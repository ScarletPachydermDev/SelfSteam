"""PC game discs: list and copy out the files of a CD/DVD image.

Reads .iso, .img and .bin/.cue (raw 2352-byte sectors, MODE1 or MODE2)
directly, sector by sector, so nothing is converted first. ISO 9660 with
Joliet names when the disc has them. UDF-only discs are not read.

Zip archives at the top of a disc (EA's installers keep the game in
compressed.zip) can be looked into and unpacked as well: their paths
are given with "/" whatever the zip used.
"""

import io
import os
import re
import struct
import zipfile

EXTENSIONS = (".iso", ".bin", ".cue", ".img")


def is_disc_image(path):
    return os.path.splitext(path)[1].lower() in EXTENSIONS


class _Image(io.RawIOBase):
    """The disc's 2048-byte user data as one seekable stream."""

    def __init__(self, path):
        self.path, self.sector, self.offset = _layout(path)
        self.f = open(self.path, "rb")
        size = os.path.getsize(self.path)
        self.length = size // self.sector * 2048
        self.pos = 0

    def seekable(self):
        return True

    def readable(self):
        return True

    def seek(self, pos, whence=0):
        self.pos = {0: pos, 1: self.pos + pos, 2: self.length + pos}[whence]
        return self.pos

    def tell(self):
        return self.pos

    def readinto(self, buf):
        want = min(len(buf), max(self.length - self.pos, 0))
        if self.sector == 2048:
            self.f.seek(self.pos)
            data = self.f.read(want)
        else:
            parts = []
            pos, left = self.pos, want
            while left > 0:
                lba, within = divmod(pos, 2048)
                n = min(2048 - within, left)
                self.f.seek(lba * self.sector + self.offset + within)
                chunk = self.f.read(n)
                if not chunk:
                    break
                parts.append(chunk)
                pos += len(chunk)
                left -= len(chunk)
            data = b"".join(parts)
        buf[:len(data)] = data
        self.pos += len(data)
        return len(data)

    def close(self):
        self.f.close()
        super().close()


def _layout(path):
    """(data file, bytes per sector, user data offset in a sector)."""
    mode = None
    if path.lower().endswith(".cue"):
        text = open(path, errors="replace").read()
        m = re.search(r'FILE\s+"?([^"\n]+?)"?\s+BINARY', text, re.I)
        if not m:
            raise ValueError("The .cue names no data file")
        folder = os.path.dirname(path)
        name = m.group(1).strip()
        # Cue files often name the .bin in another case than it has.
        match = next((n for n in os.listdir(folder) if n.lower() == name.lower()), None)
        if not match:
            raise ValueError(f"{name}, named in the .cue, is not beside it")
        path = os.path.join(folder, match)
        t = re.search(r"TRACK\s+\d+\s+(MODE[12]/\d+)", text, re.I)
        mode = t.group(1).upper() if t else None
    size = os.path.getsize(path)
    with open(path, "rb") as f:
        head = f.read(16)
    raw = head[:12] == b"\x00" + b"\xff" * 10 + b"\x00"
    if mode in ("MODE1/2048",) or (not raw and size % 2048 == 0):
        return path, 2048, 0
    if raw or mode:
        # Raw sectors: 16 bytes of sync and header (MODE1), plus an
        # 8-byte subheader for MODE2 (form 1).
        is_mode2 = (mode or "").startswith("MODE2") or (raw and head[15] == 2)
        return path, 2352, 24 if is_mode2 else 16
    raise ValueError("Not a disc image SelfSteam can read")


def _records(img, lba, size, joliet):
    """(name, is_dir, lba, size) for one directory's entries."""
    img.seek(lba * 2048)
    data = img.read(size)
    out, i = [], 0
    while i < len(data):
        n = data[i]
        if n == 0:  # the rest of this sector is padding
            i = (i // 2048 + 1) * 2048
            continue
        rec = data[i:i + n]
        i += n
        name_len = rec[32]
        raw = rec[33:33 + name_len]
        if raw in (b"\x00", b"\x01"):
            continue  # . and ..
        name = raw.decode("utf-16-be", "replace") if joliet else raw.decode("latin-1")
        name = name.split(";")[0].rstrip(".") if not rec[25] & 2 else name
        out.append((name, bool(rec[25] & 2), struct.unpack("<I", rec[2:6])[0], struct.unpack("<I", rec[10:14])[0]))
    return out


def _walk(img):
    """{"DIR/FILE": (lba, size)} for every file on the disc."""
    best = None
    for n in range(16, 32):
        img.seek(n * 2048)
        vd = img.read(2048)
        if len(vd) < 2048 or vd[1:6] != b"CD001":
            raise ValueError("No ISO 9660 file system (a UDF-only disc, or not a data disc)")
        kind = vd[0]
        if kind == 255:
            break
        if kind == 1 and best is None:
            best = (vd, False)
        if kind == 2 and vd[88:91] in (b"%/@", b"%/C", b"%/E"):  # Joliet
            best = (vd, True)
    if not best:
        raise ValueError("No ISO 9660 file system")
    vd, joliet = best
    root = vd[156:190]
    files = {}
    todo = [("", struct.unpack("<I", root[2:6])[0], struct.unpack("<I", root[10:14])[0])]
    seen = set()
    while todo:
        prefix, lba, size = todo.pop()
        if lba in seen:
            continue
        seen.add(lba)
        for name, is_dir, child, csize in _records(img, lba, size, joliet):
            rel = f"{prefix}{name}"
            if is_dir:
                todo.append((rel + "/", child, csize))
            else:
                files[rel] = (child, csize)
    return files


class _Slice(io.RawIOBase):
    """One file on the disc, seekable (zipfile needs that)."""

    def __init__(self, img, lba, size):
        self.img, self.start, self.length, self.pos = img, lba * 2048, size, 0

    def seekable(self):
        return True

    def readable(self):
        return True

    def seek(self, pos, whence=0):
        self.pos = {0: pos, 1: self.pos + pos, 2: self.length + pos}[whence]
        return self.pos

    def tell(self):
        return self.pos

    def readinto(self, buf):
        want = min(len(buf), max(self.length - self.pos, 0))
        self.img.seek(self.start + self.pos)
        data = self.img.read(want)
        buf[:len(data)] = data
        self.pos += len(data)
        return len(data)


def _top_zips(files):
    return [p for p in files if "/" not in p and p.lower().endswith(".zip")]


def list_files(path):
    """Every file path on the disc, and inside the zips at its top."""
    img = _Image(path)
    try:
        files = _walk(img)
        names = set(files)
        for z in _top_zips(files):
            try:
                with zipfile.ZipFile(_Slice(img, *files[z])) as zf:
                    names.update(n.replace("\\", "/") for n in zf.namelist() if not n.endswith(("/", "\\")))
            except zipfile.BadZipFile:
                pass
        return names
    finally:
        img.close()


def extract(path, dest, on_progress=lambda _d, _t: None):
    """Copy every file off the disc into dest, then unpack the zips at
    its top there too (and drop them: their files are what is wanted)."""
    img = _Image(path)
    try:
        files = _walk(img)
        total = sum(size for _lba, size in files.values()) or 1
        done = 0
        for rel, (lba, size) in files.items():
            target = os.path.join(dest, *rel.split("/"))
            os.makedirs(os.path.dirname(target), exist_ok=True)
            img.seek(lba * 2048)
            with open(target, "wb") as out:
                left = size
                while left > 0:
                    chunk = img.read(min(left, 1 << 20))
                    if not chunk:
                        break
                    out.write(chunk)
                    left -= len(chunk)
                    done += len(chunk)
                    on_progress(done, total)
        for z in _top_zips(files):
            zpath = os.path.join(dest, z)
            try:
                with zipfile.ZipFile(zpath) as zf:
                    for info in zf.infolist():
                        rel = info.filename.replace("\\", "/")
                        if rel.endswith("/") or rel.startswith("/") or ".." in rel.split("/"):
                            continue
                        target = os.path.join(dest, *rel.split("/"))
                        os.makedirs(os.path.dirname(target), exist_ok=True)
                        with zf.open(info) as src, open(target, "wb") as out:
                            while (b := src.read(1 << 20)):
                                out.write(b)
            except zipfile.BadZipFile:
                continue
            os.remove(zpath)
    finally:
        img.close()
