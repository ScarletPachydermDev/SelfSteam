"""Plugged-in drives nobody mounted yet, and mounting them.

SteamOS' Game Mode only mounts ext4 and the like by itself: an NTFS or
exFAT thumb drive is refused ("wrong fstype: ntfs"), so its files never
show in the file browser. udisks can mount it without root.

Functions:
  unmounted() -- [{"path", "name"}] of removable partitions that could be mounted.
  mount(path) -- mounts one of those, returns its folder; RuntimeError with the reason.
"""
import json
import re
import subprocess
import threading
import time

import host_exec

_FILESYSTEMS = {"ntfs", "exfat", "vfat", "ext4", "ext3", "ext2", "btrfs", "xfs", "f2fs"}
_COLUMNS = "PATH,FSTYPE,LABEL,SIZE,RM,HOTPLUG,MOUNTPOINT,PARTTYPENAME"
_SECONDS = 3  # one page draws several pickers

_lock = threading.Lock()
_seen = {"at": 0.0, "drives": []}


def _candidates(devices, plugged=False):
    for dev in devices:
        removable = plugged or bool(dev.get("rm")) or bool(dev.get("hotplug"))
        # An EFI partition holds a boot loader, never games.
        efi = "EFI" in (dev.get("parttypename") or "") or (dev.get("label") or "").upper().endswith("EFI")
        if removable and dev.get("fstype") in _FILESYSTEMS and not dev.get("mountpoint") and not efi:
            size = re.sub(r"(?<=\d)(?=[A-Z]$)", " ", dev.get("size") or "")
            size = size + "B" if size[-1:].isalpha() else size
            yield {"path": dev["path"], "name": " ".join(x for x in (dev.get("label"), size) if x) or dev["path"]}
        yield from _candidates(dev.get("children") or [], removable)


def unmounted():
    with _lock:
        if time.monotonic() - _seen["at"] > _SECONDS:
            try:
                out = subprocess.run(host_exec.wrap(["lsblk", "-J", "-o", _COLUMNS]),
                                     capture_output=True, text=True, timeout=5)
                _seen["drives"] = list(_candidates(json.loads(out.stdout).get("blockdevices") or []))
            except (OSError, subprocess.SubprocessError, ValueError):
                _seen["drives"] = []
            _seen["at"] = time.monotonic()
        return list(_seen["drives"])


def mount(path):
    _seen["at"] = 0.0
    if path not in {d["path"] for d in unmounted()}:
        raise RuntimeError("That drive is no longer there, or is already mounted")
    try:
        out = subprocess.run(
            host_exec.wrap(["udisksctl", "mount", "--no-user-interaction", "-b", path]),
            capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as e:
        raise RuntimeError("Could not mount this drive") from e
    finally:
        _seen["at"] = 0.0
    if out.returncode != 0:
        print(f"Mounting {path} failed: {out.stderr.strip()}", flush=True)
        if "NotAuthorized" in out.stderr:
            raise RuntimeError("Mounting needs your password: mount this drive in Desktop Mode")
        raise RuntimeError("Could not mount this drive: " + (out.stderr.strip().rsplit(": ", 1)[-1] or "unknown error"))
    where = re.search(r" at (/.+?)\.?$", out.stdout.strip())
    if not where:
        raise RuntimeError("Mounted, but its folder could not be found")
    return where.group(1)
