"""Read Xbox and Xbox 360 disc images (XDVDFS), enough to list and
unpack their files. No tool on SteamOS reads this format.

A disc image holds the game partition at one of a few known offsets:
0 for an image already trimmed to the game partition (".xiso"), and
further in for full Redump-style dumps of each disc generation. The
partition's volume descriptor sits at sector 32 and starts and ends
with MICROSOFT*XBOX*MEDIA. Each directory is a binary tree of entries:
left and right child offsets (in 4-byte units, 0xFFFF for none), the
start sector, the size, attributes (0x10 for a folder) and the name.
"""
import os
import struct

SECTOR = 2048
_MAGIC = b"MICROSOFT*XBOX*MEDIA"
# Trimmed image, then the offsets of the game partition on XGD1, XGD2
# and XGD3 full dumps.
_PARTITION_OFFSETS = (0, 0x18300000, 0xFD90000, 0x2080000)

# Functions:
#   is_xdvdfs(path) -- whether a disc image holds an XDVDFS game partition.
#   list_files(path) -- every file path inside, with sizes.
#   extract(path, dest, on_progress) -- unpacks every file into dest.
#   read_file(path, name) -- one top-level file's bytes, found case-insensitively.
#   xbe_region(data) -- the region names an XBE's certificate allows.


def _partition(f):
    for offset in _PARTITION_OFFSETS:
        f.seek(offset + 32 * SECTOR)
        head = f.read(0x800)
        if len(head) == 0x800 and head[:20] == _MAGIC and head[0x7EC:0x800] == _MAGIC:
            root_sector, root_size = struct.unpack_from("<II", head, 20)
            return offset, root_sector, root_size
    return None


def is_xdvdfs(path):
    try:
        with open(path, "rb") as f:
            return _partition(f) is not None
    except OSError:
        return False


def _walk(f, offset, sector, size, prefix=""):
    """Yield (relative path, start sector, size, is_dir) for one directory."""
    if size == 0:
        return
    f.seek(offset + sector * SECTOR)
    table = f.read(size)
    seen = set()
    stack = [0]
    while stack:
        pos = stack.pop()
        if pos in seen or pos + 14 > len(table):
            continue
        seen.add(pos)
        left, right, start, length, attrs, name_len = struct.unpack_from("<HHIIBB", table, pos)
        if left == 0xFFFF and right == 0xFFFF and start == 0xFFFFFFFF:
            continue  # padding
        name = table[pos + 14:pos + 14 + name_len].decode("latin-1")
        path = prefix + name
        if attrs & 0x10:
            yield path, start, length, True
            yield from _walk(f, offset, start, length, path + "/")
        else:
            yield path, start, length, False
        if left not in (0, 0xFFFF):
            stack.append(left * 4)
        if right not in (0, 0xFFFF):
            stack.append(right * 4)


def list_files(path):
    with open(path, "rb") as f:
        part = _partition(f)
        if not part:
            raise RuntimeError(f"{os.path.basename(path)} is not an Xbox disc image")
        offset, root_sector, root_size = part
        return [(p, length) for p, _s, length, is_dir in _walk(f, offset, root_sector, root_size) if not is_dir]


def extract(path, dest, on_progress=lambda _done, _total: None):
    with open(path, "rb") as f:
        part = _partition(f)
        if not part:
            raise RuntimeError(f"{os.path.basename(path)} is not an Xbox disc image")
        offset, root_sector, root_size = part
        entries = list(_walk(f, offset, root_sector, root_size))
        total = sum(length for _p, _s, length, is_dir in entries if not is_dir) or 1
        done = 0
        for rel, start, length, is_dir in entries:
            target = os.path.join(dest, *rel.split("/"))
            if ".." in rel.split("/"):
                continue
            if is_dir:
                os.makedirs(target, exist_ok=True)
                continue
            os.makedirs(os.path.dirname(target), exist_ok=True)
            f.seek(offset + start * SECTOR)
            remaining = length
            with open(target, "wb") as out:
                while remaining:
                    chunk = f.read(min(remaining, 8 << 20))
                    if not chunk:
                        raise RuntimeError(f"{os.path.basename(path)} ends early, inside {rel}")
                    out.write(chunk)
                    remaining -= len(chunk)
                    done += len(chunk)
                    on_progress(done, total)


def read_file(path, name, limit=1 << 20):
    """The first `limit` bytes of a root-level file, or None."""
    with open(path, "rb") as f:
        part = _partition(f)
        if not part:
            return None
        offset, root_sector, root_size = part
        for rel, start, length, is_dir in _walk(f, offset, root_sector, root_size):
            if not is_dir and rel.lower() == name.lower():
                f.seek(offset + start * SECTOR)
                return f.read(min(length, limit))
    return None


# Certificate "game region" flags.
_XBE_REGIONS = {1: "USA", 2: "Japan", 4: "Europe"}


def xbe_region(data):
    """Region names from an XBE header (base address at 0x104, the
    certificate's address at 0x118, its region flags at +0xA0)."""
    if not data or len(data) < 0x120 or data[:4] != b"XBEH":
        return []
    base, = struct.unpack_from("<I", data, 0x104)
    cert, = struct.unpack_from("<I", data, 0x118)
    at = cert - base + 0xA0
    if not 0 <= at <= len(data) - 4:
        return []
    flags, = struct.unpack_from("<I", data, at)
    return [n for bit, n in _XBE_REGIONS.items() if flags & bit]
