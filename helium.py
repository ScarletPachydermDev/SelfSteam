"""Helium (https://github.com/imputnet/helium), the browser every URL
tab shortcut opens in: a Chromium one that ships as an AppImage.

It lives in SelfSteam's own folder with its own profile, shared by every
site, so a login made in one shortcut is there in the next and nothing
here touches a Helium the user runs themselves.

DRM (Netflix and the like) needs Google's Widevine, which Helium only
downloads after the user accepts its services and Widevine's terms, in
pop-ups that are no use with a controller. The URL tab asks instead
(config's helium_drm) and prepare() stores that answer in the profile,
the same settings the pop-ups write. Widevine also only works from the
start after the one that downloaded it, so prepare() does that download
in a hidden run.

Controllers: vendor/helium-gamepad is a small extension that moves around
a site with the D-pad, whatever the controller and without a Steam Input
layout. It is loaded on every launch, from a copy the host can see. It
also stops SteamOS's keyboard module typing every letter twice.

Helium does not update itself on Linux: update() does, from updater.py
and whenever a shortcut is created.

Functions:
  installed() -- whether the AppImage is there.
  installed_version() / newer_version() -- for the Updates page.
  update() -- installs it, or replaces it when a newer release is out.
  install_addon() -- (re)copies the controller extension.
  running() -- whether a shortcut has it open.
  prepare(drm) -- stores the DRM answer, downloads Widevine if needed.
  launch_args(url, user_agent=None) -- argv for a fullscreen shortcut.
"""
import hashlib
import json
import os
import platform
import re
import shlex
import shutil
import subprocess
import threading
import urllib.request

import host_exec

NAME = "Helium"
HOMEPAGE = "https://github.com/imputnet/helium"
ICON = "https://raw.githubusercontent.com/imputnet/helium/main/resources/branding/app_icon/raw.png"
_RELEASE_API = "https://api.github.com/repos/imputnet/helium-linux/releases/latest"

_DIR = os.path.join(os.path.expanduser("~"), ".local", "share", "selfsteam", "helium")
APPIMAGE = os.path.join(_DIR, "Helium.AppImage")
_ADDON_SOURCE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor", "helium-gamepad")
_ADDON = os.path.join(_DIR, "gamepad-addon")
_VERSION_FILE = os.path.join(_DIR, "version")
_PROFILE = os.path.join(_DIR, "profile")
_PREFERENCES = os.path.join(_PROFILE, "Default", "Preferences")
_LOCAL_STATE = os.path.join(_PROFILE, "Local State")
# Written once Widevine is in place; the next start loads it.
_WIDEVINE_READY = os.path.join(_PROFILE, "WidevineCdm", "latest-component-updated-widevine-cdm")

# Version 3 is the current list of what Helium's services do.
_SERVICES_VERSION = 3

_UA = {"User-Agent": "SelfSteam"}
_lock = threading.Lock()


def installed():
    return os.path.isfile(APPIMAGE) and os.access(APPIMAGE, os.X_OK)


def uninstall():
    """The browser only: its profile (logins, DRM choice) and the add-on
    stay, so sites added later start where they were."""
    with _lock:
        for path in (APPIMAGE, _VERSION_FILE):
            if os.path.isfile(path):
                os.remove(path)


def _installed_version():
    try:
        with open(_VERSION_FILE) as f:
            return f.read().strip()
    except OSError:
        return ""


def installed_version():
    return _installed_version()


def newer_version():
    """The newest release's version when it isn't the installed one, else
    None. Raises when it cannot be looked up."""
    with urllib.request.urlopen(urllib.request.Request(_RELEASE_API, headers=_UA), timeout=30) as resp:
        tag = json.load(resp)["tag_name"]
    return None if tag == _installed_version() else tag


def update():
    """Raises when there is no Helium at all and it cannot be had; an
    installed one that cannot be updated is simply kept."""
    with _lock:
        try:
            _download_newest()
        except (OSError, ValueError, KeyError, RuntimeError) as e:
            if not installed():
                raise RuntimeError(f"Helium could not be downloaded: {e}") from e
            print(f"Helium update failed: {e}", flush=True)


def _download_newest():
    with urllib.request.urlopen(urllib.request.Request(_RELEASE_API, headers=_UA), timeout=30) as resp:
        release = json.load(resp)
    if installed() and release["tag_name"] == _installed_version():
        return
    arch = "arm64" if platform.machine() == "aarch64" else "x86_64"
    asset = next((a for a in release["assets"] if re.fullmatch(rf"helium-.*-{arch}\.AppImage", a["name"])), None)
    if not asset:
        raise RuntimeError(f"release {release['tag_name']} has no {arch} AppImage")
    os.makedirs(_DIR, exist_ok=True)
    part = APPIMAGE + ".part"
    digest = hashlib.sha256()
    try:
        with urllib.request.urlopen(urllib.request.Request(asset["browser_download_url"], headers=_UA), timeout=300) as resp, \
                open(part, "wb") as f:
            while chunk := resp.read(1 << 20):
                digest.update(chunk)
                f.write(chunk)
        if os.path.getsize(part) != asset["size"] or (
                asset.get("digest") and asset["digest"] != f"sha256:{digest.hexdigest()}"):
            raise RuntimeError("the download is damaged")
        os.chmod(part, 0o755)
        # One that is open keeps running from the old file.
        os.replace(part, APPIMAGE)
    finally:
        if os.path.exists(part):
            os.remove(part)
    with open(_VERSION_FILE, "w") as f:
        f.write(release["tag_name"])


def install_addon():
    shutil.copytree(_ADDON_SOURCE, _ADDON, dirs_exist_ok=True)


def running():
    """The profile's lock is a link named <host>-<pid>. The pid is the
    host's, so it is asked there."""
    try:
        pid = os.readlink(os.path.join(_PROFILE, "SingletonLock")).rsplit("-", 1)[-1]
    except OSError:
        return False
    return pid.isdigit() and subprocess.run(
        host_exec.wrap(["kill", "-0", pid]), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0


def _read(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def _write(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(data, f)
    os.replace(path + ".tmp", path)


def _store_answer(drm):
    """Puts the DRM answer in the profile. Returns whether that changed
    anything; raises when it has to while Helium is open, as Helium
    would write its own copy over it on closing."""
    prefs, state = _read(_PREFERENCES), _read(_LOCAL_STATE)
    before = json.dumps([prefs, state], sort_keys=True)
    ours = prefs.setdefault("helium", {})
    ours["completed_onboarding"] = True  # its setup page needs a mouse
    if drm:
        # Only what Widevine and the ad blocker's lists need.
        ours.setdefault("services", {}).update({
            "enabled": True, "user_consented": True, "schema_version": _SERVICES_VERSION,
            "browser_updates": True, "ublock_assets": True, "ext_proxy": False, "bangs": False,
            "spellcheck_files": False, "web_push": False, "connectivity_check": False,
        })
    sites = prefs.setdefault("profile", {}).setdefault("default_content_setting_values", {})
    if drm:
        sites["helium_drm"] = 1  # allowed, without asking on every site
    else:
        sites.pop("helium_drm", None)
    state.setdefault("helium", {})["widevine_consent"] = bool(drm)
    if json.dumps([prefs, state], sort_keys=True) == before:
        return False
    if running():
        raise RuntimeError("Helium is open. Close it and try again")
    _write(_PREFERENCES, prefs)
    _write(_LOCAL_STATE, state)
    return True


# Runs on the host: starts Helium without a window until Widevine is in
# place, 90 seconds at most. The switch makes it look for Widevine right
# away instead of after a minute. Helium's own process, the one in the
# profile's lock, is what has to be stopped (the AppImage's does not take
# it along) and be gone: left open, it would swallow the first shortcut.
_FETCH_WIDEVINE = """
"$1" --headless=new --user-data-dir="$2" --no-first-run --password-store=basic --component-updater=fast-update about:blank >/dev/null 2>&1 &
wrapper=$!
helium() { p=$(readlink "$2/SingletonLock") && kill $1 "${p##*-}" 2>/dev/null; }
i=0
while [ $i -lt 90 ] && [ ! -s "$3" ]; do
  [ $i -gt 5 ] && ! helium -0 "$2" && break
  sleep 1; i=$((i+1))
done
sleep 1
helium -TERM "$2"
i=0
while [ $i -lt 10 ] && helium -0 "$2"; do sleep 1; i=$((i+1)); done
helium -KILL "$2"
kill $wrapper 2>/dev/null
[ -s "$3" ]
"""


def prepare(drm):
    with _lock:
        install_addon()
        _store_answer(drm)
        if not drm or os.path.exists(_WIDEVINE_READY):
            return
        if running():
            raise RuntimeError("Helium is open. Close it and try again")
        done = subprocess.run(
            host_exec.wrap(["sh", "-c", _FETCH_WIDEVINE, "sh", APPIMAGE, _PROFILE, _WIDEVINE_READY]),
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=150)
        if done.returncode != 0:
            raise RuntimeError("Widevine (DRM) could not be downloaded. If you block Google domains, allow "
                               "edgedl.me.gvt1.com and try again, or turn DRM off")


def launch_args(url, user_agent=None):
    """Quoted where needed: joined with spaces into LaunchOptions."""
    args = [
        APPIMAGE, f"--user-data-dir={_PROFILE}", f"--load-extension={_ADDON}", f"--app={url}",
        "--kiosk", "--start-fullscreen", "--hide-scrollbars", "--no-first-run", "--no-default-browser-check",
        # Arrow keys (a controller's D-pad) move between links and buttons.
        "--enable-spatial-navigation",
        # Logins are kept the same way in Game Mode and on the desktop,
        # where it would otherwise use KWallet and lose them in between.
        "--password-store=basic",
    ]
    if user_agent:
        args.append(f"--user-agent={user_agent}")
    return [shlex.quote(a) for a in args]
