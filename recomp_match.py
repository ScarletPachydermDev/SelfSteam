"""Finds recomps of a ROM picked in the RetroArch or
Emulators tab, for the "Recomp available" line under it.

A game is matched on its console and its title. The title comes from
No-Intro/Redump by checksum (small files, and files inside a .zip, whose
checksums are stored in it), from the disc's or package's own header, or
from the file name. A match says a recomp of the game exists; whether
this copy suits it is only said when the recomp lists what it needs."""
import os
import re
import unicodedata
import urllib.parse
import zipfile
import zlib

import archives
import recomps
import standalone_emulators

# Larger files are not read whole on a page load.
_READ_LIMIT = 80 << 20
_SHOWN = 3

# RetroArch tab groups and Emulators tab consoles, as RecompLauncher ids.
_CONSOLES = {
    "Atari 2600": {"atari2600"}, "Commodore Amiga": {"amiga"},
    "Game Boy": {"gb", "gbc"}, "Game Boy Color": {"gb", "gbc"}, "Game Boy Advance": {"gba"},
    "Nintendo (NES)": {"nes"}, "Super Nintendo": {"snes"}, "Nintendo 64": {"n64"},
    "Nintendo DS": {"ds"}, "Nintendo 3DS": {"3ds"}, "PSP": {"psp"}, "PlayStation Portable": {"psp"},
    "PlayStation 1": {"ps1"}, "PlayStation": {"ps1"}, "PlayStation 2": {"ps2"},
    "PlayStation 3": {"ps3"}, "PlayStation 4": {"ps4"}, "PlayStation Vita": {"vita"},
    "Sega 32X": {"s32x"}, "Sega Dreamcast": {"dc"}, "Sega Game Gear": {"gg"},
    "Sega Genesis": {"genesis"}, "Sega Saturn": {"saturn"}, "TurboGrafx-16 / PC Engine": {"pce"},
    "Nintendo GameCube / Wii": {"gc", "wii"}, "Nintendo Wii U": {"wiiu"}, "Nintendo Switch": {"switch"},
    "Original Xbox": {"xbox"}, "Xbox 360": {"x360"},
}


def ra_consoles(console):
    """"Nintendo 64 - Mupen64Plus" (the RetroArch tab's pick) as ids."""
    return next((ids for name, ids in _CONSOLES.items()
                 if console == name or console.startswith(name + " - ")), set())


def em_consoles(emulator):
    entry = standalone_emulators.EMULATORS.get(emulator) or {}
    return _CONSOLES.get(entry.get("consoles"), set())


def _key(title):
    """A title as compared: no tags, punctuation, articles or case."""
    text = re.sub("[™®©]", "", title)
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()
    text = re.sub(r"\[[^\]]*\]|\([^)]*\)", " ", text)
    text = re.sub(r"\b(game of the year|goty)( edition)?\b", " ", text)
    moved = re.match(r"(.*?), (the|an?)\b(.*)", text)  # "Legend of Zelda, The - ..."
    if moved:
        text = moved[1] + moved[3]
    text = re.sub(r"(?<=\w)'(?=\w)", "", text)
    return "".join(w for w in re.findall(r"[a-z0-9]+", text) if w not in ("the", "a", "an", "and", "version"))


def _stem(name):
    """File name without its extensions (Game.dec.iso, Game.nsp.zip)."""
    name = re.split(r"[\\/]", name)[-1]
    # Download sites' own tags: "Game SWITCHROM.APP.xci", "Game(site.com).nsp".
    name = re.sub(r"\b[\w-]+\.(com|net|org|app)\b", " ", name, flags=re.I)
    while True:
        stem, ext = os.path.splitext(name)
        if not stem or not re.fullmatch(r"\.[A-Za-z0-9]{1,5}", ext) or ext[1:].isdigit():
            return name
        name = stem.strip()


def _crc_title(crc):
    return recomps._nointro().get(f"{crc:08x}")


def _disc_title(path):
    """The title in a GameCube/Wii disc's header: at the start of an
    .iso, 0x200 into a .wbfs and 0x58 into an .rvz."""
    start = {".iso": 0, ".gcm": 0, ".wbfs": 0x200, ".rvz": 0x58}.get(os.path.splitext(path)[1].lower())
    if start is None:
        return None
    with open(path, "rb") as f:
        f.seek(start)
        head = f.read(0x60)
    if head[0x18:0x1C] != b"\x5d\x1c\x9e\xa3" and head[0x1C:0x20] != b"\xc2\x33\x9f\x3d":
        return None
    return head[0x20:0x60].split(b"\0")[0].decode("latin-1").strip()


def _ps4_title(path):
    sfo = os.path.join(os.path.dirname(path), "sce_sys", "param.sfo")
    if os.path.basename(path).lower() != "eboot.bin" or not os.path.isfile(sfo):
        return None
    return standalone_emulators._parse_psf(sfo).get("TITLE")


def _titles(path, consoles):
    titles = [_stem(path)]
    if path.lower().endswith(".zip"):
        with zipfile.ZipFile(path) as z:
            files = [i for i in z.infolist() if not i.is_dir()]
        # An archive of many files is a set, not one game: its own name only.
        if len(files) <= 20:
            for info in files:
                titles += [_stem(info.filename), _crc_title(info.CRC)]
    elif archives.is_archive(path):
        members = archives._members(path)
        if len(members) <= 20:
            titles += [_stem(m) for m in members]
    elif consoles & {"gc", "wii"}:
        titles.append(_disc_title(path))
    elif "ps4" in consoles:
        titles.append(_ps4_title(path))
    elif os.path.getsize(path) <= _READ_LIMIT:
        with open(path, "rb") as f:
            data = f.read()
        if "n64" in consoles:
            data = recomps._n64_to_z64(data)
        elif "snes" in consoles and len(data) % 1024 == 512:
            data = data[512:]
        titles.append(_crc_title(zlib.crc32(data)))
    return [t for t in titles if t]


def _main_title(title):
    """"Wave Race 64 - Kawasaki Jet Ski" -> "Wave Race 64". Only with a
    number in it: "Tomb Raider - ..." would be taken for the first game."""
    head = re.split(r"\s+-\s+|:\s+", title)[0]
    return head if head != title and re.search(r"\d", head) else None


_index = (None, {})


def _games():
    """(console, title) -> the recomps with a Linux or Windows build."""
    global _index
    try:
        stamp = os.path.getmtime(recomps._CACHE_FILE)
    except OSError:
        recomps._refresh_in_background()  # never downloaded yet: not waited for
        return {}
    if _index[0] != stamp:
        table = {}
        for app in recomps.catalog():
            if recomps.platform(app) is None or app.get("id") in recomps._NOT_LINUX_IDS:
                continue
            for game in (app.get("game") or "").split(";"):
                if _key(game):
                    table.setdefault((app.get("origin"), _key(game)), []).append(app)
        _index = (stamp, table)
    return _index[1]


def _pick_for(app, path):
    """(input id, path to hand over, problem) for this copy in the
    recomp's own page; no path when it is known not to suit."""
    for item in recomps.shown_inputs(app):
        if item.get("role", "game") not in ("game", "disc") or item.get("switch_keys"):
            continue
        exts, takes_file, takes_folder = recomps.input_kinds(item)
        if takes_folder and os.path.basename(path).lower() == "eboot.bin":
            path = os.path.dirname(path)
        elif not takes_file:
            return None, None, "needs a game folder"
        elif exts and os.path.splitext(path)[1].lower() not in exts and not archives.is_archive(path):
            return None, None, f"needs {' or '.join(exts)}"
        iid = item.get("id", "game")
        # Checking a large disc reads all of it: left to the recomp's page.
        if os.path.isfile(path) and os.path.getsize(path) > _READ_LIMIT:
            return iid, path, None
        ok, _message = recomps.check_input(app, item, path)
        if ok:
            return iid, path, None
        wanted = " or ".join(recomps.expected_copy(app, item))
        return None, None, f"needs {wanted}" if wanted else "needs another copy"
    return None, None, None


def _kind(app):
    """"ready" (SelfSteam can create it), "unsupported" (Easy Setup, but
    needs something SelfSteam lacks) or "manual" (no Easy Setup)."""
    if not recomps._is_easy_setup(app):
        return "manual"
    return "unsupported" if recomps.unsupported_reason(app) else "ready"


def launcher_url(app):
    """RecompLauncher's page for the game, which lists all its recomps;
    it only has one for two or more, else the recomp's own page."""
    title = app.get("title")
    if title and sum(a.get("title") == title for a in recomps.catalog()) > 1:
        return "https://recomplauncher.com/games/" + urllib.parse.quote(title)
    return "https://recomplauncher.com/game/" + urllib.parse.quote(app["id"])


_found = {}


def _apps(games, titles, consoles):
    keys = {_key(t) for t in titles if t} - {""}
    return {app["id"]: app for k in keys for c in consoles for app in games.get((c, k), [])}


def find(path, consoles, names=()):
    """The recomps of a picked ROM: [{app, kind, input, path, problem}],
    the ones this copy suits first, then by downloads. All of one kind:
    those that can't be created here are only told when none can. names:
    what the user calls it, for a file name that doesn't tell."""
    if not path or not consoles or not os.path.isfile(path):
        return []
    try:
        games = _games()
        stat = os.stat(path)
        key = (path, stat.st_size, stat.st_mtime, tuple(sorted(consoles)), tuple(names), _index[0])
        if key not in _found:
            titles = _titles(path, consoles)
            apps = (_apps(games, titles, consoles)
                    or _apps(games, [_main_title(t) for t in titles], consoles)
                    or _apps(games, names, consoles))
            out = []
            kinds = {i: _kind(a) for i, a in apps.items()}
            kind = next((k for k in ("ready", "unsupported", "manual") if k in kinds.values()), None)
            for app in (a for i, a in apps.items() if kinds[i] == kind):
                iid, pick, problem = _pick_for(app, path) if kind == "ready" else (None, None, None)
                out.append({"app": app, "kind": kind, "input": iid, "path": pick, "problem": problem})
            out.sort(key=lambda m: (bool(m["problem"]), -int(m["app"].get("downloads") or 0)))
            if len(_found) > 200:
                _found.clear()
            _found[key] = out[:_SHOWN]
        return _found[key]
    except Exception as e:  # noqa: BLE001 -- only a hint: never breaks the tab
        print(f"Recomp match failed for a picked ROM: {e}", flush=True)
        return []
