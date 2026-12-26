"""Recomps and decomps from the RecompLauncher catalog, set up as Steam
shortcuts.

The catalog (recomplauncher.com/pc-catalog.json) lists every recomp and,
for the ones with Easy Setup, the recomp's own recomplauncher.json under
"launcher". That file says which copy of the game the recomp needs
(inputs), how to check it (check, dumps) and how to start it (start).
SelfSteam reads that data; it uses none of RecompLauncher's code.

Linux builds run natively, Windows-only builds through Proton (Steam's
own, set per shortcut). A prepare step runs only for Linux builds so far.
"""
import fnmatch
import gzip
import disc_images
import subprocess
import json
import hashlib
import os
import re
import shutil
import stat
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.request
import zipfile
import zlib

import archives
import host_exec
import xdvdfs

CATALOG_URL = "https://recomplauncher.com/pc-catalog.json"
CATALOG_MAX_AGE = 3600
_CACHE_FILE = os.path.join(os.path.expanduser("~"), ".cache", "selfsteam", "recomp-catalog.json")
RECOMPS_DIR = os.path.join(os.path.expanduser("~"), ".local", "share", "selfsteam", "recomps")
_RELEASE_MARKER = ".selfsteam-release"
_RELEASE_FILES = ".selfsteam-files.json"
# The release its setup step last ran for.
_SETUP_MARKER = ".selfsteam-setup"
_INPUTS_FILE = ".selfsteam-inputs.json"  # the files its setup was given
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
    "amiga": "Amiga", "pce": "PC Engine", "atari2600": "Atari 2600",
    "vb": "Virtual Boy", "s32x": "Sega 32X", "gg": "Game Gear", "cdi": "Philips CD-i", "xseries": "Xbox Series",
    "other": "Other",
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
#   newer_release(app) -- the tag an update would install, or None.
#   update(app, used) -- installs it when the shortcuts keep working, else NeedsSetup.
#   shortcut_parts(app, install_dir, rom) -- (target, start_dir, launch_options).


_catalog_lock = threading.Lock()
_scores_lock = threading.Lock()


def _download_json(url, cache_file, pick):
    """Downloads url's JSON, keeps pick(data) in cache_file and returns it.
    Asks only for what changed since the cached copy: when nothing did,
    the site answers so in a few bytes and the cached copy is returned."""
    tag_file = cache_file + ".tag"
    headers = {**_UA, "Accept-Encoding": "gzip"}
    cached = None
    try:
        with open(cache_file) as f:
            cached = json.load(f)
        with open(tag_file) as f:
            headers.update(json.load(f))
    except (OSError, ValueError):
        pass
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=60) as resp:
            raw = resp.read()
            if resp.headers.get("Content-Encoding") == "gzip":
                raw = gzip.decompress(raw)
            tags = {ask: resp.headers[got] for ask, got in
                    (("If-None-Match", "ETag"), ("If-Modified-Since", "Last-Modified")) if resp.headers.get(got)}
    except urllib.error.HTTPError as e:
        if e.code != 304 or cached is None:
            raise
        os.utime(cache_file)  # checked just now
        return cached
    data = pick(json.loads(raw))
    os.makedirs(os.path.dirname(cache_file), exist_ok=True)
    # The tag goes first and comes back last, so it never outlives its copy.
    if os.path.exists(tag_file):
        os.remove(tag_file)
    for path, content in ((cache_file, data), (tag_file, tags)):
        with open(path + ".tmp", "w") as f:
            json.dump(content, f)
        os.replace(path + ".tmp", path)
    return data


def _fetch_catalog():
    def pick(data):
        if not isinstance(data.get("apps"), list):
            raise RuntimeError("Recomp catalog has no app list")
        return data
    with _catalog_lock:
        return _download_json(CATALOG_URL, _CACHE_FILE, pick)


def refresh(wait=6):
    """Brings the catalog and the player reports up to date, for when the
    page is opened. Waits that many seconds at most: on a slow connection,
    or with the site down, the page shows the cached copy."""
    def run(fetch):
        try:
            fetch()
        except Exception as e:  # noqa: BLE001 -- the cached copy stays in use
            print(f"Recomp list refresh failed: {e}", flush=True)
    threads = [threading.Thread(target=run, args=(f,), daemon=True) for f in (_fetch_catalog, _fetch_scores)]
    for t in threads:
        t.start()
    end = time.time() + wait
    for t in threads:
        t.join(max(0, end - time.time()))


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
    """Every app in the catalog, from the cached copy. Opening the page
    brings that up to date (refresh); when it is over an hour old anyway
    (the page left open), a fresh one is fetched in the background."""
    try:
        age = time.time() - os.path.getmtime(_CACHE_FILE)
        with open(_CACHE_FILE) as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = _fetch_catalog()
        age = 0
    if age > CATALOG_MAX_AGE:
        _refresh_in_background()
    return data["apps"] + _infinity_apps(data["apps"])


# Builds of recomps the catalog has, with online play on the Infinity
# network (infinitymp) added by its developers. Each is its original's
# entry with these fields over it: same game, files and artwork.
#   base -- the original's id in the catalog.
#   env -- what turns Infinity on when Infinity Launcher isn't what starts it.
#   notice -- what the Recomps page says before it is created.
_INFINITY_APPS = {
    "overbright-infinity": {
        "base": "overbright",
        "name": "Overbright (Infinity online)",
        "repo": "InfinityMP/overbright",
        "assets": {"linux": "overbright-*-linux-x86_64.zip"},
        "env": {"OVERBRIGHT_INFINITY": "1"},
        # Signing in is only in Infinity Launcher; the game reads the
        # account it saved (docs/playing/infinity.md in its repo).
        "notice": "Online play needs Infinity Launcher once, to sign in with Discord: it is in Apps, under Others. "
                  "The game sends Infinity your race results, offline races included.",
    },
}
# What the catalog says of the original only: its releases, and the
# title RecompLauncher groups a game's recomps by.
_RELEASE_KEYS = ("title", "tag", "linux_tag", "version", "released", "released_at", "size", "files", "downloads", "stars",
                 "issues", "releases", "handheld", "players")


def _infinity_apps(apps):
    found = []
    for app_id, own in _INFINITY_APPS.items():
        base = next((a for a in apps if a.get("id") == own["base"]), None)
        if base and _is_easy_setup(base):
            kept = {k: v for k, v in base.items() if k not in _RELEASE_KEYS}
            found.append({**kept, **own, "id": app_id})
    return found


def original_id(app):
    """The catalog's id for the recomp an Infinity build comes from; any
    other recomp's own id. What SelfSteam knows of a game is kept by it."""
    return app.get("base") if app["id"] in _INFINITY_APPS else app["id"]


def page_url(app_id):
    """A recomp's page: RecompLauncher's, or its GitHub for one it doesn't list."""
    own = _INFINITY_APPS.get(app_id)
    return f"https://github.com/{own['repo']}" if own else f"https://recomplauncher.com/game/{app_id}"


SCORES_URL = "https://recomplauncher.com/api/play.php?a=scores"
_SCORES_FILE = os.path.join(os.path.dirname(_CACHE_FILE), "recomp-scores.json")
_scores_refreshing = False


def _fetch_scores():
    def pick(data):
        if not isinstance(data.get("pc"), dict):
            raise RuntimeError("Player reports have no pc list")
        return data["pc"]
    with _scores_lock:
        return _download_json(SCORES_URL, _SCORES_FILE, pick)


def scores():
    """Player reports per recomp id, from the same site: score, number of
    reports, runs/issues/broken, and per system (linux, deck...). Cached
    and refreshed in the background like the catalog; when they cannot
    be had at all the page simply shows none."""
    global _scores_refreshing
    try:
        age = time.time() - os.path.getmtime(_SCORES_FILE)
        with open(_SCORES_FILE) as f:
            data = json.load(f)
    except (OSError, ValueError):
        try:
            return _fetch_scores()
        except Exception as e:  # noqa: BLE001 -- reports are extra, never block the page
            print(f"Player reports unavailable: {e}", flush=True)
            return {}
    if age > CATALOG_MAX_AGE:
        with _lock:
            start = not _scores_refreshing
            _scores_refreshing = True
        if start:
            def run():
                global _scores_refreshing
                try:
                    _fetch_scores()
                except Exception as e:  # noqa: BLE001
                    print(f"Player reports refresh failed: {e}", flush=True)
                finally:
                    with _lock:
                        _scores_refreshing = False
            threading.Thread(target=run, daemon=True).start()
    return data


def find(app_id):
    app = next((a for a in catalog() if a.get("id") == app_id), None)
    return with_own_launcher(app) if app else None


# What a Linux release's own recomplauncher.json says over the catalog's.
_OWN_LAUNCHER_KEYS = ("prepare", "start", "config", "settings")
_OWN_LAUNCHER_CACHE = ".selfsteam-launcher.json"


def _own_launcher(dest, tag):
    """The recomplauncher.json a release ships, beside its files or
    inside its AppImage (taken out once per release), or None."""
    try:
        with open(os.path.join(dest, "recomplauncher.json"), encoding="utf-8-sig") as f:
            return json.load(f)
    except (OSError, ValueError):
        pass
    cache = os.path.join(dest, _OWN_LAUNCHER_CACHE)
    try:
        with open(cache) as f:
            cached = json.load(f)
        if cached.get("tag") == tag:
            return cached.get("launcher")
    except (OSError, ValueError):
        pass
    launcher = None
    for name in sorted(os.listdir(dest)):
        if not name.lower().endswith(".appimage"):
            continue
        work = tempfile.mkdtemp(prefix=".launcher-", dir=dest)
        try:
            # On the host, like every other run of a recomp's files.
            subprocess.run(host_exec.wrap(["env", "-C", work, os.path.join(dest, name),
                                           "--appimage-extract", "recomplauncher.json"]),
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60)
            with open(os.path.join(work, "squashfs-root", "recomplauncher.json"), encoding="utf-8-sig") as f:
                launcher = json.load(f)
            break
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
        finally:
            shutil.rmtree(work, ignore_errors=True)
    with open(cache, "w") as f:
        json.dump({"tag": tag, "launcher": launcher}, f)
    return launcher


def with_own_launcher(app):
    """The catalog holds one setup file per recomp, often the Windows
    release's, naming .exe programs its Linux release doesn't have. Once
    a Linux release is installed, the setup step, start and settings come
    from the file it ships. The inputs stay the catalog's: they are what
    the page asked for."""
    tag = installed_tag(app)
    if not tag:
        return app
    return _with_launcher_of(app, install_dir(app), tag)


def _with_launcher_of(app, folder, tag):
    """app as the release in that folder describes it."""
    if platform(app) != "linux" or not isinstance(app.get("launcher"), dict):
        return app
    try:
        own = _own_launcher(folder, tag)
    except OSError:
        own = None
    if not isinstance(own, dict) or not (own.get("start") or {}).get("program"):
        return app
    launcher = {k: v for k, v in app["launcher"].items() if k not in _OWN_LAUNCHER_KEYS}
    launcher.update({k: own[k] for k in _OWN_LAUNCHER_KEYS if own.get(k)})
    return {**app, "launcher": launcher}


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


_INPUT_ROLES = ("game", "disc", "dlc", "update", "other", "key")


def inputs(app):
    launcher = app.get("launcher") or {}
    if launcher.get("inputs"):
        return _pc_disc_inputs(app, _switch_inputs(app, launcher["inputs"]))
    game = launcher.get("game")
    if isinstance(game, dict):
        return _pc_disc_inputs(app, _switch_inputs(app, [_game_as_input(game)]))
    return []


# Files that show a PC game's folder is the right one, for recomps that
# only ask for "your game folder": a disc image is checked against them
# when it is picked. Overbright's are the ones its own --check-game needs.
_FOLDER_FILES = {
    "overbright": ["GLOBAL/GlobalB.lzc", "GLOBAL/GLOBALB.BUN", "GLOBAL/InGameCommon.bun", "FRONTEND/FrontB.lzc",
                   "LANGUAGES/English.bin", "CARS/TEXTURES.BIN", "CARS/WHEELS/TEXTURES.BIN",
                   "TRACKS/L4RA.BUN", "TRACKS/STREAML4RA.BUN"],
}
# A recomp's own check of a game folder, run once SelfSteam has made it
# from discs: its "error" lines stop Create.
FOLDER_CHECKS = {"overbright": ["game", "--check-game", "{folder}"]}


def _pc_disc_inputs(app, items):
    """A PC recomp that asks for the installed game's folder also takes
    the game's discs (.iso, .bin/.cue): SelfSteam copies the files off
    them into a folder (discs_into), and a second disc row is there for
    games that came on two."""
    if app.get("origin") != "pc":
        return items
    out = []
    for item in items:
        out.append(item)
        _exts, takes_file, takes_folder = input_kinds(item)
        if takes_folder and not takes_file and item.get("role", "game") == "game":
            iid = item.get("id", "game")
            out[-1] = {**item, "disc_images": True, "needs_files": _FOLDER_FILES.get(original_id(app)) or []}
            out.append({"id": f"{iid}-disc2", "role": "disc", "optional": True, "disc_for": iid, "by_selfsteam": True,
                        "label": "Disc 2 (.iso or .bin/.cue)", "title": "Disc 2",
                        "formats": [{"type": "file", "extensions": ["iso", "bin", "cue", "img"]}],
                        "needs": "Game's second disc, if it came on more than one"})
    return out


def is_checked(app, item):
    """Whether SelfSteam can tell a picked copy is right before Create."""
    return bool(item.get("needs_files") or item.get("contains") or (item.get("check") or {}) or item.get("sha256")
                or item.get("dumps") or item.get("switch_unpack") or item.get("switch_update_for")
                or item.get("switch_keys") or item.get("disc_for") or app.get("origin") == "n64")


def disc_check(item, paths):
    """(ok, message) for the discs picked for a folder input."""
    names = set()
    for p in paths:
        try:
            names |= {n.lower() for n in disc_images.list_files(p)}
        except (OSError, ValueError) as e:
            return False, f"{os.path.basename(p)}: {e}"
    want = item.get("needs_files") or []
    if not want:
        return True, "Disc: files copied out on Create"
    have = [w for w in want if w.lower() in names]
    if not have:
        return False, "Disc doesn't have game's files (repack or another game?): try another copy"
    if len(have) < len(want):
        return False, "Has only part of game's files: add its other disc too"
    return True, "Disc: has game's files, copied out on Create"


def needs_other_disc(item, path):
    """Whether a picked disc holds only part of the game's files, so its
    Disc 2 row is shown. Needs the game's file list to tell."""
    if not (path and os.path.isfile(path) and disc_images.is_disc_image(path)):
        return False
    ok, message = disc_check(item, [path])
    return not ok and message.startswith("Has only part")


def unpack_discs(app, item, picked, on_progress=lambda _d, _t: None):
    """Copy the files off the picked discs into one folder beside the
    install, and return the folder holding the game's files."""
    iid = item.get("id", "game")
    discs = [picked[iid]] + [picked[k] for k in sorted(picked) if k.startswith(f"{iid}-disc")]
    dest = os.path.join(unpacked_dir(app), f"discs-{iid}")
    marker = os.path.join(dest, ".selfsteam-unpacked")
    stamp = json.dumps([[p, os.path.getsize(p)] for p in discs])
    if os.path.isfile(marker) and open(marker).read() == stamp:
        return _game_root(dest, item)
    if os.path.isdir(dest):
        _make_writable(dest)
        shutil.rmtree(dest)
    os.makedirs(dest)
    for n, disc in enumerate(discs):
        disc_images.extract(disc, dest, lambda d, t, n=n: on_progress(n * 1000 + d * 1000 // max(t, 1), len(discs) * 1000))
    _make_writable(dest)
    with open(marker, "w") as f:
        f.write(stamp)
    return _game_root(dest, item)


def run_folder_check(app, dest, check, folder):
    """Run the recomp's own game-folder check: its "error" lines, or
    None when it found nothing wrong (warnings don't stop Create)."""
    exe = next((os.path.join(r, check[0]) for r, _d, f in os.walk(dest) if check[0] in f), None)
    if not exe:
        return None  # not there to ask: the recomp checks it at start
    argv = host_exec.wrap([exe, *[a.replace("{folder}", folder) for a in check[1:]]])
    try:
        out = subprocess.run(argv, capture_output=True, text=True, errors="replace", timeout=300).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    errors = [ln.strip()[len("error:"):].strip() for ln in out.splitlines() if ln.strip().lower().startswith("error:")]
    return f"Game files aren't usable: {'; '.join(errors)}" if errors else None


def _game_root(dest, item):
    """The folder (dest or one below it) that has the game's files."""
    want = item.get("needs_files") or []
    if not want:
        return dest
    for root, dirs, _files in os.walk(dest):
        if root.count(os.sep) - dest.count(os.sep) > 2:
            dirs[:] = []
            continue
        if not _missing_contents({"contains": want[:2]}, root):
            return root
    return dest


SWITCH_KEYS_ID = "selfsteam-keys"


_UPDATE_NEEDED = re.compile(r"needed with|required with|not needed when", re.I)


def _needed_updates(items):
    """An update marked optional only because the game can also be picked
    as an extracted folder that has it ("Needed with a .xci or .nsp
    game"): the game is asked for as a file, and the update required."""
    game = next((i for i in items if i.get("role", "game") == "game"), None)
    if not game:
        return items
    exts, takes_file, takes_folder = input_kinds(game)
    if not (takes_file and takes_folder and exts and set(exts) <= {".nsp", ".xci", ".nsz", ".xcz"}):
        return items
    if not any(i.get("role") == "update" and i.get("optional") and _UPDATE_NEEDED.search(i.get("label") or "") for i in items):
        return items
    out = []
    for i in items:
        if i is game:
            i = {**i, "formats": [f for f in i["formats"] if f.get("type") != "folder"],
                 "label": re.sub(r",? or (a|the) folder\b.*$", "", i.get("label") or "", flags=re.S)}
        elif i.get("role") == "update" and _UPDATE_NEEDED.search(i.get("label") or ""):
            i = {**i, "optional": False}
        out.append(i)
    return out


def _switch_inputs(app, items):
    """A Switch recomp that asks for the game's files already unpacked
    (a folder with exefs and romfs) is given the player's own NSP or XCI
    instead, plus its update: SelfSteam unpacks them with the player's
    prod.keys (switch_unpack). Every Switch recomp's keys input is shown,
    filled in with the keys Ryubing or Eden already have."""
    if app.get("origin") != "switch":
        return items
    # RecompLauncher keeps one prod.keys for every recomp; the setup file
    # only names it. Here it is an ordinary keys input.
    items = [{**{k: v for k, v in i.items() if k != "shared"}, "role": "key",
              "formats": [{"type": "file", "extensions": ["keys"]}]}
             if i.get("shared") == "switch.prod-keys" else i for i in items]
    items = _needed_updates(items)
    out, unpacked = [], []
    has_update = any(i.get("role") == "update" for i in items)
    for item in items:
        _exts, takes_file, takes_folder = input_kinds(item)
        if takes_folder and not takes_file and item.get("role", "game") == "game":
            label = item.get("label") or ""
            version = re.search(r"\bv?(\d+\.\d+\.\d+)\b", label)
            new = {k: v for k, v in item.items() if k not in ("formats", "check", "contains", "label", "help")}
            new.update({"label": "Base game (.nsp or .xci)", "switch_unpack": True, "by_selfsteam": True,
                        "formats": [{"type": "file", "extensions": ["nsp", "xci"]}],
                        "needs": f"{app.get('game') or 'The game'} base game"})
            out.append(new)
            unpacked.append(item.get("id", "game"))
            if not has_update:
                # Required when the recomp names a version past 1.0.0.
                out.append({"id": f"{item.get('id', 'game')}-update", "role": "update",
                            "optional": not (version and version.group(1) != "1.0.0"),
                            "label": "Update (.nsp)", "switch_update_for": item.get("id", "game"), "by_selfsteam": True,
                            "formats": [{"type": "file", "extensions": ["nsp"]}],
                            "needs": f"Update {version.group(1)}" if version else "Its latest update"})
            continue
        if item.get("role") == "key":
            kind = "title" if "title" in (item.get("label") or "").lower() + item.get("id", "") else "prod"
            item = {**item, "switch_keys": kind, "title": "Select title keys" if kind == "title" else "Select keys"}
        out.append(item)
    if unpacked and not any(i.get("switch_keys") == "prod" for i in out):
        out.append({"id": SWITCH_KEYS_ID, "role": "key", "label": "prod.keys", "switch_keys": "prod", "title": "Select keys", "by_selfsteam": True,
                    "formats": [{"type": "file", "extensions": ["keys"]}]})
    return out


def installed_switch_keys(kind="prod"):
    """The prod.keys (or title.keys beside it) Ryubing or Eden already
    use, and the emulator's name; (None, None) if none are installed."""
    import standalone_emulators
    path = standalone_emulators.switch_prod_keys_path()
    if not path:
        return None, None
    if kind == "title":
        path = os.path.join(os.path.dirname(path), "title.keys")
        if not os.path.isfile(path):
            return None, None
    low = path.lower()
    owner = "Ryubing" if "ryujinx" in low or "ryubing" in low else "Eden" if "eden" in low else "an emulator"
    return path, owner


def unpack_switch(app, item, picked, on_progress=lambda _d, _t: None):
    """The folder a Switch recomp gets for its base game input: the
    picked NSP or XCI, with its update, unpacked once beside the
    install."""
    import switch_unpack
    iid = item.get("id", "game")
    update = next((picked.get(i.get("id")) for i in inputs(app)
                   if i.get("switch_update_for") == iid or (i.get("role") == "update" and not i.get("switch_update_for"))), None)
    keys = next((picked.get(i.get("id")) for i in inputs(app) if i.get("switch_keys") == "prod"), None)
    keys = keys or installed_switch_keys()[0]
    if not keys:
        raise RuntimeError("Needs prod.keys to unpack the game")
    # Not unpacked_dir/<iid>: a picked archive is unpacked there.
    dest = os.path.join(unpacked_dir(app), f"switch-{iid}")
    marker = os.path.join(dest, ".selfsteam-unpacked")
    source = json.dumps([picked.get(iid), update])
    if os.path.isfile(marker) and open(marker).read() == source:
        return dest
    shutil.rmtree(dest, ignore_errors=True)
    os.makedirs(dest)
    try:
        switch_unpack.unpack(picked[iid], update, keys, dest, on_progress)
    except switch_unpack.UnpackError as e:
        shutil.rmtree(dest, ignore_errors=True)
        raise RuntimeError(str(e)) from None
    with open(marker, "w") as f:
        f.write(source)
    return dest


def _game_as_input(game):
    """The older single-game form ("game": {kind, label, dumps, check})
    as one input with the id game, filled in as {game} at start."""
    kind = game.get("kind") or "iso"
    label = game.get("label") or ""
    # Its file types are only named in the label (".sfc or .smc").
    exts = list(dict.fromkeys(re.findall(r"(?<![\w])\.([a-z0-9]{2,4})\b", label.lower())))
    formats = []
    if kind in ("iso", "iso_or_folder"):
        formats.append({"type": "file", "extensions": exts})
    if kind in ("folder", "iso_or_folder"):
        formats.append({"type": "folder"})
    item = {"id": "game", "role": "game", "label": label, "formats": formats}
    for key in ("dumps", "check", "into", "name"):
        if game.get(key):
            item[key] = game[key]
    return item


# Recomps found not to work on Linux, even through Proton: their setup
# needs something only Windows has. Listed greyed out with this label.
NOT_LINUX = "Not Linux compatible"
_NOT_LINUX_IDS = {
    # Its setup builds both games with PowerShell and Microsoft's C++
    # Build Tools (Visual Studio 2022).
    "supermonacoduo-remix-recomp",
    # Its setup runs build scripts through Windows PowerShell 5.1, which
    # Proton does not have.
    "star-fox-assault-recomp",
    # Their setup .cmd runs a PowerShell script (the same kit for both).
    "baroque-saturnrecomp",
    "virus-saturnrecomp",
    # Sets up fine, but Play hands the game to a PowerShell script.
    "rayman3-hd-recompiled",
    # Prepare.cmd runs PowerShell (BioShock 2 is the same developer's kit).
    "bioshock360productrelease",
    "bioshock2360productrelease",
    # Found by reading each Windows release's setup and start scripts
    # (2026-12-11): all hand their work to PowerShell.
    "ssx-recomp-2", "wwe-low-recomp", "opennighthawk", "mercenaries-recompiled-2",
    "mercenaries-recompiled-3", "tfu-recomp-release", "sr2-recomp-release", "starfall",
    "bomberman-ultra-live-recomp", "sws-recomp-release",
}


def unsupported_reason(app):
    if app.get("id") in _NOT_LINUX_IDS:
        return NOT_LINUX
    launcher = app.get("launcher") or {}
    if platform(app) is None:
        return "No Linux or Windows build"
    if launcher.get("prepare") and platform(app) == "windows" and not proton_path():
        return "Needs Proton for its setup step"
    items = inputs(app)
    if not items:
        return "No game copy described"
    for item in items:
        if item.get("shared"):
            if item.get("optional"):
                continue
            return "Needs shared keys or runtimes"
        if item.get("role", "game") not in _INPUT_ROLES:
            if item.get("optional"):
                continue
            return "Needs extra files"
        if item.get("extract") not in (None, "xdvdfs", "iso9660"):
            return "Needs a disc format SelfSteam cannot read"
    if not (launcher.get("start") or {}).get("program"):
        return "No start command"
    return None


def on_deck(app):
    """Reported as running well on a Steam Deck, on RecompLauncher."""
    handheld = app.get("handheld") or {}
    return bool(handheld.get("ok")) and "Steam Deck" in (handheld.get("devices") or [])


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
            "icon": app.get("icon") or app.get("project_icon") or "",
            "blurb": app.get("blurb") or "",
            "reason": unsupported_reason(app),
            "version": str(app.get("version") or ""),
            "deck": on_deck(app),
        })
    games.sort(key=lambda g: g["name"].lower())
    return games


def collection_games(app):
    """The games of a collection (one download, several games, each
    with its own inputs and start arguments), or [] for a single game."""
    games = (app.get("launcher") or {}).get("games") or []
    games = [g for g in games if isinstance(g, dict) and g.get("id")]
    return games if len(games) > 1 else []


def per_game_inputs(app):
    """Ids of inputs that belong to a collection's games: each is needed
    only for the games listing it, not for the whole recomp."""
    return {iid for g in collection_games(app) for iid in (g.get("inputs") or [])}


def ready_games(app, picked):
    """The collection games whose required inputs are all picked."""
    optional = {i.get("id", "game") for i in inputs(app) if i.get("optional")}
    have = {k for k, v in picked.items() if v and os.path.exists(v)}
    return [g for g in collection_games(app)
            if all(i in have or i in optional for i in (g.get("inputs") or []))]


def shown_inputs(app):
    """The inputs the page asks for, required ones first."""
    items = [i for i in inputs(app) if not i.get("shared") and i.get("role", "game") in _INPUT_ROLES]
    # A lone update is just "Update": which one is on the card below it.
    updates = [i for i in items if i.get("role") == "update"]
    if len(updates) == 1:
        items = [{**i, "title": i.get("title") or "Update"} if i is updates[0] else i for i in items]
    # Keys first, as in the Emulators tab; then required, then optional.
    return sorted(items, key=lambda i: (not i.get("switch_keys"), bool(i.get("optional"))))


def input_kinds(item):
    """(file extensions, takes a file, takes a folder)."""
    exts, takes_file, takes_folder = [], False, False
    for fmt in item.get("formats") or [{"type": "file"}]:
        if fmt.get("type") == "folder":
            takes_folder = True
        else:
            takes_file = True
            exts += ["." + e.lower().lstrip(".") for e in fmt.get("extensions") or []]
    return list(dict.fromkeys(exts)), takes_file, takes_folder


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


_DISC_REGIONS = {"SCUS": "USA", "SLUS": "USA", "SCES": "Europe", "SLES": "Europe", "SCED": "Europe",
                 "SCPS": "Japan", "SLPS": "Japan", "SLPM": "Japan", "SCAJ": "Asia", "SLAJ": "Asia",
                 "SCKA": "Korea", "SLKA": "Korea", "CUSA": "USA", "CUSA-": "USA"}
_N64_REGIONS = {"E": "USA", "P": "Europe", "J": "Japan", "U": "Australia", "D": "Germany", "F": "France",
                "I": "Italy", "S": "Spain", "A": "all regions"}


def _code_region(app, code):
    if app.get("origin") == "n64" and len(code) == 4:
        return _N64_REGIONS.get(code[3].upper())
    return _DISC_REGIONS.get(code.upper()[:4])


_REGION_WORDS = {"usa": "USA", "us": "USA", "ntsc-u": "USA", "north american": "USA",
                 "europe": "Europe", "european": "Europe", "pal": "Europe",
                 "japan": "Japan", "japanese": "Japan", "ntsc-j": "Japan"}


def _label_region(item):
    """The region a recomp's own input label names ("USA release"), if one."""
    m = re.search(r"\b(USA|US|NTSC-U|North American|Europe|European|PAL|Japan|Japanese|NTSC-J)\b", item.get("label") or "")
    return _REGION_WORDS[m.group(1).lower()] if m else ""


_NOINTRO = None


def _nointro():
    """CRC32 -> game name: No-Intro for cartridges, Redump for discs
    (vendor/*-crc.json.gz, built by tools/build_nointro.py), loaded once."""
    global _NOINTRO
    if _NOINTRO is None:
        import gzip
        table = {}
        for name in ("redump-crc.json.gz", "no-intro-crc.json.gz"):
            path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor", name)
            try:
                with gzip.open(path, "rt", encoding="utf-8") as f:
                    table.update(json.load(f))
            except (OSError, ValueError):
                pass
        _NOINTRO = table
    return _NOINTRO


def version_label(nointro_name):
    """'Donkey Kong Country (USA) (Rev 2)' -> 'USA v1.2': the region and
    the revision, counted the way ROM names online count it (v1.0 is
    the first release, which No-Intro leaves unmarked)."""
    tags = re.findall(r"\(([^)]*)\)", nointro_name)
    if not tags:
        return nointro_name
    region = tags[0]
    version = "v1.0"
    disc = ""
    for tag in tags[1:]:
        if re.fullmatch(r"Disc \d+", tag):
            disc = f", {tag}"
        m = re.fullmatch(r"Rev (\d+)", tag)
        if m:
            version = f"v1.{m.group(1)}"
        elif re.fullmatch(r"Rev [A-Z]", tag) or re.fullmatch(r"v\d+(\.\d+)*", tag):
            version = tag
    return f"{region} {version}{disc}"


def _dump_label(dump):
    """A listed dump as the page names it: from No-Intro by its CRC32
    when known, else the name the recomp gives it."""
    name = _nointro().get(str(dump.get("crc32", "")).lower())
    own = dump.get("name") or ""
    if not name:
        return own
    label = version_label(name)
    # A developer's name giving a version the list leaves out is kept.
    if " v1.0" in label and re.search(r"\bRev\b|\bv\d+\.\d", own):
        return own
    return label


def folder_contents(item):
    """For a folder input whose label names the games it must hold
    ("Folder with your A (World) and B (USA) ROMs"): ["A (World)",
    "B (USA)"]. Empty when it names fewer than two."""
    exts, takes_file, takes_folder = input_kinds(item)
    if takes_file or not takes_folder:
        return []
    # Only a plain list: "Folder with your <game (region)>, ... and
    # <game (region)> ROMs/games/files" and nothing else.
    m = re.fullmatch(r"\s*(?:a\s+)?folder\s+(?:with|holding|containing)\s+(?:your\s+)?(.+?)\s+(?:roms?|games?|files?)\.?\s*",
                     item.get("label") or "", flags=re.I)
    if not m:
        return []
    parts = re.split(r"\s*,\s*(?:and\s+)?|\s+and\s+", m.group(1))
    found = []
    for part in parts:
        if not re.fullmatch(r"[^():]{2,60}\([^()]{2,40}\)", part):
            return []
        found.append(part.strip())
    return found if len(found) > 1 else []


def _name_parts(name):
    """'Super Monaco GP (World) (En,Ja) (Rev A)' -> ('super monaco gp',
    'world', 'Rev A'); the revision is None for a first release."""
    title = name.split(" (", 1)[0].strip().lower()
    tags = re.findall(r"\(([^)]*)\)", name)
    rev = next((t for t in tags[1:] if re.fullmatch(r"Rev \w+|v\d+(\.\d+)*", t)), None)
    return re.sub(r"\s+", " ", title), (tags[0] if tags else "").lower(), rev


def _folder_names(path):
    """No-Intro/Redump names of the game files in a folder, loose or in
    a zip (from its own CRC32)."""
    import zipfile
    names = []
    for entry in os.listdir(path):
        full = os.path.join(path, entry)
        if not os.path.isfile(full):
            continue
        crcs = []
        try:
            if entry.lower().endswith(".zip"):
                with zipfile.ZipFile(full) as z:
                    crcs = [f"{i.CRC:08x}" for i in z.infolist() if not i.is_dir()]
            elif os.path.getsize(full) <= 64 << 20:
                with open(full, "rb") as f:
                    crcs = [f"{zlib.crc32(f.read()):08x}"]
        except (OSError, zipfile.BadZipFile):
            continue
        names += [n for n in (_nointro().get(c) for c in crcs) if n]
    return names


def _folder_games_check(item, path):
    """For a folder that must hold named games ("A (World)", "B (USA)"):
    each one there, in that region and as its first release. None when
    nothing can be said (no game recognised at all)."""
    wanted = folder_contents(item)
    if not wanted:
        return None
    found = [(n, _name_parts(n)) for n in _folder_names(path)]
    if not found:
        return None
    problems = []
    for want in wanted:
        title, region, _rev = _name_parts(want)
        same = [(n, p) for n, p in found if p[0] == title]
        if any(region in p[1] and p[2] is None for _n, p in same):
            continue
        if same:
            n, p = sorted(same, key=lambda x: region not in x[1][1])[0]
            problems.append(f"{n.split(' (', 1)[0]} is {version_label(n)}; needs {version_label(want + ' ')}")
        else:
            problems.append(f"No {want}")
    if problems:
        return False, "; ".join(problems)
    return True, "Verified: " + ", ".join(wanted)


def expected_copy(app, item):
    """What copy this input wants, for the page to show before picking:
    the exact dumps (their names carry region and version), else the
    game or disc codes with the region they stand for, else the
    recomp's own description."""
    dumps = item.get("dumps") or []
    if dumps:
        # Named from No-Intro where its CRC32 is known (the recomp's own
        # name is often just a region). Byte-swapped copies of a known
        # dump (same size: N64's .v64/.n64) are the same release.
        # N64 dumps come in byte orders (.z64, .v64, .n64) named alike
        # but for the order: one release, named from its .z64 (the only
        # order No-Intro lists).
        base = lambda d: re.sub(r"\s*\((\.[nvz]64)[^)]*\)", "", d.get("name") or "").strip()
        known = {base(d): _dump_label(d) for d in dumps if _nointro().get(str(d.get("crc32", "")).lower())}
        labels = [known.get(base(d)) or _dump_label(d) for d in dumps]
        return list(dict.fromkeys(label for label in labels if label))
    if item.get("sha256"):
        # An exact file: its name, from the path the recomp's help gives.
        m = re.search(r"[\w.-]+(?:/[\w.-]+)+", item.get("help") or "")
        if m:
            return [f"{m.group(0).rsplit('/', 1)[-1].rstrip('.')} (checksum verified)"]
    check = item.get("check") or {}
    ids = check.get("ids") or ([check["n64_id"]] if check.get("n64_id") else [])
    if not ids:
        # A PlayStation disc's boot file is its disc code (SCES_508.88).
        for value in [check.get("iso9660"), check.get("file")] + list(item.get("contains") or []):
            if isinstance(value, str) and re.match(r"^[A-Z]{4}[_-]\d{3}\.?\d{2}$", value):
                ids = [value]
                break
    if not ids:
        region = _label_region(item)
        game = app.get("game") or ""
        if re.search(r"\b(bios|firmware|prod\.keys|update|dlc|voice pack|mod)\b", (item.get("label") or "")[:40], re.I):
            return []  # not the game itself: its label says what it is
        return [f"{game} ({region})" if game else region] if region else []
    if ids:
        out = []
        for code in ids:
            region = _code_region(app, code)
            kind = "Title ID" if app.get("origin") in ("x360", "xbox") else "Code"
            out.append(f"{kind} {code}" + (f" ({region})" if region else ""))
        return out
    return []


def _wrong_copy(app, item, crc):
    """The error for a copy of the right size but not a listed dump,
    naming what it is when No-Intro knows it."""
    need = " or ".join(expected_copy(app, item))
    found = _nointro().get(crc)
    if found:
        return f"This is {version_label(found)}; needs {need}"
    return f"Wrong copy, needs {need}: modified or bad dump"


def _archive_dump_check(app, item, path, exts):
    """(ok, message) for an archive holding one game file, checked
    against the listed dumps without unpacking it to disk: a zip's own
    size and CRC32 when it can, else the file is streamed out of the
    archive (7z, rar, ...) and its CRC32 worked out. None when there is
    nothing to check this way."""
    dumps = item.get("dumps") or []
    if not dumps:
        return None
    members = [m for m in archives._members(path)
               if not exts or os.path.splitext(m)[1].lower() in exts]
    if len(members) != 1:
        return None
    member = members[0]
    snes = app.get("origin") == "snes"
    limit = max(int(d.get("size") or 0) for d in dumps) + 512

    def measure(stream):
        # Size and CRC32, past a SNES copier header; stops once larger
        # than any listed dump (it cannot match then).
        head = stream.read(512 + 1024)
        total = len(head)
        chunks = [head]
        while total <= limit:
            chunk = stream.read(1 << 20)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        data = b"".join(chunks)
        if total > limit:
            return None, None
        skip = 512 if snes and total % 1024 == 512 else 0
        return total - skip, f"{zlib.crc32(data[skip:]):08x}"

    size = crc = None
    try:
        if path.lower().endswith(".zip"):
            import zipfile
            with zipfile.ZipFile(path) as z:
                info = z.getinfo(member)
                if not (snes and info.file_size % 1024 == 512):
                    size, crc = info.file_size, f"{info.CRC:08x}"
                elif info.file_size <= limit:
                    with z.open(info) as f:
                        size, crc = measure(f)
        else:
            bsdtar = shutil.which("bsdtar")
            if not bsdtar:
                return None
            proc = subprocess.Popen([bsdtar, "-xOf", path, member],
                                    stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            try:
                size, crc = measure(proc.stdout)
            finally:
                proc.kill()
                proc.wait()
    except Exception:  # noqa: BLE001 -- unreadable now: checked at Create instead
        return None
    if size is None:
        return None
    for d in dumps:
        if d.get("size") == size and str(d.get("crc32", "")).lower() == crc:
            return True, f"Verified: {_dump_label(d)} (unpacked when you click Create)"
    if any(d.get("size") == size for d in dumps):
        return False, _wrong_copy(app, item, crc)
    return None


def check_input(app, item, path, picked=None):
    """(ok, message) for a picked file or folder. A copy matching a
    listed dump is verified. Without a dump match, a Nintendo 64
    header's game code is checked against the recomp's ids. Other checks
    are not known to SelfSteam yet, so such a copy passes with a note."""
    exts, takes_file, takes_folder = input_kinds(item)
    if item.get("disc_images") and os.path.isfile(path) and disc_images.is_disc_image(path):
        iid = item.get("id", "game")
        others = [v for k, v in sorted((picked or {}).items()) if k.startswith(f"{iid}-disc") and os.path.isfile(v)]
        return disc_check(item, [path] + others)
    if item.get("disc_images") and os.path.isfile(path) and archives.is_archive(path):
        try:
            names = [n.replace("\\", "/").lower() for n in archives._members(path)]
        except Exception:  # noqa: BLE001 -- checked again when unpacked
            names = []
        if any(disc_images.is_disc_image(n) for n in names):
            return True, "Archive with a disc: checked on Create"
        want = [w.lower() for w in item.get("needs_files") or []]
        if want and names and not any(n.endswith(w) for w in want for n in names):
            return False, "Archive doesn't have game's files: try another copy"
        return True, "Archive: unpacked and checked on Create"
    if item.get("disc_for"):
        if not disc_images.is_disc_image(path):
            return False, "Expects a disc image (.iso or .bin/.cue)"
        try:
            disc_images.list_files(path)
        except (OSError, ValueError) as e:
            return False, str(e)
        return True, ""
    if item.get("switch_keys"):
        if os.path.isdir(path):
            return False, "Expects the keys file, not a folder"
        with open(path, errors="replace") as f:
            text = f.read(1 << 20)
        if item["switch_keys"] == "prod" and "header_key" not in text:
            return False, "Not a prod.keys file"
        return True, ""
    if item.get("switch_unpack") or item.get("switch_update_for"):
        if archives.is_archive(path):
            return True, "Archive: unpacked and checked when you click Create"
        with open(path, "rb") as f:
            head = f.read(0x104)
        if head[:4] != b"PFS0" and head[0x100:0x104] != b"HEAD":
            return False, "Not a Switch game file (.nsp or .xci)"
        return True, ""
    if os.path.isdir(path):
        if not takes_folder:
            return False, "Expects a file, not a folder"
        missing = _missing_contents(item, path)
        if missing:
            return False, f"This folder has no {', '.join(missing)}: wrong game files"
        verdict = _folder_games_check(item, path)
        if verdict:
            return verdict
        want = _label_region(item)
        xbe = next((os.path.join(path, n) for n in os.listdir(path) if n.lower() == "default.xbe"), None)
        if want and xbe:
            with open(xbe, "rb") as f:
                found = xdvdfs.xbe_region(f.read(1 << 20))
            if found and want not in found:
                return False, f"These files are {'/'.join(found)}; needs {want}"
        return True, "Folder picked"
    if not takes_file:
        return False, "Expects a folder"
    ext = os.path.splitext(path)[1].lower()
    if item.get("extract") == "xdvdfs" and os.path.isfile(path):
        if not xdvdfs.is_xdvdfs(path):
            return False, "Not an Xbox disc image"
        want = _label_region(item)
        found = xdvdfs.xbe_region(xdvdfs.read_file(path, "default.xbe") or b"")
        if want and found and want not in found:
            return False, f"This disc is {'/'.join(found)}; needs {want}"
        return True, "Xbox disc image: its files are taken out when you click Create"
    if item.get("extract") == "iso9660" and os.path.isfile(path):
        return True, "Disc image: its files are taken out when you click Create"
    if archives.is_archive(path) and ext not in exts:
        # A listed dump is checked now, without unpacking to disk.
        verdict = _archive_dump_check(app, item, path, exts)
        if verdict:
            return verdict
        return True, "Archive: unpacked and checked when you click Create"
    if exts and ext not in exts:
        return False, f"Wrong file type: expects {', '.join(exts)}"
    if item.get("sha256"):
        # An exact file (a title update): its checksum is the whole check.
        digest = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                digest.update(chunk)
        if digest.hexdigest().lower() == str(item["sha256"]).lower():
            return True, "Verified"
        return False, "Wrong file (checksum differs)"
    size = os.path.getsize(path)
    dumps = item.get("dumps") or []
    # A SNES copier header (512 bytes before the game) is not part of
    # the dump: checked without it, as the recomps themselves do.
    skip = 512 if app.get("origin") == "snes" and size % 1024 == 512 else 0
    size -= skip
    if dumps and any(d.get("size") == size for d in dumps):
        crc = 0
        with open(path, "rb") as f:
            f.seek(skip)
            for chunk in iter(lambda: f.read(1 << 20), b""):
                crc = zlib.crc32(chunk, crc)
        crc_hex = f"{crc:08x}"
        for d in dumps:
            if d.get("size") == size and str(d.get("crc32", "")).lower() == crc_hex:
                return True, f"Verified: {_dump_label(d)}"
        # Right size, wrong contents: another revision, a hack or a bad
        # dump, which these recomps refuse.
        return False, _wrong_copy(app, item, crc_hex)
    check = item.get("check") or {}
    ids = check.get("ids") or ([check["n64_id"]] if check.get("n64_id") else [])
    if ids and app.get("origin") == "n64" and ext != ".zip":
        with open(path, "rb") as f:
            header = _n64_to_z64(f.read(0x40))
        code = header[0x3B:0x3F].decode("ascii", "replace")
        if any(code == i or code[1:3] == i for i in ids):
            return True, f"Game code {code} matches"
        return False, f"Game code {code}, expected {' or '.join(ids)}: wrong game or region"
    if dumps:
        return True, f"Not a listed copy ({' or '.join(expected_copy(app, item))}): may refuse to start"
    return True, "Picked (SelfSteam cannot check this kind of copy yet)"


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
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=_UA), timeout=30) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as e:
        if e.code != 404 or not tag:
            raise
    # The catalog's release is gone (replaced by a newer one).
    url = f"https://api.github.com/repos/{repo}/releases/latest"
    with urllib.request.urlopen(urllib.request.Request(url, headers=_UA), timeout=30) as resp:
        return json.load(resp)


def _zip_link(z, info, files):
    """One symlink out of a zip, unless it points outside the release."""
    path = os.path.realpath(os.path.join(files, os.path.dirname(info.filename)))
    link = os.path.join(path, os.path.basename(info.filename))
    to = z.read(info).decode("utf-8", "replace")
    root = os.path.realpath(files)
    if os.path.isabs(to) or os.path.commonpath([root, os.path.realpath(os.path.join(path, to))]) != root \
            or os.path.commonpath([root, path]) != root:
        return
    os.makedirs(path, exist_ok=True)
    if not os.path.lexists(link):
        os.symlink(to, link)


# Files a player or a game edits in place, which a new release would
# otherwise put back as shipped.
_CONFIG_FILES = (".ini", ".cfg", ".conf", ".toml", ".yaml", ".yml", ".json", ".xml")


def _keep(old, new):
    """One file of the old release into the new one, as a second name for
    it, so the old folder stays whole until the new one takes its place."""
    parent = os.path.dirname(new)
    try:
        os.makedirs(parent, exist_ok=True)
    except (FileExistsError, NotADirectoryError):
        return  # a file now has that folder's name
    if os.path.isdir(new) and not os.path.islink(new):
        return
    if os.path.lexists(new):
        os.remove(new)
    if os.path.islink(old):
        os.symlink(os.readlink(old), new)
        return
    try:
        os.link(old, new)
    except OSError:  # a drive without them
        shutil.copy2(old, new)


def _keep_added(old, new):
    """Before an update replaces a release: what was added since (saves,
    game files, setup output) and settings changed since are carried over,
    files of the old release are not. Installs made before the release's
    file list was kept carry over everything the new one doesn't have."""
    try:
        with open(os.path.join(old, _RELEASE_FILES)) as f:
            shipped = set(json.load(f))
    except (OSError, ValueError):
        shipped = set()
    try:
        installed_at = os.path.getmtime(os.path.join(old, _RELEASE_MARKER))
    except OSError:
        installed_at = None
    for folder, dirs, names in os.walk(old):
        there = os.path.join(new, os.path.relpath(folder, old))
        if not dirs and not names and not os.path.lexists(there):
            os.makedirs(there, exist_ok=True)  # an empty folder can mean something ("portable")
        for n in names + [d for d in dirs if os.path.islink(os.path.join(folder, d))]:
            path = os.path.join(folder, n)
            rel = os.path.relpath(path, old)
            target = os.path.join(new, rel)
            if rel in (_RELEASE_MARKER, _RELEASE_FILES):
                continue
            if os.path.lexists(target):
                changed = (installed_at is not None and n.lower().endswith(_CONFIG_FILES) and n != "recomplauncher.json"
                           and not n.startswith(".selfsteam") and not os.path.islink(path)
                           and os.path.getmtime(path) > installed_at + 2)
                if changed:
                    _keep(path, target)
            elif rel not in shipped:
                _keep(path, target)


_install_locks = {}


def _install_lock(app_id):
    with _lock:
        return _install_locks.setdefault(app_id, threading.Lock())


def install(app, step=lambda _msg: None, check=None):
    """Download the Linux release into its own folder, unless that
    release is already there. Unpacked beside the old folder and swapped
    in only when complete, keeping the recomp's own data folder.
    check(folder, tag) sees the unpacked release first and can refuse it
    by raising, which leaves the installed one as it was."""
    with _install_lock(app["id"]):
        return _install(app, step, check)


def _install(app, step, check):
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
                    # Zips made on Windows can store "kit\\game\\x" paths;
                    # Linux would keep the backslashes in one file name.
                    info.filename = info.filename.replace("\\", "/")
                    mode = info.external_attr >> 16
                    if stat.S_ISLNK(mode):
                        # zipfile writes a link as a text file holding its target.
                        _zip_link(z, info, files)
                        continue
                    z.extract(info, files)
                    if mode & 0o111:
                        os.chmod(os.path.join(files, info.filename), mode & 0o777)
        elif name.endswith(".appimage"):
            # Saved under the name the start command expects: releases
            # carry a version in the file name, start.program does not.
            programs = (app.get("launcher") or {}).get("start", {}).get("program") or []
            saved = next((p for p in programs if p.lower().endswith(".appimage")),
                         asset["name"] if _is_easy_setup(app) else f"{app['id']}.AppImage")
            shutil.move(archive, os.path.join(files, saved))
            os.chmod(os.path.join(files, saved), 0o755)
        elif name.endswith((".7z", ".rar", ".tar.zst")):
            result = subprocess.run(["bsdtar", "-xf", archive, "-C", files], capture_output=True, text=True)
            if result.returncode:
                raise RuntimeError(f"Could not unpack {asset['name']}: {result.stderr.strip()[:200]}")
        elif not archives.is_archive(name):  # the program itself, or a .flatpak
            shutil.move(archive, os.path.join(files, asset["name"]))
        else:
            with tarfile.open(archive) as t:
                t.extractall(files, filter="tar")
        # A release that wraps everything in one top folder: use its inside.
        entries = os.listdir(files)
        if len(entries) == 1 and os.path.isdir(os.path.join(files, entries[0])):
            files = os.path.join(files, entries[0])
        if check:
            check(files, tag)
        # Keep what is not part of the release: saves (recompdata),
        # unpacked copies (rom) and game files taken out of a disc.
        release_files = sorted(os.path.relpath(os.path.join(folder, n), files)
                               for folder, dirs, names in os.walk(files)
                               for n in names + [d for d in dirs if os.path.islink(os.path.join(folder, d))])
        if os.path.isdir(dest):
            _keep_added(dest, files)
            before = installed_tag(app)
            if before and not os.path.exists(os.path.join(files, _SETUP_MARKER)):
                with open(os.path.join(files, _SETUP_MARKER), "w") as f:
                    f.write(before)
        with open(os.path.join(files, _RELEASE_MARKER), "w") as f:
            f.write(tag)
        with open(os.path.join(files, _RELEASE_FILES), "w") as f:
            json.dump(release_files, f)
        if os.path.exists(dest):
            replaced = os.path.join(work, "replaced")
            os.rename(dest, replaced)
            try:
                os.rename(files, dest)
            except OSError:
                os.rename(replaced, dest)
                raise
        else:
            shutil.move(files, dest)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    os.makedirs(os.path.join(dest, "recompdata"), exist_ok=True)
    return dest


class NeedsSetup(RuntimeError):
    """An update that has to be done from the Recomps page."""


def newer_release(app):
    """The tag an update would install, or None. The one RecompLauncher
    lists, not the project's newest: its setup file was written for it."""
    tag = (app.get("linux_tag") if platform(app) == "linux" else None) or app.get("tag")
    now = installed_tag(app)
    if tag and now == tag:
        return None
    newest = _release(app).get("tag_name") or ""
    return newest if newest and newest != now else None


_BUILDS = re.compile(r"build|compil", re.I)


def _setup_is_tied(app):
    """Whether what the setup step made belongs to one release: code built
    from the game's files, or a step that doesn't say what it makes."""
    step = (app.get("launcher") or {}).get("prepare")
    return bool(step) and (not step.get("done") or bool(_BUILDS.search(step.get("label") or "")))


_SETUP_AGAIN = "this version needs its setup run again with your game files"


def why_not_updated(app):
    """Why an installed recomp can't be updated on its own, or None."""
    if platform(app) != "linux":
        return "Windows builds aren't updated automatically"
    if _is_easy_setup(app) and _setup_is_tied(app):
        return _SETUP_AGAIN
    return None


def link_renamed(files, rel):
    """Releases often carry their version in the AppImage's name, and a
    shortcut starts one name: the new file gets the old name as well.
    Returns whether rel is there now."""
    if os.path.isfile(os.path.join(files, rel)):
        return True
    folder = os.path.join(files, os.path.dirname(rel))
    if not rel.lower().endswith(".appimage") or not os.path.isdir(folder):
        return False
    images = [n for n in os.listdir(folder) if n.lower().endswith(".appimage") and not os.path.islink(os.path.join(folder, n))]
    if len(images) != 1:
        return False
    os.symlink(images[0], os.path.join(files, rel))
    return True


def update(app, used, step=lambda _m: None):
    """Update an Easy Setup recomp. used: (program, launch options) of
    every shortcut starting it, the program relative to its folder. They
    are left alone, so a release they would no longer start right is
    refused (NeedsSetup) and the installed one stays."""
    reason = why_not_updated(app)
    if reason:
        raise NeedsSetup(reason)
    dest = install_dir(app)

    def check(files, tag):
        new = _with_launcher_of(app, files, tag)
        if _setup_is_tied(new):
            raise NeedsSetup(_SETUP_AGAIN)
        launcher = new.get("launcher") or {}
        done = (launcher.get("prepare") or {}).get("done") or []
        for path in [done] if isinstance(done, str) else done:
            path = _fill(path, _values(app, dest, {}))
            if "{" in path or not (os.path.exists(path) or os.path.exists(os.path.join(files, os.path.relpath(path, dest)))):
                raise NeedsSetup(_SETUP_AGAIN)
        start = launcher.get("start") or {}
        for rel, options in used:
            if not link_renamed(files, rel):
                raise NeedsSetup("this version starts another way, so its shortcut has to be made again")
            os.chmod(os.path.join(files, rel), 0o755)
            wanted = [] if collection_games(app) else [_quote(a) for a in start.get("args") or [] if "{" not in a]
            wanted += [f"{k}=" for k in start.get("env") or {}]
            if any(w not in options for w in wanted):
                raise NeedsSetup("this version starts with other options, so its shortcut has to be made again")

    return install(app, step, check)


def keep_input(app, item, path, on_progress=lambda _d, _t: None):
    """The path the recomp is given for a picked copy, after preparing it
    the way the input asks:
    - an archive (zip, 7z, rar, tar) the recomp cannot read itself is
      unpacked into the recomp's own folder, once, and the game file in
      it used: a .cue before its .bin, else the largest matching file;
    - extract: a disc image's files are taken out into a folder;
    - into: a picked folder or file is copied into the recomp's folder;
    - contains (and check.file): files that must then be there.
    Anything else stays where it is."""
    if item.get("disc_for") or (item.get("disc_images") and disc_images.is_disc_image(path)):
        return path  # discs are copied out together, by unpack_discs
    path = _unpack_archive(app, item, path)
    if item.get("extract") and os.path.isfile(path):
        path = _extract_disc(app, item, path, on_progress)
    elif item.get("into"):
        path = _copy_into(app, item, path)
    missing = _missing_contents(item, path)
    if missing:
        raise RuntimeError(f"{os.path.basename(path)} has no {', '.join(missing)}: wrong game files")
    return path


def _missing_contents(item, path):
    if not os.path.isdir(path):
        return []
    want = list(item.get("contains") or [])
    if (item.get("check") or {}).get("file"):
        want.append(item["check"]["file"])
    want = list(dict.fromkeys(want))
    missing = []
    for rel in want:
        # Case-insensitive, one part at a time: discs mix the two.
        here = path
        for part in rel.split("/"):
            match = next((n for n in os.listdir(here) if n.lower() == part.lower()), None) if os.path.isdir(here) else None
            if not match:
                missing.append(rel)
                break
            here = os.path.join(here, match)
    return missing


def _extract_disc(app, item, path, on_progress):
    """Take every file out of a disc image into the recomp's own folder,
    once: into the input's own "into" folder, or one named after it."""
    dest = os.path.join(install_dir(app), item.get("into") or f"disc-{item.get('id', 'game')}")
    marker = os.path.join(dest, ".selfsteam-extracted")
    try:
        with open(marker) as f:
            if f.read() == os.path.basename(path):
                return dest
    except OSError:
        pass
    if os.path.isdir(dest):
        _make_writable(dest)
        shutil.rmtree(dest)
    os.makedirs(dest)
    if item["extract"] == "xdvdfs":
        xdvdfs.extract(path, dest, on_progress)
    else:
        archives._unpack(path, dest)
    # Files off a disc keep its read-only modes; the recomp may write
    # beside them, and a later Create must be able to replace them.
    _make_writable(dest)
    with open(marker, "w") as f:
        f.write(os.path.basename(path))
    return dest


def _make_writable(folder):
    for root, dirs, files in os.walk(folder):
        for name in dirs + files:
            p = os.path.join(root, name)
            if not os.path.islink(p):
                os.chmod(p, os.stat(p).st_mode | 0o200 | (0o100 if name in dirs else 0))
    os.chmod(folder, os.stat(folder).st_mode | 0o700)


def _copy_into(app, item, path):
    """Copy a picked folder's contents, or a picked file, into the
    recomp's own "into" folder."""
    dest = os.path.join(install_dir(app), item["into"])
    os.makedirs(dest, exist_ok=True)
    if os.path.isdir(path):
        shutil.copytree(path, dest, dirs_exist_ok=True)
        return dest
    target = os.path.join(dest, os.path.basename(path))
    if not os.path.exists(target) or os.path.getsize(target) != os.path.getsize(path):
        shutil.copy(path, target)
    return target


def unpacked_dir(app):
    """Where picked archives are unpacked: beside the install, not in it
    (some setup steps refuse a copy from inside their own folder)."""
    return os.path.join(os.path.dirname(install_dir(app)), ".unpacked", app["id"])


def _unpack_archive(app, item, path):
    exts, _f, _d = input_kinds(item)
    ext = os.path.splitext(path)[1].lower()
    if not archives.is_archive(path) or ext in exts:
        return path
    out_dir = os.path.join(unpacked_dir(app), item.get("id", "game"), archives._stem(path))
    if not os.path.isdir(out_dir):
        os.makedirs(os.path.dirname(out_dir), exist_ok=True)
        tmp = tempfile.mkdtemp(prefix=".unpacking-", dir=os.path.dirname(out_dir))
        try:
            archives._unpack(path, tmp)
            os.rename(tmp, out_dir)
        except BaseException:
            shutil.rmtree(tmp, ignore_errors=True)
            raise
    if item.get("disc_images"):
        # A game folder: a disc image inside is copied out like a picked
        # disc (unpack_discs); else the folder with the game's files.
        disc = next((os.path.join(r, f) for r, _d, fs in os.walk(out_dir) for f in sorted(fs)
                     if os.path.splitext(f)[1].lower() in (".cue", ".iso", ".img")), None) or \
            next((os.path.join(r, f) for r, _d, fs in os.walk(out_dir) for f in fs if f.lower().endswith(".bin")
                  and os.path.getsize(os.path.join(r, f)) > 50 << 20), None)
        if disc:
            return disc
        root = _game_root(out_dir, item)
        while root == out_dir and len(os.listdir(root)) == 1 and os.path.isdir(os.path.join(root, os.listdir(root)[0])):
            root = out_dir = os.path.join(root, os.listdir(root)[0])
        return root
    picked = archives.main_file(out_dir, exts or None)
    if not picked:
        raise RuntimeError(f"Nothing usable found inside {os.path.basename(path)}")
    return picked


def _fill(text, values):
    for key, value in values.items():
        text = text.replace("{" + key + "}", value)
    return text


def _quote(arg):
    if arg and not any(c in arg for c in ' "\'\\$`&;|<>()*?'):
        return arg
    return '"' + arg.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _values(app, dest, picked):
    home = os.path.expanduser("~")
    values = {
        "install": dest, "data": os.path.join(dest, "recompdata"), "home": home,
        "documents": os.path.join(home, "Documents"),
        "local": os.path.join(home, ".local", "share"), "appdata": os.path.join(home, ".local", "share"),
        "config": os.path.join(home, ".config"),
    }
    for input_id, path in picked.items():
        values[f"input:{input_id}"] = path
    if "game" in picked:
        values["game"] = picked["game"]
    return values


def _windows_path(path):
    """A Linux path as a Windows program under Proton sees it (Z: is /)."""
    return "Z:" + path.replace("/", "\\") if path.startswith("/") else path


def _windows_values(values):
    return {k: _windows_path(v) for k, v in values.items()}


_RETCOMM_URL = ("https://github.com/TechnicallyComputers/retcomm-toolchains/releases/latest/download/"
                "cmake-clang-v1-windows-x64.zip")


def _uses_retcomm_toolchain(program):
    """Recomps that build the game on the player's PC (the retcomm
    family) fetch their cmake/clang pack with Windows' curl.exe, which
    Proton has not got: SelfSteam fetches it for them instead."""
    try:
        with open(program, "rb") as f:
            return b"RETCOMM_TOOLCHAIN_DIR" in f.read()
    except OSError:
        return False


def retcomm_toolchain(on_line=lambda _l: None):
    """The shared cmake-clang-v1 pack, downloaded and unpacked once."""
    root = os.path.join(os.path.expanduser("~"), ".local", "share", "selfsteam", "toolchains")
    dest = os.path.join(root, "cmake-clang-v1")
    if os.path.isfile(os.path.join(dest, "retcomm-toolchain.json")):
        return dest
    os.makedirs(root, exist_ok=True)
    zip_path = os.path.join(root, "cmake-clang-v1.zip.part")
    on_line("Downloading build tools (about 200 MB, once)")
    with urllib.request.urlopen(_RETCOMM_URL, timeout=60) as r, open(zip_path, "wb") as f:
        shutil.copyfileobj(r, f, 1 << 20)
    tmp = tempfile.mkdtemp(prefix=".unpacking-", dir=root)
    try:
        import zipfile
        with zipfile.ZipFile(zip_path) as z:
            z.extractall(tmp)
        if os.path.isdir(dest):
            shutil.rmtree(dest)
        os.rename(tmp, dest)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        os.remove(zip_path)
    return dest


def proton_path():
    """Proton Experimental's proton script on the host (the same Proton
    Windows recomp shortcuts get), else the newest numbered Proton."""
    common = os.path.expanduser("~/.local/share/Steam/steamapps/common")
    try:
        names = os.listdir(common)
    except OSError:
        return None
    numbered = sorted((n for n in names if re.fullmatch(r"Proton \d+(\.\d+)?", n)),
                      key=lambda n: float(n.split()[1]), reverse=True)
    for name in ["Proton - Experimental", *numbered]:
        path = os.path.join(common, name, "proton")
        if os.path.isfile(path):
            return path
    return None


def _program(app, dest, programs, values):
    want_exe = platform(app) == "windows"
    for candidate in programs:
        for base in (dest, os.path.join(dest, "usr", "bin")):
            path = os.path.join(base, _fill(candidate, values))
            if os.path.isfile(path) and path.lower().endswith((".exe", ".cmd", ".bat")) == want_exe:
                if not want_exe:
                    os.chmod(path, os.stat(path).st_mode | 0o111)
                return path
    # Some Linux releases ship the AppImage already unpacked: a folder
    # with its AppRun entry point instead of the .AppImage file.
    apprun = os.path.join(dest, "AppRun")
    if not want_exe and os.path.isfile(apprun) and any(str(c).lower().endswith(".appimage") for c in programs):
        os.chmod(apprun, os.stat(apprun).st_mode | 0o111)
        return apprun
    # An AppImage named for another version than the one released.
    if not want_exe and any(str(c).lower().endswith(".appimage") for c in programs):
        images = [n for n in os.listdir(dest) if n.lower().endswith(".appimage") and not os.path.islink(os.path.join(dest, n))]
        if len(images) == 1:
            return os.path.join(dest, images[0])
    if not want_exe and all(str(c).lower().endswith((".exe", ".cmd", ".bat")) for c in programs):
        raise RuntimeError(f"{app.get('name')}: developer's setup file only covers Windows, not its Linux release")
    raise RuntimeError(f"{app.get('name')}: none of {', '.join(programs)} found in the release")


def _args(raw_args, values):
    out = []
    for arg in raw_args or []:
        filled = _fill(arg, values)
        if "{input:" in filled:
            continue  # an input that was not given: the argument is dropped whole
        out.append(filled)
    return out


def _setup_tag(dest):
    """The release its setup ran for, or "" when that isn't known."""
    try:
        with open(os.path.join(dest, _SETUP_MARKER)) as f:
            return f.read().strip()
    except OSError:
        return ""


def _note_inputs(dest, picked):
    """Keeps the files a setup was given, so Edit and "Needs to be recompiled
    again" open the recomp with them already picked."""
    files = {k: v for k, v in (picked or {}).items() if isinstance(v, str) and os.path.isabs(v)}
    if files:
        try:
            with open(os.path.join(dest, _INPUTS_FILE), "w") as f:
                json.dump(files, f)
        except OSError:
            pass


def noted_inputs(app):
    """{input id: path} its last setup was given, the ones still there."""
    try:
        with open(os.path.join(install_dir(app), _INPUTS_FILE)) as f:
            files = json.load(f)
    except (OSError, ValueError):
        return {}
    return {k: v for k, v in files.items() if isinstance(v, str) and os.path.exists(v)}


_FAILED_RE = re.compile(r"\b(?:FAILED|ERROR|Error|error)\b:?\s*(.+)")


def _logged_failure(app, values, since):
    """A setup step that exits non-zero without an "error" line often
    says why in its own log (Savage Wind: "[launcher] FAILED: ..."):
    the last such line from a log the recomp lists, written since the
    step started."""
    logs = ((app.get("launcher") or {}).get("folders") or {}).get("logs") or []
    found = None
    for entry in logs:
        folder = _fill(entry.get("path") if isinstance(entry, dict) else entry, values)
        try:
            names = os.listdir(folder)
        except OSError:
            continue
        for name in names:
            path = os.path.join(folder, name)
            if not name.endswith((".log", ".txt")) or not os.path.isfile(path) or os.path.getmtime(path) < since:
                continue
            with open(path, errors="replace") as f:
                for line in f:
                    m = _FAILED_RE.search(line)
                    if m:
                        found = m.group(1).strip()
    if not found:
        return None
    # A message's untranslated short form before "|" is dropped, and an
    # unfilled "%s" gets the version the catalog asks for, when it names one.
    found = found.split("|")[-1].strip()
    if "%s" in found:
        version = re.search(r"version (\d+(?:\.\d+)+)", (app.get("launcher") or {}).get("game", {}).get("label") or "")
        found = found.replace("%s ExeFS", "ExeFS").replace(" %s", f" {version.group(1)}" if version else "")
        found = found.replace("%s", "")
    return found


def prepare(app, dest, picked, on_line=lambda _l: None, on_start=lambda _p: None):
    """Run the recomp's own prepare step on the host, with no window,
    and wait for it. Its output lines go to on_line. Fails on a non-zero
    exit, or when a file listed under done is missing afterwards."""
    step = (app.get("launcher") or {}).get("prepare")
    if not step:
        return
    values = _values(app, dest, picked)
    done = step.get("done") or []
    if isinstance(done, str):  # one file, given on its own
        done = [done]
    done = [_fill(d, values) for d in done]
    made_for = _setup_tag(dest)
    stale = made_for and made_for != installed_tag(app) and _setup_is_tied(app)
    _note_inputs(dest, picked)
    if done and not stale and all(os.path.exists(p) for p in done):
        on_line("Already set up, skipping setup")
        _switch_fonts(app, dest, on_line)
        return
    # Some say how much room they take ("about 30 GB"): better known now
    # than when the drive fills up an hour in.
    size = re.search(r"(\d+(?:\.\d+)?) ?GB", step.get("label") or "")
    free = shutil.disk_usage(dest).free / 1e9
    if size and free < float(size.group(1)):
        raise RuntimeError(f"Setup needs about {size.group(1)} GB of free space, {free:.0f} GB left")
    program = _program(app, dest, step["program"], values)
    windows = platform(app) == "windows"
    # A Windows setup tool runs through Proton and sees paths as Z:\...
    arg_values = _windows_values(values) if windows else values
    os_name = "windows" if windows else "linux"
    args = _args(step.get("args"), arg_values)
    for option in step.get("options") or []:
        if option.get("required") and option.get("os") in (None, os_name, [os_name]):
            args += _args(option.get("args"), arg_values)
    # Some setup steps open a window (shaders are built on the GPU):
    # the session's own display, as SelfSteam's splash screen uses.
    env = {"RECOMPLAUNCHER": "1", "RECOMPLAUNCHER_DATA": arg_values["data"],
           "DISPLAY": ":0", "XDG_RUNTIME_DIR": f"/run/user/{os.getuid()}"}
    env.update({k: _fill(str(v), arg_values) for k, v in (step.get("env") or {}).items()})
    command = [program, *args]
    if windows and program.lower().endswith((".cmd", ".bat")):
        # Proton's powershell.exe is a stub that does nothing and exits 0:
        # a script handing its work to PowerShell "succeeds" having built
        # nothing.
        with open(program, "rb") as f:
            if b"powershell" in f.read().lower():
                raise RuntimeError(f"{NOT_LINUX}: setup needs Windows PowerShell")
    if windows:
        proton = proton_path()
        if not proton:
            raise RuntimeError("Its setup step is a Windows program, and Proton is not installed in Steam")
        # Its own prefix beside the install: everything the tool writes
        # goes to the paths it is given, not into the prefix.
        compat = os.path.join(dest, "proton-setup")
        os.makedirs(compat, exist_ok=True)
        env.update({"STEAM_COMPAT_DATA_PATH": compat,
                    "STEAM_COMPAT_CLIENT_INSTALL_PATH": os.path.expanduser("~/.local/share/Steam")})
        if _uses_retcomm_toolchain(program):
            env["RETCOMM_TOOLCHAIN_DIR"] = _windows_path(retcomm_toolchain(on_line))
        command = [proton, "waitforexitandrun", *command]
    # Through the host, not this sandbox: AppImages need the host's FUSE
    # and the recomp was built against the host's libraries.
    argv = host_exec.wrap_with_env(["env", "-C", dest, *command], env)
    proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            stdin=subprocess.DEVNULL, text=True, errors="replace", cwd=dest,
                            env={**os.environ, **env})
    on_start(proc)  # so a cancel can stop it
    started = time.time() - 2
    reported = None
    for line in proc.stdout:
        line = line.rstrip()
        if line:
            # "error <text>": the setup step's own reason, as RecompLauncher shows it.
            if line.startswith("error "):
                reported = line[6:].strip()
            elif line.startswith("wrong-input "):  # "wrong-input <input> <reason>"
                reported = line.split(" ", 2)[-1].strip()
            on_line(line)
    code = proc.wait()
    if code != 0:
        reported = reported or _logged_failure(app, values, started)
        raise RuntimeError(f"Setup failed: {reported}" if reported else f"Setup step failed (exit code {code})")
    missing = [p for p in done if not os.path.exists(p)]
    if missing:
        raise RuntimeError(f"Setup step finished but did not create {', '.join(missing)}")
    with open(os.path.join(dest, _SETUP_MARKER), "w") as f:
        f.write(installed_tag(app) or "")
    _switch_fonts(app, dest, on_line)


# The Switch's shared fonts, slots 0 to 4 (5 the recomp brings itself).
# Switch recomps look for them on Debian's font paths, which SteamOS
# doesn't have, and without them a game can crash at start (Captain
# Toad does, in its font setup). Filled with the font the recomp ships
# in slot 5 when there is one: its font code draws that one fine, where
# a host .ttc (Noto CJK) crashed Super Mario 3D World mid-game.
_SWITCH_FONT_SLOTS = range(5)
_HOST_FONTS = ["TTF/DejaVuSans.ttf", "truetype/dejavu/DejaVuSans.ttf", "noto/NotoSans-Regular.ttf"]


def _switch_fonts(app, dest, on_line):
    """Fill a Switch recomp's missing shared fonts."""
    if app.get("origin") != "switch":
        return
    fonts = os.path.join(dest, "data", "fonts")
    if not os.path.isdir(fonts):
        return
    own = os.path.join(fonts, "shared_5.ttf")
    roots = ["/run/host/fonts", "/run/host/usr/share/fonts", "/usr/share/fonts"]
    source = own if os.path.isfile(own) else next(
        (os.path.join(r, n) for n in _HOST_FONTS for r in roots if os.path.isfile(os.path.join(r, n))), None)
    if not source:
        return
    marker = os.path.join(fonts, ".selfsteam-fonts")
    for slot in _SWITCH_FONT_SLOTS:
        target = os.path.join(fonts, f"shared_{slot}.ttf")
        # Ones SelfSteam put there before (the marker says which) are redone.
        ours = os.path.isfile(marker) and str(slot) in open(marker).read().split()
        if os.path.exists(target) and not ours:
            continue
        shutil.copyfile(source, target)
        with open(marker, "a") as f:
            f.write(f"{slot}\n")
        on_line(f"Font {slot}: {os.path.basename(source)}")


def shortcut_parts(app, dest, picked, game=None):
    """(target, start_dir, launch_options) from the recomp's start block;
    for one game of a collection, with that game's own arguments added
    so the shortcut starts it directly."""
    start = app["launcher"]["start"]
    values = _values(app, dest, picked)
    program = _program(app, dest, start["program"], values)
    # A whole collection starts with no arguments: its own launcher's
    # game menu then opens (the start args, like --play, go straight
    # into a game).
    base = [] if (collection_games(app) and not game) else list(start.get("args") or [])
    if platform(app) == "windows":
        values = _windows_values(values)
    args = [_quote(a) for a in _args(base + list((game or {}).get("args") or []), values)]
    # RecompLauncher sets these at every launch, and some recomps find
    # their prepared files only through RECOMPLAUNCHER_DATA.
    env_vars = {"RECOMPLAUNCHER": "1", "RECOMPLAUNCHER_DATA": values["data"]}
    env_vars.update({k: _fill(str(v), values) for k, v in (start.get("env") or {}).items()})
    env_vars.update(app.get("env") or {})
    toolchain = os.path.join(os.path.expanduser("~"), ".local", "share", "selfsteam", "toolchains", "cmake-clang-v1")
    if platform(app) == "windows" and os.path.isdir(toolchain) and _uses_retcomm_toolchain(program):
        env_vars["RETCOMM_TOOLCHAIN_DIR"] = _windows_path(toolchain)
    env = [f"{k}={_quote(v)}" for k, v in env_vars.items()]
    launch_options = " ".join(env) + " %command% " + " ".join(args)
    return f'"{program}"', f'"{dest}"', launch_options.strip()
