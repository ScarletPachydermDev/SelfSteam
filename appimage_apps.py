"""Curated AppImage apps for the Apps tab's own AppImage source toggle
(see selfsteam_server.py's _apps_tab_panel_html) -- unlike Flathub
browsing (a real catalog with its own API, see flathub_browse.py),
there's no equivalent "browse every AppImage app" source, so this is a
small, hand-picked list, same spirit as standalone_emulators.py's own
EMULATORS dict but for general apps instead of emulators (no romfile,
just installed -> launch with no arguments). itch.io was removed from
here (2026-08-25) once it turned out to already be a real, installable
Flathub app in its own right (io.itch.itch on Flathub) -- no reason to
offer it a second time through a separate, less-standard AppImage
install path when Flathub already covers it.

Only one install mechanism among the entries here: "github" -- a
real GitHub releases API + asset regex, same mechanism
standalone_emulators.install_binary already uses for its own
binary-install emulators.

Functions:
  installed(app_id) -- whether this app's AppImage is on disk and executable.
  install(app_id) -- installs via whichever mechanism this entry declares.
  binary_path(app_id) -- where this app's AppImage lives once installed.
"""
import json
import os
import re
import shutil
import urllib.error
import urllib.request

_RL_ART = "https://raw.githubusercontent.com/elripalda/RecompLauncher/main/src-tauri/"

_LICHII_ART = "https://raw.githubusercontent.com/zortos293/Lichii/nx2/dist/branding/"

APPS = {
    "com.anthonycaccese.240MP": {
        "name": "240-MP",
        # Real description, confirmed via the repo's own GitHub
        # "description" field (not guessed) -- a media/CRT frontend,
        # not a generic game launcher.
        "summary": "Retro VCR-styled media frontend for CRT displays, SteamOS and Raspberry Pi",
        "icon": "https://raw.githubusercontent.com/anthonycaccese/240-MP/main/assets/images/logo.svg",
        "homepage": "https://github.com/anthonycaccese/240-MP",
        "install_type": "github",
        "release_api": "https://api.github.com/repos/anthonycaccese/240-MP/releases?per_page=1",
        "binary_asset_re": re.compile(r"^240-MP-linux-x86_64\.AppImage$"),
    },
    "io.github.sharkwouter.Minigalaxy": {
        "name": "Minigalaxy",
        # Real description, confirmed via the repo's own GitHub
        # "description" field.
        "summary": "A simple GOG client for Linux",
        "icon": "https://raw.githubusercontent.com/sharkwouter/minigalaxy/master/data/icons/128x128/io.github.sharkwouter.Minigalaxy.png",
        "homepage": "https://github.com/sharkwouter/minigalaxy",
        "install_type": "github",
        "release_api": "https://api.github.com/repos/sharkwouter/minigalaxy/releases?per_page=1",
        "binary_asset_re": re.compile(r"^Minigalaxy-.*-x86_64\.AppImage$"),
    },
    "io.github.tgeorgiadis.QuiverLauncher": {
        "name": "Quiver Launcher",
        # Real description, confirmed via the repo's own GitHub
        # "description" field.
        "summary": "Download, install and run apps from GitHub and GitLab releases",
        "icon": "https://raw.githubusercontent.com/tgeorgiadis/quiver-launcher/main/apps/launcher/public/quiver-icon-96.png",
        "homepage": "https://github.com/tgeorgiadis/quiver-launcher",
        "install_type": "github",
        # releases/latest, not releases?per_page=1: this project ships
        # release candidates as GitHub pre-releases (v3.5.0-rc.1 was
        # newest when this was added), and only /latest leaves those out.
        "release_api": "https://api.github.com/repos/tgeorgiadis/quiver-launcher/releases/latest",
        # Versioned name since v4; a .sig sits beside it.
        "binary_asset_re": re.compile(r"^QuiverLauncher_.*_amd64\.AppImage$"),
    },
    "io.github.domsvoboda.XodusNexus": {
        "name": "Xodus Nexus",
        # Real description, confirmed via the repo's own GitHub
        # "description" field.
        "summary": "Open-source Xbox-inspired desktop launcher for Xodus",
        "icon": "https://raw.githubusercontent.com/domsvoboda/xodus-nexus/main/assets/icon.png",
        "homepage": "https://github.com/domsvoboda/xodus-nexus",
        "install_type": "github",
        # The list, not releases/latest: the same repo also publishes
        # backend releases (backend-v*) with no AppImage, and whichever
        # of the two went out last is "latest".
        "release_api": "https://api.github.com/repos/domsvoboda/xodus-nexus/releases?per_page=20",
        "binary_asset_re": re.compile(r"^Xodus-Nexus-.*-x86_64\.AppImage$"),
    },
    "io.github.elripalda.RecompLauncher": {
        "name": "RecompLauncher",
        # Real description, confirmed via the repo's own GitHub
        # "description" field.
        "summary": "Find, install, update and play PC recomps from one launcher",
        "icon": "https://raw.githubusercontent.com/elripalda/RecompLauncher/main/src-tauri/icons/128x128.png",
        "homepage": "https://github.com/elripalda/RecompLauncher",
        "install_type": "github",
        "release_api": "https://api.github.com/repos/elripalda/RecompLauncher/releases?per_page=5",
        # Every release so far is a beta, published as a GitHub
        # pre-release, so those count here.
        "allow_prerelease": True,
        "binary_asset_re": re.compile(r"^RecompLauncher_.*_amd64\.AppImage$"),
        # The project ships its own Steam library artwork; offered ahead of
        # SteamGridDB's (see selfsteam_server's apps artwork lookup).
        "steam_artwork": {
            "grid_vertical": _RL_ART + "steam-art/poster.jpg",
            "grid_horizontal": _RL_ART + "steam-art/header.jpg",
            "hero": _RL_ART + "steam-art/hero.jpg",
            "logo": _RL_ART + "steam-art/logo.png",
            "icon": _RL_ART + "icons/icon.png",
        },
    },
    "io.github.xjaus.xjaus": {
        "name": "XJAUS",
        # Real description, confirmed via the repo's own GitHub
        # "description" field.
        "summary": "Desktop client for Xbox Cloud Gaming and Xbox Remote Play",
        "icon": "https://raw.githubusercontent.com/perjesus111-hub/xjaus/main/resources/icons/128x128.png",
        "homepage": "https://github.com/perjesus111-hub/xjaus",
        "install_type": "github",
        "release_api": "https://api.github.com/repos/perjesus111-hub/xjaus/releases/latest",
        # Versioned name; a .zsync and source tarballs sit beside it.
        "binary_asset_re": re.compile(r"^XJAUS-.*-x86_64\.AppImage$"),
    },
    "io.github.crazyriddler.xbased": {
        "name": "xbased",
        # From the repo's own GitHub "description" field, shortened.
        "summary": "Original Xbox emulator with a console-like dashboard",
        "icon": "https://raw.githubusercontent.com/crazyriddler/xbased/main/native/app/win/icon256.png",
        "homepage": "https://github.com/crazyriddler/xbased",
        "install_type": "github",
        "release_api": "https://api.github.com/repos/crazyriddler/xbased/releases/latest",
        # Versioned name; Windows and Xbox builds sit beside it.
        "binary_asset_re": re.compile(r"^xbased-.*-x86_64\.AppImage$"),
        # SteamGridDB has nothing for it yet; the project has an icon.
        "steam_artwork": {
            "icon": "https://raw.githubusercontent.com/crazyriddler/xbased/main/native/app/win/icon256.png",
        },
    },
    "io.github.zortos293.Lichii": {
        "name": "Lichii",
        "summary": "Experimental Nintendo Switch and Switch 2 emulator",
        "icon": _LICHII_ART + "lichii_icon.png",
        "homepage": "https://github.com/zortos293/Lichii",
        "install_type": "github",
        # releases/latest leaves out its rolling "nightly" pre-release.
        "release_api": "https://api.github.com/repos/zortos293/Lichii/releases/latest",
        # Not the -pgo one beside it: see standalone_emulators' entry.
        "binary_asset_re": re.compile(r"^lichii-linux-x86_64\.AppImage$"),
        "steam_artwork": {
            "grid_vertical": _LICHII_ART + "lichii_vertical_grid.png",
            "logo": _LICHII_ART + "lichii_logo.png",
            "icon": _LICHII_ART + "lichii_icon.png",
        },
    },
}

# Same layout convention as standalone_emulators._binary_dir -- a
# per-app subdirectory under the shared appimages root, one real
# AppImage file inside it.
_APPIMAGE_APPS_DIR = os.path.join(
    os.path.expanduser("~"), ".local", "share", "selfsteam", "appimage-apps",
)


def binary_path(app_id):
    return os.path.join(_APPIMAGE_APPS_DIR, app_id, f"{app_id}.AppImage")


def installed(app_id):
    if app_id not in APPS:
        return False
    path = binary_path(app_id)
    return os.path.isfile(path) and os.access(path, os.X_OK)


def _install_github(app_id, entry):
    """Same mechanism as standalone_emulators.install_binary -- fetch
    the latest release fresh from the entry's own release API, match
    the one asset meant for this machine, download it, chmod +x."""
    req = urllib.request.Request(entry["release_api"], headers={"User-Agent": "SelfSteam"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        releases = json.load(resp)
    # /releases returns a list, /releases/latest a single release.
    if isinstance(releases, dict):
        releases = [releases]
    if not releases:
        raise RuntimeError(f"{entry['name']}: release API returned no releases")
    # The newest stable release that actually has the AppImage: a repo
    # can publish other releases beside the app's own (see Xodus Nexus).
    asset_re = entry["binary_asset_re"]
    match = None
    for release in releases:
        if release.get("draft") or (release.get("prerelease") and not entry.get("allow_prerelease")):
            continue
        match = next((a for a in release["assets"] if asset_re.match(a["name"])), None)
        if match:
            break
    if not match:
        raise RuntimeError(f"{entry['name']} {releases[0].get('tag_name', '?')}: no asset matching {asset_re.pattern!r}")
    dest_path = binary_path(app_id)
    os.makedirs(os.path.dirname(dest_path), exist_ok=True)
    dl_req = urllib.request.Request(match["browser_download_url"], headers={"User-Agent": "SelfSteam"})
    with urllib.request.urlopen(dl_req, timeout=300) as resp, open(dest_path, "wb") as f:
        shutil.copyfileobj(resp, f)
    os.chmod(dest_path, 0o755)


def uninstall(app_id):
    """Removes this app's own AppImage (and its containing per-app
    directory, same layout install() writes into) -- the Apps tab's own
    Remove button, same idea as standalone_emulators.uninstall_flathub_app_id
    but for a bare on-disk file instead of a real flatpak uninstall."""
    path = binary_path(app_id)
    if os.path.isfile(path):
        os.remove(path)
    app_dir = os.path.dirname(path)
    if os.path.isdir(app_dir) and not os.listdir(app_dir):
        os.rmdir(app_dir)


def install(app_id):
    entry = APPS.get(app_id)
    if not entry:
        raise ValueError(f"No known AppImage app: {app_id}")
    try:
        if entry["install_type"] == "github":
            _install_github(app_id, entry)
        else:
            raise NotImplementedError(f"install_type {entry['install_type']!r} not implemented")
    except (urllib.error.URLError, OSError) as e:
        raise RuntimeError(f"{entry['name']}: install failed: {e}") from e
