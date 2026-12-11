"""Builds vendor/no-intro-crc.json.gz: CRC32 -> No-Intro name, for the
cartridge consoles recomps come from. The Recomp/decomp tab uses it to
name the copy a recomp needs ("USA, v1.0") and the copy a player picked.

Source: libretro-database's No-Intro DATs (CC BY-SA 4.0). Run again to
refresh: python3 tools/build_nointro.py"""
import gzip
import json
import os
import re
import urllib.parse
import urllib.request

BASE = "https://raw.githubusercontent.com/libretro/libretro-database/master/metadat/no-intro/"
DATS = [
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


def main():
    table = {}
    for dat in DATS:
        url = BASE + urllib.parse.quote(dat + ".dat")
        text = urllib.request.urlopen(url, timeout=60).read().decode("utf-8", "replace")
        for m in GAME.finditer(text):
            for crc in CRC.findall(m.group(0)):
                table.setdefault(crc.lower(), m.group(1))
        print(f"{dat}: {len(table)} so far")
    out = os.path.join(os.path.dirname(__file__), "..", "vendor", "no-intro-crc.json.gz")
    with gzip.open(out, "wt", encoding="utf-8") as f:
        json.dump(table, f, separators=(",", ":"), sort_keys=True)
    print(out, os.path.getsize(out))


if __name__ == "__main__":
    main()
