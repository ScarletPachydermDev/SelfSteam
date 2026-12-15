"""Programs SelfSteam installs as one file from a project's release page
(AppImages): which release is newest, whether the installed file is it,
and replacing it safely.

A download goes beside the installed file and is checked before it takes
its place, so a dropped connection leaves the old one working. The file
it replaced is kept in a .previous folder, for going back.

Which release a file came from is kept in .selfsteam-release beside it,
as {"id", "version"}; the plain text older SelfSteams wrote there never
matches, and the file itself is then compared (see is_current).

Functions:
  fetch(api) -- the releases an API address lists, newest first.
  pick(releases, asset_re, ...) -- (release, asset) for this machine, or None.
  too_soon(path, version) -- a daily build that can wait.
  version_of(release, asset) -- what to call it on a page.
  is_current(path, release, asset) -- whether the installed file is that one.
  installed_version(path) -- the version noted when it was installed.
  install(path, release, asset) -- download, check, swap in.
  note(folder, release, asset) -- records a release installed another way.
  previous_version(path) / restore_previous(path) -- going back to the one before.
  forget(path) -- deletes what is kept beside an uninstalled file.
"""
import hashlib
import json
import os
import re
import shutil
import threading
import time
import urllib.error
import urllib.request

_UA = {"User-Agent": "SelfSteam"}
_ATTEMPTS = 3
_MARKER = ".selfsteam-release"
_PREVIOUS = ".previous"
# Create and the updater can want the same emulator at once.
_install_lock = threading.Lock()
# Left free on the drive besides the download itself.
_SPACE_MARGIN = 256 * 1024 * 1024


def fetch(api):
    last = None
    for _attempt in range(_ATTEMPTS):
        try:
            with urllib.request.urlopen(urllib.request.Request(api, headers=_UA), timeout=30) as resp:
                reply = json.load(resp)
            # A releases/latest address answers with the one release.
            return [reply] if isinstance(reply, dict) else reply
        except urllib.error.HTTPError as e:
            raise RuntimeError(_http_reason(e)) from e
        except (OSError, ValueError) as e:
            last = e
    raise RuntimeError(f"release page could not be read: {last}")


def _http_reason(e):
    if e.code in (403, 429):
        return "GitHub's hourly limit is reached, try again later"
    return f"release page answered {e.code}"


def pick(releases, asset_re, prereleases=True):
    """The newest release with a file for this machine: a repo can publish
    others beside it (per platform, or another part of the project)."""
    for release in releases:
        if release.get("draft") or (release.get("prerelease") and not prereleases):
            continue
        asset = next((a for a in release.get("assets") or () if asset_re.match(a["name"])), None)
        if asset:
            return release, asset
    return None


def _id(release, asset):
    # The asset's own id too: some projects replace the file under one
    # tag that never changes ("latest", "nightly").
    return f"{release.get('tag_name', '')} {asset['name']} {asset.get('id', '')}"


_BUILD_OF = "build of "
_BUILD_MIN_AGE = 7 * 24 * 3600


def too_soon(path, version):
    """Projects that publish a build a day would mean a download a day:
    theirs is replaced once the installed one is a week old."""
    return version.startswith(_BUILD_OF) and time.time() - os.path.getmtime(path) < _BUILD_MIN_AGE


_ROLLING = {"latest", "nightly", "continuous", "canary", "dev", "preview"}


def version_of(release, asset):
    tag = release.get("tag_name") or ""
    dated = re.match(r"[0-9a-f]{7,}@(\d{4}-\d\d-\d\d)", tag)  # Xenia Canary: commit@day_number
    if dated:
        return f"{_BUILD_OF}{dated[1]}"
    if tag and not any(word in tag.lower() for word in _ROLLING):
        return tag
    day = (asset.get("updated_at") or asset.get("created_at") or release.get("published_at") or "")[:10]
    return f"{_BUILD_OF}{day}" if day else tag


def _read_marker(folder):
    try:
        with open(os.path.join(folder, _MARKER)) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def installed_version(path):
    return _read_marker(os.path.dirname(path)).get("version") or ""


def note(folder, release, asset):
    part = os.path.join(folder, _MARKER + ".part")
    with open(part, "w") as f:
        json.dump({"id": _id(release, asset), "version": version_of(release, asset)}, f)
    os.replace(part, os.path.join(folder, _MARKER))


def noted(folder, release, asset):
    return _read_marker(folder).get("id") == _id(release, asset)


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    return f"sha256:{digest.hexdigest()}"


def is_current(path, release, asset):
    folder = os.path.dirname(path)
    if noted(folder, release, asset):
        return True
    # No note of it, or an old one: installed by an older SelfSteam, or the
    # program updated itself. The same file then only needs noting.
    if not asset.get("size") or os.path.getsize(path) != asset["size"]:
        return False
    if (asset.get("digest") or "").startswith("sha256:") and _sha256(path) != asset["digest"]:
        return False
    note(folder, release, asset)
    return True


def download(asset, dest):
    """asset's file to dest, whole and checked, or an error and nothing."""
    size = asset.get("size") or 0
    free = shutil.disk_usage(os.path.dirname(dest)).free
    if free < size + _SPACE_MARGIN:
        raise RuntimeError(f"not enough free space ({free / 1e9:.1f} GB left)")
    last = None
    for _attempt in range(_ATTEMPTS):
        try:
            digest = hashlib.sha256()
            got = 0
            with urllib.request.urlopen(urllib.request.Request(asset["browser_download_url"], headers=_UA),
                                        timeout=300) as resp, open(dest, "wb") as f:
                while chunk := resp.read(1 << 20):
                    digest.update(chunk)
                    got += len(chunk)
                    f.write(chunk)
            expected = asset.get("digest") or ""
            if (size and got != size) or (expected.startswith("sha256:") and expected != f"sha256:{digest.hexdigest()}"):
                raise OSError("the download is damaged")
            return
        except (OSError, urllib.error.URLError) as e:
            last = e
            if os.path.exists(dest):
                os.remove(dest)
    raise RuntimeError(f"download failed after {_ATTEMPTS} attempts: {last}")


def install(path, release, asset):
    folder = os.path.dirname(path)
    os.makedirs(folder, exist_ok=True)
    part = path + ".part"
    with _install_lock:
        try:
            download(asset, part)
            os.chmod(part, 0o755)
            if os.path.isfile(path):
                _keep_previous(path)
            # One that is open keeps running from the old file.
            os.replace(part, path)
        finally:
            if os.path.exists(part):
                os.remove(part)
        note(folder, release, asset)


def _keep_previous(path):
    """A second name for the installed file, not a move: it stays in
    place until the new one replaces it."""
    folder = os.path.dirname(path)
    previous = os.path.join(folder, _PREVIOUS)
    shutil.rmtree(previous, ignore_errors=True)
    os.makedirs(previous)
    os.link(path, os.path.join(previous, os.path.basename(path)))
    marker = os.path.join(folder, _MARKER)
    if os.path.isfile(marker):
        shutil.copyfile(marker, os.path.join(previous, _MARKER))


def previous_version(path):
    """None when there is none to go back to, "" when it has no name."""
    previous = os.path.join(os.path.dirname(path), _PREVIOUS)
    if not os.path.isfile(os.path.join(previous, os.path.basename(path))):
        return None
    return _read_marker(previous).get("version") or ""


def restore_previous(path):
    """The one before takes the installed one's place. It can be updated
    again, so nothing of the newer one is kept."""
    folder = os.path.dirname(path)
    previous = os.path.join(folder, _PREVIOUS)
    if previous_version(path) is None:
        raise RuntimeError("no previous version kept")
    os.replace(os.path.join(previous, os.path.basename(path)), path)
    marker = os.path.join(folder, _MARKER)
    if os.path.isfile(os.path.join(previous, _MARKER)):
        os.replace(os.path.join(previous, _MARKER), marker)
    elif os.path.isfile(marker):
        os.remove(marker)
    shutil.rmtree(previous, ignore_errors=True)


def forget(path):
    """What this module keeps beside an uninstalled file."""
    folder = os.path.dirname(path)
    shutil.rmtree(os.path.join(folder, _PREVIOUS), ignore_errors=True)
    if os.path.isfile(os.path.join(folder, _MARKER)):
        os.remove(os.path.join(folder, _MARKER))
