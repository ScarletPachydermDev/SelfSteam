"""Recomps and decomps from the RecompLauncher catalog, set up as Steam
shortcuts.

The catalog (recomplauncher.com/pc-catalog.json) lists every recomp and,
for the ones with Easy Setup, the recomp's own recomplauncher.json under
"launcher". That file says which copy of the game the recomp needs
(inputs), how to check it (check, dumps) and how to start it (start).
SelfSteam reads that data; it uses none of RecompLauncher's code.

Covers recomps with no prepare step: Linux builds run natively,
Windows-only builds through Proton (Steam's own, set per shortcut).
"""
import fnmatch
import json
import os
import shutil
import tarfile
import tempfile
import threading
import time
import urllib.request
import zipfile
import zlib

CATALOG_URL = "https://recomplauncher.com/pc-catalog.json"
CATALOG_MAX_AGE = 3600
_CACHE_FILE = os.path.join(os.path.expanduser("~"), ".cache", "selfsteam", "recomp-catalog.json")
RECOMPS_DIR = os.path.join(os.path.expanduser("~"), ".local", "share", "selfsteam", "recomps")
_RELEASE_MARKER = ".selfsteam-release"
_UA = {"User-Agent": "SelfSteam"}

CONSOLE_NAMES = {
    "n64": "Nintendo 64", "snes": "SNES", "nes": "NES", "gb": "Game Boy",
    "gbc": "Game Boy Color", "gba": "Game Boy Advance", "ds": "Nintendo DS",
    "3ds": "Nintendo 3DS", "gc": "GameCube", "wii": "Wii", "wiiu": "Wii U",
    "switch": "Switch", "switch2": "Switch 2", "ps1": "PlayStation",
    "ps2": "PlayStation 2", "ps3": "PlayStation 3", "ps4": "PlayStation 4",
    "ps5": "PlayStation 5", "psp": "PSP", "vita": "PS Vita", "xbox": "Xbox",
    "x360": "Xbox 360", "genesis": "Genesis", "saturn": "Saturn",
    "dc": "Dreamcast", "arcade": "Arcade", "pc": "PC", "mobile": "Mobile",
    "amiga": "Amiga", "pce": "PC Engine", "other": "Other",
}

_lock = threading.Lock()
_refreshing = False

# Functions:
#   catalog() -- the cached catalog apps, refreshed in the background when old.
#   easy_setup_games() -- summaries of every Easy Setup recomp, grouped later by console.
#   find(app_id) -- one catalog app.
#   unsupported_reason(app) -- why SelfSteam cannot set it up yet, or None.
#   check_rom(app, path) -- (ok, message) for a picked copy.
#   install(app) -- downloads and unpacks the Linux release; returns the install folder.
#   shortcut_parts(app, install_dir, rom) -- (target, start_dir, launch_options).


def _fetch_catalog():
    req = urllib.request.Request(CATALOG_URL, headers=_UA)
    with urllib.request.urlopen(req, timeout=60) as resp:
        data = json.load(resp)
    if not isinstance(data.get("apps"), list):
        raise RuntimeError("Recomp catalog has no app list")
    os.makedirs(os.path.dirname(_CACHE_FILE), exist_ok=True)
    tmp = _CACHE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f)
    os.replace(tmp, _CACHE_FILE)
    return data


def _refresh_in_background():
    global _refreshing
    with _lock:
        if _refreshing:
            return
        _refreshing = True

    def run():
        global _refreshing
        try:
            _fetch_catalog()
        except Exception as e:  # noqa: BLE001 -- the cached copy stays in use
            print(f"Recomp catalog refresh failed: {e}", flush=True)
        finally:
            with _lock:
                _refreshing = False

    threading.Thread(target=run, daemon=True).start()


def catalog():
    """Every app in the catalog. A cached copy answers at once; when it
    is over an hour old a fresh one is fetched in the background for the
    next visit. Only the very first visit waits for the download."""
    try:
        age = time.time() - os.path.getmtime(_CACHE_FILE)
        with open(_CACHE_FILE) as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = _fetch_catalog()
        age = 0
    if age > CATALOG_MAX_AGE:
        _refresh_in_background()
    return data["apps"]


def find(app_id):
    return next((a for a in catalog() if a.get("id") == app_id), None)


def _is_easy_setup(app):
    return bool((app.get("support") or {}).get("easy_setup")) and isinstance(app.get("launcher"), dict)


def platform(app):
    """linux when the recomp has a Linux build, else windows (run
    through Proton), else None."""
    assets = app.get("assets") or {}
    if "linux" in assets:
        return "linux"
    if "windows" in assets:
        return "windows"
    return None


def unsupported_reason(app):
    launcher = app.get("launcher") or {}
    if platform(app) is None:
        return "No Linux or Windows build"
    if launcher.get("prepare"):
        return "Needs a setup step"
    inputs = launcher.get("inputs") or []
    if not inputs:
        return "No game copy described"
    for item in inputs:
        if item.get("optional"):
            continue
        if item.get("role", "game") not in ("game", "disc"):
            return "Needs extra files"
        if not any(f.get("type") == "file" for f in item.get("formats") or []):
            return "Needs a game folder"
    if not (launcher.get("start") or {}).get("program"):
        return "No start command"
    return None


def easy_setup_games():
    games = []
    for app in catalog():
        if not _is_easy_setup(app):
            continue
        games.append({
            "id": app["id"],
            "name": app.get("name") or app["id"],
            "game": app.get("game") or "",
            "origin": app.get("origin") or "other",
            "cover": app.get("cover") or app.get("grid") or "",
            "blurb": app.get("blurb") or "",
            "reason": unsupported_reason(app),
        })
    games.sort(key=lambda g: g["name"].lower())
    return games


def game_input(app):
    """The one required input step 1 supports."""
    for item in (app.get("launcher") or {}).get("inputs") or []:
        if not item.get("optional"):
            return item
    return None


def extensions(app):
    item = game_input(app) or {}
    out = []
    for fmt in item.get("formats") or []:
        out += ["." + e.lower().lstrip(".") for e in fmt.get("extensions") or []]
    return list(dict.fromkeys(out))


def _n64_to_z64(data):
    """N64 ROMs come in three byte orders; the header is read in .z64's."""
    magic = data[:4]
    if magic == b"\x37\x80\x40\x12":  # .v64, byte-swapped pairs
        b = bytearray(data)
        b[0::2], b[1::2] = data[1::2], data[0::2]
        return bytes(b)
    if magic == b"\x40\x12\x37\x80":  # .n64, little-endian words
        b = bytearray(len(data))
        for i in range(0, len(data) - 3, 4):
            b[i:i + 4] = data[i:i + 4][::-1]
        return bytes(b)
    return data


def check_rom(app, path):
    """(ok, message). A copy matching a listed dump is verified. Without
    a dump match, a Nintendo 64 header's game code is checked against
    the recomp's ids. Other checks are not known to SelfSteam yet, so
    such a copy passes with a warning."""
    item = game_input(app) or {}
    exts = extensions(app)
    if exts and os.path.splitext(path)[1].lower() not in exts:
        return False, f"Wrong file type: expects {', '.join(exts)}"
    size = os.path.getsize(path)
    dumps = item.get("dumps") or []
    if dumps and any(d.get("size") == size for d in dumps):
        crc = 0
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                crc = zlib.crc32(chunk, crc)
        crc_hex = f"{crc:08x}"
        for d in dumps:
            if d.get("size") == size and str(d.get("crc32", "")).lower() == crc_hex:
                return True, f"Verified: {d.get('name', 'known dump')}"
    check = item.get("check") or {}
    ids = check.get("ids") or ([check["n64_id"]] if check.get("n64_id") else [])
    if ids and app.get("origin") == "n64":
        with open(path, "rb") as f:
            header = _n64_to_z64(f.read(0x40))
        code = header[0x3B:0x3F].decode("ascii", "replace")
        if any(code == i or code[1:3] == i for i in ids):
            return True, f"Game code {code} matches"
        return False, f"Game code {code}, expected {' or '.join(ids)}: wrong game or region"
    if dumps:
        names = ", ".join(d.get("name", "?") for d in dumps)
        return True, f"Not the copy this recomp lists ({names}): it may refuse to start"
    return True, "Could not be checked"


def install_dir(app):
    return os.path.join(RECOMPS_DIR, app["id"])


def installed_tag(app):
    try:
        with open(os.path.join(install_dir(app), _RELEASE_MARKER)) as f:
            return f.read().strip()
    except OSError:
        return None


def _release(app):
    repo = app["repo"]
    tag = (app.get("linux_tag") if platform(app) == "linux" else None) or app.get("tag")
    url = (f"https://api.github.com/repos/{repo}/releases/tags/{tag}" if tag
           else f"https://api.github.com/repos/{repo}/releases/latest")
    with urllib.request.urlopen(urllib.request.Request(url, headers=_UA), timeout=30) as resp:
        return json.load(resp)


def install(app, step=lambda _msg: None):
    """Download the Linux release into its own folder, unless that
    release is already there. Unpacked beside the old folder and swapped
    in only when complete, keeping the recomp's own data folder."""
    release = _release(app)
    tag = release.get("tag_name") or ""
    dest = install_dir(app)
    if installed_tag(app) == tag and tag:
        return dest
    pattern = app["assets"][platform(app)]
    asset = next((a for a in release.get("assets") or [] if fnmatch.fnmatch(a["name"], pattern)), None)
    if not asset:
        raise RuntimeError(f"{app.get('name')}: no release file matching {pattern}")
    os.makedirs(RECOMPS_DIR, exist_ok=True)
    work = tempfile.mkdtemp(prefix=".installing-", dir=RECOMPS_DIR)
    try:
        step(f"Downloading {asset['name']}")
        archive = os.path.join(work, asset["name"])
        req = urllib.request.Request(asset["browser_download_url"], headers=_UA)
        with urllib.request.urlopen(req, timeout=600) as resp, open(archive, "wb") as f:
            shutil.copyfileobj(resp, f)
        step(f"Unpacking {asset['name']}")
        files = os.path.join(work, "files")
        os.makedirs(files)
        name = asset["name"].lower()
        if name.endswith(".zip"):
            with zipfile.ZipFile(archive) as z:
                for info in z.infolist():
                    z.extract(info, files)
                    mode = info.external_attr >> 16
                    if mode & 0o111:
                        os.chmod(os.path.join(files, info.filename), mode & 0o777)
        elif name.endswith(".appimage"):
            # Saved under the name the start command expects: releases
            # carry a version in the file name, start.program does not.
            programs = (app.get("launcher") or {}).get("start", {}).get("program") or []
            saved = next((p for p in programs if p.lower().endswith(".appimage")), asset["name"])
            shutil.move(archive, os.path.join(files, saved))
            os.chmod(os.path.join(files, saved), 0o755)
        else:
            with tarfile.open(archive) as t:
                t.extractall(files, filter="tar")
        # A release that wraps everything in one top folder: use its inside.
        entries = os.listdir(files)
        if len(entries) == 1 and os.path.isdir(os.path.join(files, entries[0])):
            files = os.path.join(files, entries[0])
        old_data = os.path.join(dest, "recompdata")
        if os.path.isdir(old_data) and not os.path.exists(os.path.join(files, "recompdata")):
            shutil.move(old_data, os.path.join(files, "recompdata"))
        old_rom = os.path.join(dest, "rom")
        if os.path.isdir(old_rom) and not os.path.exists(os.path.join(files, "rom")):
            shutil.move(old_rom, os.path.join(files, "rom"))
        with open(os.path.join(files, _RELEASE_MARKER), "w") as f:
            f.write(tag)
        if os.path.exists(dest):
            shutil.rmtree(dest)
        shutil.move(files, dest)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    os.makedirs(os.path.join(dest, "recompdata"), exist_ok=True)
    return dest


def keep_rom(app, path):
    """A zipped copy is unpacked into the recomp's own rom folder, since
    the recomp opens the ROM itself. An unzipped one stays where it is."""
    if not path.lower().endswith(".zip"):
        return path
    exts = extensions(app)
    with zipfile.ZipFile(path) as z:
        names = [n for n in z.namelist() if not n.endswith("/")]
        wanted = [n for n in names if os.path.splitext(n)[1].lower() in exts] or names
        if not wanted:
            raise RuntimeError(f"{os.path.basename(path)} is empty")
        member = max(wanted, key=lambda n: z.getinfo(n).file_size)
        out_dir = os.path.join(install_dir(app), "rom")
        os.makedirs(out_dir, exist_ok=True)
        out = os.path.join(out_dir, os.path.basename(member))
        with z.open(member) as src, open(out, "wb") as dst:
            shutil.copyfileobj(src, dst)
    return out


def _fill(text, values):
    for key, value in values.items():
        text = text.replace("{" + key + "}", value)
    return text


def _quote(arg):
    if arg and not any(c in arg for c in ' "\'\\$`&;|<>()*?'):
        return arg
    return '"' + arg.replace("\\", "\\\\").replace('"', '\\"') + '"'


def shortcut_parts(app, dest, rom):
    """(target, start_dir, launch_options) from the recomp's start block."""
    launcher = app["launcher"]
    start = launcher["start"]
    item = game_input(app) or {}
    home = os.path.expanduser("~")
    values = {
        "install": dest, "data": os.path.join(dest, "recompdata"), "home": home,
        "documents": os.path.join(home, "Documents"),
        "local": os.path.join(home, ".local", "share"), "appdata": os.path.join(home, ".local", "share"),
        "config": os.path.join(home, ".config"), f"input:{item.get('id', 'game')}": rom,
    }
    program = None
    for candidate in start["program"]:
        for base in (dest, os.path.join(dest, "usr", "bin")):
            path = os.path.join(base, _fill(candidate, values))
            if os.path.isfile(path) and path.lower().endswith(".exe") == (platform(app) == "windows"):
                program = path
                break
        if program:
            break
    if not program:
        raise RuntimeError(f"{app.get('name')}: none of {start['program']} found in the release")
    if platform(app) == "linux":
        os.chmod(program, os.stat(program).st_mode | 0o111)
    args = []
    for arg in start.get("args") or []:
        filled = _fill(arg, values)
        if "{input:" in filled:
            continue  # an input that was not given: the argument is dropped whole
        args.append(_quote(filled))
    env = [f"{k}={_quote(_fill(str(v), values))}" for k, v in (start.get("env") or {}).items()]
    launch_options = " ".join(args)
    if env:
        launch_options = " ".join(env) + " %command% " + launch_options
    return f'"{program}"', f'"{dest}"', launch_options.strip()
