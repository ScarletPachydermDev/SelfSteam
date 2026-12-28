"""Keeps what SelfSteam installed up to date: emulators, RetroArch and its
cores, apps with a shortcut, recomps, Helium and Preflight.

None of these has anything else to update it in Game Mode, and many stop a
game from starting to ask for an update no controller can answer. So once
a day, when no game is running, SelfSteam looks for newer versions and
installs them. The Updates page shows the same list and can do it by hand,
hold one at its version, or go back to the one before (AppImages).

A system-wide flatpak needs an administrator and isn't listed. SelfSteam
itself is, but only when asked to, as that restarts it: last, so it
cuts no other update short.

What a check found is kept in updates.json, so an update found while a
game ran is installed later without asking every project again.

Functions:
  items() -- the list as of the last check, for the page.
  status() -- what is being done right now.
  waiting() -- how many updates could be installed.
  check_now() / update_now(keys=None) -- by hand; False when busy.
  forget(key) -- drop one from the list (its version is checked next time).
  run_forever() -- the daily part, its own thread.
"""
import json
import os
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import appimage_apps
import config
import create_webapp
import flatpak_bundle_apps
import helium
import host_exec
import recomp_manual
import recomps
import release_files
import retroarch_cores
import standalone_emulators

SELFSTEAM_APP_ID = "io.github.ScarletPachydermDev.SelfSteam"
SELFSTEAM_KEY = f"flatpak:{SELFSTEAM_APP_ID}"

_STATE_FILE = os.path.join(config.CONFIG_DIR, "updates.json")
_CHECK_EVERY = 24 * 3600
_LOOK_EVERY = 600
_START_DELAY = 300  # right after a boot, the player wants to play
_FLATPAK_TIMEOUT = 1800

_lock = threading.Lock()
_state_lock = threading.Lock()
_status = {"running": False, "step": "", "key": ""}

# Set by selfsteam_server: whether a recomp is being set up right now.
recomp_busy = lambda _app_id: False  # noqa: E731
any_recomp_busy = lambda: False  # noqa: E731


def _load():
    try:
        with open(_STATE_FILE) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _change(fn):
    with _state_lock:
        data = _load()
        fn(data)
        config.atomic_write_json(_STATE_FILE, data)


# ---- what is installed ----

def _flatpak_list():
    """{app id: {name, version, origin}} of this user's flatpaks."""
    flatpak = host_exec.which("flatpak")
    if not flatpak:
        return {}
    out = subprocess.run(
        host_exec.wrap([flatpak, "list", "--user", "--app", "--columns=application,name,version,origin"]),
        capture_output=True, text=True, timeout=60)
    found = {}
    for line in out.stdout.splitlines():
        app_id, name, version, origin = (line.split("\t") + [""] * 4)[:4]
        found[app_id] = {"name": name or app_id, "installed": version, "origin": origin}
    return found


def _shortcuts():
    try:
        return create_webapp.list_gridge_shortcuts()
    except Exception as e:  # noqa: BLE001 -- no Steam: nothing has a shortcut
        print(f"Updates: shortcuts could not be read: {e}", flush=True)
        return []


def _recomp_uses(shortcuts):
    """{recomp id: [(program inside its folder, launch options)]}"""
    uses = {}
    root = recomps.RECOMPS_DIR + os.sep
    for s in shortcuts:
        exe = (s.get("exe") or "").strip().strip('"')
        if exe.startswith(root):
            app_id, _, rel = exe[len(root):].partition(os.sep)
            if rel:
                uses.setdefault(app_id, []).append((rel, s.get("launch_options") or ""))
    return uses


def _installed():
    """Every item this keeps up to date, with no look at the network."""
    out = []
    shortcuts = _shortcuts()
    flatpaks = _flatpak_list()
    emulator_ids = {}
    for name, entry in standalone_emulators.EMULATORS.items():
        shown = entry.get("display_name", name)
        icon = standalone_emulators.emulator_icon_url(name)
        if entry["install_type"] == "flathub":
            emulator_ids[entry["app_id"]] = (shown, icon)
        elif standalone_emulators.installed(name) and (
                standalone_emulators.NEXTENDO_ENABLED
                or name not in (standalone_emulators.NEXTENDO_NAME, standalone_emulators.NEXTENDO_CITRON_NAME)):
            path = standalone_emulators.binary_path(name)
            out.append({"key": f"emulator:{name}", "group": "Emulators", "name": shown, "icon": icon,
                        "installed": release_files.installed_version(path),
                        "previous": None if entry.get("archive_binary") else release_files.previous_version(path)})
    wanted = {s["apps_app_id"] for s in shortcuts if s.get("apps_app_id")}
    for app_id, info in flatpaks.items():
        if app_id in flatpak_bundle_apps.APPS:
            entry = flatpak_bundle_apps.APPS[app_id]
            if app_id in wanted:
                out.append({"key": f"bundle:{app_id}", "group": "Apps", "name": entry["name"], "icon": entry["icon"],
                            "installed": info["installed"]})
            continue
        item = {"key": f"flatpak:{app_id}", "installed": info["installed"], "name": info["name"], "origin": info["origin"],
                "icon": f"https://dl.flathub.org/repo/appstream/x86_64/icons/128x128/{app_id}.png"}
        if app_id == SELFSTEAM_APP_ID:
            out.append({**item, "group": "SelfSteam", "icon": "/vendor/favicon.png"})
        elif app_id == retroarch_cores.RETROARCH_APP_ID:
            out.append({**item, "group": "RetroArch"})
        elif app_id in emulator_ids:
            name, icon = emulator_ids[app_id]
            out.append({**item, "group": "Emulators", "name": name, "icon": icon or item["icon"]})
        elif app_id in wanted:
            out.append({**item, "group": "Apps"})
    if retroarch_cores.RETROARCH_APP_ID in flatpaks:
        for core in retroarch_cores.installed_cores():
            out.append({"key": f"core:{core}", "group": "RetroArch", "name": f"{retroarch_cores.core_name(core)} core", "icon": "",
                        "installed": retroarch_cores.core_date(core)})
    for app_id, entry in appimage_apps.APPS.items():
        if app_id in wanted and appimage_apps.installed(app_id):
            path = appimage_apps.binary_path(app_id)
            out.append({"key": f"appimage:{app_id}", "group": "Apps", "name": entry["name"], "icon": entry.get("icon", ""),
                        "installed": release_files.installed_version(path), "previous": release_files.previous_version(path)})
    uses = _recomp_uses(shortcuts)
    if uses:
        known = {a["id"]: a for a in recomps.catalog()}
        for app_id in uses:
            app = known.get(app_id)
            if app and recomps.installed_tag(app):
                out.append({"key": f"recomp:{app_id}", "group": "Recomps and decomps", "name": app.get("name") or app_id,
                            "icon": app.get("icon") or app.get("project_icon") or "", "installed": recomps.installed_tag(app)})
    if helium.installed():
        out.append({"key": "helium", "group": "Browser", "name": helium.NAME, "icon": helium.ICON,
                    "installed": helium.installed_version()})
    if standalone_emulators.preflight_installed():
        out.append({"key": "preflight", "group": "Apps", "name": "Preflight", "icon": "",
                    "installed": (standalone_emulators.preflight_version() or "")[:7]})
    return out


# ---- looking for newer ones ----

def _flatpak_updates(origins):
    """{app id: new version} and {origin: error} for these remotes."""
    flatpak = host_exec.which("flatpak")
    newer, errors = {}, {}
    for origin in origins:
        try:
            out = subprocess.run(
                host_exec.wrap([flatpak, "remote-ls", "--user", "--updates", "--app", "--columns=application,version", origin]),
                capture_output=True, text=True, timeout=180)
        except subprocess.TimeoutExpired:
            errors[origin] = f"{origin} did not answer"
            continue
        if out.returncode:
            errors[origin] = _last_line(out.stderr) or f"{origin} did not answer"
            continue
        for line in out.stdout.splitlines():
            app_id, _, version = line.partition("\t")
            newer[app_id] = version.strip()
    return newer, errors


def _last_line(text):
    lines = [x.strip() for x in (text or "").splitlines() if x.strip()]
    return lines[-1].removeprefix("error: ")[:200] if lines else ""


def _newer(key, known):
    """The version an update would bring, or None."""
    kind, _, rest = key.partition(":")
    if kind in ("emulator", "appimage"):
        path = standalone_emulators.binary_path(rest) if kind == "emulator" else appimage_apps.binary_path(rest)
        version = standalone_emulators.binary_update(rest) if kind == "emulator" else appimage_apps.update_available(rest)
        return None if version and release_files.too_soon(path, version) else version
    if kind == "bundle":
        return flatpak_bundle_apps.update_available(rest)
    if kind == "core":
        return retroarch_cores.core_update(rest)
    if kind == "recomp":
        return recomps.newer_release(known[rest])
    if kind == "helium":
        return helium.newer_version()
    if kind == "preflight":
        commit = standalone_emulators.preflight_newer_version()
        return commit[:7] if commit else None
    raise ValueError(key)


def _check():
    _set_step("Checking for updates")
    found = _installed()
    if any(i["key"].startswith("recomp:") for i in found):
        recomps.refresh(wait=60)
    known = {a["id"]: a for a in recomps.catalog()} if any(i["key"].startswith("recomp:") for i in found) else {}
    newer, errors = _flatpak_updates({i["origin"] for i in found if i.get("origin")})
    refused = _load().get("refused") or {}

    def look(item):
        key = item["key"]
        item["available"], item["error"], item["blocked"] = None, "", ""
        try:
            if key.startswith("flatpak:"):
                app_id = key.partition(":")[2]
                item["error"] = errors.get(item.get("origin"), "")
                if app_id in newer:
                    # The same version number can be a newer build of it.
                    same = newer[app_id] in ("", item["installed"])
                    item["available"] = "new build" if same else newer[app_id]
            else:
                item["available"] = _newer(key, known)
        except Exception as e:  # noqa: BLE001 -- one project's page down, the rest still checked
            item["error"] = f"Could not check: {e}"
        if item["available"] and key.startswith("recomp:"):
            app = recomps.find(key.partition(":")[2])
            item["blocked"] = recomps.why_not_updated(app) or ""
        before = refused.get(key) or {}
        if item["available"] and before.get("version") == item["available"]:
            item["blocked"] = before["why"]
        return item

    with ThreadPoolExecutor(6) as pool:
        found = list(pool.map(look, found))

    def keep(data):
        data["items"] = found
        # Nothing could be asked (no connection): again in an hour.
        offline = bool(found) and all(i["error"] for i in found)
        data["checked"] = time.time() - (_CHECK_EVERY - 3600 if offline else 0)
        data["refused"] = {k: v for k, v in refused.items() if any(i["key"] == k and i["blocked"] for i in found)}

    _change(keep)


# ---- installing them ----

def game_running():
    """Whether Steam is running anything: every game and shortcut it
    starts has a "reaper SteamLaunch" of its own. SelfSteam's own screen
    doesn't count."""
    out = subprocess.run(host_exec.wrap(["pgrep", "-af", "[r]eaper SteamLaunch AppId="]), capture_output=True, text=True)
    return any("selfsteam/code_screen.py" not in line for line in out.stdout.splitlines())


def _in_use(folder):
    """Whether a program in that folder is running."""
    pattern = "[" + folder[0] + "]" + "".join(f"\\{c}" if c in ".+*?()[]{}^$|" else c for c in folder[1:]) + "/"
    return subprocess.run(host_exec.wrap(["pgrep", "-f", pattern]), stdout=subprocess.DEVNULL).returncode == 0


def _update_recomp(app_id):
    app = recomps.find(app_id)
    if not app:
        raise RuntimeError("no longer in RecompLauncher's list")
    if recomp_busy(app_id) or _in_use(recomps.install_dir(app)):
        raise RuntimeError("in use, try again later")
    used = _recomp_uses(_shortcuts()).get(app_id) or []

    def step(message):
        _set_step(f"{app.get('name') or app_id}: {message}")

    (recomp_manual if recomp_manual.is_manual(app) else recomps).update(app, used, step)


def _update_flatpak(app_id):
    flatpak = host_exec.which("flatpak")
    try:
        with host_exec.FLATPAK_LOCK:
            out = subprocess.run(host_exec.wrap([flatpak, "update", "--user", "-y", "--noninteractive", app_id]),
                                 capture_output=True, text=True, timeout=_FLATPAK_TIMEOUT)
    except subprocess.TimeoutExpired as e:
        raise RuntimeError("download stalled") from e
    if out.returncode:
        raise RuntimeError(_last_line(out.stderr or out.stdout) or "flatpak update failed")


def _install(key):
    kind, _, rest = key.partition(":")
    if kind == "emulator":
        standalone_emulators.install_binary(rest)
    elif kind == "appimage":
        appimage_apps.install(rest)
    elif kind == "bundle":
        flatpak_bundle_apps.install(rest)
    elif kind == "core":
        retroarch_cores.update_core(rest)
    elif kind == "recomp":
        _update_recomp(rest)
    elif kind == "flatpak":
        _update_flatpak(rest)
    elif kind == "helium":
        helium.update()
        if helium.newer_version():  # update() keeps the old one quietly
            raise RuntimeError("could not be downloaded")
    elif kind == "preflight":
        standalone_emulators.ensure_preflight_installed()
    else:
        raise ValueError(key)


def _set_item(key, **fields):
    def change(data):
        for item in data.get("items") or []:
            if item["key"] == key:
                item.update(fields)
    _change(change)


def installed_elsewhere(key, version):
    """Something installed outside this module (a recomp set up again on
    its page): the list shows it without waiting for the next check."""
    def change(data):
        for item in data.get("items") or []:
            if item["key"] == key:
                caught_up = item.get("available") in (None, version)
                item.update(installed=version, error="", updated=time.time(),
                            **({"available": None, "blocked": ""} if caught_up else {}))
    _change(change)


def _update(keys, keep_going=lambda: True):
    """One after another. keep_going is asked before each."""
    for key in keys:
        if not keep_going():
            return
        here = {i["key"]: i for i in _installed()}
        item = next((i for i in _load().get("items") or [] if i["key"] == key), None)
        if not item or not item.get("available"):
            continue
        if key not in here:  # removed since the check
            forget(key)
            continue
        _set_step(f"Updating {item['name']}", key)
        try:
            if key == SELFSTEAM_KEY and any_recomp_busy():
                raise RuntimeError("a recomp is being set up, try again later")
            _install(key)
        except recomps.NeedsSetup as e:
            def refuse(data, key=key, item=item, why=str(e)):
                data.setdefault("refused", {})[key] = {"version": item["available"], "why": why}
            _change(refuse)
            _set_item(key, blocked=str(e), error="")
            continue
        except Exception as e:  # noqa: BLE001 -- shown on its row, the others still go
            print(f"Update failed: {key}: {e}", flush=True)
            _set_item(key, error=f"Update failed: {e}")
            continue
        now = next((i for i in _installed() if i["key"] == key), {})
        _set_item(key, **{"available": None, "error": "", "blocked": "", "updated": time.time(),
                          "installed": now.get("installed") or item["available"], "previous": now.get("previous")})
        print(f"Updated {key} from {item['installed'] or '?'} to {item['available']}", flush=True)
        if key == SELFSTEAM_KEY:
            # Ends this process; its service starts the new version.
            subprocess.run(host_exec.wrap(["flatpak", "kill", SELFSTEAM_APP_ID]))


# ---- one job at a time ----

def _set_step(step, key=None):
    with _lock:
        _status["step"] = step
        if key is not None:
            _status["key"] = key


def _claim(step):
    with _lock:
        if _status["running"]:
            return False
        _status.update(running=True, step=step, key="")
        return True


def _release():
    with _lock:
        _status.update(running=False, step="", key="")


def _start(step, work):
    if not _claim(step):
        return False

    def run():
        try:
            work()
        except Exception as e:  # noqa: BLE001 -- shown on the page
            print(f"Updates: {e}", flush=True)
            message = str(e)
            _change(lambda data: data.update(error=message))
        finally:
            _release()

    _change(lambda data: data.update(error=""))
    threading.Thread(target=run, daemon=True).start()
    return True


def status():
    with _lock:
        return dict(_status)


def items():
    """(items, when they were checked, error of the last job)"""
    data = _load()
    out = list(data.get("items") or [])
    return out, data.get("checked"), data.get("error") or ""


def _can_update(item):
    return bool(item.get("available")) and not item.get("blocked")


def _all_keys():
    """Everything "Update all" installs: Preflight and then SelfSteam
    last, as updating SelfSteam ends this process."""
    last = ("preflight", SELFSTEAM_KEY)
    keys = [i["key"] for i in items()[0] if _can_update(i)]
    return [k for k in keys if k not in last] + [k for k in last if k in keys]


def waiting():
    """Recomps needing their setup again count too: they are waiting on the player."""
    return sum(1 for i in items()[0] if i.get("available"))


def check_now():
    return _start("Checking for updates", _check)


def update_now(keys=None):
    """keys, or everything that can be updated without its setup."""
    keys = _all_keys() if keys is None else keys
    return _start("Starting", lambda: _update(keys))


def forget(key):
    def change(data):
        data["items"] = [i for i in data.get("items") or [] if i["key"] != key]
    _change(change)


def _daily():
    if not config.get_auto_updates() or game_running() or not _claim("Checking for updates"):
        return
    try:
        if time.time() - (_load().get("checked") or 0) >= _CHECK_EVERY:
            _check()
        keys = [i["key"] for i in items()[0] if _can_update(i) and not i.get("error") and i["key"] != SELFSTEAM_KEY]
        _update(keys, keep_going=lambda: config.get_auto_updates() and not game_running())
    finally:
        _release()


def run_forever():
    time.sleep(_START_DELAY)
    while True:
        try:
            _daily()
        except Exception as e:  # noqa: BLE001 -- tried again later
            print(f"Updates: {e}", flush=True)
        time.sleep(_LOOK_EVERY)
