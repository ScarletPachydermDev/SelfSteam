"""Recomps without Easy Setup: SelfSteam installs the Linux release and
makes the shortcut, the player does the rest in the recomp's own
launcher. Nothing describes these, so the file that starts the game is
found by looking at what came out of the download.

Functions:
  is_manual(app) -- one of these, with a Linux build this machine can run.
  games() -- the list for the Recomps page, like recomps.easy_setup_games.
  needs(app) -- the game files it needs, in a few words, or "".
  copies(app), region_note(app) -- which copy fits, when RecompLauncher says.
  install(app, step) -- downloads and unpacks the release, returns its folder.
  candidates(app, dest) -- files that could start the game, best first.
  automatic(found) -- the one to use when it clearly stands out, else None.
  chosen(app) / choose(app, rel) -- the file a shortcut was made with.
  prepare(app, dest, rel, step) -- the path a shortcut starts.
  update(app, used, step) -- installs the newer release under the same shortcuts.
  uninstall(dest) -- what removing its folder would leave behind.
"""
import json
import os
import re
import struct
import subprocess

import archives
import host_exec
import recomps
import standalone_emulators

_CHOICE = ".selfsteam-start.json"
_START_SCRIPT = "selfsteam-start.sh"
_ARM = re.compile(r"aarch64|arm64|armhf|armv7|[-_.]arm[-_.]", re.I)
_OTHER_OS = re.compile(r"macos|darwin|\.app\.|windows|sources?\.(tar|zip)", re.I)


def is_manual(app):
    asset = (app.get("assets") or {}).get("linux") or ""
    return (bool(asset) and not recomps._is_easy_setup(app)
            and not _ARM.search(asset) and not _OTHER_OS.search(asset))


def games():
    return sorted(({
        "id": a["id"], "name": a.get("name") or a["id"], "game": a.get("game") or "",
        "origin": a.get("origin") or "other", "icon": a.get("icon") or a.get("project_icon") or "",
        "reason": None, "deck": recomps.on_deck(a),
    } for a in recomps.catalog() if is_manual(a)), key=lambda g: g["name"].lower())


def _key(text):
    return re.sub(r"[^a-z0-9]", "", (text or "").lower())


def needs(app):
    """RecompLauncher's own line. Where nobody wrote one it says "Your own
    copy of <project>", so the original game's name is used instead, and
    nothing when that is the project itself."""
    text = re.sub(r"\s+", " ", app.get("needs") or "").strip().rstrip(".")
    if not re.match(r"your own copy of\b", text, re.I):
        text = re.sub(r"^(your\s+)?(own\s+)?", "", text, flags=re.I)
        return text[:1].upper() + text[1:]
    if "(" in text or _REGION.search(text):
        return text  # written by someone: says which copy
    game = app.get("game") or ""
    if not game or _key(game) in (_key(app.get("name")), _key((app.get("repo") or "").split("/")[-1])):
        return ""
    return f"Your own copy of {game}"


_REGION = re.compile(r"\b(USA?|NTSC(-[UJ])?|PAL|EUR?|Europe(an)?|Japan(ese)?|JPN?|American|Korean?|S[CL][UEP][SMH][-_ ]?\d+)\b")
_DISC_REGIONS = {"E": "USA", "P": "Europe", "J": "Japan", "K": "Korea"}
_SONY_REGIONS = {"U": "USA", "E": "Europe", "P": "Japan"}


def copies(app):
    """The disc codes RecompLauncher lists as fitting, with their region
    when the code tells it: ["USA (GMSE01)"]."""
    out = []
    for code in app.get("copy_ids") or []:
        region = ""
        if app.get("origin") in ("gc", "wii") and re.fullmatch(r"[A-Z0-9]{6}", code):
            region = _DISC_REGIONS.get(code[3], "")
        elif re.match(r"S[CL][UEP][SM]", code):
            region = _SONY_REGIONS[code[2]]
        out.append(f"{region} ({code})" if region else code)
    return out


def region_note(app):
    """The sentence of RecompLauncher's note for players that says which
    region works, when nothing else shown does, or ""."""
    if app.get("copy_ids") or _REGION.search(needs(app)):
        return ""
    text = re.sub(r"\s+", " ", app.get("player_note") or "").strip()
    return next((x for x in re.split(r"(?<=[^.\s]{3}[.!])\s+(?=[A-Z])", text) if _REGION.search(x)), "")


def _elf_program(path):
    """64 or 32 for a PC program of that kind, 0 for a library or
    another machine's."""
    try:
        with open(path, "rb") as f:
            head = f.read(64)
            if len(head) < 64 or head[:4] != b"\x7fELF":
                return 0
            kind, machine = struct.unpack_from("<HH", head, 16)
            bits = {(2, 62): 64, (1, 3): 32}.get((head[4], machine), 0)
            if not bits or kind not in (2, 3):
                return 0
            if kind == 2:
                return bits
            # Programs name a loader (PT_INTERP), libraries don't.
            offset, = struct.unpack_from("<Q", head, 32) if bits == 64 else struct.unpack_from("<I", head, 28)
            size, count = struct.unpack_from("<HH", head, 54 if bits == 64 else 42)
            f.seek(offset)
            table = f.read(size * count)
            return bits if size and any(struct.unpack_from("<I", table, i * size)[0] == 3 for i in range(len(table) // size)) else 0
    except (OSError, struct.error):
        return 0


_SKIP_DIRS = {"lib", "lib64", "libs", "lib32", "node_modules", "jre", "jdk", "python", "toolchain", "tools", "sdk", "include",
              "src", "source", "licenses", "locales", "_internal", "docs", "doc", "share", "etc", "recompdata", "third_party",
              "ffmpeg", "llvm", "wine", "proton", "__pycache__"}
_GOOD = re.compile(r"run|start|launch|play", re.I)
_BAD = re.compile(r"install|setup|build|extract|test|updat|server|edit|tool|convert|dump|crash|sandbox|helper|debug|"
                  r"dedicated|compil|rip|pack|ffmpeg|7z|python|prepare|import|patch|check|verify|desktop|diagnos|"
                  r"bench|report|clean|gen|validate|collect|log|setting|config|modkit|xlate|shader|shortcut|acceso|goalc", re.I)


def _walk(dest, depth=4):
    for folder, dirs, names in os.walk(dest):
        level = 0 if folder == dest else os.path.relpath(folder, dest).count(os.sep) + 1
        dirs[:] = [] if level >= depth else sorted(d for d in dirs if d.lower() not in _SKIP_DIRS and not d.startswith("."))
        for n in sorted(names):
            if not n.startswith(".") and n != _START_SCRIPT:
                yield os.path.join(folder, n), level


def candidates(app, dest):
    """[(path inside dest, score)], best first."""
    names = {_key(x) for x in (app.get("name"), app.get("id"), (app.get("repo") or "").split("/")[-1], app.get("game")) if x}
    names = {n for n in names if len(n) >= 3}
    found, scripts, desktop = {}, {}, ""

    def bad(stem):
        # A word of the game's own name doesn't count: Crash Bandicoot
        # is no crash handler.
        return any(not any(w.lower() in n for n in names) for w in _BAD.findall(stem))

    for path, level in _walk(dest):
        n = os.path.basename(path)
        if os.path.islink(path) and n.lower().endswith(".appimage"):
            continue  # an older release's name for this one (recomps.link_renamed)
        low = n.lower()
        stem = _key(re.sub(r"\.(appimage|sh|x86_64|x64|flatpak|elf|bin)$", "", low))
        if low.endswith(".desktop") and level == 0:
            try:
                with open(path, errors="replace") as f:
                    desktop += f.read(4000)
            except OSError:
                pass
            continue
        if low.endswith(".appimage"):
            if _ARM.search(n):
                continue
            score = 60 - (15 if bad(stem) else 0)
        elif low.endswith(".flatpak"):
            score = 55
        elif n == "AppRun":
            score = 75 if level == 0 else 0
        elif low.endswith(".so") or ".so." in low:
            continue
        elif bits := _elf_program(path):
            score = (40 if bits == 64 else 35) + min(5, int(os.path.getsize(path) / 4e6)) - (40 if bad(stem) else 0)
        else:
            try:
                with open(path, "rb") as f:
                    if f.read(2) != b"#!" or not (low.endswith(".sh") or "." not in low):
                        continue
                    text = f.read(20000).decode("utf-8", "replace")
            except OSError:
                continue
            scripts[path] = text
            score = 30 - (40 if bad(stem) else 0) + (15 if _GOOD.search(stem) else 0)
        if stem in names:
            score += 30
        elif len(stem) >= 4 and any(stem in x or x in stem for x in names if len(x) >= 4):
            score += 20
        found[path] = score - 8 * level
    for path in found:
        if os.path.basename(path) in desktop:
            found[path] += 15
    # A script that starts one of the programs sets up what it needs
    # (its libraries, its folder): better than the program on its own.
    for script, text in scripts.items():
        if found[script] < 20:
            continue
        started = [p for p in found if p != script and p not in scripts and os.path.basename(p) in text]
        if started:
            found[script] = max(found[script], max(found[p] for p in started) + 12)
            # Play.sh or run.sh at the top is the release's own way in.
            if os.path.dirname(script) == dest and _GOOD.match(os.path.basename(script)):
                found[script] += 10
    ranked = sorted(found.items(), key=lambda kv: (-kv[1], kv[0]))
    return [(os.path.relpath(p, dest), score) for p, score in ranked]


def automatic(found):
    if not found:
        return None
    # An install.sh at the top and the program only in a folder: it has to
    # be installed by that script first, so the player picks.
    if os.sep in found[0][0] and any(re.match(r"(install|setup)[^/]*$", rel, re.I) for rel, _score in found):
        return None
    if len(found) == 1 or found[0][1] - found[1][1] >= 10:
        return found[0][0]
    return None


def _unpack_inner(dest):
    """Some releases are an archive holding the real archive."""
    for path, _level in list(_walk(dest, 2)):
        n = os.path.basename(path)
        if archives.is_archive(path) and not _ARM.search(n) and not _OTHER_OS.search(n):
            result = subprocess.run(["bsdtar", "-xf", path, "-C", os.path.dirname(path)], capture_output=True, text=True)
            if result.returncode == 0:
                os.remove(path)
                return True
    return False


def _make_runnable(dest):
    """Zips made on Windows lose the mark that lets a file be run."""
    for folder, _dirs, names in os.walk(dest):
        for n in names:
            path = os.path.join(folder, n)
            if os.path.islink(path) or os.access(path, os.X_OK):
                continue
            try:
                with open(path, "rb") as f:
                    head = f.read(4)
            except OSError:
                continue
            if head == b"\x7fELF" or head[:2] == b"#!":
                os.chmod(path, os.stat(path).st_mode | 0o111)


def install(app, step=lambda _m: None):
    fresh = not recomps.installed_tag(app)
    dest = recomps.install(app, step)
    for _ in range(2):
        if candidates(app, dest) or not _unpack_inner(dest):
            break
        step("Unpacking")
    _make_runnable(dest)
    if fresh and not candidates(app, dest):
        raise RuntimeError("No program found in its Linux download")
    return dest


def _version_free(rel):
    return re.sub(r"v?\d+([._-]\d+)*", "", rel.lower())


def update(app, used, step=lambda _m: None):
    """Update a recomp without Easy Setup; used is as in recomps.update.
    The file a shortcut starts can have another name in the new release:
    it gets the old name too, when it is clear which one it is."""
    if recomps.platform(app) != "linux":
        raise recomps.NeedsSetup(recomps.why_not_updated(app))
    bundle = []

    def check(files, _tag):
        for _ in range(2):
            if candidates(app, files) or not _unpack_inner(files):
                break
        _make_runnable(files)
        found = candidates(app, files)
        names = [rel for rel, _score in found]
        for rel, _options in used:
            if rel == _START_SCRIPT:
                # Runs an installed .flatpak: the new one is installed below.
                bundle[:] = [n for n in names if n.lower().endswith(".flatpak")][:1]
                if not bundle:
                    raise recomps.NeedsSetup("this version comes in another form, so its shortcut has to be made again")
                continue
            if os.path.isfile(os.path.join(files, rel)):
                continue
            alike = [n for n in names if _version_free(n) == _version_free(rel)]
            new = alike[0] if len(alike) == 1 else automatic(found)
            if not new or os.path.lexists(os.path.join(files, rel)):
                raise recomps.NeedsSetup("this version starts another way, so its shortcut has to be made again")
            os.makedirs(os.path.dirname(os.path.join(files, rel)) or files, exist_ok=True)
            os.symlink(os.path.relpath(os.path.join(files, new), os.path.dirname(os.path.join(files, rel))),
                       os.path.join(files, rel))

    dest = recomps.install(app, step, check)
    if bundle:
        prepare(app, dest, bundle[0], step)
    return dest


def _record(dest):
    try:
        with open(os.path.join(dest, _CHOICE)) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def chosen(app):
    dest = recomps.install_dir(app)
    rel = _record(dest).get("start")
    return rel if rel and os.path.isfile(os.path.join(dest, rel)) else None


def choose(app, rel, **more):
    dest = recomps.install_dir(app)
    with open(os.path.join(dest, _CHOICE), "w") as f:
        json.dump({**_record(dest), "start": rel, **more}, f)


def _bundle_id(path):
    """The app id inside a .flatpak file."""
    with open(path, "rb") as f:
        m = re.search(rb"app/([A-Za-z_][\w-]*(?:\.[\w-]+)+)/x86_64/", f.read(1 << 20))
    return m.group(1).decode() if m else None


def prepare(app, dest, rel, step=lambda _m: None):
    """A .flatpak is installed for this user and started through a small
    script in the recomp's folder; anything else starts as it is."""
    path = os.path.join(dest, rel)
    if not rel.lower().endswith(".flatpak"):
        os.chmod(path, os.stat(path).st_mode | 0o111)
        choose(app, rel)
        return path
    app_id = _bundle_id(path)
    flatpak = host_exec.which("flatpak")
    if not app_id or not flatpak:
        raise RuntimeError(f"Could not read {os.path.basename(rel)}")
    step("Installing flatpak")
    # One the player already had is not SelfSteam's to uninstall later.
    ours = _record(dest).get("flatpak") == app_id or standalone_emulators.flathub_app_id_scope(app_id) is None
    standalone_emulators._ensure_flathub_remote(flatpak)
    with host_exec.FLATPAK_LOCK:
        result = subprocess.run(host_exec.wrap([flatpak, "install", "--user", "-y", "--noninteractive", "--reinstall", path]),
                                capture_output=True, text=True, timeout=900)
    if result.returncode:
        raise RuntimeError(f"flatpak install failed: {(result.stderr or result.stdout).strip()[-300:]}")
    script = os.path.join(dest, _START_SCRIPT)
    with open(script, "w") as f:
        f.write(f"#!/bin/sh\nexec flatpak run {app_id}\n")
    os.chmod(script, 0o755)
    choose(app, rel, flatpak=app_id if ours else None)
    return script


def uninstall(dest):
    app_id = _record(dest).get("flatpak")
    if app_id:
        try:
            standalone_emulators.uninstall_flathub_app_id(app_id)
        except RuntimeError as e:
            print(f"Uninstall failed: {e}", flush=True)
