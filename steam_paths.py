"""Locate Steam's userdata directory across native and Flatpak installs."""
import os
import re

NATIVE_ROOTS = ["~/.local/share/Steam", "~/.steam/steam"]
FLATPAK_ROOT = "~/.var/app/com.valvesoftware.Steam/.local/share/Steam"


# Functions:
#   class SteamNotFoundError -- raised when no Steam install/userdata dir can be found.
#   find_steam_root() -- the first Steam install root that has a userdata dir.
#   current_user_id() -- the account signed in to Steam, for devices with several.
#   find_userdata_dir(user_id=None) -- <steam_root>/userdata/<user_id>.
class SteamNotFoundError(RuntimeError):
    pass


def find_steam_root():
    """Return the first Steam install root that has a userdata dir."""
    for path in NATIVE_ROOTS + [FLATPAK_ROOT]:
        root = os.path.expanduser(path)
        if os.path.isdir(os.path.join(root, "userdata")):
            return root
    raise SteamNotFoundError(
        "No Steam install found (checked native ~/.local/share/Steam, "
        "~/.steam/steam, and Flatpak com.valvesoftware.Steam)"
    )


# A Steam account's userdata folder is named by its SteamID64 less this.
_STEAMID64_BASE = 76561197960265728


def _last_signed_in(root):
    """Account ids, the one signed in last first. Steam notes the time at
    every sign-in, and marks the newest on some versions."""
    try:
        with open(os.path.join(root, "config", "loginusers.vdf"), encoding="utf-8", errors="replace") as f:
            text = f.read()
    except OSError:
        return []
    found = []
    for steamid, body in re.findall(r'"(\d{17})"\s*\{([^{}]*)\}', text):
        fields = {k.lower(): v for k, v in re.findall(r'"(\w+)"\s+"((?:[^"\\]|\\.)*)"', body)}
        stamp = fields.get("timestamp", "")
        found.append((fields.get("mostrecent") == "1", int(stamp) if stamp.isdigit() else 0,
                      str(int(steamid) - _STEAMID64_BASE)))
    return [account for _recent, _stamp, account in sorted(found, reverse=True)]


def current_user_id():
    """The Steam account shortcuts are for: the only one, else the one
    signed in to Steam, or signed in last while Steam is closed."""
    root = find_steam_root()
    userdata = os.path.join(root, "userdata")
    # "0" is not an account: Steam keeps things from before a sign-in there.
    user_ids = [d for d in os.listdir(userdata) if d.isdigit() and d != "0"]
    if not user_ids:
        raise SteamNotFoundError(f"No Steam user directories found under {userdata}")
    if len(user_ids) == 1:
        return user_ids[0]
    for account in _last_signed_in(root):
        if account in user_ids:
            return account

    def last_used(user_id):
        try:
            return os.path.getmtime(os.path.join(userdata, user_id, "config", "localconfig.vdf"))
        except OSError:
            return 0
    return max(user_ids, key=last_used)


def find_userdata_dir(user_id=None):
    """<steam_root>/userdata/<user_id>, current_user_id()'s unless one is given."""
    userdata = os.path.join(find_steam_root(), "userdata")
    if user_id is None:
        user_id = current_user_id()
    elif not os.path.isdir(os.path.join(userdata, str(user_id))):
        raise SteamNotFoundError(f"Steam user '{user_id}' not found under {userdata}")
    return os.path.join(userdata, str(user_id))
