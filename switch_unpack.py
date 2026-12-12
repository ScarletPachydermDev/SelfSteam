"""Unpacks a Switch game into the folder Switch recomps ask for
(exefs/ and romfs/), from the player's own NSP files: the base game,
with an update applied on top when one is given.

Decryption uses the player's own prod.keys (the same file Ryubing and
Eden use) and each NSP's ticket. An update's RomFS is a patch over the
base game's (Nintendo's "BKTR" format: an indirect table saying which
ranges come from the base and which from the update, and an AES-CTR-EX
table giving the update data's per-range counters); it is applied here
while reading, so nothing but the final files is written.

Layouts follow switchbrew's NCA page and Atmosphere's fssystem sources.
"""
import io
import os
import struct

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

import nsp_metadata as nsp


class UnpackError(Exception):
    pass


_CHUNK = 8 << 20


def _ecb_decrypt(key, data):
    d = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
    return d.update(data) + d.finalize()


def _ctr(key, upper, offset, data):
    """AES-128-CTR, Nintendo's counter: upper 8 bytes, then the absolute
    block index; offset must be 16-aligned."""
    iv = upper.to_bytes(8, "big") + (offset >> 4).to_bytes(8, "big")
    d = Cipher(algorithms.AES(key), modes.CTR(iv)).decryptor()
    return d.update(data) + d.finalize()


class _Keys:
    def __init__(self, path):
        self.values = {}
        with open(path, encoding="utf-8", errors="replace") as f:
            for line in f:
                name, _, value = line.partition("=")
                value = value.strip()
                if name.strip() and value and all(c in "0123456789abcdefABCDEF" for c in value):
                    self.values[name.strip().lower()] = bytes.fromhex(value)

    def get(self, name):
        key = self.values.get(name)
        if key is None:
            raise UnpackError(f"prod.keys has no {name}: dump keys from a newer system version")
        return key


class _Nsp:
    """One NSP: its files, tickets and NCAs."""

    def __init__(self, path, keys):
        self.path, self.keys = path, keys
        self.f = open(path, "rb")
        self.f.seek(0x100)
        is_xci = self.f.read(4) == b"HEAD"
        self.f.seek(0)
        listed = nsp._xci_secure_entries(self.f) if is_xci else nsp._pfs0_entries(self.f)
        self.entries = {name: (off, size) for name, off, size in listed}
        self.titlekeys = {}
        for name, (off, size) in self.entries.items():
            if name.endswith(".tik"):
                self.f.seek(off)
                tik = self.f.read(size)
                # Still encrypted: its titlekek is picked by the NCA's
                # own key generation, when the key is used.
                self.titlekeys[tik[0x2A0:0x2B0]] = tik[0x180:0x190]

    def program_nca(self):
        """The game's own program NCA: content type 0, the largest."""
        best = None
        for name, (off, size) in self.entries.items():
            if name.endswith(".nca") and not name.endswith(".cnmt.nca"):
                nca = _Nca(self, off, size)
                if nca.content_type == 0 and (best is None or size > best.size):
                    best = nca
        if best is None:
            raise UnpackError(f"{os.path.basename(self.path)} has no game in it (an update or DLC file?)")
        return best

    def read(self, offset, size):
        self.f.seek(offset)
        return self.f.read(size)


class _Nca:
    def __init__(self, nsp_file, offset, size):
        self.nsp, self.offset, self.size = nsp_file, offset, size
        self.header = nsp._decrypt_nca_header(nsp_file.read(offset, 0xC00), nsp_file.keys.get("header_key"))
        if self.header[0x200:0x204] != b"NCA3":
            raise UnpackError("Not a readable game file (wrong keys?)")
        self.content_type = self.header[0x205]
        self.title_id = struct.unpack("<Q", self.header[0x210:0x218])[0]

    def key(self):
        rights_id = self.header[0x230:0x240]
        generation = max(self.header[0x206], self.header[0x220])
        if rights_id != bytes(16):
            key = self.nsp.titlekeys.get(rights_id)
            if key is None:
                raise UnpackError("Its ticket is missing: the file is incomplete")
            kek = self.nsp.keys.get(f"titlekek_{nsp._master_key_revision(generation):02x}")
            return _ecb_decrypt(kek, key)
        kak = nsp._KAK_NAMES[self.header[0x207]]
        area_key = self.nsp.keys.get(f"key_area_key_{kak}_{nsp._master_key_revision(generation):02x}")
        return _ecb_decrypt(area_key, self.header[0x320:0x330])

    def section(self, index):
        start, end = struct.unpack("<II", self.header[0x240 + index * 0x10:0x248 + index * 0x10])
        if not end:
            return None
        return _Section(self, index, start * 0x200, (end - start) * 0x200)


class _Section:
    """One NCA section, read decrypted (plain AES-CTR sections)."""

    def __init__(self, nca, index, start, size):
        self.nca, self.index, self.start, self.size = nca, index, start, size
        self.fs = nca.header[0x400 + index * 0x200:0x600 + index * 0x200]
        self.fs_type, self.hash_type, self.encryption = self.fs[2], self.fs[3], self.fs[4]
        generation, secure = struct.unpack("<II", self.fs[0x140:0x148])
        self.generation, self.secure = generation, secure
        self.key = nca.key()

    def read(self, offset, size):
        lo = offset & ~0xF
        raw = self.nca.nsp.read(self.nca.offset + self.start + lo, size + (offset - lo))
        if self.encryption == 1:
            plain = raw
        elif self.encryption in (3, 4):
            plain = _ctr(self.key, (self.secure << 32) | self.generation, self.start + lo, raw)
        else:
            raise UnpackError(f"Unsupported section encryption {self.encryption}")
        return plain[offset - lo:offset - lo + size]

    def data_region(self):
        """(offset, size) of the section's real data under its hash levels."""
        if self.hash_type == 2:  # HierarchicalSha256: last of its levels
            count = struct.unpack("<I", self.fs[0x2C:0x30])[0]
            return struct.unpack("<qq", self.fs[0x30 + 0x10 * (count - 1):0x40 + 0x10 * (count - 1)])
        if self.hash_type == 3:  # HierarchicalIntegrity (IVFC): its data level
            if self.fs[0x08:0x0C] != b"IVFC":
                raise UnpackError("Unreadable RomFS header")
            levels = struct.unpack("<I", self.fs[0x14:0x18])[0]
            base = 0x18 + 0x18 * (levels - 2)
            return struct.unpack("<qq", self.fs[base:base + 0x10])
        return 0, self.size


def _bucket_entries(table, entry_size, count):
    """Every entry of a bucket tree (BKTR) as raw bytes, in order, and the
    tree's end offset. table: the decrypted node + entry storage."""
    node = 0x4000
    per_node = (node - 16) // 8
    per_set = (node - 16) // entry_size
    sets = -(-count // per_set)
    l2 = 0
    if sets > per_node:
        n2 = -(-sets // per_node)
        l2 = -(-(sets - (per_node - (n2 - 1))) // per_node)
    base = node * (1 + l2)
    out, end = [], 0
    for s in range(sets):
        at = base + s * node
        _index, n, end = struct.unpack("<iiq", table[at:at + 16])
        out += [table[at + 16 + i * entry_size:at + 16 + (i + 1) * entry_size] for i in range(n)]
    return out, end


class _Patched:
    """An update's RomFS section as the game sees it: base and update
    data combined through the update's BKTR tables."""

    def __init__(self, patch, base):
        self.patch, self.base = patch, base
        info = patch.fs[0x100:0x140]
        ind_off, ind_size, ind_hdr = struct.unpack("<qq", info[0:16]) + (info[16:32],)
        ex_off, ex_size, ex_hdr = struct.unpack("<qq", info[32:48]) + (info[48:64],)
        if ind_hdr[:4] != b"BKTR" or ex_hdr[:4] != b"BKTR":
            raise UnpackError("The update's game data is in an unknown format")
        # The tables themselves: plain AES-CTR like any section data.
        ind = patch.read(ind_off, ind_size)
        ex = patch.read(ex_off, ex_size)
        entries, self.size = _bucket_entries(ind, 0x14, struct.unpack("<i", ind_hdr[8:12])[0])
        self.indirect = [struct.unpack("<qqi", e) for e in entries]
        entries, self.ex_end = _bucket_entries(ex, 0x10, struct.unpack("<i", ex_hdr[8:12])[0])
        self.ctr_ex = [(o, enc, gen) for o, enc, _r, gen in (struct.unpack("<qB3si", e) for e in entries)]

    def _patch_data(self, offset, size):
        """Update data at a physical offset: AES-CTR-EX, each range with
        its own generation in the counter."""
        out = bytearray()
        end = offset + size
        ex = self.ctr_ex
        i = max(0, next((k for k in range(len(ex) - 1, -1, -1) if ex[k][0] <= offset), 0))
        while offset < end:
            start, enc, gen = ex[i]
            stop = ex[i + 1][0] if i + 1 < len(ex) else self.ex_end
            n = min(end, stop) - offset
            lo = offset & ~0xF
            raw = self.patch.nca.nsp.read(self.patch.nca.offset + self.patch.start + lo, n + (offset - lo))
            if enc == 0:
                raw = _ctr(self.patch.key, (self.patch.secure << 32) | gen, self.patch.start + lo, raw)
            out += raw[offset - lo:offset - lo + n]
            offset += n
            i += 1
        return bytes(out)

    def read(self, offset, size):
        out = bytearray()
        end = offset + size
        ind = self.indirect
        i = next(k for k in range(len(ind) - 1, -1, -1) if ind[k][0] <= offset)
        while offset < end:
            virt, phys, storage = ind[i]
            stop = ind[i + 1][0] if i + 1 < len(ind) else self.size
            n = min(end, stop) - offset
            at = phys + (offset - virt)
            out += self.base.read(at, n) if storage == 0 else self._patch_data(at, n)
            offset += n
            i += 1
        return bytes(out)


class _Window:
    def __init__(self, storage, offset):
        self.storage, self.offset = storage, offset

    def read(self, offset, size):
        return self.storage.read(self.offset + offset, size)


def _extract_pfs0(storage, size, dest):
    data = storage.read(0, size)
    f = io.BytesIO(data)
    os.makedirs(dest, exist_ok=True)
    for name, off, n in nsp._pfs0_entries(f):
        with open(os.path.join(dest, name), "wb") as out:
            out.write(data[off:off + n])


def _extract_romfs(romfs, dest, progress):
    header = romfs.read(0, 0x50)
    (_hsize, _dh_off, _dh_size, dir_off, dir_size, _fh_off, _fh_size,
     file_off, file_size, data_off) = struct.unpack("<10q", header)
    dirs = romfs.read(dir_off, dir_size)
    files = romfs.read(file_off, file_size)
    todo, total = [], 0

    def walk_dir(at, path):
        nonlocal total
        _parent, _sibling, child, first_file, _hash, name_len = struct.unpack("<6I", dirs[at:at + 24])
        name = dirs[at + 24:at + 24 + name_len].decode("utf-8")
        here = os.path.join(path, name) if at else path
        os.makedirs(here, exist_ok=True)
        f = first_file
        while f != 0xFFFFFFFF:
            _p, sibling, off, size, _h, nlen = struct.unpack("<IIqqII", files[f:f + 32])
            todo.append((os.path.join(here, files[f + 32:f + 32 + nlen].decode("utf-8")), data_off + off, size))
            total += size
            f = sibling
        c = child
        while c != 0xFFFFFFFF:
            walk_dir(c, here)
            c = struct.unpack("<I", dirs[c + 4:c + 8])[0]

    walk_dir(0, dest)
    done = 0
    for path, off, size in todo:
        with open(path, "wb") as out:
            pos = 0
            while pos < size:
                n = min(_CHUNK, size - pos)
                out.write(romfs.read(off + pos, n))
                pos += n
                done += n
                progress(done, total)


def unpack(base_nsp, update_nsp, prod_keys, dest, progress=lambda done, total: None):
    """Writes dest/exefs and dest/romfs for the base game NSP, patched
    to the update NSP's version when one is given."""
    keys = _Keys(prod_keys)
    base = _Nsp(base_nsp, keys).program_nca()
    program = base
    if update_nsp:
        program = _Nsp(update_nsp, keys).program_nca()
        if program.title_id != base.title_id:
            raise UnpackError("The update is for a different game")
    exefs = romfs = None
    for i in range(4):
        sec = program.section(i)
        if sec is None:
            continue
        if sec.fs_type == 1 and exefs is None:
            exefs = sec
        elif sec.fs_type == 0:
            romfs = sec
    if exefs is None or romfs is None:
        raise UnpackError("The game file is missing its code or its data")
    off, size = exefs.data_region()
    _extract_pfs0(_Window(exefs, off), size, os.path.join(dest, "exefs"))
    if romfs.encryption == 4 or program is not base:
        base_romfs = next(s for s in (base.section(i) for i in range(4)) if s is not None and s.fs_type == 0)
        storage = _Patched(romfs, base_romfs)
    else:
        storage = romfs
    off, _size = romfs.data_region()
    _extract_romfs(_Window(storage, off), os.path.join(dest, "romfs"), progress)
