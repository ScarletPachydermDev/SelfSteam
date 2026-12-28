"""Curated apps for the Apps tab's "Flatpaks" source: apps that ship a
.flatpak bundle on their own GitHub releases instead of being on
Flathub. Same hand-picked shape as appimage_apps.APPS.

A bundle installs as an ordinary user flatpak (`flatpak install --user
<file>`), pulling its runtime from Flathub through the runtime-repo the
bundle names, so once installed it is checked, launched (`flatpak run
<app_id>`) and removed exactly like a Flathub app. Each key is the
bundle's real app ID, read from the bundle itself.

Functions:
  installed(app_id) -- whether this app is installed as a flatpak.
  install(app_id) -- downloads the newest release's bundle and installs it.
  update_available(app_id) -- the newer release's version, or None.
"""
import os
import re
import subprocess
import tempfile

import host_exec
import release_files
import standalone_emulators

_DVP_ART = "https://raw.githubusercontent.com/nicocarbone/DeckVideoPlayer/main/packaging/steam/"

APPS = {
    "com.monodivision.archivereader": {
        "name": "Archivist",
        # Its repo has no description of its own beyond "Repo for Linux
        # flatpak"; this says what the app does (an archive.org browser
        # and player, per its own screenshots).
        "summary": "Browse, search and play archive.org videos, audio and texts",
        # The repo hosts no icon of its own; this is the 128px icon from
        # its Linux release, kept in vendor/.
        "icon": "/vendor/app-icons/com.monodivision.archivereader.png",
        "homepage": "https://github.com/boblothian/archivist-browser",
        "release_api": "https://api.github.com/repos/boblothian/archivist-browser/releases?per_page=5",
        "bundle_asset_re": re.compile(r"^archivist-browser-[\d.]+\.flatpak$"),
    },
    "io.github.nicocarbone.DeckVideoPlayer": {
        "name": "Deck Video Player",
        "summary": "Video player for the Steam Deck",
        "icon": "https://raw.githubusercontent.com/nicocarbone/DeckVideoPlayer/main/packaging/icons/io.github.nicocarbone.DeckVideoPlayer-256.png",
        "homepage": "https://github.com/nicocarbone/DeckVideoPlayer",
        "release_api": "https://api.github.com/repos/nicocarbone/DeckVideoPlayer/releases?per_page=5",
        "bundle_asset_re": re.compile(r"^DeckVideoPlayer\.flatpak$"),
        # The project ships its own Steam library artwork; used ahead of
        # SteamGridDB's (see selfsteam_server's apps artwork lookup).
        "steam_artwork": {
            "grid_vertical": _DVP_ART + "capsule.png",
            "grid_horizontal": _DVP_ART + "header.png",
            "hero": _DVP_ART + "hero.png",
            "logo": _DVP_ART + "logo.png",
            "icon": _DVP_ART + "icon.png",
        },
    },
}

_INSTALL_TIMEOUT_SECONDS = 900
_BUNDLE_DIR = os.path.join(os.path.expanduser("~"), ".local", "share", "selfsteam", "flatpak-bundles")


def installed(app_id):
    return app_id in APPS and standalone_emulators.flathub_app_id_installed(app_id)


def _newest(app_id):
    entry = APPS[app_id]
    found = release_files.pick(release_files.fetch(entry["release_api"]), entry["bundle_asset_re"], prereleases=False)
    if not found:
        raise RuntimeError("no release has a .flatpak bundle")
    return found


def _note_dir(app_id):
    """Which release is installed is noted here: a bundle can't be asked."""
    return os.path.join(_BUNDLE_DIR, app_id)


def update_available(app_id):
    """The newest release's version when it isn't the one SelfSteam last
    installed, else None. One with no note (installed by an older
    SelfSteam, or by the user) counts as old, once."""
    release, asset = _newest(app_id)
    return None if release_files.noted(_note_dir(app_id), release, asset) else release_files.version_of(release, asset)


def install(app_id):
    entry = APPS.get(app_id)
    if not entry:
        raise ValueError(f"No known Flatpak bundle app: {app_id}")
    flatpak = host_exec.which("flatpak")
    if not flatpak:
        raise RuntimeError("flatpak isn't available on this host")
    # The runtime comes from Flathub, so make sure that remote exists.
    standalone_emulators._ensure_flathub_remote(flatpak)
    try:
        release, asset = _newest(app_id)
        # Downloaded into the real home (not /tmp), since the host's
        # flatpak, run outside this sandbox, has to read the file.
        os.makedirs(_BUNDLE_DIR, exist_ok=True)
        fd, bundle = tempfile.mkstemp(suffix=".flatpak", dir=_BUNDLE_DIR)
        os.close(fd)
        try:
            release_files.download(asset, bundle)
            with host_exec.FLATPAK_LOCK:
                result = subprocess.run(
                    host_exec.wrap([flatpak, "install", "--user", "-y", "--noninteractive", "--reinstall", bundle]),
                    capture_output=True, text=True, timeout=_INSTALL_TIMEOUT_SECONDS,
                )
        finally:
            if os.path.exists(bundle):
                os.remove(bundle)
    except (RuntimeError, OSError, subprocess.TimeoutExpired) as e:
        raise RuntimeError(f"{entry['name']}: install failed: {e}") from e
    if result.returncode != 0:
        raise RuntimeError(f"{entry['name']}: flatpak install failed: "
                           f"{result.stderr.strip() or result.stdout.strip()}")
    os.makedirs(_note_dir(app_id), exist_ok=True)
    release_files.note(_note_dir(app_id), release, asset)
