"""FlatPark (https://flatpark.org) for the Apps tab: a signed
third-party Flatpak remote, browsed like Flathub. Its whole catalog is
one JSON file, so categories, search and pages are worked out here.

Functions:
  search_category(category, page) -- one page of a category, most installed first.
  search_apps(query, page) -- one page of apps matching a text query.
  install(app_id) -- adds the remote for this user if missing, then installs.
  remember(app_id) / remembered() -- apps added from here, since a shortcut's
    own "flatpak run <app_id>" doesn't say which remote it came from.
"""
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request

import standalone_emulators

CATEGORIES = [
    ("games", "Games"),
    ("ai", "AI"),
    ("audio-video", "Audio & Video"),
    ("development", "Development"),
    ("finance", "Finance"),
    ("graphics", "Graphics & Design"),
    ("internet", "Internet"),
    ("office", "Office"),
    ("science", "Science"),
    ("system", "System"),
    ("utilities", "Utilities"),
]
CATEGORY_SLUGS = {slug for slug, _label in CATEGORIES}

REPO_URL = "https://dl.flatpark.org/flatpark.flatpakrepo"
_SITE = "https://flatpark.org"
_PER_PAGE = 24
_CATALOG_SECONDS = 3600
_REMEMBERED = os.path.join(os.path.expanduser("~"), ".local", "share", "selfsteam", "flatpark-apps.json")

_catalog = {"at": 0.0, "apps": []}
_lock = threading.Lock()


def _get(path):
    req = urllib.request.Request(_SITE + path, headers={"User-Agent": "SelfSteam"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        return resp.read().decode("utf-8", "replace")


def _install_counts():
    """{app_id: installs}, only found in the site's own browse page.
    Just for the order, so {} when that page changes."""
    try:
        found = re.search(r"data-browse-catalog>(.*?)</script>", _get("/apps/"), re.S)
        return {a["id"]: int(a.get("in") or 0) for a in json.loads(found.group(1))}
    except (AttributeError, KeyError, TypeError, ValueError, OSError):
        return {}


def _fetch():
    """Downloads the catalog. Raises RuntimeError, the one already loaded
    untouched, when that fails."""
    with _lock:
        try:
            raw = json.loads(_get("/search-index.json"))
            # Extensions only run inside another app: no shortcut to make.
            apps = [a for a in raw if a.get("id") and a.get("section") != "extensions"]
        except (AttributeError, TypeError, ValueError, OSError) as e:
            raise RuntimeError(f"Flatpark catalog failed: {e}") from e
        counts = _install_counts()
        apps.sort(key=lambda a: (-counts.get(a["id"], 0), (a.get("name") or "").lower()))
        _catalog.update(at=time.time(), apps=apps)


def refresh(wait=6):
    """Brings the catalog up to date, for when Flatpark is opened. Waits
    that many seconds at most, then the one already loaded is shown."""
    def run():
        try:
            _fetch()
        except RuntimeError as e:
            print(e, flush=True)
    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(wait)


def _apps():
    """The loaded catalog. Over an hour old (the page left open), a fresh
    one is fetched in the background for the next request."""
    if not _catalog["apps"]:
        _fetch()
    elif time.time() - _catalog["at"] > _CATALOG_SECONDS and not _lock.locked():
        refresh(wait=0)
    return _catalog["apps"]


def _page(apps, page):
    """(hits, total_pages), hits shaped like Flathub's."""
    start = (max(1, page) - 1) * _PER_PAGE
    hits = [{
        "app_id": a["id"], "name": a.get("name") or a["id"], "summary": a.get("summary") or "",
        "icon": _SITE + a["icon"] if a.get("icon") else "", "homepage": f"{_SITE}/apps/{a['id']}/",
    } for a in apps[start:start + _PER_PAGE]]
    return hits, max(1, -(-len(apps) // _PER_PAGE))


def search_category(category, page=1):
    if category not in CATEGORY_SLUGS:
        category = "games"
    return _page([a for a in _apps() if a.get("section") == category], page)


def search_apps(query, page=1):
    """Every word has to appear somewhere; names matching come first."""
    words = (query or "").lower().split()
    if not words:
        return [], 1
    ranked = []
    for a in _apps():
        name = (a.get("name") or "").lower()
        text = " ".join([name, a["id"].lower(), (a.get("summary") or "").lower(),
                         *(str(t).lower() for t in a.get("tags") or [])])
        if all(w in text for w in words):
            rank = 0 if name.startswith(words[0]) else 1 if all(w in name for w in words) else 2
            ranked.append((rank, a))
    ranked.sort(key=lambda pair: pair[0])
    return _page([a for _rank, a in ranked], page)


def _needs_from_flathub(app_id):
    """Other refs the app's own install command asks for (Windows apps
    need Flathub's Wine, which flatpak does not pull in by itself)."""
    for line in _get("/llms.txt").splitlines():
        if f"({_SITE}/apps/{app_id}/)" in line:
            return re.findall(r"flatpak install flathub ([\w.-]+(?:/[\w.-]*){0,2})", line)
    return []


def install(app_id):
    if app_id not in {a["id"] for a in _apps()}:
        raise RuntimeError(f"{app_id} is not on Flatpark")
    try:
        needs = _needs_from_flathub(app_id)
    except OSError as e:
        raise RuntimeError(f"Flatpark catalog failed: {e}") from e
    for ref in needs:
        standalone_emulators.install_flathub_app_id(ref)
    standalone_emulators.install_flathub_app_id(app_id, remote="flatpark", remote_url=REPO_URL)


def remembered():
    try:
        with open(_REMEMBERED) as f:
            return set(json.load(f))
    except (OSError, ValueError, TypeError):
        return set()


def remember(app_id, added=True):
    """added=False: the same app, now added from Flathub instead."""
    ids = remembered()
    if (app_id in ids) == added:
        return
    ids = ids | {app_id} if added else ids - {app_id}
    os.makedirs(os.path.dirname(_REMEMBERED), exist_ok=True)
    with open(_REMEMBERED, "w") as f:
        json.dump(sorted(ids), f)
