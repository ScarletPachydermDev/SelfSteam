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

Two install mechanisms among the entries here: "github" -- a real
GitHub releases API + asset regex, same mechanism
standalone_emulators.install_binary already uses for its own
binary-install emulators -- and "archive", for an app its developer
only offers as a .tar.gz or .zip on their own site: the newest one linked from
its download page, unpacked into a folder of its own.

Functions:
  installed(app_id) -- whether this app's AppImage is on disk and executable.
  install(app_id) -- installs via whichever mechanism this entry declares.
  update_available(app_id) -- the newer release's version, or None.
  binary_path(app_id) -- where this app's AppImage lives once installed.
  package(app_id) -- what it is downloaded as: "AppImage", ".tar.gz" or ".zip".
"""
import os
import re
import shutil
import tarfile
import tempfile
import urllib.parse
import urllib.request
import zipfile
import zlib

import release_files

_RL_ART = "https://raw.githubusercontent.com/elripalda/RecompLauncher/main/src-tauri/"

_FILEPAD_ART = "https://raw.githubusercontent.com/ryanhossain9797/filepad/main/packaging/"

_INFINITY_ART = "https://raw.githubusercontent.com/InfinityMP/Launcher/main/data/brand/"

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
    "io.github.ryanhossain9797.filepad": {
        "name": "Filepad",
        # From the repo's own GitHub "description" field, shortened.
        "summary": "Controller-driven file browser and media player",
        "icon": _FILEPAD_ART + "filepad.png",
        "homepage": "https://github.com/ryanhossain9797/filepad",
        "install_type": "github",
        "release_api": "https://api.github.com/repos/ryanhossain9797/filepad/releases/latest",
        # An aarch64 build and a .zsync sit beside it.
        "binary_asset_re": re.compile(r"^Filepad-x86_64\.AppImage$"),
        # The same files as its release's Filepad-steam-artwork.zip.
        "steam_artwork": {
            "grid_vertical": _FILEPAD_ART + "steam/cover.png",
            "grid_horizontal": _FILEPAD_ART + "steam/wide.png",
            "hero": _FILEPAD_ART + "steam/hero.png",
            "logo": _FILEPAD_ART + "steam/logo.png",
            "icon": _FILEPAD_ART + "steam/icon.png",
        },
    },
    "io.github.InfinityMP.Launcher": {
        "name": "Infinity Launcher",
        # From its README; the repo has no "description" field.
        "summary": "Set up and play recomps with online multiplayer on the Infinity network",
        "icon": _INFINITY_ART + "icons/launcher.png",
        "homepage": "https://github.com/InfinityMP/Launcher",
        "install_type": "github",
        # releases/latest leaves out its release candidates.
        "release_api": "https://api.github.com/repos/InfinityMP/Launcher/releases/latest",
        # A .zip of the same file and the bare program sit beside it.
        "binary_asset_re": re.compile(r"^infinity-launcher-x86_64\.AppImage$"),
        "steam_artwork": {
            "logo": _INFINITY_ART + "logo.png",
            "icon": _INFINITY_ART + "icons/launcher.png",
        },
    },
    "io.tetr.tetrio_desktop": {
        "name": "TETR.IO",
        "summary": "Free-to-win online stacker: multiplayer, ranked and solo modes",
        "icon": "https://tetr.io/favicon.ico",
        "homepage": "https://tetr.io/about/desktop/",
        "install_type": "archive",
        "page": "https://tetr.io/about/desktop/",
        # The build number is only in the link: builds/11/TETR.IO Setup.tar.gz
        "archive_re": re.compile(r'href="(builds/(\d+)/[^"/]+\.tar\.gz)"'),
        # Steam's overlay preload stops it from starting (its developer's
        # advice is "LD_PRELOAD= %command%"). launch.sh clears that for
        # every shortcut, so --no-sandbox is not needed.
        "program": "TETR.IO",
    },
    "com.akouzoukos.apotris": {
        "name": "Apotris",
        "summary": "Free block stacking game with responsive controls and lots of customization",
        "icon": "https://akouzoukos.com/logo192.png",
        "homepage": "https://akouzoukos.com/apotris",
        "install_type": "archive",
        "page": "https://akouzoukos.com/apotris/downloads",
        # Every older version is linked there too; some are "...x64rev2.zip".
        "archive_re": re.compile(r'href="(https://apotrisstorage\.blob\.core\.windows\.net/binaries/'
                                 r'Apotris-v([\d.]+)Linux-x64(?:rev\d+)?\.zip)"'),
        # Saves are in ~/.local/share/Apotris, not in here.
        "program": "Apotris-x86_64.AppImage",
    },
}

# Same layout convention as standalone_emulators._binary_dir -- a
# per-app subdirectory under the shared appimages root, one real
# AppImage file inside it.
_APPIMAGE_APPS_DIR = os.path.join(
    os.path.expanduser("~"), ".local", "share", "selfsteam", "appimage-apps",
)


def _is_archive(app_id):
    return APPS[app_id]["install_type"] == "archive"


def package(app_id):
    if not _is_archive(app_id):
        return "AppImage"
    return ".zip" if r"\.zip" in APPS[app_id]["archive_re"].pattern else ".tar.gz"


def binary_path(app_id):
    if app_id in APPS and _is_archive(app_id):
        return os.path.join(_APPIMAGE_APPS_DIR, app_id, "app", APPS[app_id]["program"])
    return os.path.join(_APPIMAGE_APPS_DIR, app_id, f"{app_id}.AppImage")


def installed(app_id):
    if app_id not in APPS:
        return False
    path = binary_path(app_id)
    return os.path.isfile(path) and os.access(path, os.X_OK)


def _newest(app_id):
    """(release, asset): the newest stable release that actually has the
    AppImage, as a repo can publish others beside the app's own (see Xodus
    Nexus)."""
    entry = APPS[app_id]
    if _is_archive(app_id):
        return _newest_archive(entry)
    releases = release_files.fetch(entry["release_api"])
    found = release_files.pick(releases, entry["binary_asset_re"], prereleases=bool(entry.get("allow_prerelease")))
    if not found:
        tag = releases[0].get("tag_name", "?") if releases else "no releases"
        raise RuntimeError(f"{tag}: no asset matching {entry['binary_asset_re'].pattern!r}")
    return found


def _newest_archive(entry):
    """The same (release, asset) shape, from the links on a download page."""
    try:
        with urllib.request.urlopen(urllib.request.Request(entry["page"], headers={"User-Agent": "SelfSteam"}), timeout=30) as resp:
            page = resp.read().decode("utf-8", "replace")
    except OSError as e:
        raise RuntimeError(f"download page could not be read: {e}") from e
    links = entry["archive_re"].findall(page)
    if not links:
        raise RuntimeError("no Linux download found on its page")
    # By every number in the link, so a "rev2" beats the build it replaces.
    link, build = max(links, key=lambda found: [int(n) for n in re.findall(r"\d+", found[0])])
    url = urllib.parse.urljoin(entry["page"], urllib.parse.quote(link, safe="/:"))
    return {"tag_name": f"v{build}"}, {"name": os.path.basename(link), "browser_download_url": url}


def _install_archive(app_id, release, asset):
    """Unpacked beside the installed folder and swapped in only when
    whole, so a failed download leaves the old one working."""
    folder = os.path.dirname(binary_path(app_id))
    parent = os.path.dirname(folder)
    os.makedirs(parent, exist_ok=True)
    work = tempfile.mkdtemp(prefix=".installing-", dir=parent)
    try:
        archive = os.path.join(work, "download")
        release_files.download(asset, archive)
        files = os.path.join(work, "files")
        try:
            if asset["name"].endswith(".zip"):
                with zipfile.ZipFile(archive) as z:
                    z.extractall(files)
            else:
                with tarfile.open(archive, "r:gz") as t:
                    t.extractall(files, filter="data")
        except (tarfile.TarError, zipfile.BadZipFile, EOFError, zlib.error) as e:
            raise RuntimeError(f"the download is damaged: {e}") from e
        # Some wrap everything in one top folder named for the version.
        entries = os.listdir(files)
        if len(entries) == 1 and os.path.isdir(os.path.join(files, entries[0])):
            files = os.path.join(files, entries[0])
        program = os.path.join(files, APPS[app_id]["program"])
        if not os.path.isfile(program):
            raise RuntimeError(f"no {APPS[app_id]['program']} in the download")
        os.chmod(program, 0o755)
        release_files.note(files, release, asset)
        if os.path.isdir(folder):
            os.rename(folder, os.path.join(work, "replaced"))
        os.rename(files, folder)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def update_available(app_id):
    """The newest release's version when it isn't the installed one, else
    None. Raises when the release page cannot be read."""
    release, asset = _newest(app_id)
    return None if release_files.is_current(binary_path(app_id), release, asset) else release_files.version_of(release, asset)


def uninstall(app_id):
    """Removes this app's own AppImage (and its containing per-app
    directory, same layout install() writes into) -- the Apps tab's own
    Remove button, same idea as standalone_emulators.uninstall_flathub_app_id
    but for a bare on-disk file instead of a real flatpak uninstall."""
    path = binary_path(app_id)
    if app_id in APPS and _is_archive(app_id):
        shutil.rmtree(os.path.join(_APPIMAGE_APPS_DIR, app_id), ignore_errors=True)
        return
    if os.path.isfile(path):
        os.remove(path)
    app_dir = os.path.dirname(path)
    release_files.forget(path)
    if os.path.isdir(app_dir) and not os.listdir(app_dir):
        os.rmdir(app_dir)


def install(app_id):
    entry = APPS.get(app_id)
    if not entry:
        raise ValueError(f"No known AppImage app: {app_id}")
    try:
        if entry["install_type"] == "github":
            release_files.install(binary_path(app_id), *_newest(app_id))
        elif _is_archive(app_id):
            _install_archive(app_id, *_newest(app_id))
        else:
            raise NotImplementedError(f"install_type {entry['install_type']!r} not implemented")
    except (RuntimeError, OSError) as e:
        raise RuntimeError(f"{entry['name']}: install failed: {e}") from e
