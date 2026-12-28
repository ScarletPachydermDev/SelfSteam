"""RetroArch console/core catalog and Flatpak launch/install helpers.

RetroArch itself is a single Flatpak app (org.libretro.RetroArch) --
individual console "cores" are separate .so files it loads at launch
via -L, not separate Flatpak packages of their own. Real prebuilt core
binaries come straight from libretro's own public buildbot (the same
source RetroDECK/EmuDeck/Portmaster all pull from), since RetroArch's
built-in Core Downloader is a GUI-only menu action with no headless
equivalent -- confirmed live: buildbot.libretro.com/nightly/linux/x86_64/latest/
lists real, currently-served <core>_libretro.so.zip files matching
every core name below.
"""
import email.utils
import os
import shlex
import shutil
import subprocess
import tempfile
import time
import urllib.request
import zipfile

import host_exec

RETROARCH_APP_ID = "org.libretro.RetroArch"
_BUILDBOT_BASE = "https://buildbot.libretro.com/nightly/linux/x86_64/latest"
# Same official, stable Flathub repo URL as standalone_emulators.py's own
# FLATHUB_REPO_URL -- duplicated rather than imported, matching this
# project's existing preference for small self-contained modules over a
# new inter-module dependency for two lines of code.
_FLATHUB_REPO_URL = "https://flathub.org/repo/flathub.flatpakrepo"

# Functions:
#   _cores_dir() -- RetroArch's own real cores directory.
#   core_path(console) -- the .so file path for a given console/core entry.
#   core_installed(console) -- whether that core's .so is already on disk.
#   retroarch_installed() -- whether the RetroArch Flatpak itself is installed.
#   _ensure_flathub_remote(flatpak) -- adds the Flathub remote if it's missing.
#   install_retroarch() -- flatpak installs RetroArch.
#   install_core(console) -- downloads the real prebuilt core .so from libretro's buildbot.
#   installed_cores() / core_name(core) / core_date(core) -- which are there, and since when.
#   core_update(core) / update_core(core) -- a newer build's day, and installing it.
#   _system_dir() -- RetroArch's own real BIOS/system directory.
#   bios_installed(console) -- real on-disk check for that console's required BIOS file(s).
#   install_bios(console, file_path) -- copies a picked BIOS file into RetroArch's system dir.
#   launch_args(console, romfile) -- argv for launching console's core against romfile.
#   default_label_for_group(group) -- the full "<group> - <core>" label for group's own recommended core.
#   console_icon_url(group) -- the /vendor/console-icons/ URL for group's own icon.

# (console group, libretro core name, needs BIOS, core's own real display
# name, is_default). Wider than the original 7-console starter list, but
# still a curated pick -- one or more cores per mainstream system
# RetroArch/libretro actually ships a real, currently-published core
# build for (every entry below confirmed against buildbot.libretro.com/
# nightly/linux/x86_64/latest/ for the .so.zip itself, and against
# libretro's own libretro-core-info repo for its corename field, not
# guessed), not the full ~200-entry libretro catalog (which includes
# homebrew/fantasy-console/engine-port cores this picker has no reason to
# list). BIOS flags are best-effort based on each core/system's own
# documented requirements, not individually live-tested the way PS1/mGBA
# were.
#
# More than one core per console group is deliberate and, as of
# 2026-08-25, the norm rather than the exception (most groups below have
# 2-3) -- every core actually available gets its own picker entry rather
# than this module picking a single "best" one on the user's behalf, so
# the group name alone is NOT a unique identifier; the picker shows (and
# state stores) "<group> - <corename>" as the real unique value instead.
# Exactly one entry per group is marked is_default=True -- the Emulators
# tab's own two-dropdown picker (console, then that console's own cores)
# pre-selects it the moment a console is chosen, based on general
# community consensus for "most accurate/most recommended" at the time
# this list was put together (RetroHandheldHQ's own core-recommendation
# guide, cross-checked against libretro-core-info), not a hard rule --
# any entry in the same group can still be picked instead.
_CONSOLE_ENTRIES = [
    ("Atari 2600", "stella", False, "Stella", True),
    ("Atari 7800", "prosystem", True, "ProSystem", True),
    ("Nintendo (NES)", "nestopia", False, "Nestopia", False),
    # corename confirmed via libretro-core-info's own fceumm_libretro.info
    # ("FCEUmm"), mesen_libretro.info ("Mesen"), and quicknes_libretro.info
    # ("QuickNES").
    ("Nintendo (NES)", "fceumm", False, "FCEUmm", False),
    ("Nintendo (NES)", "mesen", False, "Mesen", True),
    ("Nintendo (NES)", "quicknes", False, "QuickNES", False),
    # Confirmed real and non-experimental via libretro's own core-info
    # entry (citra_libretro.info: is_experimental="false") -- needs
    # decrypted ROMs to function per that same entry's description, not
    # a system-file/BIOS requirement this module's own needs_bios flag
    # is meant to gate on. Azahar is the actively-maintained continuation
    # of Citra (confirmed via its own azahar_libretro.info: corename
    # "Azahar", systemname "3DS", same no-BIOS-needed shape) -- the
    # default here now that Citra's own original team has moved on,
    # Citra kept as a real alternative for anyone already set up with it.
    ("Nintendo 3DS", "citra", False, "Citra", False),
    ("Nintendo 3DS", "azahar", False, "Azahar", True),
    ("Super Nintendo", "snes9x", False, "Snes9x", False),
    # corename confirmed via libretro-core-info's own bsnes_libretro.info
    # ("bsnes") and mesen-s_libretro.info ("Mesen-S").
    ("Super Nintendo", "bsnes", False, "bsnes", True),
    ("Super Nintendo", "mesen-s", False, "Mesen-S", False),
    # ParaLLEl N64 is the default rather than Mupen64Plus-Next:
    # confirmed live on a Steam Deck (2026-09-17) that Mupen64Plus-Next
    # renders inset, letterboxed on all four sides, instead of filling
    # the screen, while ParaLLEl N64 fills it correctly with everything
    # else identical -- same shortcut launcher, same RetroArch config,
    # and both cores reporting the same 640x480 geometry at aspect
    # 1.333 into the same 1024x1024 HW-render framebuffer. The drawn
    # area stayed pinned at ~1025x624 no matter what was changed
    # (aspect_ratio_index core-provided vs explicit 4:3, the core's own
    # 43screensize from 640x480 to 1280x960, which really did move its
    # reported geometry and double the framebuffer), so the cause is
    # inside Mupen64Plus-Next's own presentation and not anything
    # SelfSteam or RetroArch config can reach.
    ("Nintendo 64", "mupen64plus_next", False, "Mupen64Plus-Next", False),
    ("Nintendo 64", "parallel_n64", False, "ParaLLEl N64", True),
    ("Game Boy", "gambatte", False, "Gambatte", True),
    ("Game Boy Color", "gambatte", False, "Gambatte", True),
    # corename confirmed via libretro-core-info's own sameboy_libretro.info
    # ("SameBoy") -- its two boot ROMs (dmg_boot.bin/cgb_boot.bin) are
    # listed there as optional, not required, same as Gambatte's own
    # needs_bios=False.
    ("Game Boy", "sameboy", False, "SameBoy", False),
    ("Game Boy Color", "sameboy", False, "SameBoy", False),
    ("Game Boy Advance", "mgba", False, "mGBA", True),
    # VBA-M, confirmed real via vbam_libretro.so.zip on the buildbot --
    # same no-BIOS-needed shape as mGBA (GBA's own boot ROM is optional,
    # not required, for either core).
    ("Game Boy Advance", "vbam", False, "VBA-M", False),
    ("Nintendo DS", "melonds", False, "melonDS", True),
    # DeSmuME, the long-standing alternative -- real via desmume_libretro.
    # so.zip on the buildbot.
    ("Nintendo DS", "desmume", False, "DeSmuME", False),
    ("Sega Master System", "genesis_plus_gx", False, "Genesis Plus GX", True),
    ("Sega Game Gear", "genesis_plus_gx", False, "Genesis Plus GX", True),
    ("Sega Genesis", "genesis_plus_gx", False, "Genesis Plus GX", True),
    # BlastEm, confirmed real via blastem_libretro.so.zip on the buildbot --
    # Genesis/Mega Drive specifically, not the wider Master System/Game
    # Gear scope Genesis Plus GX also covers.
    ("Sega Genesis", "blastem", False, "BlastEm", False),
    ("Sega CD", "genesis_plus_gx", True, "Genesis Plus GX", True),
    ("Sega 32X", "picodrive", True, "PicoDrive", True),
    ("Sega Saturn", "mednafen_saturn", True, "Beetle Saturn", True),
    # Kronos, confirmed real via libretro-core-info's own kronos_libretro.
    # info (corename "Kronos", systemname "Saturn", needs the same
    # mandatory Saturn BIOS + ST-V BIOS as Beetle Saturn) -- an actively-
    # developed Yabause fork, kept as an alternative rather than the
    # default since Beetle Saturn is what this app already shipped with.
    ("Sega Saturn", "kronos", True, "Kronos", False),
    ("Sega Dreamcast", "flycast", True, "Flycast", True),
    ("PlayStation 1", "pcsx_rearmed", True, "PCSX-ReARMed", False),
    # Beetle PSX HW, confirmed real via libretro-core-info's own
    # mednafen_psx_hw_libretro.info (corename "Beetle PSX HW", needs one
    # of the standard scph550x.bin BIOS files) -- the more accuracy-
    # focused, hardware-accelerated pick, default here over PCSX-ReARMed
    # (built for ARM/mobile, not this app's own target hardware).
    # SwanStation, confirmed real via its own swanstation_libretro.info
    # (corename "SwanStation", same BIOS requirement) -- a modern, fast
    # alternative.
    ("PlayStation 1", "mednafen_psx_hw", True, "Beetle PSX HW", True),
    ("PlayStation 1", "swanstation", True, "SwanStation", False),
    ("PlayStation 2", "pcsx2", True, "LRPS2", True),
    ("PSP", "ppsspp", False, "PPSSPP", True),
    ("TurboGrafx-16 / PC Engine", "mednafen_pce", False, "Beetle PCE", True),
    # Beetle PCE Fast, confirmed real via mednafen_pce_fast_libretro.so.zip
    # on the buildbot -- a lighter/faster variant of the same core family.
    ("TurboGrafx-16 / PC Engine", "mednafen_pce_fast", False, "Beetle PCE Fast", False),
    ("Neo Geo", "fbneo", True, "FinalBurn Neo", True),
    ("Neo Geo Pocket", "mednafen_ngp", False, "Beetle NeoPop", True),
    ("WonderSwan", "mednafen_wswan", False, "Beetle WonderSwan", True),
    # Beetle Lynx, confirmed real via mednafen_lynx_libretro.so.zip on the
    # buildbot -- generally considered the more accurate of the two, made
    # the default here; Handy (already shipped) kept as the lighter
    # alternative.
    ("Atari Lynx", "mednafen_lynx", True, "Beetle Lynx", True),
    ("Atari Lynx", "handy", True, "Handy", False),
    ("ColecoVision", "gearcoleco", True, "Gearcoleco", True),
    ("Intellivision", "freeintv", True, "FreeIntv", True),
    ("Vectrex", "vecx", False, "vecx", True),
    ("MSX", "bluemsx", True, "blueMSX", True),
    # fMSX, confirmed real via fmsx_libretro.so.zip on the buildbot.
    ("MSX", "fmsx", True, "fMSX", False),
    ("Commodore Amiga", "puae", True, "PUAE", True),
    ("Commodore 64", "vice_x64sc", False, "VICE x64sc", True),
    # VICE x64, confirmed real via vice_x64_libretro.so.zip on the
    # buildbot -- the older, non-cycle-exact (faster, less accurate)
    # sibling of x64sc.
    ("Commodore 64", "vice_x64", False, "VICE x64", False),
]

# (label, core, needs_bios), sorted alphabetically by the combined
# "<group> - <corename>" label -- single source of truth for ordering,
# so every consumer (the picker dropdown, BIOS lookups, install/launch)
# sees the same alphabetical order with no separate sort step of its own.
CONSOLES = sorted(
    (
        (f"{group} - {core_display}", core, needs_bios)
        for group, core, needs_bios, core_display, _is_default in _CONSOLE_ENTRIES
    ),
    key=lambda entry: entry[0].lower(),
)
_CORE_FOR_CONSOLE = {label: core for label, core, _ in CONSOLES}
CONSOLES_NEEDING_BIOS = {label for label, _, needs in CONSOLES if needs}

# Console groups (the RetroArch tab's own first dropdown), sorted --
# and, per group, its own real cores (the second dropdown, populated
# once a group is picked) as (core_display, full "<group> - <core>"
# label, is_default), sorted by core_display. Kept separate from
# CONSOLES above (which stays the flat, already-widely-used "one
# picker, one combined label" shape every existing consumer --
# core_path/install_core/bios_installed/launch_args, none of which
# needed to change) rather than replacing it -- these two only exist
# for the picker's own two-dropdown rendering.
CONSOLE_GROUPS = sorted({group for group, *_rest in _CONSOLE_ENTRIES})
CORES_BY_GROUP = {}
for _group, _core, _needs_bios, _core_display, _is_default in _CONSOLE_ENTRIES:
    CORES_BY_GROUP.setdefault(_group, []).append((_core_display, f"{_group} - {_core_display}", _is_default))
for _group in CORES_BY_GROUP:
    CORES_BY_GROUP[_group].sort(key=lambda entry: entry[0].lower())


# Real per-console *brand logos* for the RA tab's own console picker
# (see selfsteam_server._console_picker_html) -- PRO100BYTE/console-
# logos (MIT, see vendor/CONSOLE-ICONS-LICENSE.txt), "Recommended
# Versions (Normal) (1 Per Platform) v2.1" / "Dark - Color" set. Not
# libretro's own XMB theme icons (tried first) -- those are console/
# controller silhouettes, not logos, confirmed live to be the wrong
# style for what was actually asked for (e.g. the N64's own stylized
# "N" mark, not a picture of an N64 controller). Downloaded once and
# bundled under vendor/console-icons/<slug>.png rather than hotlinked
# on every page load. Super Nintendo intentionally uses this pack's
# "Nintendo Super Famicom" file, not the plain US wordmark one -- its
# colored-circles mark is the more iconic of the two real logo
# variants this pack ships for that same console/brand.
CONSOLE_ICON_SLUGS = {
    "Atari 2600": "atari-2600",
    "Atari 7800": "atari-7800",
    "Atari Lynx": "atari-lynx",
    "ColecoVision": "colecovision",
    "Commodore 64": "commodore-64",
    "Commodore Amiga": "commodore-amiga",
    "Game Boy": "game-boy",
    "Game Boy Advance": "game-boy-advance",
    "Game Boy Color": "game-boy-color",
    "Intellivision": "intellivision",
    "MSX": "msx",
    "Neo Geo": "neo-geo",
    "Neo Geo Pocket": "neo-geo-pocket",
    "Nintendo (NES)": "nintendo-nes",
    "Nintendo 3DS": "nintendo-3ds",
    "Nintendo 64": "nintendo-64",
    "Nintendo DS": "nintendo-ds",
    "PSP": "psp",
    "PlayStation 1": "playstation-1",
    "PlayStation 2": "playstation-2",
    "Sega 32X": "sega-32x",
    "Sega CD": "sega-cd",
    "Sega Dreamcast": "sega-dreamcast",
    "Sega Game Gear": "sega-game-gear",
    "Sega Genesis": "sega-genesis",
    "Sega Master System": "sega-master-system",
    "Sega Saturn": "sega-saturn",
    "Super Nintendo": "super-nintendo",
    "TurboGrafx-16 / PC Engine": "turbografx-16-pc-engine",
    "Vectrex": "vectrex",
    "WonderSwan": "wonderswan",
}


def console_icon_url(group):
    """The /vendor/console-icons/ URL for group's own icon, or "" for an
    unknown group (the placeholder state) rather than a broken <img>
    src."""
    slug = CONSOLE_ICON_SLUGS.get(group)
    return f"/vendor/console-icons/{slug}.png" if slug else ""


def default_label_for_group(group):
    """The full "<group> - <core>" label for group's own is_default
    entry -- what the RetroArch tab's core dropdown pre-selects the
    moment its console dropdown picks this group. Falls back to
    group's own first (alphabetical) entry if somehow none is marked
    default, rather than raising -- every real group here does have
    exactly one, but an unknown/empty group (the placeholder "pick a
    console" option) has to resolve to something rather than crash."""
    entries = CORES_BY_GROUP.get(group)
    if not entries:
        return ""
    for _core_display, label, is_default in entries:
        if is_default:
            return label
    return entries[0][1]


# Settings SelfSteam fills in on a RetroArch it creates shortcuts for.
#
# input_menu_toggle_gamepad_combo -- 2 is L3 + R3, clicking both
# sticks. RetroArch's full option list, read out of its own binary
# rather than recalled: Down+Y+L1+R1, L3+R3, L1+R1+Start+Select,
# L3+R1, Hold Start, Hold Select (there is no bare Start+Select).
# L3+R3 is the safest of them for this catalog's consoles -- nothing
# before the sixth generation has stick clicks at all, so on an N64,
# SNES or Mega Drive core there is no game input it can collide with.
# Without it there is no controller route to RetroArch's menu at all:
# it ships menu toggle on F1 and quit on Escape, combo at 0 and every
# hotkey _btn at "nul", which is keyboard-only and therefore useless in
# Game Mode.
#
# savestate_auto_save / savestate_auto_load -- resume each game where
# it was left. Confirmed live on a Steam Deck that the state really is
# written when the game is closed through Steam's own Exit Game, not
# just through RetroArch's menu, so this does not quietly fail for the
# way most people will actually exit.
#
# savestate_auto_index is deliberately NOT set: left at false, each
# game keeps one auto state that is overwritten, rather than
# accumulating a numbered pile. Starting a game fresh then means
# loading a different state or clearing that one from RetroArch's own
# menu, which is the accepted trade for resuming by default.
_SHORTCUT_SETTINGS = {
    "input_menu_toggle_gamepad_combo": "2",
    "savestate_auto_save": "true",
    "savestate_auto_load": "true",
}


# The file types each core opens, from libretro's own core-info files
# (libretro-core-info, "supported_extensions", fetched 2026-09-30). Used
# to keep files a core cannot open -- a document, a photo, another
# console's ROM -- out of the ROM picker and away from Create. A "/"
# entry in a couple of these (folder support) is left out: it is not a
# file type.
_SUPPORTED_EXTENSIONS = {
    "azahar": "3ds 3dsx z3dsx elf axf cci zcci cxi zcxi app",
    "blastem": "md gen smd 68k sgd 32x sms gg sg sg1 sc sc3 sf7 col cue toc iso chd vgm vgz flac wav bin rom gz",
    "bluemsx": "rom ri mx1 mx2 dsk col sg sc sf cas m3u",
    "bsnes": "smc sfc swc fig gb gbc bs",
    "citra": "3ds 3dsx elf axf cci cxi app",
    "desmume": "nds ids bin",
    "fbneo": "zip 7z cue ccd",
    "fceumm": "fds nes unif unf",
    "flycast": "chd cdi elf bin cue gdi lst zip dat 7z m3u",
    "fmsx": "rom mx1 mx2 dsk fdi cas m3u",
    "freeintv": "int bin rom",
    "gambatte": "gb gbc dmg",
    "gearcoleco": "col cv bin rom zip ddp dsk m3u",
    "genesis_plus_gx": "mdx md smd gen bin cue iso sms bms gg sg 68k sgd chd m3u",
    "handy": "lnx lyx o",
    "kronos": "ccd chd cue iso mds zip m3u",
    "mednafen_lynx": "lnx lyx bll o",
    "mednafen_ngp": "ngp ngc ngpc npc",
    "mednafen_pce": "pce sgx cue ccd chd toc m3u",
    "mednafen_pce_fast": "pce cue ccd chd toc m3u",
    "mednafen_psx_hw": "cue toc m3u ccd exe pbp chd bin",
    "mednafen_saturn": "ccd chd cue toc m3u zip",
    "mednafen_wswan": "ws wsc pc2 pcv2",
    "melonds": "nds ids dsi",
    "mesen": "nes fds unf unif",
    "mesen-s": "sfc smc fig swc bs gb gbc",
    "mgba": "gb gbc gba",
    "mupen64plus_next": "n64 v64 z64 ndd bin u1",
    "nestopia": "nes fds unf unif nsf",
    "parallel_n64": "n64 v64 z64 bin u1 ndd",
    "pcsx2": "elf iso ciso cue bin gz chd cso zso mdf nrg dump img m3u",
    "pcsx_rearmed": "bin cue img mdf pbp toc cbn m3u ccd chd iso exe",
    "picodrive": "bin gen smd md 32x cue iso chd sms gg sg sc m3u 68k sgd pco",
    "ppsspp": "elf iso cso prx pbp chd",
    "prosystem": "a78 bin cdf",
    "puae": "adf adz dms fdi ipf hdf hdz lha slave info cue ccd nrg mds iso chd uae m3u zip 7z rp9",
    "quicknes": "nes",
    "sameboy": "gb gbc",
    "snes9x": "smc sfc swc fig bs st",
    "stella": "a26 bin",
    "swanstation": "exe psexe cue bin img iso chd pbp ecm mds psf m3u",
    "vbam": "dmg gb gbc cgb sgb gba",
    "vecx": "bin vec",
    "vice_x64": "d64 d71 d80 d81 d82 g64 g41 x64 t64 tap prg p00 crt bin zip gz d6z d7z d8z g6z g4z x6z cmd m3u vfl vsf nib nbz d2m d4m",
    "vice_x64sc": "d64 d71 d80 d81 d82 g64 g41 x64 t64 tap prg p00 crt bin zip gz d6z d7z d8z g6z g4z x6z cmd m3u vfl vsf nib nbz d2m d4m",
}

# Accepted for every core on top of its own list: RetroArch opens .zip
# and .7z itself, and SelfSteam unpacks the rest (see archives.py).
_ARCHIVE_EXTENSIONS = frozenset({
    ".zip", ".7z", ".rar", ".tar", ".tgz", ".tbz2", ".txz", ".gz", ".bz2", ".xz", ".zst",
})


def _core_name(console):
    for group, core, _bios, display, _default in _CONSOLE_ENTRIES:
        if f"{group} - {display}" == console:
            return core
    return None


def supported_extensions(console):
    """The file types this console's core opens, archives included, or
    None if the core is not known -- in which case nothing is filtered."""
    listed = _SUPPORTED_EXTENSIONS.get(_core_name(console) or "")
    if listed is None:
        return None
    return frozenset("." + e.lower() for e in listed.split()) | _ARCHIVE_EXTENSIONS


def accepts_file(console, path):
    allowed = supported_extensions(console)
    if allowed is None:
        return True
    lower = path.lower()
    return any(lower.endswith(ext) for ext in allowed)


def _retroarch_config_path():
    return os.path.expanduser(f"~/.var/app/{RETROARCH_APP_ID}/config/retroarch/retroarch.cfg")


def _shortcut_settings_marker():
    # SelfSteam-owned, beside RetroArch's own config -- the leading dot
    # (unlike every real file RetroArch writes there) marks it as ours,
    # same convention as standalone_emulators' own preflight marker.
    return os.path.join(os.path.dirname(_retroarch_config_path()), ".selfsteam-defaults")


# RetroArch ships 438 controller profiles and finds a pad by matching one
# against it. The Flatpak points joypad_autoconfig_dir at a folder in the
# user's own config instead, so people can add their own, and that folder
# starts out empty: with it set, nothing matches and no controller is
# configured at all. Seen live on a Steam Machine, where a fresh RetroArch
# shortcut launched with no working pad.
#
# /app/... is the path inside RetroArch's own sandbox, which is where it
# reads this, and it stays the same across updates -- unlike the real
# on-disk location, which carries a per-version hash.
# Every folder RetroArch ships content in and then points at a copy in
# the user's own config, which starts out empty. The consequences differ
# but the shape is identical: whatever the empty folder was meant to
# hold, RetroArch behaves as though it does not exist.
#
#   joypad_autoconfig_dir -- 438 controller profiles. Empty means no pad
#     is ever recognised, so a game launches with no working controller.
#   assets_directory -- the menu's own fonts and icons. Empty means the
#     menu falls back to a plain font with no button glyphs in its
#     legend, which is what someone reading it on a TV actually needs.
#   video_shader_dir -- the bundled shader presets, simply absent.
#
# /app/... is the path inside RetroArch's own sandbox, which is where it
# reads these, and it stays the same across updates, unlike the real
# on-disk location which carries a per-version hash.
_BUNDLED_DIRS = {
    "joypad_autoconfig_dir": "/app/share/libretro/autoconfig",
    "assets_directory": "/app/share/libretro/assets",
    "video_shader_dir": "/app/share/libretro/shaders",
}


def _dir_is_empty(value):
    """True if a configured folder holds nothing, so whatever RetroArch
    expected to find there is effectively missing."""
    path = os.path.expanduser(value.strip().strip('"'))
    if not path:
        return True
    try:
        return not any(os.scandir(path))
    except FileNotFoundError:
        return True
    except OSError:
        return False


def repair_bundled_dirs():
    """Point RetroArch back at its own bundled content wherever the
    folder it is using is empty. Returns the keys it changed.

    Unlike the settings above these are not preferences, so there is no
    write-once marker: an empty folder means the content is missing
    outright, and that is worth fixing on an install that already
    exists, not only on a fresh one. A folder with anything in it is
    left alone, since that is someone keeping their own files there.
    A key that is absent entirely is also left alone: RetroArch's own
    default already points at the bundled copy.
    """
    path = _retroarch_config_path()
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()
    except OSError:
        return []

    changed = []
    for i, line in enumerate(lines):
        key = line.split("=", 1)[0].strip()
        bundled = _BUNDLED_DIRS.get(key)
        if not bundled:
            continue
        value = line.split("=", 1)[1] if "=" in line else ""
        # Already pointed at the bundled copy: nothing to do, and
        # nothing to check either. That path lives inside RetroArch's
        # own sandbox, which SelfSteam cannot see from inside its own,
        # so testing whether it is empty would always say yes and
        # rewrite the same value for ever.
        if value.strip().strip('"') == bundled:
            continue
        if not _dir_is_empty(value):
            continue
        lines[i] = f'{key} = "{bundled}"\n'
        changed.append(key)

    if not changed:
        return []
    try:
        with open(path, "w", encoding="utf-8") as fh:
            fh.writelines(lines)
    except OSError:
        return []
    return changed


# RetroArch can keep game saves in a per-core folder ("saves/ParaLLEl
# N64/..."), which the Flatpak turns on. Switching a shortcut to another
# core then looks like a wiped game: the new core reads a different
# folder and finds nothing, while the real save sits untouched under the
# old core's name. Cores for the same system share the cartridge save
# format, so one shared folder is both simpler and what RetroArch itself
# defaults to.
#
# Savestates keep their per-core folders on purpose. A savestate is a
# dump of one core's internal state and means nothing to another, so
# mixing them in one folder would only invite loading one into a core
# that cannot read it.
_SORT_SAVES_KEY = "sort_savefiles_enable"
_SAVEFILE_DIR_KEY = "savefile_directory"


def _config_value(lines, key):
    for line in lines:
        if line.split("=", 1)[0].strip() == key:
            return line.split("=", 1)[1].strip().strip('"') if "=" in line else ""
    return None


def share_saves_between_cores():
    """Stop RetroArch filing game saves per core, and bring any already
    filed that way back out into the shared folder. Returns True if it
    changed anything.

    Copied, never moved: the per-core copy stays where it is, so nothing
    is lost if this turns out to be unwanted. Saves are kilobytes.
    Where the same game has a save under several cores, the newest wins,
    which is the one whoever played it last would expect.
    """
    path = _retroarch_config_path()
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()
    except OSError:
        return False
    if (_config_value(lines, _SORT_SAVES_KEY) or "false").lower() != "true":
        return False

    for i, line in enumerate(lines):
        if line.split("=", 1)[0].strip() == _SORT_SAVES_KEY:
            lines[i] = f'{_SORT_SAVES_KEY} = "false"\n'
            break
    try:
        with open(path, "w", encoding="utf-8") as fh:
            fh.writelines(lines)
    except OSError:
        return False

    saves_dir = os.path.expanduser(_config_value(lines, _SAVEFILE_DIR_KEY) or "")
    if saves_dir and os.path.isdir(saves_dir):
        _lift_saves_out_of_core_folders(saves_dir)
    return True


def _lift_saves_out_of_core_folders(saves_dir):
    """Copy each per-core save up into saves_dir, newest wins."""
    newest = {}
    for entry in os.scandir(saves_dir):
        if not entry.is_dir():
            continue
        for save in os.scandir(entry.path):
            if not save.is_file():
                continue
            existing = newest.get(save.name)
            if existing is None or save.stat().st_mtime > existing[1]:
                newest[save.name] = (save.path, save.stat().st_mtime)
    for name, (src, mtime) in newest.items():
        dest = os.path.join(saves_dir, name)
        # An existing shared save that is newer than every per-core one
        # is already the live save; leave it be.
        if os.path.exists(dest) and os.path.getmtime(dest) >= mtime:
            continue
        try:
            shutil.copy2(src, dest)
        except OSError:
            continue


# What ra_overscan.py needs in order to work at all. Unlike
# _SHORTCUT_SETTINGS these are not preferences anyone would set
# deliberately, so they carry no write-once marker and are ensured on
# every Create -- the same reasoning as the repairs above.
#
#   network_cmd_enable -- RetroArch's UDP command port, which is how the
#     calibration asks a running game for a screenshot to measure.
#   notification_show_screenshot -- off, so those measurements do not
#     put "Screenshot saved" over the game every ten seconds.
#   notification_show_screenshot_flash -- 2, which is OFF in
#     RetroArch's own enum (gfx_widgets.h: 0 normal, 1 fast, 2 off).
#     A separate setting from the message above, and the one that
#     actually whites out the screen for each measurement.
#   game_specific_options -- lets the measured crop be saved against one
#     ROM instead of the whole core, which matters because the right
#     amount differs per game.
_OVERSCAN_SETTINGS = {
    "network_cmd_enable": "true",
    "notification_show_screenshot": "false",
    "notification_show_screenshot_flash": "2",
    "game_specific_options": "true",
}


def enable_overscan_calibration():
    """Ensure the settings ra_overscan.py depends on. Returns True if it
    changed anything."""
    path = _retroarch_config_path()
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()
    except OSError:
        return False

    remaining = dict(_OVERSCAN_SETTINGS)
    changed = False
    for i, line in enumerate(lines):
        key = line.split("=", 1)[0].strip()
        if key in remaining:
            want = remaining.pop(key)
            if line.split("=", 1)[1].strip().strip('"') != want:
                lines[i] = f'{key} = "{want}"\n'
                changed = True
    for key, value in remaining.items():
        lines.append(f'{key} = "{value}"\n')
        changed = True

    if not changed:
        return False
    try:
        with open(path, "w", encoding="utf-8") as fh:
            fh.writelines(lines)
    except OSError:
        return False
    return True


def configure_for_shortcuts():
    """Apply _SHORTCUT_SETTINGS to RetroArch's own config, once ever.

    Once, not every Create, and that is the whole reason the marker
    exists. These are ordinary booleans whose "off" value is also
    RetroArch's default, so there is no way to tell a user who
    deliberately turned autosave off from one who never touched it.
    Re-applying on every Create would silently overrule that choice
    every time they made it. Writing once and recording that we did
    means SelfSteam sets a better starting point and then stays out of
    the way permanently.

    Line-level edit of a large, hand-tuned file, same care as
    standalone_emulators._eden_register_external_content_dir -- every
    line other than the ones named here is preserved byte for byte.
    """
    marker = _shortcut_settings_marker()
    if os.path.exists(marker):
        return

    path = _retroarch_config_path()
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()
    except FileNotFoundError:
        # RetroArch has never run. A config holding only these keys is
        # valid -- RetroArch fills in every default it does not find.
        lines = []
    except OSError:
        return

    remaining = dict(_SHORTCUT_SETTINGS)
    for i, line in enumerate(lines):
        key = line.split("=", 1)[0].strip()
        if key in remaining:
            lines[i] = f'{key} = "{remaining.pop(key)}"\n'
    for key, value in remaining.items():
        lines.append(f'{key} = "{value}"\n')

    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as fh:
            fh.writelines(lines)
        with open(marker, "w", encoding="utf-8") as fh:
            fh.write("applied\n")
    except OSError:
        return


def _cores_dir():
    # Where RetroArch's own Flatpak sandbox looks for cores -- same
    # ~/.var/app/<app-id>/... layout every Flatpak app's persistent data
    # lives under, confirmed live against a real RetroArch install
    # rather than assumed from the general pattern alone.
    return os.path.expanduser(f"~/.var/app/{RETROARCH_APP_ID}/config/retroarch/cores")


def core_path(console):
    core = _CORE_FOR_CONSOLE.get(console)
    if not core:
        return None
    return os.path.join(_cores_dir(), f"{core}_libretro.so")


def core_installed(console):
    path = core_path(console)
    return path is not None and os.path.exists(path)


def retroarch_installed():
    flatpak = host_exec.which("flatpak")
    if not flatpak:
        return False
    result = subprocess.run(
        host_exec.wrap([flatpak, "info", RETROARCH_APP_ID]),
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    return result.returncode == 0


def _ensure_flathub_remote(flatpak):
    # --if-not-exists makes this safe to run every install unconditionally
    # -- a no-op on the common case (Flathub's already configured), a
    # real remote-add on a genuinely fresh machine that's never
    # installed anything from Flathub before. Without this, a machine
    # that had never touched Flathub and added a RetroArch shortcut
    # *before* ever using the Emulators tab (the only place this check
    # used to run, in standalone_emulators.py's own install()) would
    # fail with "specified remote not found" instead of just working.
    subprocess.run(
        host_exec.wrap([flatpak, "remote-add", "--if-not-exists", "--user", "flathub", _FLATHUB_REPO_URL]),
        check=True,
    )


def install_retroarch():
    flatpak = host_exec.which("flatpak")
    _ensure_flathub_remote(flatpak)
    with host_exec.FLATPAK_LOCK:
        subprocess.run(
            host_exec.wrap([flatpak, "install", "--user", "-y", "flathub", RETROARCH_APP_ID]),
            check=True,
        )


def pending_installs(console):
    """RetroArch itself and this console's core, whichever of the two
    is not on disk yet, named the way the Create button should say them
    -- the same job standalone_emulators.pending_installs does for the
    Emulators tab. Empty once both are present, which is what lets the
    button fall through to its generic "Creating Shortcut" wording.
    """
    pending = []
    if not retroarch_installed():
        pending.append("RetroArch")
    if not core_installed(console):
        # CONSOLES labels are "<group> - <core display>" (see the
        # comprehension that builds them), and it is the core being
        # fetched, not the console.
        _, _, core_display = console.partition(" - ")
        pending.append(core_display or console)
    return pending


def install_core(console):
    """Downloads the real prebuilt core .so from libretro's buildbot and
    places it where RetroArch's Flatpak sandbox expects it. Raises
    ValueError for an unknown console, urllib/zipfile's own exceptions
    for a real download/extract failure -- surfaced to the caller
    rather than swallowed, since a shortcut built against a core that
    silently failed to install would just fail to launch later with no
    clue why."""
    core = _CORE_FOR_CONSOLE.get(console)
    if not core:
        raise ValueError(f"No known RetroArch core for console: {console}")
    _download_core(core)


def _download_core(core):
    """Unpacked beside the installed one and then swapped in, so a failed
    download leaves it working."""
    cores_dir = _cores_dir()
    os.makedirs(cores_dir, exist_ok=True)
    name = f"{core}_libretro.so"
    with tempfile.TemporaryDirectory(prefix=".selfsteam-", dir=cores_dir) as work:
        zip_path = os.path.join(work, "core.zip")
        with urllib.request.urlopen(f"{_BUILDBOT_BASE}/{name}.zip", timeout=120) as resp, open(zip_path, "wb") as f:
            shutil.copyfileobj(resp, f)
        with zipfile.ZipFile(zip_path) as z:
            z.extract(name, work)
        # Dated now, whatever the zip says: core_update goes by it.
        os.utime(os.path.join(work, name))
        os.replace(os.path.join(work, name), os.path.join(cores_dir, name))


def installed_cores():
    """The cores SelfSteam knows that are there, by libretro's own name."""
    return sorted({c for c in _CORE_FOR_CONSOLE.values() if os.path.isfile(os.path.join(_cores_dir(), f"{c}_libretro.so"))})


def core_name(core):
    """As the RetroArch tab says it: "Game Boy - Gambatte" is Gambatte."""
    return next((label.rpartition(" - ")[2] for label, c in _CORE_FOR_CONSOLE.items() if c == core), core)


def core_date(core):
    """The day a core was installed."""
    return time.strftime("%Y-%m-%d", time.localtime(os.path.getmtime(os.path.join(_cores_dir(), f"{core}_libretro.so"))))


_CORE_MIN_AGE = 7 * 24 * 3600


def core_update(core):
    """The day of the newer build of an installed core, or None. The
    buildbot rebuilds many of them every night, so one is only replaced
    once it is a week old."""
    installed_at = os.path.getmtime(os.path.join(_cores_dir(), f"{core}_libretro.so"))
    if time.time() - installed_at < _CORE_MIN_AGE:
        return None
    req = urllib.request.Request(f"{_BUILDBOT_BASE}/{core}_libretro.so.zip", method="HEAD")
    with urllib.request.urlopen(req, timeout=30) as resp:
        built = resp.headers.get("Last-Modified")
    built = email.utils.parsedate_to_datetime(built) if built else None
    return built.strftime("%Y-%m-%d") if built and built.timestamp() > installed_at else None


def update_core(core):
    _download_core(core)


def _system_dir():
    # RetroArch's documented BIOS/firmware location -- confirmed live
    # (this directory is created alongside cores/saves/states/etc. the
    # first time RetroArch itself runs). Cores like pcsx_rearmed scan
    # here, not wherever the ROM happens to live.
    return os.path.expanduser(f"~/.var/app/{RETROARCH_APP_ID}/config/retroarch/system")


# Real expected BIOS filenames per console, confirmed against each
# core's own page under docs.libretro.com/library/<core> (not guessed) --
# ("any", [...]) means any one of these satisfies the requirement
# (region variants, alternate dumps); ("all", [...]) means every one of
# them has to be present (FreeIntv's exec.bin/grom.bin are two separate,
# both-required files, not alternatives of each other). A console
# missing from this dict has no single reliably-checkable filename (PS2's
# LRPS2 core accepts any filename at all; Neo Geo/FBNeo and MSX/blueMSX
# both need a whole romset/folder dropped in, not one system-dir file;
# Sega 32X's own BIOS docs list no required file at all) -- those consoles
# just always show the picker, same as before this existed.
#
# Keyed by the same combined "<group> - <corename>" label CONSOLES now
# uses, not the bare group name -- each of these BIOS files is really
# tied to one specific core's own system dir, not the console group as a
# whole (a second core for one of these systems would need its own entry
# here too, since it may expect a different filename or directory).
_BIOS_FILENAMES = {
    "Atari 7800 - ProSystem": ("any", ["7800 BIOS (U).rom"]),
    "Sega CD - Genesis Plus GX": ("any", ["bios_CD_U.bin", "bios_CD_E.bin", "bios_CD_J.bin"]),
    "Sega Saturn - Beetle Saturn": ("any", ["sega_101.bin", "mpr-17933.bin"]),
    "Sega Dreamcast - Flycast": ("any", ["dc/dc_boot.bin"]),
    "PlayStation 1 - PCSX-ReARMed": ("any", ["scph5501.bin", "scph1001.bin", "scph7001.bin", "scph101.bin", "PSXONPSP660.bin"]),
    "Atari Lynx - Handy": ("any", ["lynxboot.img"]),
    "ColecoVision - Gearcoleco": ("any", ["colecovision.rom", "coleco.rom"]),
    "Intellivision - FreeIntv": ("all", ["exec.bin", "grom.bin"]),
    "Commodore Amiga - PUAE": ("any", ["kick34005.A500", "kick37175.A500", "kick40063.A600", "kick39106.A1200", "kick40068.A1200", "kick33180.A500"]),
}


def bios_installed(console):
    """Real on-disk check, same idea as standalone_emulators.keys_installed/
    firmware_installed -- lets a second/third/... game for a console that
    already has its BIOS in place skip picking it again. Returns the
    real filename(s) actually found (comma-joined for "all"-mode
    consoles needing more than one), or None -- the picker shows this
    directly rather than a vague "installed" label.

    Matched case-insensitively against what's actually on disk --
    install_bios keeps whatever case the picked file originally had
    (real BIOS dumps routinely ship as e.g. "SCPH1001.BIN", not the
    lowercase "scph1001.bin" _BIOS_FILENAMES lists), and this runs on a
    case-sensitive filesystem, so a naive os.path.isfile against the
    lowercase name alone missed a BIOS that was genuinely already
    there -- confirmed live, a real install left behind on disk as
    "SCPH1001.BIN" kept showing the picker again instead of "already
    installed"."""
    entry = _BIOS_FILENAMES.get(console)
    if not entry:
        return None
    mode, filenames = entry
    system_dir = _system_dir()
    try:
        on_disk = {f.lower(): f for f in os.listdir(system_dir)}
    except FileNotFoundError:
        on_disk = {}
    present = [on_disk[fn.lower()] for fn in filenames if fn.lower() in on_disk]
    if mode == "all":
        return ", ".join(present) if len(present) == len(filenames) else None
    return present[0] if present else None


def install_bios(bios_src_path):
    """Copies a picked BIOS file into RetroArch's system directory,
    keeping its own filename -- the picker never needs to know each
    core's exact expected BIOS filename, since RetroArch/the core
    itself matches by scanning the directory, not a hardcoded path."""
    system_dir = _system_dir()
    os.makedirs(system_dir, exist_ok=True)
    dest = os.path.join(system_dir, os.path.basename(bios_src_path))
    shutil.copy2(bios_src_path, dest)
    return dest


def launch_args(console, romfile):
    """argv for launching `console`'s core against romfile, already
    shell-quoted where needed -- same "ready to ' '.join() into
    LaunchOptions" contract as helium.launch_args.
    ROM filenames routinely have spaces/parens in them ("Chrono Trigger
    (USA).sfc"), and LaunchOptions is stored/parsed as one shell-like
    string, so both the core path and the ROM path need quoting or they
    silently word-split into bogus arguments -- same footgun already
    documented in helium.launch_args."""
    flatpak = host_exec.which("flatpak")
    core = core_path(console)
    if not flatpak or not core:
        return None
    # -f/--fullscreen: confirmed real via RetroArch's own --help output
    # ("Start the program in fullscreen regardless of config setting")
    # -- without it RetroArch opens windowed, which is what a shortcut
    # meant to launch straight into a game shouldn't do.
    return [flatpak, "run", RETROARCH_APP_ID, "-f", "-L", shlex.quote(core), shlex.quote(romfile)]
