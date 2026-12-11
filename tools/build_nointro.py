"""Builds vendor/no-intro-crc.json.gz and vendor/redump-crc.json.gz:
CRC32 -> game name, for the cartridge (No-Intro) and disc (Redump)
consoles recomps come from. The Recomp/decomp tab uses it to
name the copy a recomp needs ("USA, v1.0") and the copy a player picked.

Source: libretro-database's No-Intro and Redump DATs (CC BY-SA 4.0). Run again to
refresh: python3 tools/build_nointro.py"""
import gzip
import json
import os
import re
import urllib.parse
import urllib.request

BASE = "https://raw.githubusercontent.com/libretro/libretro-database/master/metadat/"
REDUMP = [
    "Sony - PlayStation",
    "Sony - PlayStation 2",
    "Sony - PlayStation 3",
    "Sony - PlayStation Portable",
    "Nintendo - GameCube",
    "Nintendo - Wii",
    "Microsoft - Xbox",
    "Microsoft - Xbox 360",
    "Sega - Dreamcast",
    "Sega - Saturn",
    "Sega - Mega-CD - Sega CD",
    "NEC - PC Engine CD - TurboGrafx-CD",
]
NO_INTRO = [
    "Nintendo - Super Nintendo Entertainment System",
    "Nintendo - Nintendo 64",
    "Nintendo - Nintendo Entertainment System",
    "Nintendo - Family Computer Disk System",
    "Nintendo - Game Boy",
    "Nintendo - Game Boy Color",
    "Nintendo - Game Boy Advance",
    "Nintendo - Nintendo DS",
    "Nintendo - Virtual Boy",
    "Sega - Mega Drive - Genesis",
    "Sega - 32X",
    "Sega - Master System - Mark III",
    "Sega - Game Gear",
    "NEC - PC Engine - TurboGrafx 16",
]
GAME = re.compile(r'game \(\s*name "([^"]+)".*?\)\s*\n\)', re.S)
CRC = re.compile(r"\bcrc ([0-9A-Fa-f]{8})\b")


def build(folder, dats, out_name):
    table = {}
    for dat in dats:
        url = BASE + folder + "/" + urllib.parse.quote(dat + ".dat")
        text = urllib.request.urlopen(url, timeout=120).read().decode("utf-8", "replace")
        for m in GAME.finditer(text):
            for crc in CRC.findall(m.group(0)):
                table.setdefault(crc.lower(), m.group(1))
        print(f"{dat}: {len(table)} so far")
    out = os.path.join(os.path.dirname(__file__), "..", "vendor", out_name)
    data = json.dumps(table, separators=(",", ":"), sort_keys=True).encode()
    with open(out, "wb") as raw, gzip.GzipFile(fileobj=raw, mode="wb", mtime=0) as f:
        f.write(data)  # mtime 0: the same lists give the same file
    print(out, os.path.getsize(out))


def main():
    build("no-intro", NO_INTRO, "no-intro-crc.json.gz")
    build("redump", REDUMP, "redump-crc.json.gz")


if __name__ == "__main__":
    main()
