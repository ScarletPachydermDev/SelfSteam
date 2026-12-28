"""Standalone (non-RetroArch) emulator catalog and launch helpers.

Unlike retroarch_cores.py -- one RetroArch app loading many interchangeable
cores via a single -L flag -- each entry here is its own separate, self-
contained application with its own CLI conventions. There's no shared
launch pattern across them, so each gets its own small args-builder
function rather than a generic one.

Two install_type values (package_label names the package each entry
comes as, for the Emulators tab's own list):
  "flathub" -- a real Flatpak app, installed via `flatpak install`.
  "binary"  -- a portable build (AppImage or tarball) resolved fresh from
               the emulator project's own update API/release feed each
               time (same idea as retroarch_cores.py pulling cores from
               libretro's buildbot), not a fixed URL. Not implemented
               yet -- installed()/install() only handle "flathub" so
               far; the field exists now so the tab's dropdown-filtering
               logic has something real to filter on ahead of the first
               binary-type entry being added.
"""
import configparser
import json
import os
import platform
import re
import struct
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
import xml.etree.ElementTree as ET
import zipfile

import gamescope_splash
import emu_resolution
import host_exec
import release_files
import steamos_session

# Functions, grouped:
#
# Public catalog/dispatch API (used by selfsteam_server.py):
#   package_label(name) -- "Flathub", "AppImage" or ".tar.gz".
#   project_page(name) -- its Flathub page, or its GitHub (etc.) repository.
#   picker_emulator_names() -- every emulator name, minus the Eden CPU-target
#     variants this machine's own CPU can't use (see detect_eden_variant).
#   installed(name) / install(name) -- whether/how to install an entry's own app.
#   flathub_app_id_installed(app_id) / install_flathub_app_id(app_id) -- same, for a bare Flathub app_id not in EMULATORS (the Apps tab).
#   installed_flathub_app_ids() -- every installed Flatpak app id in one call (the Apps tab's own browse grid, avoids a subprocess per card).
#   uninstall_flathub_app_id(app_id) -- flatpak uninstall for a bare app_id (the Apps tab's own Remove button).
#   remove_unused_runtimes_in_background() -- the shared runtimes no app needs any more.
#   grant_permissions(name) -- flatpak override for an entry's own permission gap, if any.
#   launch_args(name, romfile, zrif=None) -- argv for launching name against romfile (zrif only used for a Vita3K .pkg -- see install_vita3k_pkg).
#   configure_game_dir(name, game_dir) -- registers game_dir as a watched ROM folder, if supported.
#   bios_slots(name) / bios_slot_installed(name, prefix) / install_bios_slot(name, prefix, path) --
#       the multi-BIOS-file dispatch (xemu, PCSX2, RPCS3, Vita3K).
#   keys_installed(name) / install_keys(name, path) -- Switch prod.keys/title.keys handling.
#   firmware_installed(name) / install_firmware_zip(name, path) -- Switch firmware handling.
#   configure_renderer(name) -- sets an emulator's own renderer preference, if it has one and its config names none yet (xemu, Flycast -> Vulkan).
#   bootstrap_config(name) -- copies an emulator's own bundled config it needs but won't set up itself, if any (no current user).
#   binary_path(name) -- real AppImage path for a "binary" install_type entry.
#
# Per-emulator launch-arg builders (one per catalog entry, e.g. _dolphin_args, _pcsx2_args,
#   _xemu_args, _eden_args, _rpcs3_args, ...) -- each returns the real argv tail for that
#   emulator, confirmed against its own source/docs, not guessed.
#
# Per-emulator game-dir configurators (_dolphin_configure_game_dir, _ryubing_configure_game_dir,
#   _cemu_configure_game_dir, _flycast_configure_game_dir) -- registers a watched ROM folder in
#   that emulator's own config format.
#
# Switch-family (Ryubing/Eden) keys sharing:
#   _switch_keys_dirs() -- every real prod.keys/title.keys directory across the whole family.
#   _switch_keys_installed(entry) / _switch_install_keys(entry, path) -- shared keys dispatch.
#   _ryujinx_family_contents_dirs() -- every real bis/system/Contents dir across the Ryujinx family.
#   _firmware_marker_path/_old_firmware_marker_path(dir) -- sidecar file recording what was installed.
#
# Per-emulator one-off config helpers (Cemu keys, xemu's own TOML, PCSX2's own INI):
#   _cemu_keys_path/_cemu_keys_installed/_cemu_install_keys
#   _toml_get_in_section/_toml_set_in_section/_xemu_toml_path/xemu_bios_slot_installed/
#     install_xemu_bios_slot
#   _pcsx2_bios_dir/_pcsx2_ini_path/pcsx2_bios_slot_installed/install_pcsx2_bios_slot
#   _rpcs3_dev_flash_dir/rpcs3_firmware_installed/install_rpcs3_firmware -- PUP install via
#     RPCS3's own --installfw (needs its real GUI, not headless).
#   _vita3k_fs_dir/vita3k_firmware_installed/install_vita3k_firmware -- Vita3K's own --firmware flag.
#   install_vita3k_pkg(pkg_path, zrif) -- Vita3K's own --pkg/--zrif install (headless, unlike RPCS3's), returns the installed title id.
#
# Binary (AppImage) install machinery:
#   _xdg_data_dir/_xdg_config_dir -- real (unsandboxed) XDG dirs on the host.
#   _binary_dir_name(name)/_binary_dir(name)/_binary_path(name, entry) -- where an AppImage lives.
#   _ensure_flathub_remote() -- adds the Flathub remote if it's missing.
#   install_binary(name, entry) -- resolves the latest release fresh from the emulator's own
#       release feed (GitHub/Forgejo API) and downloads/chmods the AppImage.
#
# Shared path helpers:
#   _flatpak_config_dir/_flatpak_data_dir(app_id, *parts) -- a Flatpak app's own sandboxed dir.

# Official, stable URL for Flathub's own repo file -- same one Flathub's
# own "Quick Setup" instructions use. Needed because a fresh machine
# (never having installed anything from Flathub before) doesn't have
# this remote configured at all, and `flatpak install ... flathub <id>`
# fails outright with "specified remote not found" until it is.
FLATHUB_REPO_URL = "https://flathub.org/repo/flathub.flatpakrepo"


def _dolphin_args(romfile):
    # -b/--batch: exit Dolphin when the game closes instead of returning
    # to its own game list UI. -e/--exec: load and run this file
    # directly. No BIOS/IPL needed -- Dolphin ships its own built-in
    # GameCube IPL emulation (HLE) by default; a real console's IPL/font
    # file is an optional accuracy enhancement, not required to boot.
    #
    # -C Dolphin.Display.Fullscreen=True: Dolphin has no dedicated
    # --fullscreen switch (confirmed via its own --help), only this
    # generic -C <System>.<Section>.<Key>=<Value> config-override flag.
    # "Dolphin.Display.Fullscreen" was inferred from Dolphin.ini's own
    # [Display] section (not persisted anywhere -C overrides could be
    # read back from to confirm ahead of time) and confirmed live by
    # launching a real shortcut on X1 -- it actually opens fullscreen.
    return ["-b", "-C", "Dolphin.Display.Fullscreen=True", "-e", shlex.quote(romfile)]


WHEEL_WIZARD_APP_ID = "io.github.TeamWheelWizard.WheelWizard"
WHEEL_WIZARD_NAME = "Wheel Wizard"
WHEEL_WIZARD_SHORTCUT_NAME = "Mario Kart Retro Rewind"
_MARIO_KART_WII_IDS = {"RMCE01", "RMCP01", "RMCJ01", "RMCK01"}


# Every Wii disc header carries this magic word 0x18 bytes in. It's
# what lets a six-byte game ID be trusted as an actual disc header
# rather than six bytes that merely happen to spell one -- an earlier
# version searched a 1MB prefix for the bare ID string, which would
# match any disc that so much as mentions Mario Kart Wii's ID
# somewhere in its own data.
_WII_MAGIC = b"\x5d\x1c\x9e\xa3"
_WII_MAGIC_OFFSET = 0x18
_WII_HEADER_SCAN_BYTES = 0x100000


def _wii_game_id_at(buf, start):
    """The six-byte Wii disc ID at start, but only when the magic word
    really sits at start+0x18 -- otherwise None."""
    if start < 0 or start + _WII_MAGIC_OFFSET + len(_WII_MAGIC) > len(buf):
        return None
    if buf[start + _WII_MAGIC_OFFSET:start + _WII_MAGIC_OFFSET + len(_WII_MAGIC)] != _WII_MAGIC:
        return None
    try:
        return buf[start:start + 6].decode("ascii")
    except UnicodeDecodeError:
        return None


def is_mario_kart_wii(path):
    """Recognize Mario Kart Wii from its Wii disc header, not its filename."""
    if os.path.splitext(path)[1].lower() not in {".iso", ".wbfs"}:
        return False
    try:
        with open(path, "rb") as f:
            prefix = f.read(_WII_HEADER_SCAN_BYTES)
    except (OSError, ValueError):
        return False

    # A plain ISO keeps the disc header at zero; a WBFS container keeps
    # its copy of it at 0x200, straight after the WBFS header itself.
    # Those two cover every ordinary dump.
    for start in (0x0, 0x200):
        if _wii_game_id_at(prefix, start) in _MARIO_KART_WII_IDS:
            return True

    # Anything laid out differently (WBFS tools vary in what they keep
    # up front) still gets found: locate a real disc header anywhere in
    # the bounded prefix by its magic word, then read the ID back from
    # the header that magic belongs to.
    at = prefix.find(_WII_MAGIC)
    while at != -1:
        if _wii_game_id_at(prefix, at - _WII_MAGIC_OFFSET) in _MARIO_KART_WII_IDS:
            return True
        at = prefix.find(_WII_MAGIC, at + 1)
    return False


def _dolphin_configure_for_shortcut(ini_path, iso_dir):
    """Point a Dolphin.ini at one ROM directory and make it behave like
    a Steam shortcut should, leaving every other setting untouched.

    Three things, all in one read-modify-write so the file is only
    rewritten once:

    * the ROM directory joins [General]'s ISOPath list;
    * [Display] Fullscreen -- a shortcut launched from Steam (Game Mode
      especially) should fill the screen, not open a window. This is a
      separate setting from GFX.ini's InternalResolution, which is the
      internal *render* scale: raising that in Wheel Wizard sharpens the
      image but never changes the window mode, which is why the scale
      control there appears to do nothing;
    * [Analytics] PermissionAsked -- Dolphin re-asks its "may we report
      usage statistics" question on every single startup until this is
      set, and the dialog is close to undismissable with only a
      controller in Game Mode. Enabled is written only when the file
      does not already carry a choice, and it opts *out*: suppressing
      the prompt is what the shortcut needs, and silently opting
      somebody into telemetry on their behalf is not ours to do.

    Dolphin stores the list as contiguous ISOPath0..ISOPathN-1 keys
    plus an ISOPaths count. The existing entries are discovered by
    walking the ISOPath<n> keys themselves rather than trusting the
    stored count -- a wrong or missing ISOPaths would otherwise make us
    drop real paths the user had configured. Already-present
    directories are left alone instead of being added twice, so
    re-creating the same shortcut is a no-op.
    """
    cp = configparser.ConfigParser(interpolation=None)
    cp.optionxform = str
    if os.path.isfile(ini_path):
        cp.read(ini_path)
    if not cp.has_section("General"):
        cp.add_section("General")

    paths, i = [], 0
    while cp.has_option("General", f"ISOPath{i}"):
        value = cp.get("General", f"ISOPath{i}")
        if value:
            paths.append(value)
        i += 1
    if iso_dir not in paths:
        paths.append(iso_dir)

    for n, value in enumerate(paths):
        cp.set("General", f"ISOPath{n}", value)
    cp.set("General", "ISOPaths", str(len(paths)))
    # Any stale higher-numbered keys left behind by a previously longer
    # list would otherwise still be read back by the loop above next
    # time, resurrecting a path that was meant to be gone.
    n = len(paths)
    while cp.has_option("General", f"ISOPath{n}"):
        cp.remove_option("General", f"ISOPath{n}")
        n += 1

    if not cp.has_section("Display"):
        cp.add_section("Display")
    cp.set("Display", "Fullscreen", "True")

    if not cp.has_section("Analytics"):
        cp.add_section("Analytics")
    cp.set("Analytics", "PermissionAsked", "True")
    if not cp.has_option("Analytics", "Enabled"):
        cp.set("Analytics", "Enabled", "False")

    parent = os.path.dirname(ini_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(ini_path, "w") as f:
        cp.write(f, space_around_delimiters=True)


def _wheelwizard_configure(entry, game_path):
    """Write only Wheel Wizard's game/Dolphin paths, preserving its profiles."""
    config_path = _flatpak_config_dir(entry["app_id"], "CT-MKWII", "config.json")
    os.makedirs(os.path.dirname(config_path), exist_ok=True)
    data = {}
    if os.path.isfile(config_path):
        try:
            with open(config_path) as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                data = loaded
        except (OSError, ValueError) as e:
            raise RuntimeError("Wheel Wizard's config.json is unreadable") from e
    dolphin_app_id = EMULATORS["Dolphin"]["app_id"]
    # Wheel Wizard validates three settings, not two. Without
    # UserFolderPath it logs "InvalidUserFolderPath (UserFolderPath)"
    # and keeps asking for Dolphin's config directory on every launch,
    # however correct the other two are.
    #
    # It has to be the Flatpak's *data* dir specifically: Wheel Wizard
    # matches this value against its own
    # ^\.var/app/(?<AppId>...)/data/dolphin-emu/?$ pattern and recovers
    # which Dolphin Flatpak to launch from the AppId inside the path
    # (see its ExtractDolphinFlatpakAppIdOverrideFromUserFolder).
    # Confirmed by reading that regex out of WheelWizard.dll and then
    # watching its own log go from InvalidUserFolderPath to no
    # validation warnings at all once this was written.
    #
    # Created if missing -- Wheel Wizard rejects a path that isn't
    # there, and on a fresh install Dolphin hasn't made it yet.
    user_folder = os.path.expanduser(f"~/.var/app/{dolphin_app_id}/data/dolphin-emu")
    os.makedirs(user_folder, exist_ok=True)
    data["GameLocation"] = game_path
    data["DolphinLocation"] = f"flatpak run {dolphin_app_id}"
    data["UserFolderPath"] = user_folder
    with open(config_path, "w") as f:
        json.dump(data, f, indent=2)

    # Only the real Dolphin's own config is written. Wheel Wizard's
    # ~/.var/app/<ww>/config-dolphin-emu/dolphin-emu is deliberately
    # NOT touched: Wheel Wizard creates that path itself, as a relative
    # *symlink* to the Dolphin user folder, every time it launches
    # (FileHelper.EnsureRelativeSymlink, called from
    # DolphinLaunchHelper.LaunchDolphin). An earlier version wrote a
    # Dolphin.ini there, which meant creating it as a real directory --
    # and Wheel Wizard then refused to start the game at all:
    #   "Should have created a symlink at '.../config-dolphin-emu/
    #    dolphin-emu', but a directory already existed at this path!"
    # Since that symlink resolves to this same Dolphin anyway, writing
    # here covers both views of the config.
    #
    # Read and rewritten in place rather than replaced -- an earlier
    # version wrote one ConfigParser over both files, silently
    # replacing a real Dolphin's entire configuration (controllers,
    # graphics backend, every other ISO path). That never showed up in
    # testing because the test machine had Dolphin's user data wiped
    # before each run, so there was nothing there to destroy.
    _dolphin_configure_for_shortcut(
        _flatpak_config_dir(EMULATORS["Dolphin"]["app_id"], "dolphin-emu", "Dolphin.ini"),
        os.path.dirname(game_path),
    )


def install_prerequisites(name):
    """Every catalog entry that has to be installed before `name`'s own
    shortcut can work, in the order the Create flow installs them.

    Only Wheel Wizard has any: it drives a separate Dolphin rather than
    emulating anything itself, so a first Wheel Wizard shortcut installs
    two Flatpaks, not one. The Create button reads this to name what it
    is actually downloading instead of claiming it is only fetching
    Wheel Wizard (see selfsteam_server's own em_pending_installs).
    """
    if name == WHEEL_WIZARD_NAME:
        return ["Dolphin", WHEEL_WIZARD_NAME]
    return [name]


def pending_installs(name):
    """install_prerequisites minus whatever is already on disk."""
    return [n for n in install_prerequisites(name) if not installed(n)]


def wheelwizard_game_path():
    config_path = _flatpak_config_dir(WHEEL_WIZARD_APP_ID, "CT-MKWII", "config.json")
    try:
        with open(config_path) as f:
            value = json.load(f).get("GameLocation", "")
    except (OSError, ValueError, AttributeError):
        return ""
    return value if isinstance(value, str) else ""


def configure_wheelwizard(game_path):
    """Point Wheel Wizard and its bundled Dolphin at one Mario Kart Wii file."""
    _wheelwizard_configure(EMULATORS[WHEEL_WIZARD_NAME], game_path)
    flatpak = host_exec.which("flatpak")
    if not flatpak:
        raise RuntimeError("flatpak isn't available on this host")
    game_dir = os.path.dirname(game_path)
    for app_id in (WHEEL_WIZARD_APP_ID, EMULATORS["Dolphin"]["app_id"]):
        result = subprocess.run(
            host_exec.wrap([flatpak, "override", "--user", app_id, f"--filesystem={game_dir}:ro"]),
            capture_output=True, text=True,
        )
        if result.returncode != 0:
            raise RuntimeError(
                f"could not grant {app_id} access to the Mario Kart Wii directory: "
                f"{result.stderr.strip() or result.stdout.strip()}"
            )


def _wheelwizard_args(_romfile):
    return []


def _dolphin_configure_game_dir(entry, game_dir):
    # Dolphin.ini, [General] section, count-then-indexed-keys pattern
    # (ISOPaths=<count>, ISOPath0=..., ISOPath1=..., ...) -- confirmed
    # via Dolphin's own real source (Source/Core/Core/Config/
    # MainSettings.cpp's GetIsoPaths()/SetIsoPaths()), not guessed.
    #
    # Only touches an existing ini file -- a fresh install (this
    # emulator has never actually run yet) has no Dolphin.ini at all,
    # and Dolphin creates its own on first launch with a full set of
    # its own defaults; writing a partial one ourselves ahead of that
    # isn't necessary for Dolphin specifically (its ini format is
    # tolerant of missing keys/sections), but staying consistent with
    # every other emulator's own same rule here keeps this one
    # predictable rather than a special case.
    ini_path = _flatpak_config_dir(entry["app_id"], "dolphin-emu", "Dolphin.ini")
    if not os.path.isfile(ini_path):
        return
    cp = configparser.ConfigParser(interpolation=None)
    cp.optionxform = str  # preserve exact key casing -- Dolphin's own keys are case-sensitive PascalCase, not the case-insensitive convention configparser assumes by default
    cp.read(ini_path)
    if not cp.has_section("General"):
        cp.add_section("General")
    count = int(cp.get("General", "ISOPaths", fallback="0") or "0")
    existing = {cp.get("General", f"ISOPath{i}", fallback="") for i in range(count)}
    if game_dir in existing:
        return
    cp.set("General", f"ISOPath{count}", game_dir)
    cp.set("General", "ISOPaths", str(count + 1))
    with open(ini_path, "w") as f:
        cp.write(f, space_around_delimiters=True)


def _ryubing_configure_game_dir(entry, game_dir):
    # Config.json, top-level "game_dirs" array -- the C# field is
    # GameDirs, but Ryubing serializes everything through a real
    # SnakeCaseNamingPolicy (confirmed in its own JsonHelper.cs), so
    # the actual on-disk key is game_dirs, not GameDirs. Confirmed via
    # source, not assumed the C# name and the JSON key would match.
    config_path = _flatpak_config_dir(entry["app_id"], "Ryujinx", "Config.json")
    if not os.path.isfile(config_path):
        # Same reasoning as Dolphin's own -- nothing to safely add to
        # yet. More load-bearing here than for Dolphin: Ryubing's own
        # ConfigurationFileFormat.TryLoad treats Version == 0 (or a
        # missing file) as invalid and silently regenerates its own
        # defaults, discarding anything written -- so even attempting
        # to bootstrap a minimal file here would just get thrown away
        # the moment Ryubing actually starts, not merely be unnecessary
        # the way it is for Dolphin.
        return
    try:
        with open(config_path) as f:
            data = json.load(f)
    except (OSError, ValueError):
        return
    if not data.get("version"):
        return
    game_dirs = data.get("game_dirs") or []
    if game_dir in game_dirs:
        return
    game_dirs.append(game_dir)
    data["game_dirs"] = game_dirs
    with open(config_path, "w") as f:
        json.dump(data, f, indent=2)


def _ryubing_args(romfile):
    # -f/--fullscreen and the bare romfile positional arg, both confirmed
    # real via Ryubing's own CommandLineState.cs (the actual CLI argument
    # parser in its source, not guessed/assumed): "-f"/"--fullscreen"
    # sets StartFullscreenArg, and anything not matching a known flag
    # falls through to LaunchPathArg, i.e. a bare positional path.
    return ["--fullscreen", shlex.quote(romfile)]


def _cemu_args(romfile):
    # -f/--fullscreen and -g/--game <path>, both confirmed real via
    # Cemu's own src/config/LaunchSettings.cpp (boost::program_options
    # definitions, not guessed): "fullscreen,f" takes an implicit true
    # value (bare -f is enough), "game,g" takes the path of the title to
    # launch directly, bypassing Cemu's own game-list UI.
    return ["-f", "-g", shlex.quote(romfile)]


def _cemu_configure_game_dir(entry, game_dir):
    # settings.xml, <content><GamePaths><Entry>...</Entry></GamePaths>,
    # confirmed via Cemu's own source (config/CemuConfig.cpp's Load/Save)
    # -- a flat list of directories, not per-game entries, same shape as
    # Dolphin's own ISOPaths.
    #
    # Unlike Dolphin/Ryubing's own configurators, this DOES bootstrap a
    # fresh settings.xml if one doesn't exist yet -- deliberately, not
    # an oversight. Confirmed via Cemu's own source (CemuApp.cpp): the
    # "Getting Started" first-run wizard (the "library path and game
    # mods" window) is gated purely on
    # `!fs::exists(GetConfigPath("settings.xml"))`, nothing more --
    # every field CemuConfig::Load reads back out of it falls back to a
    # built-in default if missing, and the on-first-run MLC setup
    # (CreateDefaultMLCFiles) runs identically whether settings.xml
    # existed beforehand or not. So a settings.xml existing before
    # Cemu's own first launch safely skips the wizard outright, which is
    # exactly what a shortcut meant to launch straight into a game
    # should do -- verified from source, not a guess. (Ryubing's own
    # config is version-gated and gets silently discarded if malformed,
    # which is why that one still stays read-only-if-missing.)
    settings_path = _flatpak_config_dir(entry["app_id"], "Cemu", "settings.xml")
    if os.path.isfile(settings_path):
        try:
            tree = ET.parse(settings_path)
            root = tree.getroot()
        except ET.ParseError:
            return
    else:
        os.makedirs(os.path.dirname(settings_path), exist_ok=True)
        root = ET.Element("content")
        tree = ET.ElementTree(root)
        # The wizard's two display choices, answered the way a couch
        # setup wants them. Only on a fresh file: an existing one holds
        # the player's own answers.
        ET.SubElement(root, "fullscreen").text = "true"
        ET.SubElement(root, "open_pad").text = "true"
        # Vulkan (Graphic/api 1). Left out, Cemu falls back to 0, OpenGL.
        ET.SubElement(ET.SubElement(root, "Graphic"), "api").text = "1"
    changed = _cemu_fix_audio_api(root)
    game_paths = root.find("GamePaths")
    if game_paths is None:
        game_paths = ET.SubElement(root, "GamePaths")
    if not any((e.text or "") == game_dir for e in game_paths.findall("Entry")):
        entry_el = ET.SubElement(game_paths, "Entry")
        entry_el.text = game_dir
        changed = True
    if changed:
        tree.write(settings_path, encoding="utf-8", xml_declaration=True)


# Cemu's AudioAPI enum (src/audio/IAudioAPI.h): 0 DirectSound, 1 XAudio27,
# 2 XAudio2, 3 Cubeb. Only Cubeb exists on Linux, yet a settings.xml with
# no <Audio><api> (including the one bootstrapped above) loads as 0. Cemu
# then can't find any TV audio device, and some titles hang at their boot
# splash instead of running silent. Confirmed live on the Machine with
# Wind Waker HD: frozen at 0% CPU with api 0, booted with sound on api 3.
_CEMU_AUDIO_API_CUBEB = "3"


def _cemu_fix_audio_api(root):
    """Point Cemu at Cubeb when its audio API is missing or set to a
    Windows-only one. Returns True if it changed anything."""
    audio = root.find("Audio")
    if audio is None:
        audio = ET.SubElement(root, "Audio")
    api = audio.find("api")
    if api is None:
        api = ET.SubElement(audio, "api")
    if (api.text or "").strip() == _CEMU_AUDIO_API_CUBEB:
        return False
    api.text = _CEMU_AUDIO_API_CUBEB
    device = audio.find("TVDevice")
    if device is None:
        device = ET.SubElement(audio, "TVDevice")
    # Cubeb's own built-in entry, which follows the system's current
    # output. A device name from another API would never match.
    device.text = "default"
    return True


def _switch_keys_dirs():
    """Every real prod.keys/title.keys directory across the whole
    Switch-emulator family this catalog knows about: Flathub Ryubing
    (sandboxed), the AppImage Ryubing build (shared by stable and
    Canary -- confirmed via source, both are built from the same
    AppDataManager.DefaultBaseDir="Ryujinx" regardless of channel, so
    they were already going to land in the same real directory with no
    extra work), and Eden (shared by all four of its own CPU-target
    variants, which are likewise just different builds of one codebase
    reading from the same $XDG_DATA_HOME/eden/keys/).

    prod.keys/title.keys are a literal per-console dump with no
    emulator-specific format -- there's no reason picking them once for
    any one of these should still demand picking them again for any
    other, so install/installed-check below write to and read from all
    of these together rather than per-entry."""
    return [
        _flatpak_config_dir("io.github.ryubing.Ryujinx", "Ryujinx", "system"),
        _xdg_config_dir("Ryujinx", "system"),
        _xdg_data_dir("eden", "keys"),
        # Flathub Eden is sandboxed, so it cannot see the AppImage
        # builds' real ~/.local/share/eden/keys at all -- same
        # sandboxed-vs-real split this list already makes for Ryubing.
        _flatpak_data_dir(EDEN_FLATHUB_APP_ID, "eden", "keys"),
        _xdg_data_dir("lichii", "keys"),
        os.path.join(nextendo_root(), "system"),
        os.path.join(nextendo_citron_root(), "keys"),
    ]


def _switch_keys_installed(entry):
    dirs = _switch_keys_dirs()
    source_dir, source_files = None, None
    for keys_dir in dirs:
        if not os.path.isdir(keys_dir):
            continue
        found = sorted(f for f in os.listdir(keys_dir) if f.endswith(".keys"))
        if found:
            source_dir, source_files = keys_dir, found
            break
    if not source_dir:
        return None

    # Backfill any sibling dir that's missing what this one has --
    # closes a real gap confirmed live: keys/firmware installed before
    # this sharing mechanism existed (e.g. via Flathub Ryubing alone)
    # made this function report "already installed" for every family
    # member, but a member whose own directory was never actually
    # populated would still be missing the real files at launch --
    # Ryubing Canary AppImage hit exactly this, reporting installed
    # while its own ~/.config/Ryujinx/system stayed empty until a fresh
    # reinstall happened to propagate it. Checking here instead of only
    # propagating on a fresh install makes the "already installed"
    # claim actually true, not just true for one directory.
    for keys_dir in dirs:
        if keys_dir == source_dir:
            continue
        os.makedirs(keys_dir, exist_ok=True)
        for fname in source_files:
            dest = os.path.join(keys_dir, fname)
            if not os.path.isfile(dest):
                shutil.copy2(os.path.join(source_dir, fname), dest)

    return ", ".join(source_files)


def _switch_install_keys(entry, keys_path):
    """Copies picked keys into every real keys directory across the
    whole Switch-emulator family (see _switch_keys_dirs) at once, not
    just the one the current shortcut's emulator happens to use --
    confirmed real per-directory paths via each emulator's own source,
    same as the single-directory version this replaced.

    keys_path is a single picked file (prod.keys) -- a real Switch key
    dump typically has title.keys (per-game) sitting right alongside it
    too, so this also auto-picks up title.keys from that same folder if
    it's there, without the user needing to pick it separately (see
    _em_picker_section's own "keys" display for the matching UI side of
    this). Returns the list of files actually copied. No parsing/
    verification of the keys' own contents either way -- each emulator
    does that itself on next launch."""
    sibling = os.path.join(os.path.dirname(keys_path), "title.keys")
    has_sibling = os.path.basename(keys_path) != "title.keys" and os.path.isfile(sibling)

    copied = []
    for dest_dir in _switch_keys_dirs():
        os.makedirs(dest_dir, exist_ok=True)
        dest = os.path.join(dest_dir, os.path.basename(keys_path))
        shutil.copy2(keys_path, dest)
        copied.append(dest)
        if has_sibling:
            sibling_dest = os.path.join(dest_dir, "title.keys")
            shutil.copy2(sibling, sibling_dest)
            copied.append(sibling_dest)

    return copied


def switch_prod_keys_path():
    """The first real prod.keys found across every Switch-family keys
    directory (see _switch_keys_dirs) -- used by nsp_metadata's
    header-key read for DLC/update title-ID parsing (selfsteam_server.
    py's own DLC+updates picker), so that doesn't need to re-derive
    these directories a second way. None if no keys are installed yet
    anywhere in the family."""
    for keys_dir in _switch_keys_dirs():
        path = os.path.join(keys_dir, "prod.keys")
        if os.path.isfile(path):
            return path
    return None


def _nsz_conversion_dir():
    return _xdg_data_dir("selfsteam", "nsz-converted")


def _nsz_output_path(nsz_path):
    stem = os.path.splitext(os.path.basename(nsz_path))[0]
    return os.path.join(_nsz_conversion_dir(), stem, stem + ".nsp")


def convert_nsz_to_nsp(nsz_path):
    """Converts a Switch .nsz (compressed NSP) into a real .nsp Ryubing/
    Eden can actually load -- neither fork understands .nsz directly
    (confirmed via real user testing, see EMULATORS' own rom_exclude_
    extensions), so this is the same "one-time real-content conversion,
    cached forever after by content" shape as shadPS4's own extract_
    shadps4_pkg, just for Switch instead of PS4. The real engine is
    nicoboss/nsz (pip package "nsz"), run as its own real CLI (`python3
    -m nsz -D`) rather than reimplementing zstd/NCA decompression here
    -- the exact same tool micherwa/nsz-to-nsp's own batch-conversion
    wrapper is built on top of, not a separate implementation. sys.
    executable, not a bare "python3" -- this needs to be the same
    interpreter nsz itself was pip-installed into (the Flatpak's own
    /app/bin/python3, or the dev-test venv's own), not whatever "python3"
    happens to resolve to on the host.

    Needs the same prod.keys already required for every other Switch-
    family feature here (DLC/updates, keys install) -- compression never
    removes an NCA's own per-title key layer, nsz's own decompression
    still has to unwrap it the same way nsp_metadata.py's own DLC-
    content pipeline does. Returns None (rather than raising) if no
    prod.keys are installed yet, since that's a normal, recoverable
    state everywhere else this file deals with Switch keys, not a bug."""
    keys_path = switch_prod_keys_path()
    if not keys_path:
        return None
    out_path = _nsz_output_path(nsz_path)
    if os.path.isfile(out_path):
        return out_path
    out_dir = os.path.dirname(out_path)
    os.makedirs(out_dir, exist_ok=True)
    result = subprocess.run(
        # Not `-m nsz` -- confirmed live it has no __main__.py of its
        # own ("'nsz' is a package and cannot be directly executed"),
        # unlike pkgextract's own real standalone binary. `import nsz;
        # nsz.main()` is what its own pip-installed "nsz" console-script
        # entry point (setup.py: "nsz = nsz:main") actually runs under
        # the hood -- main() takes no args itself, reading real CLI
        # args straight from sys.argv the normal argparse way, which is
        # exactly what the rest of this argv list becomes for a `-c`
        # script. Also needs the output directory to already exist --
        # confirmed live it raises outright otherwise ("Unable to open
        # output directory"), unlike most CLI tools that just create it.
        [sys.executable, "-c", "import nsz; nsz.main()", "-D", nsz_path, "-o", out_dir, "--keys", keys_path],
        capture_output=True, text=True,
    )
    if not os.path.isfile(out_path):
        raise RuntimeError(f"NSZ conversion failed: {result.stderr.strip() or result.stdout.strip() or 'no .nsp produced'}")
    return out_path


def nsz_converted_display_name(nsp_path):
    """The original .nsz filename a converted .nsp path came from, or
    None if nsp_path isn't actually one of convert_nsz_to_nsp's own
    outputs. Once Create's ever run, a saved shortcut's own LaunchOptions
    holds this converted .nsp path, not the original .nsz (launch_args
    substitutes it before building argv, the same "real content-path
    substitution" shape as shadPS4's own .pkg->eboot.bin swap) -- without
    this, every such shortcut's Edit page would show the converted
    file's own real name instead, same class of bug _em_romfile_
    display_name's own shadPS4 case exists to avoid (there it was a
    meaningless "eboot.bin"; here it would only be a wrong extension,
    since _nsz_output_path keeps the same basename, but still wrong).
    Reconstructed the same way: _nsz_output_path names each output's own
    parent directory after the original .nsz's basename (minus
    extension), so that's recoverable without having kept the original
    path anywhere."""
    if not nsp_path.lower().endswith(".nsp"):
        return None
    parent = os.path.dirname(nsp_path)
    if os.path.dirname(parent) != _nsz_conversion_dir():
        return None
    return os.path.basename(parent) + ".nsz"


def nsz_conversion_needed(romfile):
    """True if launch_args (via convert_nsz_to_nsp) would actually run a
    real conversion for this romfile -- lets the UI show "Converting
    NSZ to NSP" ahead of time, same shape as shadps4_pkg_extraction_
    needed."""
    return bool(romfile) and romfile.lower().endswith(".nsz") and not os.path.isfile(_nsz_output_path(romfile))


# github.com/ScarletPachydermDev/Preflight -- a separate, actively-
# developed project (a pre-launch controller-registration check, so
# local multiplayer pads land in the right player slot instead of
# scrambling) this app points a preflight-enabled shortcut's own
# Target/Launch Options at, rather than something bundled/vendored
# here. Confirmed live it has no GitHub Releases or tags at all yet
# (just commits on its own default branch, "master"), so unlike
# pkgextract/nsz there's no versioned release asset to fetch -- its own
# real "Contract with Gridge" section (PLAN.md; the doc still says
# "Gridge", this project's old name, since that section hasn't been
# updated for the rename) already specifies the intended update
# mechanism instead: a plain VERSION file, compared against this
# project's own copy, re-fetching the whole default branch as a tarball
# when they differ.
_PREFLIGHT_REPO = "ScarletPachydermDev/Preflight"
_PREFLIGHT_BRANCH = "master"


def _preflight_dir():
    return _xdg_data_dir("selfsteam", "preflight")


def _preflight_installed_commit_path():
    # A SelfSteam-owned marker, not anything from Preflight's own repo
    # content -- the leading dot (unlike every real file the tarball
    # extracts) is deliberate, so it reads as "ours" at a glance and
    # can never collide with a real file Preflight adds later.
    return os.path.join(_preflight_dir(), ".selfsteam-commit")


def _preflight_installed_commit():
    path = _preflight_installed_commit_path()
    if not os.path.isfile(path):
        return None
    with open(path) as f:
        return f.read().strip()


def preflight_installed():
    """True if Preflight is already installed at all -- lets a caller
    (selfsteam_server.py's own on-SelfSteam-update check) decide to
    update an existing install without also force-installing it for a
    user who's never enabled the preflight toggle on any shortcut."""
    return _preflight_installed_commit() is not None


def _preflight_remote_commit():
    # The real repo's own latest commit SHA on its default branch, not
    # a VERSION file -- confirmed live (2026-09-03) that Preflight's
    # own VERSION has sat at "0.1.0" since the project's very first
    # commit and was never bumped for any real change since, which
    # would make a VERSION-string comparison here silently never
    # notice an update at all. A commit SHA needs no discipline from
    # Preflight's own side to stay meaningful -- it changes on every
    # real push, full stop.
    url = f"https://api.github.com/repos/{_PREFLIGHT_REPO}/commits/{_PREFLIGHT_BRANCH}"
    req = urllib.request.Request(url, headers={"User-Agent": "SelfSteam", "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=15) as resp:
        return json.load(resp)["sha"]


def preflight_version():
    return _preflight_installed_commit()


def preflight_newer_version():
    """The newest commit when it isn't the installed one, else None."""
    newest = _preflight_remote_commit()
    return newest if newest != _preflight_installed_commit() else None


def ensure_preflight_installed():
    """Installs or updates Preflight at _preflight_dir(), returning that
    path -- called right before a preflight-enabled shortcut's
    own Create/Save, same "cheap once already done, real work only
    when something's actually missing/stale" shape as every other
    install_* helper here. Compares the branch's own latest commit SHA
    (see _preflight_remote_commit's own docstring on why, not a VERSION
    file, decides staleness) against a SelfSteam-owned marker written
    after the last successful install/update -- and downloads a plain
    default-branch tarball snapshot rather than assuming a fixed
    release asset exists, since no GitHub Releases/tags exist for this
    project yet either. Offline/unreachable GitHub is tolerated by
    falling back to whatever's already installed (a real, if possibly
    slightly stale, install beats none at all) -- only raises if
    nothing is installed AND the network's unreachable, since there's
    genuinely nothing to run in that case.

    A genuine wipe-and-replace on update (shutil.rmtree then move the
    freshly extracted tree straight into place) -- Preflight itself
    keeps its own user data (known_pads.json, backups/) under a real
    XDG state directory now, not inside this install directory, so
    there's nothing here worth preserving across an update. No
    migration of anything older than that: both projects are still
    pre-userbase, so simplicity wins over guarding data neither project
    needs to care about keeping yet."""
    try:
        remote_commit = _preflight_remote_commit()
    except (urllib.error.URLError, OSError, ValueError, KeyError):
        remote_commit = None
    installed_commit = _preflight_installed_commit()
    if installed_commit is not None and (remote_commit is None or installed_commit == remote_commit):
        return _preflight_dir()
    if remote_commit is None:
        raise RuntimeError("Preflight isn't installed yet and GitHub couldn't be reached to install it")

    tarball_url = f"https://github.com/{_PREFLIGHT_REPO}/archive/refs/heads/{_PREFLIGHT_BRANCH}.tar.gz"
    req = urllib.request.Request(tarball_url, headers={"User-Agent": "SelfSteam"})
    with tempfile.TemporaryDirectory() as tmp_dir:
        tar_path = os.path.join(tmp_dir, "preflight.tar.gz")
        with urllib.request.urlopen(req, timeout=60) as resp, open(tar_path, "wb") as f:
            shutil.copyfileobj(resp, f)
        with tarfile.open(tar_path) as tar:
            tar.extractall(tmp_dir, filter="data")
        # GitHub's own archive tarball wraps everything in a single
        # "<repo>-<branch>/" root directory -- not assumed by name (the
        # branch is part of it), just taken as whatever directory
        # actually got extracted alongside the tarball itself.
        extracted_root = next(
            os.path.join(tmp_dir, name) for name in os.listdir(tmp_dir)
            if os.path.isdir(os.path.join(tmp_dir, name))
        )
        dest = _preflight_dir()
        if os.path.isdir(dest):
            shutil.rmtree(dest)
        shutil.move(extracted_root, dest)
        entry_point = os.path.join(dest, "preflight.sh")
        if os.path.isfile(entry_point):
            os.chmod(entry_point, 0o755)
    with open(_preflight_installed_commit_path(), "w") as f:
        f.write(remote_commit)
    return dest


# Eden's own release matrix ships one AppImage per CPU target, all
# built from the same source tree -- the split is purely which
# instruction set the compiler was allowed to assume (see each entry's
# own comment in EMULATORS). Keyed by the slug Eden itself uses in its
# asset names, so detect_eden_variant can map a detected target
# straight to a catalog name, and collected into one set so the
# several places that mean "every Eden entry" stop each re-listing
# them.
_EDEN_CPU_TARGETS = {
    "rog-ally": "Eden (Zen 4 — AMD Z1/Z2, ROG Ally X, Legion Go S, Steam Machine)",
    "steamdeck": "Eden (Zen 2 — Steam Deck)",
    "amd64": "Eden (amd64 — Intel/AMD desktop)",
    "legacy": "Eden (Legacy amd64 — pre-Ryzen/pre-Haswell CPUs)",
}

EDEN_EMULATORS = frozenset(_EDEN_CPU_TARGETS.values())

# Eden's own Flathub build, published later than the AppImages above.
# Deliberately NOT part of EDEN_EMULATORS: that set exists to drive the
# CPU-target filtering (see picker_emulator_names), and there is only
# one Flatpak build to choose from -- Flathub resolves the right binary
# itself. It is still Eden for every other purpose, so it joins the
# Preflight and DLC sets below.
EDEN_FLATHUB_NAME = "Eden"
EDEN_FLATHUB_APP_ID = "dev.eden_emu.eden"


# Catalog entries Preflight can actually launch -- whichever emulators
# Preflight itself has grown support for, nothing about the install
# shape limits it: Preflight used to build its own `flatpak run
# <app_id>` command internally (find_app_id()/launch()), which had no
# path for a bare AppImage binary, but its CLI is now
# `preflight.sh -- <full command>` and execs whatever it is handed --
# so an AppImage command works just as well as a Flatpak one, and a
# non-Switch emulator just as well as Ryubing.


# Every Ryubing catalog entry -- the "Ryubing" family specifically,
# which keeps a real per-title dlc.json/updates.json (see
# switch_registered_dlc_and_updates) confirmed against its own real
# source. Eden (a yuzu/C++ fork, NOT a Ryujinx fork despite this
# comment once claiming otherwise) is wired up separately via
# EDEN_DLC_UPDATE_EMULATORS below -- its own directory-scan mechanism
# has no per-title index file the way this dict/JSON approach does, so
# it needs its own distinct install/seed logic rather than sharing this
# set.
# Nextendo offers more than one emulator build (Ryujinx now, Citron
# announced), each its own catalog entry under the Nextendo tab.
# Nextendo's service shut down (2026-12): its source is hidden from the
# Emulators tab. All the code stays; set True to bring the source back
# (or reuse it for a similar service).
NEXTENDO_ENABLED = False
NEXTENDO_NAME = "Nextendo Ryujinx"
SWITCH_DLC_UPDATE_EMULATORS = {"Ryubing", "Ryubing (AppImage)", "Ryubing Canary (AppImage)", NEXTENDO_NAME}
# The Nextendo tab's whole emulator list; the Emulators tab hides these.
NEXTENDO_CITRON_NAME = "Nextendo Citron"
NEXT_EMULATORS = (NEXTENDO_NAME, NEXTENDO_CITRON_NAME)

# An Eden fork that also runs Switch 2 games. Same command line, config
# file layout and external content folders as Eden, under its own name.
LICHII_NAME = "Lichii"


def nextendo_root():
    """Nextendo's whole config tree. It runs in Ryujinx's portable mode
    (a "portable" folder beside the binary), so it never shares
    ~/.config/Ryujinx with the Ryubing AppImage builds: keys, firmware,
    saves, per-game updates and its own account token all live here."""
    return os.path.join(_binary_dir(NEXTENDO_NAME), "publish", "portable")


# Nextendo's first-run wizard has no way to open on its sign-in page.
# Its other pages ask for what SelfSteam already installed, so the
# launch wrapper below presses through them: one Tab, Enter five times,
# then Tab and Enter once more to press Sign in (found by hand on a
# Steam Machine). The
# window title is localised, so it matches the "Nextendo " prefix (the
# main window's starts with "Ryujinx"; an em dash in the pattern never
# matched under xdotool).
# Named with "Ryujinx" so Preflight picks its Ryujinx backend; lives
# beside the binary so Preflight, which looks for portable/
# beside cmd[0], still finds Nextendo's own config.
_NEXTENDO_LAUNCHER = """#!/bin/sh
DIR="$(cd "$(dirname "$0")" && pwd)"
if [ ! -e "$DIR/portable/nextendo_setup_done" ] && command -v xdotool >/dev/null 2>&1; then
  (
    i=0
    while [ $i -lt 120 ]; do
      WIN="$(xdotool search --name '^Nextendo ' 2>/dev/null | head -n 1)"
      if [ -n "$WIN" ]; then
        sleep 1.5
        xdotool windowactivate --sync "$WIN" 2>/dev/null
        xdotool key --window "$WIN" --delay 400 Tab Return Return Return Return Return Tab Return
        exit 0
      fi
      sleep 0.5
      i=$((i + 1))
    done
  ) &
fi
exec "$DIR/Ryujinx" "$@"
"""


def nextendo_launcher_path():
    """Writes (if changed) and returns the wrapper shortcuts launch."""
    path = os.path.join(_binary_dir(NEXTENDO_NAME), "publish", "Ryujinx-selfsteam.sh")
    try:
        with open(path) as f:
            current = f.read()
    except OSError:
        current = None
    if current != _NEXTENDO_LAUNCHER:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(_NEXTENDO_LAUNCHER)
    os.chmod(path, 0o755)
    return path


def nextendo_citron_root():
    """Citron's portable "user" folder. Citron goes portable when a
    user/ folder sits in its working directory (path_util.cpp), so the
    launch wrapper below cds next to it first."""
    return os.path.join(_binary_dir(NEXTENDO_CITRON_NAME), "user")


# Citron Nextendo has no setup wizard. Its "Toggle Nextendo Account"
# hotkey (Ctrl+F, main window) starts the browser sign-in while no
# account is linked, so the wrapper presses it once the main window
# (titled "citron ...") is up, and only while
# user/config/nextendo_account.txt is missing.
_NEXTENDO_CITRON_LAUNCHER = """#!/bin/sh
DIR="$(cd "$(dirname "$0")" && pwd)"
mkdir -p "$DIR/user"
cd "$DIR" || exit 1
if [ ! -s "$DIR/user/config/nextendo_account.txt" ] && command -v xdotool >/dev/null 2>&1; then
  (
    i=0
    while [ $i -lt 120 ]; do
      WIN="$(xdotool search --name '^citron ' 2>/dev/null | head -n 1)"
      if [ -n "$WIN" ]; then
        sleep 3
        xdotool windowactivate --sync "$WIN" 2>/dev/null
        xdotool key --window "$WIN" ctrl+f
        exit 0
      fi
      sleep 0.5
      i=$((i + 1))
    done
  ) &
fi
exec "$DIR/APPIMAGE" "$@"
"""


def nextendo_citron_launcher_path():
    entry = EMULATORS[NEXTENDO_CITRON_NAME]
    appimage = os.path.basename(_binary_path(NEXTENDO_CITRON_NAME, entry))
    path = os.path.join(_binary_dir(NEXTENDO_CITRON_NAME), "citron-selfsteam.sh")
    content = _NEXTENDO_CITRON_LAUNCHER.replace("APPIMAGE", appimage)
    try:
        with open(path) as f:
            current = f.read()
    except OSError:
        current = None
    if current != content:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(content)
    os.chmod(path, 0o755)
    os.makedirs(nextendo_citron_root(), exist_ok=True)
    return path


def _nextendo_citron_bootstrap_config(entry):
    """Turns on Citron's Nextendo redirection (Nextendo menu > Enable
    Redirection, setting enable_nextendo). It is off by default, and
    without it a game's online traffic goes to Nintendo, not Nextendo:
    a signed-in Citron still failed online in MK8D on a Steam Machine.
    Qt writes it under both [Network] and [Services]; every copy is set.
    With no qt-config.ini yet, a [Network] section alone is written --
    Citron fills every other setting with its default on first start."""
    path = os.path.join(nextendo_citron_root(), "config", "qt-config.ini")
    on = ["enable_nextendo\\default=false\n", "enable_nextendo=true\n"]
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.readlines()
    except FileNotFoundError:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.writelines(["[Network]\n"] + on)
        return
    out = []
    found = False
    for line in lines:
        key = line.split("=", 1)[0]
        if key == "enable_nextendo\\default":
            out.append(on[0])
            found = True
        elif key == "enable_nextendo":
            out.append(on[1])
            found = True
        else:
            out.append(line)
    if not found:
        idx = next((i for i, l in enumerate(out) if l.strip() == "[Network]"), None)
        if idx is None:
            out += ["[Network]\n"] + on
        else:
            out[idx + 1:idx + 1] = on
    if out != lines:
        with open(path, "w", encoding="utf-8") as f:
            f.writelines(out)


def _nextendo_bootstrap_config(entry):
    """A Config.json for Nextendo before its first launch, copied from
    the newest Ryujinx-family one on this machine.

    Without it, Preflight runs before Nextendo has written its own and,
    finding none beside the binary, falls back to ~/.config/Ryujinx --
    the Ryubing AppImage's config -- so the controllers it sets up land
    in the wrong emulator (seen on a Steam Machine). An older version
    number is fine: Ryujinx migrates a config forward on load; only a
    missing or version-0 one is thrown away (see _ryubing_configure_
    game_dir).

    Fullscreen without a title bar or log console, and 1080p rendering
    (one step lower on a Deck's own screen), applied once when seeding;
    after that the file is Nextendo's and the player's."""
    config_path = os.path.join(nextendo_root(), "Config.json")
    if os.path.isfile(config_path):
        return
    candidates = []
    for path in (
        _flatpak_config_dir("io.github.ryubing.Ryujinx", "Ryujinx", "Config.json"),
        _xdg_config_dir("Ryujinx", "Config.json"),
    ):
        try:
            with open(path) as f:
                data = json.load(f)
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data.get("version"):
            candidates.append(data)
    if not candidates:
        return
    data = max(candidates, key=lambda d: d["version"])
    data.update(
        start_fullscreen=True, show_title_bar=False, show_console=False,
        res_scale=1 if emu_resolution._deck() else 2,
    )
    os.makedirs(nextendo_root(), exist_ok=True)
    with open(config_path, "w") as f:
        json.dump(data, f, indent=2)


_SHADER_CACHE_FILE_RE = re.compile(r"^(guest|shared|vulkan_\w+|opengl\w*)\.(data|toc)$", re.IGNORECASE)


_NEXTENDO_CATALOG_URL = "https://nextendo.network/service-catalog/v1/game-catalog"
_nextendo_catalog = {"at": 0.0, "games": None}


def _nextendo_catalog_games():
    """Nextendo's game list (which games have online play, and which
    versions it accepts). Fetched from the public catalog at most once an
    hour; falls back to the copy Nextendo itself saved, if any. The
    signature is not checked: this only feeds a hint on the page."""
    import base64
    now = time.time()
    if _nextendo_catalog["games"] is not None and now - _nextendo_catalog["at"] < 3600:
        return _nextendo_catalog["games"]

    def _games(envelope):
        payload = envelope["payload"]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload))["games"]

    games = None
    try:
        req = urllib.request.Request(_NEXTENDO_CATALOG_URL, headers={"User-Agent": "SelfSteam"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            games = _games(json.load(resp))
    except Exception:  # noqa: BLE001 -- offline or a changed format: try the local copy
        try:
            with open(os.path.join(nextendo_root(), "service-catalog-v1", "catalog.cache.json")) as f:
                games = _games(json.loads(json.load(f)["Envelope"]))
        except Exception:  # noqa: BLE001
            games = None
    if games is not None:
        _nextendo_catalog.update(at=now, games=games)
    return games


def nextendo_online_versions(title_id_base):
    """(accepted versions, recommended) for one game's online play, or
    None when Nextendo doesn't list it or the list can't be read."""
    tid = f"{title_id_base:016x}"
    for game in _nextendo_catalog_games() or ():
        if tid in [t.lower() for t in game.get("title_ids", ())]:
            versions = game.get("versions") or {}
            return list(versions.get("accepted") or ()), versions.get("recommended")
    return None


def install_nextendo_shader_cache(title_id_base, paths):
    """Puts a shared shader cache in Nextendo's own folder for one game,
    games/<title id>/cache/shader -- where Nextendo's own community
    cache download installs to (NextendoCacheSync.ShaderInstallPath).

    paths are zips or loose files; only Ryujinx shader cache files
    (guest/shared .data/.toc, and the per-GPU vulkan_*/opengl* ones) are
    taken, wherever they sit inside a zip, so a folder-in-a-zip download
    works as it is. Whatever was there before is kept as shader.old.
    Returns the files written."""
    shader_dir = os.path.join(nextendo_root(), "games", f"{title_id_base:016x}", "cache", "shader")
    staging = shader_dir + ".new"
    shutil.rmtree(staging, ignore_errors=True)
    os.makedirs(staging)
    written = []
    for path in paths:
        if zipfile.is_zipfile(path):
            with zipfile.ZipFile(path) as zf:
                for info in zf.infolist():
                    name = os.path.basename(info.filename)
                    if info.is_dir() or not _SHADER_CACHE_FILE_RE.match(name):
                        continue
                    with zf.open(info) as src, open(os.path.join(staging, name), "wb") as dst:
                        shutil.copyfileobj(src, dst)
                    written.append(name)
        elif _SHADER_CACHE_FILE_RE.match(os.path.basename(path)):
            shutil.copy2(path, os.path.join(staging, os.path.basename(path)))
            written.append(os.path.basename(path))
    if not written:
        shutil.rmtree(staging, ignore_errors=True)
        raise RuntimeError("No Ryujinx shader cache files (guest.data, guest.toc...) found in the shader cache pick")
    if os.path.isdir(shader_dir):
        old = shader_dir + ".old"
        shutil.rmtree(old, ignore_errors=True)
        os.rename(shader_dir, old)
    os.rename(staging, shader_dir)
    return [os.path.join(shader_dir, n) for n in written]


def _switch_games_dir(entry):
    """Real per-title games/ directory Ryujinx/Ryubing keeps dlc.json
    and updates.json under (AppDataManager.GamesDirPath in its own
    source) -- same Flathub-sandboxed-vs-real-host-path split every
    other Switch-family helper here already makes (see
    _ryubing_configure_game_dir's own app_id check): the Flathub build
    only ever sees its own sandboxed ~/.var/app/.../config/Ryujinx, the
    AppImage builds (no app_id at all -- install_type "binary") read
    the real ~/.config/Ryujinx directly."""
    if entry is EMULATORS.get(NEXTENDO_NAME):
        return os.path.join(nextendo_root(), "games")
    app_id = entry.get("app_id")
    if app_id:
        return _flatpak_config_dir(app_id, "Ryujinx", "games")
    return _xdg_config_dir("Ryujinx", "games")


def install_switch_title_updates(entry, title_id_base_hex, update_abs_paths):
    """Writes this title's updates.json -- confirmed real schema from
    Ryubing's own source (TitleUpdatesHelper.SaveTitleUpdatesJson):
    {"selected": "<path>", "paths": ["<path>", ...]}. update_abs_paths
    is every *enabled* update NSP's absolute path (already classified
    and validated against this title by selfsteam_server.py's own
    _em_dlc_classify -- this function trusts that list as-is, same
    division of labor install_keys/install_firmware_zip already have
    with their own callers).

    Deliberately a full overwrite of this title's updates.json, not a
    merge with whatever was there before -- the picker's own state
    (accumulated across every upload this session, see em_dlc_paths) is
    already meant to be the complete current set for this shortcut, the
    same way re-picking a BIOS file replaces the old one rather than
    keeping both. The first path becomes "selected" (Ryujinx only ever
    applies one update at a time regardless of how many are listed) --
    picking the highest version isn't attempted here since that needs
    actually re-parsing each one's Cnmt version field, not just its
    title ID; in practice a title only ever has one real update file
    picked at once anyway.

    No-op (returns without writing) if update_abs_paths is empty --
    leaves any existing updates.json untouched rather than clearing a
    previously-registered update just because this particular Create
    didn't have one re-picked."""
    if not update_abs_paths:
        return
    games_dir = _switch_games_dir(entry)
    title_dir = os.path.join(games_dir, title_id_base_hex.lower())
    os.makedirs(title_dir, exist_ok=True)
    path = os.path.join(title_dir, "updates.json")
    data = {"selected": update_abs_paths[0], "paths": list(update_abs_paths)}
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


def install_switch_dlc(entry, title_id_base_hex, dlc_entries):
    """Writes this title's dlc.json -- confirmed real schema from
    Ryubing's own source (DownloadableContentsHelper.
    SaveDownloadableContentsJson / DownloadableContentContainer/Nca):
    a list of {"path": <container path>, "dlc_nca_list":
    [{"path": "/<nca id>.nca", "title_id": <int>, "is_enabled": bool}]}
    -- one container entry per DLC .nsp, one nca entry per container
    (the real, overwhelmingly common shape; this doesn't attempt
    multi-nca-per-container DLC, which isn't something any real file
    seen so far actually does). The internal "/<nca id>.nca" path
    (not just the container's own path) is what makes this different
    from install_switch_title_updates -- Ryujinx opens that path
    *inside* the DLC's own PFS0 at load time, it doesn't just re-scan
    the whole container the way it does for updates.

    dlc_entries is [{"container_path", "content_nca_id", "title_id",
    "enabled"}, ...] -- container_path is the DLC .nsp's own absolute
    path, content_nca_id is nsp_metadata.read_dlc_content_nca_id's own
    return value (a hex string, no ".nca"/leading slash), title_id is
    that same content NCA's own real title ID (nsp_metadata.
    read_title_id's own .title_id on that DLC file, not the base
    game's) -- all already resolved by selfsteam_server.py's own
    caller, this function just writes them in the confirmed shape.

    Same full-overwrite-if-non-empty policy as install_switch_title_
    updates -- see its own docstring for why."""
    if not dlc_entries:
        return
    games_dir = _switch_games_dir(entry)
    title_dir = os.path.join(games_dir, title_id_base_hex.lower())
    os.makedirs(title_dir, exist_ok=True)
    path = os.path.join(title_dir, "dlc.json")
    data = [
        {
            "path": e["container_path"],
            "dlc_nca_list": [
                {"path": f"/{e['content_nca_id']}.nca", "title_id": e["title_id"], "is_enabled": e["enabled"]}
            ],
        }
        for e in dlc_entries
    ]
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)


def switch_registered_dlc_and_updates(entry, title_id_base_hex):
    """Every real container path already registered in this title's own
    dlc.json/updates.json (see install_switch_dlc/install_switch_title_
    updates' own docstrings for the exact schemas) -- used to seed the
    DLC+updates picker with what's already there instead of starting
    blank, e.g. Edit reopening a shortcut for a game that already has
    DLC/updates from a previous Create. Container paths only (not the
    internal per-nca paths dlc.json also stores) -- the picker
    re-derives everything else itself once these paths are back in
    em_dlc_paths, the same as any freshly re-added file.

    Malformed/missing files are treated as "nothing registered" rather
    than raised -- this is a best-effort convenience seed, not
    something Create itself depends on."""
    games_dir = _switch_games_dir(entry)
    title_dir = os.path.join(games_dir, title_id_base_hex.lower())
    paths = []

    updates_path = os.path.join(title_dir, "updates.json")
    if os.path.isfile(updates_path):
        try:
            with open(updates_path, encoding="utf-8") as f:
                data = json.load(f)
            paths.extend(data.get("paths") or [])
        except (OSError, ValueError):
            pass

    dlc_path = os.path.join(title_dir, "dlc.json")
    if os.path.isfile(dlc_path):
        try:
            with open(dlc_path, encoding="utf-8") as f:
                data = json.load(f)
            paths.extend(container["path"] for container in data if container.get("path"))
        except (OSError, ValueError):
            pass

    return paths


# Eden's own DLC/update mechanism -- fundamentally different from
# Ryubing's, not just a same-shape-different-name reuse. Confirmed via
# a real clone of Eden's own source (git.eden-emu.dev/eden-emu/eden.git,
# not GitHub -- Nintendo DMCA'd Eden's GitHub mirror, confirmed live via
# `gh api` returning a 451 with that exact takedown notice, same
# reasoning as this project's own release_api already points at
# Eden's/Ryubing's self-hosted Forgejo instances instead):
# FileSys::ExternalContentProvider (core/file_sys/registered_cache.cpp)
# recursively scans a set of configured directories for *.nsp/*.xci at
# startup and figures out each file's own title ID/content type
# itself -- no per-file JSON metadata needed the way dlc.json/
# updates.json are for Ryubing, just getting the real file into a
# directory Eden already knows to scan.
EDEN_DLC_UPDATE_EMULATORS = set(EDEN_EMULATORS) | {EDEN_FLATHUB_NAME, NEXTENDO_CITRON_NAME, LICHII_NAME}


def _eden_config_path(name=None):
    # The 4 CPU-target AppImage variants all share one real host path:
    # same codebase and config layout, just different build targets,
    # none of them sandboxed. Flathub Eden is sandboxed though, so it
    # reads its own ~/.var/app/<app-id>/config/eden instead -- the same
    # Flathub-vs-AppImage split _switch_games_dir already makes for
    # Ryubing. Defaults to the unsandboxed path when no name is given.
    if name == LICHII_NAME:
        return _xdg_config_dir("lichii", "qt-config.ini")
    entry = EMULATORS.get(name or "", {})
    if entry.get("install_type") == "flathub":
        return _flatpak_config_dir(entry["app_id"], "eden", "qt-config.ini")
    return _xdg_config_dir("eden", "qt-config.ini")


def eden_external_content_dir():
    """Real, fixed directory SelfSteam keeps its own copies of picked
    Eden DLC/update files in, registered once into Eden's own
    external_content_dirs config array (see _eden_register_external_
    content_dir). A fixed SelfSteam-owned path, not the user's own
    folder the file was originally picked from -- deliberately, so the
    one config edit this needs to make only ever has to write this
    one, known-safe (no spaces/special characters) path string, rather
    than needing to correctly reproduce Qt's own QSettings value-
    escaping rules for an arbitrary user path. Public since
    selfsteam_server.py's own picker-seeding logic needs to list what's
    already there."""
    return _xdg_data_dir("selfsteam", "eden-external-content")


def _eden_register_external_content_dir(name=None):
    """Idempotently ensures eden_external_content_dir() is one of
    Eden's own configured external_content_dirs. A real line-level edit
    of qt-config.ini, confirmed against a genuine installed one (not
    assumed from source alone): Qt's QSettings INI backend writes
    Category::Paths' own settings as flat, backslash-joined compound
    keys ("Paths\\external_content_dirs\\1\\path=...") directly inside
    the single "[UI]" bracket section -- NOT a real nested "[Paths]"
    bracket section of its own, which the C++ source's own
    BeginGroup(Category::Paths) call would otherwise suggest. Only
    ever appends one new array entry and bumps that array's own
    "\\size" line -- every other line in this (very large, hand-tuned)
    config file is left untouched.

    No-op if qt-config.ini doesn't exist yet (Eden has never been
    launched) or its [UI] section can't be found -- same "nothing safe
    to bootstrap yet" reasoning as _ryubing_configure_game_dir's own
    missing-config-file case: Qt would need this file in an exact,
    fully-populated shape to avoid silently discarding a hand-crafted
    partial one the next time Eden actually starts."""
    config_path = _eden_config_path(name)
    if not os.path.isfile(config_path):
        return
    target_dir = eden_external_content_dir()
    os.makedirs(target_dir, exist_ok=True)

    with open(config_path, encoding="utf-8") as f:
        lines = f.readlines()

    ui_start = next((i for i, line in enumerate(lines) if line.strip() == "[UI]"), None)
    if ui_start is None:
        return
    ui_end = next((i for i in range(ui_start + 1, len(lines)) if lines[i].startswith("[")), len(lines))

    size_key = "Paths\\external_content_dirs\\size="
    path_suffix = f"\\path={target_dir}"
    size_line_idx = None
    size = 0
    already_present = False
    for i in range(ui_start, ui_end):
        line = lines[i].rstrip("\n")
        if line.startswith(size_key):
            size_line_idx = i
            size = int(line[len(size_key):])
        elif line.startswith("Paths\\external_content_dirs\\") and line.endswith(path_suffix):
            already_present = True

    if size_line_idx is None or already_present:
        return

    new_index = size + 1
    lines[size_line_idx] = f"{size_key}{new_index}\n"
    lines.insert(size_line_idx + 1, f"Paths\\external_content_dirs\\{new_index}\\path={target_dir}\n")

    with open(config_path, "w", encoding="utf-8") as f:
        f.writelines(lines)


def install_eden_dlc_and_updates(abs_paths, name=None):
    """Copies each picked DLC/update file into Eden's own registered
    external-content directory (see eden_external_content_dir) and
    makes sure that directory is actually registered in Eden's config
    to be scanned. No per-file metadata/JSON written at all, unlike
    Ryubing -- Eden's own ExternalContentProvider figures out each
    file's real title ID/content type itself by reading the file when
    it scans this directory at its own next startup.

    Skips a file outright if something with the same basename is
    already sitting in the destination -- same "already registered,
    nothing to redo" reasoning install_switch_title_updates' own no-op-
    if-empty case has, just checked per-file here since this directory
    accumulates across every game rather than being one file per
    title. Hardlinks where possible (same filesystem) rather than a
    real second multi-hundred-MB-to-multi-GB copy of a file that
    already exists on disk, falling back to a real copy across
    filesystems."""
    if not abs_paths:
        return
    if name == NEXTENDO_CITRON_NAME:
        # Citron seeds sdmc/citron/content into its external content
        # dirs on first start (qt_config.cpp), so dropping files there
        # needs no config edit, even before its first launch.
        target_dir = os.path.join(nextendo_citron_root(), "sdmc", "citron", "content")
        os.makedirs(target_dir, exist_ok=True)
        for src in abs_paths:
            dest = os.path.join(target_dir, os.path.basename(src))
            if not os.path.exists(dest):
                try:
                    os.link(src, dest)
                except OSError:
                    shutil.copy2(src, dest)
        return
    # Flathub Eden is sandboxed and its own manifest grants no
    # filesystem access at all, so without this it cannot read the
    # directory it was just told to scan. The entry's own
    # grant_permissions (--filesystem=host:ro) covers this along with
    # the ROM itself, and grant_permissions runs on every Create, so
    # this is just making sure it has happened before the config edit
    # points Eden at a path it might not be able to open.
    grant_permissions(name)
    _eden_register_external_content_dir(name)
    target_dir = eden_external_content_dir()
    os.makedirs(target_dir, exist_ok=True)
    for src in abs_paths:
        dest = os.path.join(target_dir, os.path.basename(src))
        if os.path.exists(dest):
            continue
        try:
            os.link(src, dest)
        except OSError:
            shutil.copy2(src, dest)


def eden_external_content_files():
    """Every real file currently sitting in eden_external_content_dir()
    -- used by selfsteam_server.py's own picker-seeding logic (which
    already has nsp_metadata on hand to filter these down by title ID
    the same way it classifies any other DLC/update pick) to show what
    Eden already has registered for a given ROM, the same seeding
    Ryubing's own switch_registered_dlc_and_updates provides. Deliber-
    ately just a flat file listing, not title-ID-aware itself -- that
    parsing already lives in nsp_metadata/selfsteam_server.py, no
    reason to duplicate it here."""
    target_dir = eden_external_content_dir()
    if not os.path.isdir(target_dir):
        return []
    return [os.path.join(target_dir, name) for name in os.listdir(target_dir) if os.path.isfile(os.path.join(target_dir, name))]


# Steam's virtual gamepad, as SDL names it: the same for every controller
# Steam Input handles.
_STEAM_PAD = "engine:sdl,port:0,guid:03000000de280000ff11000001000000"

# Player 1 on that pad, by button position (Switch A is the right one),
# in the form Lichii itself saves a mapping.
_LICHII_PLAYER_1 = {
    "button_a": "button:1", "button_b": "button:0", "button_x": "button:3", "button_y": "button:2",
    "button_lstick": "button:9", "button_rstick": "button:10",
    "button_l": "button:4", "button_r": "button:5",
    "button_zl": "axis:2,threshold:0.500000,invert:+",
    "button_zr": "axis:5,threshold:0.500000,invert:+",
    "button_plus": "button:7", "button_minus": "button:6", "button_home": "button:8",
    "button_dleft": "hat:0,direction:left", "button_dup": "hat:0,direction:up",
    "button_dright": "hat:0,direction:right", "button_ddown": "hat:0,direction:down",
    "lstick": "axis_x:0,axis_y:1,offset_x:0.000000,offset_y:0.000000,invert_x:+,invert_y:+,deadzone:0.150000",
    "rstick": "axis_x:3,axis_y:4,offset_x:0.000000,offset_y:0.000000,invert_x:+,invert_y:+,deadzone:0.150000",
}


def _lichii_bootstrap_config(entry):
    """Lets a game start with no Lichii window in the way, and with the
    controller working. Only fills in what was never set:

    - its first start offers to import Eden's (or another fork's) data,
      and waits for an answer. A "fresh" file in lichii.migration is how
      it records "Start fresh" (its common/fs/profile_migration.cpp).
    - its update prompt opens over the game; Create updates it instead.
    - its default input is the keyboard, and Preflight cannot set it up.

    A partial qt-config.ini is fine: it fills the rest with defaults."""
    state_dir = _xdg_data_dir("lichii.migration")
    if not any(os.path.exists(os.path.join(state_dir, f)) for f in ("complete", "pending", "journal", "fresh")):
        os.makedirs(state_dir, exist_ok=True)
        with open(os.path.join(state_dir, "fresh"), "w"):
            pass

    path = _eden_config_path(LICHII_NAME)
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except FileNotFoundError:
        # The folder list install_eden_dlc_and_updates adds to.
        lines = ["[UI]", "Paths\\external_content_dirs\\size=0"]
    before = list(lines)

    def is_set(key):
        return f"{key}\\default=false" in lines

    def put(section, values):
        stale = {k for key in values for k in (key, f"{key}\\default")}
        lines[:] = [line for line in lines if line.split("=", 1)[0] not in stale]
        if section not in lines:
            lines.append(section)
        at = lines.index(section) + 1
        lines[at:at] = [line for key, value in values.items()
                        for line in (f"{key}\\default=false", f"{key}={value}")]

    if not is_set("check_for_updates"):
        put("[UI]", {"check_for_updates": "false"})
    if not any(is_set(f"player_0_{name}") for name in _LICHII_PLAYER_1):
        put("[Controls]", {f"player_0_{name}": f'"{_STEAM_PAD},{value}"'
                           for name, value in _LICHII_PLAYER_1.items()})
    if lines != before or not os.path.isfile(path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")


def keys_required(name, romfile):
    """Whether this game needs keys. A .nup (Lichii's own format) holds a
    game's files already unpacked, so it does not."""
    entry = EMULATORS.get(name)
    return bool(entry and entry.get("needs_keys")) and not (romfile or "").lower().endswith(".nup")


def _azahar_args(romfile):
    # -f/--fullscreen plus a bare positional romfile -- both confirmed
    # real via Azahar's own source (src/citra_qt/citra_qt.cpp's
    # ParseArguments: explicit "-f"/"--fullscreen" check, and the last
    # non-flag argument becomes game_path).
    return ["-f", shlex.quote(romfile)]


def _play_stylesheet_path():
    # The real home, which Play! can read (its Flatpak has host:ro), and
    # SelfSteam's own folder rather than Play!'s, so Play!'s config is
    # never touched.
    return os.path.join(_xdg_data_dir("selfsteam"), "play-fullscreen.qss")


def _play_bootstrap_config(entry):
    """Writes the stylesheet _play_args points Play! at."""
    path = _play_stylesheet_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("QMenuBar, QStatusBar { max-height: 0px; min-height: 0px; }\n")


def _play_args(romfile):
    # --disc <path> and --fullscreen, both confirmed real via Play!'s
    # own source (Source/ui_qt/main.cpp's QCommandLineParser setup:
    # explicit "disc" option feeding w.LoadCDROM()/w.BootCDROM(), and
    # "fullscreen" feeding w.showFullScreen()). Named option, not a bare
    # positional arg, unlike most other emulators here.
    #
    # -stylesheet: --fullscreen alone left Play!'s menu bar and status
    # bar on screen under Gamescope (seen on a Steam Machine). Play! only
    # hides them once the window manager confirms the window really went
    # fullscreen (MainWindow::changeEvent), and Gamescope never does --
    # a shortcut's window fills the screen already -- so its own
    # Alt+Enter toggle cannot help either. A Qt stylesheet collapsing
    # both to nothing does it without Play!'s cooperation: Qt applies
    # -stylesheet itself and strips it before Play!'s strict parser sees
    # it (checked: no "unknown option"). The menus are only reachable
    # with a mouse anyway; Play!'s own settings stay where they are.
    return ["-stylesheet", shlex.quote(_play_stylesheet_path()),
            "--fullscreen", "--disc", shlex.quote(romfile)]


def _pcsx2_args(romfile):
    # -batch (skip the game list UI, quit instead of returning to it on
    # close) and -fullscreen, both confirmed real via PCSX2's own source
    # (pcsx2-qt/QtHost.cpp's ParseCommandLineOptions) -- notably the
    # exact same flags PCSX2's own built-in "Create Shortcut" dialog
    # generates for a fullscreen shortcut (confirmed via
    # pcsx2-qt/ShortcutCreationDialog.cpp), not independently guessed.
    # Bare positional romfile -- any non-flag token accumulates into the
    # boot filename (same file, same ParseCommandLineOptions).
    return ["-batch", "-fullscreen", shlex.quote(romfile)]


def _ppsspp_args(romfile):
    # --fullscreen (forces fullscreen, ignoring saved config -- confirmed
    # real via PPSSPP's own command-line docs) plus a bare positional
    # romfile -- confirmed real via PPSSPP's own source (SDL/SDLMain.cpp
    # logs "Boot filename found in args" for the first non-flag arg it
    # sees).
    return ["--fullscreen", shlex.quote(romfile)]


def _xemu_args(romfile):
    # -full-screen (QEMU's own legacy option, still real and wired up --
    # confirmed via ui/xemu.c: `gui_fullscreen = o->has_full_screen &&
    # o->full_screen`) plus -dvd_path <path>, xemu's own added override
    # (confirmed via system/vl.c: an explicit argv scan for "-dvd_path"
    # that overrides the persisted g_config.sys.files.dvd_path setting
    # for just this one launch). No bare positional romfile convention
    # here unlike most other emulators -- this is a QEMU fork, and
    # that's QEMU's own CLI style, not something xemu simplified away.
    return ["-full-screen", "-dvd_path", shlex.quote(romfile)]


def _xbased_args(romfile):
    # With a disc image it starts the game, not its dashboard, and needs
    # no setup or BIOS first. fullscreen=1 is the same name=value line its
    # xbased.ini takes, the command line's winning (its win_main.c).
    return ["fullscreen=1", shlex.quote(romfile)]


def _melonds_args(romfile):
    # -f/--fullscreen plus a bare positional "nds" romfile -- both
    # confirmed real via melonDS's own source (src/frontend/qt_sdl/
    # CLI.cpp: addOption({"f","fullscreen"}, ...), addPositionalArgument
    # ("nds", ...)).
    return ["-f", shlex.quote(romfile)]


def _m64py_args(romfile):
    # Bare positional romfile -- confirmed real via M64Py's own source
    # (src/m64py/opts.py: `usage = 'usage: %prog <romfile>'`, only other
    # option is -v/--verbose). No fullscreen flag, which is why fullscreen
    # is set in its config instead -- see _m64py_configure_fullscreen.
    return [shlex.quote(romfile)]


# One implementation, shared with the launcher -- see emu_resolution.
_set_ini_key = emu_resolution.set_ini_key


def _m64py_configure_fullscreen(entry):
    """Makes M64Py games open fullscreen, rather than inside M64Py's own
    window with its menu bar and status bar around them.

    M64Py cannot do it by itself: by default it draws the game inside its
    own Qt window ("video extension", enable_vidext), and its handler for
    the core's window request (core/vidext.py, set_mode) drops the
    fullscreen flag entirely -- the only way in is its View > Fullscreen
    toggle, by hand, every launch. With the video extension off, the
    Mupen64Plus core opens its own window instead, and that one does
    honour [Video-General] Fullscreen. Confirmed on a Steam Machine with
    Kirby 64: full screen, no menu or status bar.

    Enforced on every Create rather than only on a fresh config, because
    M64Py writes enable_vidext=1 itself on its first run -- a write-once
    rule would never win. The core only fills in keys that are missing,
    so writing these two into files it has not created yet is safe."""
    app_id = entry["app_id"]
    _set_ini_key(_flatpak_config_dir(app_id, "m64py", "m64py.conf"),
                 "General", "enable_vidext", "0")
    _set_ini_key(_flatpak_config_dir(app_id, "mupen64plus", "mupen64plus.cfg"),
                 "Video-General", "Fullscreen", "True", sep=" = ")


def _rmg_args(romfile):
    # -f/-n/-q (fullscreen, hide menubar/toolbar/statusbar, quit once
    # emulation ends) plus a bare positional ROM path -- confirmed real
    # via RMG's own source (Source/RMG/main.cpp's QCommandLineParser
    # setup: fullscreenOption/noGuiOption/quitAfterEmulationOption,
    # addPositionalArgument("ROM", ...)). No configure_game_dir entry --
    # RMG does have a real watched-folder setting (RomBrowser_Directory,
    # confirmed via Source/RMG-Core/Settings.cpp), unlike gopher64's
    # capped recent-list-only approach, but its on-disk config file path
    # wasn't pinned down with the same confidence as Dolphin/Cemu/
    # Flycast's own configure_game_dir writers, so this skips writing to
    # it rather than guessing a path that could silently no-op or hit
    # the wrong file.
    return ["-f", "-n", "-q", shlex.quote(romfile)]


def _gopher64_args(romfile):
    # -f/--fullscreen (clap's derive macro auto-shortens "fullscreen" to
    # -f since no explicit short letter is given) plus a bare positional
    # rom path -- confirmed real via gopher64's own source
    # (src/lib.rs's Args struct: `pub game: Option<String>` with no
    # #[arg(...)] above it is clap's plain-positional convention,
    # `#[arg(short, long)] pub fullscreen: bool`). No configure_game_dir
    # entry for this one -- confirmed via source (src/ui/gui.rs) that
    # gopher64 only keeps a capped 5-item "recently played" list, no
    # watched-folder/library concept at all to register anything into.
    return ["-f", shlex.quote(romfile)]


# The single commented-out line Cemu's own KeyCache.cpp writes into a
# freshly-created keys.txt on first run ("541b9889519b27d363cd21604b97c67a
# # example key (can be deleted)") -- confirmed via source. keys.txt
# existing at all doesn't mean a usable key was ever added, since Cemu
# creates this file itself before the user has done anything.
_CEMU_EXAMPLE_KEY = "541b9889519b27d363cd21604b97c67a"


def _cemu_keys_path(entry):
    # keys.txt lives under Cemu's *data* path, not its config path --
    # confirmed via source (ActiveSettings::GetUserDataPath("keys.txt")
    # in KeyCache.cpp; CemuApp.cpp sets user_data_path from
    # XDG_DATA_HOME, separately from config_path's XDG_CONFIG_HOME).
    # Under Flatpak that's ~/.var/app/<id>/data/Cemu/keys.txt, a
    # genuinely different subtree than the ~/.var/app/<id>/config one
    # Ryubing's keys and Cemu's own settings.xml both live under.
    return _flatpak_data_dir(entry["app_id"], "Cemu", "keys.txt")


def _flycast_args(romfile):
    # A bare positional disc image path plus -config window:fullscreen=yes,
    # both confirmed real via Flycast's own source and man page (not
    # guessed): core/cfg/cl.cpp's parseCommandLine takes any non-flag
    # argument as the content path directly (no -g/--game flag exists),
    # and shell/linux/man/flycast.1 documents "-config
    # window:fullscreen=yes" as the real, working way to start in
    # fullscreen ("-config section:option=value" is a transient config
    # override, not persisted to emu.cfg).
    return ["-config", "window:fullscreen=yes", shlex.quote(romfile)]


def _flycast_configure_game_dir(entry, game_dir):
    # emu.cfg, [config] section, key "Dreamcast.ContentPath" -- a
    # semicolon-separated list of directories Flycast's own game browser
    # scans (core/ui/game_scanner.cpp reads config::ContentPath.get()).
    # Confirmed via source, including the exact on-disk section/key
    # split: Option's constructor defaults its own `section` argument to
    # "config" unless explicitly overridden (see core/cfg/option.cpp's
    # ContentPath("Dreamcast.ContentPath") call, only one arg passed),
    # so the dotted name is a literal key string under [config], not a
    # nested [Dreamcast] section the way it might look at a glance.
    #
    # Only touches an existing emu.cfg -- same "don't bootstrap a config
    # file the app hasn't initialized yet" rule as Dolphin's own
    # configurator (no evidence, unlike Cemu, that pre-creating one here
    # would suppress anything -- not verified either way, so this stays
    # on the conservative default).
    config_path = _flatpak_config_dir(entry["app_id"], "flycast", "emu.cfg")
    if not os.path.isfile(config_path):
        return
    cp = configparser.ConfigParser(interpolation=None)
    cp.optionxform = str
    cp.read(config_path)
    if not cp.has_section("config"):
        cp.add_section("config")
    existing = cp.get("config", "Dreamcast.ContentPath", fallback="")
    paths = [p for p in existing.split(";") if p]
    if game_dir in paths:
        return
    paths.append(game_dir)
    cp.set("config", "Dreamcast.ContentPath", ";".join(paths))
    with open(config_path, "w") as f:
        cp.write(f, space_around_delimiters=True)


def _cemu_keys_marker_path(entry):
    return os.path.join(os.path.dirname(_cemu_keys_path(entry)), ".selfsteam-keys-source")


def _cemu_keys_installed(entry):
    keys_path = _cemu_keys_path(entry)
    if not os.path.isfile(keys_path):
        return None
    with open(keys_path) as f:
        for line in f:
            line = line.split("#", 1)[0].strip()
            if line and line.lower() != _CEMU_EXAMPLE_KEY.lower():
                return _read_source_filename_marker(_cemu_keys_marker_path(entry)) or "keys.txt"
    return None


def _cemu_install_keys(entry, keys_path):
    """Copies a picked keys.txt into Cemu's own real data directory --
    same file KeyCache.cpp itself reads from (one AES-128 key per line,
    hex, '#'/';' start a comment) and creates with just the example key
    commented out if missing entirely. Overwrites whatever's there,
    same "last pick wins" behavior as every other keys/firmware picker
    in this app."""
    dest = _cemu_keys_path(entry)
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    shutil.copy2(keys_path, dest)
    _write_source_filename_marker(_cemu_keys_marker_path(entry), keys_path)
    return [dest]


# Keyed by the emulator's own name (not "<consoles> (<emulator>)") --
# the dropdown shows "<name> - <consoles>" built from these two fields
# directly (native <option> elements can't mix two text colors/weights
# inside one option, so this is plain text, not a styled label+hint
# pairing the way e.g. the browser picker's own label works).
#
# Each entry: install_type ("flathub" for now), app_id (real Flathub
# id), consoles (display string for the hint line), needs_bios/
# needs_keys/needs_firmware (whether the picker should show those extra
# fields at all -- Dolphin needs none of them, Ryubing needs keys and
# firmware but not a traditional "BIOS"), args(romfile) -> argv (already
# shell-quoted where needed, same "ready to append after flatpak run
# <app_id>" contract as retroarch_cores.launch_args), and
# configure_game_dir(entry, game_dir) -- optional (None if an emulator
# doesn't have one yet), called once right after a fresh install() (see
# configure_game_dir's own docstring below) to register SelfSteam's own
# upload folder as a watched game directory in the emulator's own
# settings, so uploaded games show up in its own game list too, not
# just as Steam shortcuts.
def _toml_get_in_section(content, section, key):
    """Read key = "value" back from inside [section] of a TOML file's
    raw text. Hand-rolled instead of a real TOML parser -- Python's
    stdlib only ships a *reader* (tomllib, no writer) and this only ever
    needs to touch one flat table of plain string values (xemu's own
    [sys.files]), not anything with arrays/nesting/other value types a
    real parser would be needed to not mangle.

    Matches a value in either quote style, not just the double quotes
    this file's own _toml_set_in_section writes -- confirmed live that
    real xemu rewrites its entire xemu.toml in its own native (single-
    quoted) style the moment it actually launches, silently converting
    every entry this tool wrote. Double-quote-only matching meant a
    shortcut's BIOS/EEPROM/HDD files stopped showing as "already
    installed" on Edit forever after its first real launch, even though
    the files were still genuinely configured and in use."""
    section_re = re.compile(r"^\[" + re.escape(section) + r"\]\s*$", re.MULTILINE)
    m = section_re.search(content)
    if not m:
        return None
    body_start = m.end()
    next_section = re.search(r"^\[", content[body_start:], re.MULTILINE)
    body_end = body_start + next_section.start() if next_section else len(content)
    body = content[body_start:body_end]
    key_re = re.compile(r'^' + re.escape(key) + r'''\s*=\s*['"](.*)['"]\s*$''', re.MULTILINE)
    km = key_re.search(body)
    return km.group(1) if km else None


def _toml_set_in_section(content, section, key, value):
    """Write key = "value" into [section] of a TOML file's raw text,
    replacing an existing key = ... line in place if there is one,
    appending one to the section if not, or appending the whole section
    if it doesn't exist yet -- same "targeted line patch, not a full
    rewrite" approach as Dolphin/Cemu's own ini/xml editors, just for
    TOML's simpler [section]/key = "value" shape. See
    _toml_get_in_section's own docstring for why this isn't a real TOML
    library."""
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    line = f'{key} = "{escaped}"'
    section_re = re.compile(r"^\[" + re.escape(section) + r"\]\s*$", re.MULTILINE)
    m = section_re.search(content)
    if not m:
        sep = "\n" if content and not content.endswith("\n") else ""
        return content + f"{sep}\n[{section}]\n{line}\n"
    body_start = m.end()
    next_section = re.search(r"^\[", content[body_start:], re.MULTILINE)
    body_end = body_start + next_section.start() if next_section else len(content)
    body = content[body_start:body_end]
    key_re = re.compile(r"^" + re.escape(key) + r"\s*=.*$", re.MULTILINE)
    if key_re.search(body):
        new_body = key_re.sub(line, body, count=1)
    else:
        new_body = body.rstrip("\n") + f"\n{line}\n"
    return content[:body_start] + new_body + content[body_end:]


# slot prefix (matches the em_<prefix>file/path/source state keys) ->
# (label, xemu's own real TOML key under [sys.files], required) --
# confirmed via xemu's own required-files docs (xemu.app/docs/required-
# files) and config_spec.yml: MCPX bootrom, flash BIOS, and a hard disk
# image are all genuinely required (no HLE fallback the way GameCube/
# DS/N64 have -- no "enable HLE"-style toggle exists anywhere in xemu's
# settings, and unlike EEPROM below, nothing auto-generates a usable
# HDD image). EEPROM is the one exception -- xemu's own docs confirm it
# auto-generates a default if none is configured -- so it's last in
# this list and marked optional (4th tuple element, defaults True when
# omitted -- see render_page's own em_prereqs_ready), not gated on the
# way the first three are. Kept as its own slot regardless of being
# optional, rather than dropped entirely, since a user migrating an
# existing profile still needs a way to point at their real EEPROM
# (serial/MAC/HDD key/region) instead of always getting xemu's freshly
# generated one.
XEMU_BIOS_SLOTS = [
    ("bios", "Select MCPX Boot ROM", "bootrom_path"),
    ("bios2", "Select Xbox BIOS", "flashrom_path"),
    ("bios3", "Select Hard Disk Image", "hdd_path"),
    ("bios4", "Select EEPROM (optional)", "eeprom_path", False),
]


def _xemu_toml_path(entry):
    # SDL_GetPrefPath("xemu", "xemu") -- confirmed via xemu's own source
    # (ui/xemu-settings.cc) -- resolves to $XDG_DATA_HOME/xemu/xemu/ on
    # Linux (SDL's own GetPrefPath reads XDG_DATA_HOME, not
    # XDG_CONFIG_HOME), so this is a bare os.path.expanduser join, not
    # _flatpak_config_dir like most other emulators here.
    return os.path.join(os.path.expanduser(f"~/.var/app/{entry['app_id']}/data"), "xemu", "xemu", "xemu.toml")


def xemu_bios_slot_installed(entry, slot_prefix):
    """Real filename already configured for this slot, or None. Doesn't
    copy files anywhere the way Ryubing/Cemu's keys installers do --
    xemu's own Flathub manifest already grants --filesystem=host:ro, so
    xemu.toml just points straight at wherever the user's real file
    already lives on disk, same as Dolphin's own ISOPaths referencing
    real host paths rather than copies."""
    toml_key = next(k for p, _label, k, *_r in XEMU_BIOS_SLOTS if p == slot_prefix)
    toml_path = _xemu_toml_path(entry)
    if not os.path.isfile(toml_path):
        return None
    with open(toml_path) as f:
        content = f.read()
    value = _toml_get_in_section(content, "sys.files", toml_key)
    return os.path.basename(value) if value and os.path.isfile(value) else None


def install_xemu_bios_slot(entry, slot_prefix, file_path):
    """Points xemu.toml's real [sys.files] key at file_path -- bootstraps
    a fresh xemu.toml if one doesn't exist yet (unlike Dolphin/Ryubing's
    own configurators, which only touch an existing file), since xemu is
    installed here via a bare `flatpak install`, never an actual first
    launch, so nothing would ever create one otherwise -- every real
    BIOS write would silently no-op on a fresh install without this."""
    toml_key = next(k for p, _label, k, *_r in XEMU_BIOS_SLOTS if p == slot_prefix)
    toml_path = _xemu_toml_path(entry)
    os.makedirs(os.path.dirname(toml_path), exist_ok=True)
    content = ""
    if os.path.isfile(toml_path):
        with open(toml_path) as f:
            content = f.read()
    content = _toml_set_in_section(content, "sys.files", toml_key, file_path)
    with open(toml_path, "w") as f:
        f.write(content)


def _xemu_configure_vulkan(entry):
    """Sets xemu's own [display] renderer to Vulkan (Machine > Settings
    > Display > Backend in xemu's own UI, confirmed via its docs) --
    same xemu.toml this file's BIOS-slot writes already touch, just a
    different section/key ([display] renderer = "VULKAN" rather than
    [sys.files]). OpenGL is xemu's own default, and Vulkan is generally
    the better-performing backend on modern GPUs.

    Written only when the config names no renderer at all -- a better
    starting point for someone who has never opened xemu's settings,
    and then out of the way. This used to be applied on every Create,
    which quietly put Vulkan back every time for anyone who had chosen
    OpenGL themselves; same rule as Cemu's own first-run config."""
    toml_path = _xemu_toml_path(entry)
    os.makedirs(os.path.dirname(toml_path), exist_ok=True)
    content = ""
    if os.path.isfile(toml_path):
        with open(toml_path) as f:
            content = f.read()
    if _toml_get_in_section(content, "display", "renderer"):
        return
    content = _toml_set_in_section(content, "display", "renderer", "VULKAN")
    with open(toml_path, "w") as f:
        f.write(content)


def _flycast_configure_vulkan(entry):
    """Sets Flycast's renderer to Vulkan, on a config that names none.

    emu.cfg, [config] key "pvr.rend", the same file and section
    _flycast_configure_game_dir already writes. Values come from
    Flycast's own RenderType enum (core/types.h): 0 OpenGL, 4 Vulkan,
    with the _OIT variants at 3 and 5. Its default on a Linux build with
    OpenGL compiled in is OpenGL (core/cfg/option.h's RendererOption),
    which is why this is worth setting at all -- unlike PCSX2 and
    DuckStation, which already pick Vulkan for themselves on Linux, or
    Vita3K and Dolphin, which default to it.

    Only touches an existing emu.cfg, same reasoning as the game-dir
    writer above, and only when no renderer is named."""
    config_path = _flatpak_config_dir(entry["app_id"], "flycast", "emu.cfg")
    if not os.path.isfile(config_path):
        return
    cp = configparser.ConfigParser(interpolation=None)
    cp.optionxform = str
    cp.read(config_path)
    if not cp.has_section("config"):
        cp.add_section("config")
    if cp.get("config", "pvr.rend", fallback=""):
        return
    cp.set("config", "pvr.rend", "4")
    with open(config_path, "w") as f:
        cp.write(f, space_around_delimiters=True)


def _pcsx2_bios_dir(entry):
    # [Folders] Bios = "bios" (relative to DataRoot), confirmed via
    # source (Pcsx2Config.cpp's EmuFolders::SetDataDirectory) --
    # DataRoot itself is $XDG_CONFIG_HOME/PCSX2 on Linux, so under
    # Flatpak that's ~/.var/app/<id>/config/PCSX2/bios. Unlike xemu,
    # PCSX2 scans this folder for BIOS files rather than accepting an
    # arbitrary path, so the picked file has to actually be copied here,
    # not just referenced.
    return _flatpak_config_dir(entry["app_id"], "PCSX2", "bios")


def _pcsx2_ini_path(entry):
    # DataRoot/inis/PCSX2.ini -- confirmed via source
    # (EmuFolders::Settings = Path::Combine(DataRoot, "inis")).
    return _flatpak_config_dir(entry["app_id"], "PCSX2", "inis", "PCSX2.ini")


def pcsx2_bios_slot_installed(entry, slot_prefix):
    # [Filenames] BIOS = <basename>, confirmed via source
    # (Pcsx2Config.cpp: SettingsWrapSection("Filenames") immediately
    # precedes wrap.Entry(..., "BIOS", Bios, Bios)) -- just the
    # filename, matched against what's actually sitting in
    # _pcsx2_bios_dir, same real-on-disk-check convention as every
    # other *_installed helper here.
    ini_path = _pcsx2_ini_path(entry)
    if not os.path.isfile(ini_path):
        return None
    cp = configparser.ConfigParser(interpolation=None)
    cp.optionxform = str  # preserve exact key casing -- PCSX2's own "BIOS" key is case-sensitive, not configparser's default lowercasing convention
    cp.read(ini_path)
    filename = cp.get("Filenames", "BIOS", fallback="") if cp.has_section("Filenames") else ""
    if filename and os.path.isfile(os.path.join(_pcsx2_bios_dir(entry), filename)):
        return filename
    return None


def install_pcsx2_bios_slot(entry, slot_prefix, file_path):
    """Copies the picked BIOS file into PCSX2's own bios/ folder (unlike
    xemu's install_xemu_bios_slot, which just points at the original
    path -- PCSX2 scans its own folder rather than accepting an
    arbitrary one) and points [Filenames] BIOS at its basename.
    Bootstraps a fresh PCSX2.ini if one doesn't exist yet, same
    reasoning as install_xemu_bios_slot's own docstring -- installed()
    here only ever runs a bare `flatpak install`, never a real first
    launch."""
    bios_dir = _pcsx2_bios_dir(entry)
    os.makedirs(bios_dir, exist_ok=True)
    dest = os.path.join(bios_dir, os.path.basename(file_path))
    shutil.copy2(file_path, dest)

    ini_path = _pcsx2_ini_path(entry)
    os.makedirs(os.path.dirname(ini_path), exist_ok=True)
    cp = configparser.ConfigParser(interpolation=None)
    cp.optionxform = str  # preserve exact key casing -- see pcsx2_bios_slot_installed's own comment
    if os.path.isfile(ini_path):
        cp.read(ini_path)
    if not cp.has_section("Filenames"):
        cp.add_section("Filenames")
    cp.set("Filenames", "BIOS", os.path.basename(file_path))
    # PCSX2 checks "UI"/"SettingsVersion" against its own hardcoded
    # SETTINGS_VERSION constant (confirmed via source: VMManager.cpp's
    # CheckSettingsVersion/SetDefaultSettings, SETTINGS_VERSION = 1) --
    # a fresh ini bootstrapped by us that's missing this key fails that
    # check on PCSX2's own first real launch, which makes it silently
    # discard everything (including the BIOS line just written above)
    # and reset to full defaults, setting "UI"/"SetupWizardIncomplete" =
    # true in the process (confirmed via source: QtHost.cpp's
    # InitializeConfig) -- forcing PCSX2's own onboarding wizard on
    # every launch instead of booting straight into -batch -fullscreen
    # isopath. Stamping both keys ourselves up front (only if not
    # already present, so a wizard the user genuinely ran later isn't
    # clobbered back to "incomplete") makes PCSX2 treat this ini as a
    # real, already-configured one from its very first real launch.
    if not cp.has_section("UI"):
        cp.add_section("UI")
    if not cp.has_option("UI", "SettingsVersion"):
        cp.set("UI", "SettingsVersion", "1")
    if not cp.has_option("UI", "SetupWizardIncomplete"):
        cp.set("UI", "SetupWizardIncomplete", "false")
    with open(ini_path, "w") as f:
        cp.write(f, space_around_delimiters=True)


def _duckstation_bios_dir():
    # $XDG_DATA_HOME/duckstation/bios (~/.local/share/duckstation/bios
    # unsandboxed) -- confirmed via DuckStation's own README ("User
    # Directories": "place your BIOS images" there; "if you were using
    # Linux, you would place your BIOS images in
    # ~/.local/share/duckstation/bios"). Not a Flatpak install, so no
    # _flatpak_data_dir redirect -- this is the real, plain host path,
    # same as the AppImage's own binary_path.
    return os.path.expanduser("~/.local/share/duckstation/bios")


def duckstation_bios_slot_installed(entry, slot_prefix):
    # Unlike PCSX2, DuckStation needs no ini pointer at all -- confirmed
    # via its own README, it scans every file already sitting in
    # bios/ itself rather than requiring one to be selected by name.
    # So the copied-in file's own presence (any file, since a fresh
    # install has none yet) is already the real "installed" signal.
    bios_dir = _duckstation_bios_dir()
    if not os.path.isdir(bios_dir):
        return None
    names = sorted(n for n in os.listdir(bios_dir) if os.path.isfile(os.path.join(bios_dir, n)))
    return names[0] if names else None


def install_duckstation_bios_slot(entry, slot_prefix, file_path):
    """Copies the picked BIOS file into DuckStation's own bios/ folder,
    keeping its original filename -- same "must scan its own folder"
    reasoning as install_pcsx2_bios_slot, but with no ini/version-
    bootstrap step needed since DuckStation has nothing else that
    gates a fresh config on a first real launch."""
    bios_dir = _duckstation_bios_dir()
    os.makedirs(bios_dir, exist_ok=True)
    shutil.copy2(file_path, os.path.join(bios_dir, os.path.basename(file_path)))


# File types that are never a game, for any emulator. Rather than keep
# an exact list of what each of twenty-odd emulators opens -- where one
# missing entry would block a real game -- this names what obviously is
# not one, so a document or a photo picked by mistake never becomes a
# shortcut that can only fail at launch.
NEVER_ROM_EXTENSIONS = frozenset({
    # documents
    ".pdf", ".doc", ".docx", ".odt", ".rtf", ".txt", ".md", ".ppt", ".pptx",
    ".odp", ".xls", ".xlsx", ".ods", ".csv", ".epub",
    # images
    ".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".svg", ".heic", ".tif", ".tiff",
    # audio and video
    ".mp3", ".flac", ".ogg", ".wav", ".m4a", ".aac", ".opus",
    ".mp4", ".mkv", ".avi", ".mov", ".webm", ".wmv",
    # web pages, scripts and installers for other systems
    ".html", ".htm", ".url", ".lnk", ".torrent", ".exe", ".msi", ".apk", ".dmg", ".deb", ".rpm",
})


def is_never_a_rom(path):
    return os.path.splitext(path)[1].lower() in NEVER_ROM_EXTENSIONS


# Nextendo's picker takes a shader cache instead -- see
# install_nextendo_shader_cache.
EXTRA_FILES_EMULATORS = frozenset({"DuckStation", NEXTENDO_NAME})

# Disc images that can have companion files worth carrying. Companions
# only make sense next to a disc image, so this is also what decides
# whether the picker appears at all once DuckStation is chosen.
EXTRA_FILES_ROM_EXTENSIONS = frozenset({".bin", ".cue", ".img", ".chd", ".iso", ".pbp", ".ecm", ".m3u"})

# A .sbi is found by the disc image's own name, so it is renamed to match
# rather than copied as-is. Everything else keeps the name it came with:
# a .cue names its tracks itself, and an .m3u names its discs.
_RENAME_TO_ROM_EXTENSIONS = frozenset({".sbi"})


def extra_files_picker_applies(name):
    """Whether this emulator has an additional-files picker at all.

    Some discs need a file beside the image to run. LibCrypt games
    (Crash Team Racing and other PAL discs) need an .sbi holding the
    subchannel data; a .cue needs its .bin tracks; an .m3u needs the
    discs it lists. Uploading a game cannot carry any of them, because
    an uploaded ROM is copied on its own into SelfSteam's own uploads
    folder, leaving anything beside it behind.

    Keyed on the emulator alone, like the DLC+updates picker: the
    picker is part of what setting this emulator up looks like, so it
    stays on screen from the moment the emulator is chosen rather than
    appearing partway through. It has nowhere to copy files to until a
    game is picked, so the section renders inert until then."""
    return name in EXTRA_FILES_EMULATORS


def install_extra_files(romfile, paths):
    """Copy companion files next to the disc image. Returns what it
    wrote.

    Copied, never moved, so the originals stay wherever they were
    picked from."""
    written = []
    rom_dir = os.path.dirname(romfile)
    rom_base = os.path.splitext(os.path.basename(romfile))[0]
    for path in paths:
        extension = os.path.splitext(path)[1].lower()
        name = (rom_base + extension if extension in _RENAME_TO_ROM_EXTENSIONS
                else os.path.basename(path))
        target = os.path.join(rom_dir, name)
        if os.path.realpath(path) != os.path.realpath(target):
            shutil.copy2(path, target)
        written.append(target)
    return written


def _duckstation_args(romfile):
    # "-fullscreen -- <path>" -- confirmed real via DuckStation's own
    # source (qthost.cpp's PrintCommandLineHelp: "-fullscreen: Enters
    # fullscreen mode immediately after starting."; "--: Signals that
    # no more arguments will follow and the remaining parameters make
    # up the filename. Use when the filename contains spaces or starts
    # with a dash.") -- the "--" guards against a romfile SelfSteam
    # itself may have moved into a path DuckStation's own parser could
    # otherwise misread.
    return ["-fullscreen", "--", shlex.quote(romfile)]


def _duckstation_settings_path():
    # $XDG_DATA_HOME/duckstation/settings.ini -- same DataRoot as
    # _duckstation_bios_dir's own bios/ subfolder (confirmed via
    # DuckStation's own source: Core::GetBaseSettingsPath() is
    # Path::Combine(EmuFolders::DataRoot, "settings.ini")).
    return os.path.join(_xdg_data_dir("duckstation"), "settings.ini")


def _duckstation_bootstrap_config(entry):
    """Pre-stamps DuckStation's own settings.ini so its first-run Setup
    Wizard (language, BIOS search directory, optional ROM search
    directories, resolution scale, preferred UI) never shows at all --
    confirmed via its own source: qthost.cpp's InitializeConfig sets
    run_setup_wizard whenever [Main]/SetupWizardIncomplete is true (the
    default it stamps on a genuinely fresh settings.ini) or absent
    alongside a missing [Main]/SettingsVersion, and the wizard itself,
    on completion, only ever clears that one flag -- nothing else it
    collects (BIOS dir, ROM dirs, scale, UI mode) is required to boot a
    game, only offered. Unlike PCSX2's own ini bootstrap, no
    SettingsVersion stamp is needed alongside it -- confirmed via
    source, DuckStation has no settings-version-mismatch reset
    mechanism to trip. Additive only: an existing settings.ini (already
    configured, wizard already dismissed for real) is left untouched
    beyond adding this one key if it's somehow missing."""
    settings_path = _duckstation_settings_path()
    os.makedirs(os.path.dirname(settings_path), exist_ok=True)
    cp = configparser.ConfigParser(interpolation=None)
    cp.optionxform = str
    if os.path.isfile(settings_path):
        cp.read(settings_path)
    if not cp.has_section("Main"):
        cp.add_section("Main")
    if not cp.has_option("Main", "SetupWizardIncomplete"):
        cp.set("Main", "SetupWizardIncomplete", "false")
    # [Main]/NoDesktopFile: DuckStation's AppImage build asks, on every
    # launch, whether to add itself to the application menu ("Would you
    # like to create a launcher shortcut for DuckStation?"), and the
    # dialog sits in front of the game until it is answered. Confirmed
    # via its own source (qthost.cpp's CheckDesktopFile), which prompts
    # whenever the .desktop file is missing and this key is not set,
    # and sets it itself when the dialog's "Don't ask again" is ticked.
    # Someone launching a game from a Steam shortcut never wanted an
    # application-menu entry, so this answers it for them.
    if not cp.has_option("Main", "NoDesktopFile"):
        cp.set("Main", "NoDesktopFile", "true")
    with open(settings_path, "w") as f:
        cp.write(f, space_around_delimiters=True)


def _bigpemu_args(romfile):
    # Bare positional romfile -- confirmed real via BigPEmu's own user
    # manual ("BigPEmu always expects the first command line argument
    # to be a software (e.g. cartridge) image path"). No documented
    # fullscreen flag exists anywhere in that manual (only -forcewidth/
    # -forceheight resolution overrides) -- fullscreen has to be toggled
    # once inside the app, after which BigPEmu persists it in its own
    # config for later launches, same as any other setting.
    return [shlex.quote(romfile)]


def _shadps4_args(romfile):
    # NOT the raw shadps4 binary's own CLI (src/main.cpp's "guest_arg"
    # positional + "-f,--fullscreen") -- that's what a from-source build
    # accepts, but the real Flathub app_id (net.shadps4.shadPS4) wraps
    # it in a separate launcher/version-manager binary with its own,
    # different CLI (confirmed live on real hardware: the raw form
    # above fails outright with "Unknown argument: --fullscreen, see
    # --help for info", which is exactly why a real shadPS4 shortcut
    # never actually launched a game before this fix -- the wrapper
    # silently ate the launch attempt). Its own --help: "-d" is short
    # for "-e default" (use the config's selected emulator version),
    # "-g,--game <ID|path>" is the game, and "-- ..." forwards
    # everything after it verbatim to the real core binary ("Needs to
    # be at the end of the line") -- confirmed live, the exact
    # "-d -g <path> -- --fullscreen true" invocation below actually
    # boots a real game (verified against a genuine Bloodborne PKG on
    # the Steam Machine, past its FromSoftware/PS logo splash and into
    # real asset loading).
    return ["-d", "-g", shlex.quote(romfile), "--", "--fullscreen", "true"]


# PS4 .pkg extraction for shadPS4 (real-repo release, downloaded and
# cached the same on-demand way as every AppImage emulator's own
# install_binary): shadPS4's CLI has no PKG-install path at all
# (confirmed via its own source -- src/main.cpp's gamePath resolution
# only ever accepts an existing eboot-like file/path, or a Game ID
# looked up against directories registered with --add-game-folder,
# never a raw .pkg -- the only place shadPS4 itself understands PKG
# files is its Qt GUI's own installer, which SelfSteam's headless
# Create flow never runs). paulomanrique/ps4-pkg-extractor's own
# "pkgextract" CLI is a thin wrapper around the orbis-pkg-util crate,
# whose own README documents real PFS/AES decryption (not just outer-
# metadata extraction) -- benchmarked there against a genuine ~30GB
# Bloodborne PKG (CUSA03173_01), and built with shadPS4's own (since-
# removed) PKG-install code as its initial reference. Public domain
# (Unlicense).
_PKGEXTRACT_RELEASE_API = "https://api.github.com/repos/paulomanrique/ps4-pkg-extractor/releases?per_page=1"
_PKGEXTRACT_ASSET_RE = re.compile(r"^pkgextract-x86_64-unknown-linux-gnu\.zip$")


def _pkgextract_dir():
    return _xdg_data_dir("selfsteam", "tools", "pkgextract")


def _pkgextract_bin_path():
    return os.path.join(_pkgextract_dir(), "pkgextract")


def _ensure_pkgextract():
    """Downloads and unpacks the pkgextract CLI the first time a .pkg
    needs extracting, caching it at _pkgextract_bin_path() afterward --
    same "cheap once already done" convention as every other install_*
    helper here. Its own GitHub Releases ship one .zip per platform
    (not a bare executable, unlike every AppImage emulator's own single-
    file release asset), so this can't just reuse install_binary."""
    bin_path = _pkgextract_bin_path()
    if os.path.isfile(bin_path) and os.access(bin_path, os.X_OK):
        return bin_path

    req = urllib.request.Request(_PKGEXTRACT_RELEASE_API, headers={"User-Agent": "SelfSteam"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        releases = json.load(resp)
    if not releases:
        raise RuntimeError("pkgextract: release API returned no releases")
    release = releases[0]
    match = next((a for a in release["assets"] if _PKGEXTRACT_ASSET_RE.match(a["name"])), None)
    if not match:
        raise RuntimeError(f"pkgextract {release.get('tag_name', '?')}: no asset matching {_PKGEXTRACT_ASSET_RE.pattern!r}")

    os.makedirs(_pkgextract_dir(), exist_ok=True)
    dl_req = urllib.request.Request(match["browser_download_url"], headers={"User-Agent": "SelfSteam"})
    with tempfile.TemporaryDirectory() as tmp_dir:
        zip_path = os.path.join(tmp_dir, "pkgextract.zip")
        with urllib.request.urlopen(dl_req, timeout=120) as resp, open(zip_path, "wb") as f:
            shutil.copyfileobj(resp, f)
        with zipfile.ZipFile(zip_path) as z:
            z.extractall(tmp_dir)
        extracted = next(
            (os.path.join(root, fname) for root, _dirs, files in os.walk(tmp_dir) for fname in files if fname == "pkgextract"),
            None,
        )
        if not extracted:
            raise RuntimeError("pkgextract: downloaded zip didn't contain a 'pkgextract' binary")
        shutil.copy2(extracted, bin_path)
    os.chmod(bin_path, 0o755)
    return bin_path


def _shadps4_pkg_dir():
    # Own persistent extraction dir, unrelated to shadPS4's own --add-
    # game-folder mechanism -- SelfSteam always launches by passing the
    # extracted eboot.bin's own direct path, so shadPS4 never needs to
    # be told this directory exists at all.
    return _xdg_data_dir("selfsteam", "shadps4-pkgs")


def _run_pkgextract(pkg_path, out_dir):
    """Shared subprocess call -- pkgextract writes sce_sys/* metadata
    (param.sfo included) before it gets to the real PFS content, and
    can genuinely exit non-zero after that metadata is already on disk
    if the content itself fails to parse (confirmed live against a real
    -- if seemingly truncated/incomplete -- DLC .pkg: sce_sys/param.sfo
    came out fine, "cannot open outer PFS: cannot parse header" ended
    it before any real content was written). Callers that only need
    metadata (read_ps4_pkg_metadata) can tolerate that; callers that
    need the real game content (extract_shadps4_pkg) can't -- so this
    just runs the tool and returns its own (returncode, stderr) rather
    than deciding what counts as success itself."""
    os.makedirs(out_dir, exist_ok=True)
    pkgextract = _ensure_pkgextract()
    result = subprocess.run(
        [pkgextract, pkg_path, "-o", out_dir, "-f"],
        capture_output=True, text=True,
    )
    return result.returncode, (result.stderr.strip() or result.stdout.strip())


def extract_shadps4_pkg(pkg_path):
    """Extracts a PS4 .pkg into its own folder under _shadps4_pkg_dir()
    via pkgextract, returning the extracted eboot.bin's path -- a real
    install directory always has eboot.bin sitting directly at its own
    root next to sce_sys/param.sfo, confirmed via shadPS4's own source
    (common/path_util.cpp's FindGameByID). Skips re-extracting a pkg
    that's already been extracted, same "cheap once already done"
    convention as install_keys/install_firmware_zip elsewhere in this
    file."""
    out_dir = os.path.join(_shadps4_pkg_dir(), os.path.splitext(os.path.basename(pkg_path))[0])
    eboot_path = os.path.join(out_dir, "eboot.bin")
    if os.path.isfile(eboot_path):
        return eboot_path
    _returncode, stderr = _run_pkgextract(pkg_path, out_dir)
    if not os.path.isfile(eboot_path):
        raise RuntimeError(f"PS4 .pkg extraction failed: {stderr or 'no eboot.bin in extracted output'}")
    return eboot_path


# PARAM.SFO -- the small key/value metadata file every real PS4
# package/install directory has at sce_sys/param.sfo. Stable, publicly
# documented flat binary format (psdevwiki.com's own "PARAM.SFO"
# page): a 20-byte header (magic, version, key-table offset, data-
# table offset, entry count), then one 16-byte index entry per key
# (key-table offset, a data-format tag, the value's real length/its
# slot's max length, data-table offset), then the key table (NUL-
# terminated strings back to back) and the data table (the actual
# values) -- confirmed against three real files here (a genuine DLC's,
# and this project's own already-known base-game filenames), not
# assumed from documentation alone.
_PSF_MAGIC = 0x46535000
_PSF_FMT_UTF8 = (0x0004, 0x0204)
_PSF_FMT_INT32 = 0x0404


def _parse_psf(path):
    with open(path, "rb") as f:
        data = f.read()
    magic, _version, key_table_off, data_table_off, count = struct.unpack("<IIIII", data[:20])
    if magic != _PSF_MAGIC:
        raise ValueError(f"{path} is not a real PARAM.SFO (bad magic {magic:#x})")
    fields = {}
    for i in range(count):
        entry_off = 20 + i * 16
        key_off, data_fmt, data_len, _data_max_len, data_off = struct.unpack("<HHIII", data[entry_off : entry_off + 16])
        key_end = data.index(b"\x00", key_table_off + key_off)
        key = data[key_table_off + key_off : key_end].decode("utf-8")
        raw = data[data_table_off + data_off : data_table_off + data_off + data_len]
        if data_fmt in _PSF_FMT_UTF8:
            fields[key] = raw.split(b"\x00")[0].decode("utf-8", errors="replace")
        elif data_fmt == _PSF_FMT_INT32:
            fields[key] = struct.unpack("<i", raw[:4])[0]
        else:
            fields[key] = raw
    return fields


def read_ps4_pkg_metadata(pkg_path):
    """A PS4 .pkg's own PARAM.SFO fields (TITLE, TITLE_ID, CONTENT_ID,
    CATEGORY, ...) -- read by extracting into the same staging dir
    extract_shadps4_pkg itself would use (so a DLC/update pick that
    later gets actually installed doesn't redo this work), tolerating
    the metadata-written-but-content-failed partial-failure case
    _run_pkgextract's own docstring describes.

    Deliberately does NOT try to verify a DLC/update "belongs to" a
    given base game the way nsp_metadata's title-ID-offset check does
    for Switch -- confirmed against a real Bloodborne DLC .pkg that PS4
    content has no such relationship encoded anywhere in its own
    metadata: its own TITLE_ID field (CUSA00900) is a distinct pseudo-
    title assigned to the DLC/update itself, unrelated to the base
    game's own TITLE_ID (CUSA03173) it's actually meant for. The real
    TITLE field ("Bloodborne The Old Hunters") is the only reliable
    signal here, and it's meant for a human to read, not to auto-match."""
    out_dir = os.path.join(_shadps4_pkg_dir(), os.path.splitext(os.path.basename(pkg_path))[0])
    param_sfo_path = os.path.join(out_dir, "sce_sys", "param.sfo")
    if not os.path.isfile(param_sfo_path):
        _returncode, stderr = _run_pkgextract(pkg_path, out_dir)
        if not os.path.isfile(param_sfo_path):
            raise RuntimeError(f"PS4 .pkg metadata read failed: {stderr or 'no sce_sys/param.sfo in extracted output'}")
    return _parse_psf(param_sfo_path)


PS4_DLC_UPDATE_EMULATORS = {"shadPS4"}

# CATEGORY values PARAM.SFO actually uses -- confirmed via shadPS4's
# own source (core/libraries/app_content/app_content.cpp's
# sceAppContentInitialize, which specifically checks for "ac") and
# psdevwiki's own documented category list for the others.
_PS4_CATEGORY_LABELS = {"ac": "DLC", "gp": "Update", "gd": "Base game"}


def ps4_category_label(category):
    return _PS4_CATEGORY_LABELS.get(category)


def shadps4_addon_dir(entry):
    """Real per-game additional-content directory shadPS4 itself scans
    at boot (core/libraries/app_content/app_content.cpp's
    sceAppContentInitialize: <addon_dir>/<TITLE_ID>/<any folder>/
    sce_sys/param.sfo with CATEGORY "ac") -- confirmed via its own
    source (common/emulator_settings.cpp's GetAddonInstallDir default,
    Common::FS::GetUserPath(UserDir) / "addcont") for where that
    directory itself lives. Flatpak-sandboxed since shadPS4 here is
    Flathub-only (no AppImage variant in this catalog) -- real path
    not yet empirically confirmed against a live shadPS4 run (it's
    never actually been launched on any test machine this session had
    access to, only used via SelfSteam's own headless pkg extraction),
    unlike every other path in this file that's been checked against a
    real running instance."""
    return _flatpak_data_dir(entry["app_id"], "shadPS4", "addcont")


def shadps4_resolve_eboot_path(romfile_path):
    """The base game's own real, already-extracted eboot.bin path,
    accepting either shape em_romfile can actually hold: the original
    .pkg (before Create's ever run, or a freshly re-picked ROM --
    extract_shadps4_pkg's own idempotent re-run just confirms/returns
    the existing extraction rather than redoing it), or the already-
    *extracted* eboot.bin path itself -- which is what a saved
    shortcut's own LaunchOptions really stores (launch_args substitutes
    the .pkg for its own extracted eboot.bin before ever writing
    LaunchOptions), and so what create_webapp's own
    _extract_standalone_emulator_info hands back on every Edit or re-
    Save that doesn't re-pick the ROM. Confirmed live as a real gap:
    without this, editing an existing shadPS4 shortcut to add a new DLC
    file or update silently failed to install either at all, since a
    .pkg-only extract_shadps4_pkg call raised outright on an eboot.bin
    path and the caller's own try/except just swallowed it."""
    if romfile_path.lower().endswith(".pkg"):
        return extract_shadps4_pkg(romfile_path)
    return romfile_path


def shadps4_base_title_id(romfile_path):
    """The base game's own real TITLE_ID, read from its already-
    extracted sce_sys/param.sfo -- see shadps4_resolve_eboot_path's own
    docstring on the two shapes romfile_path can actually be. This is
    what install_shadps4_dlc's own <base_title_id> folder needs to
    match for shadPS4 to associate the DLC with the right game (see
    shadps4_addon_dir's own docstring)."""
    eboot_path = shadps4_resolve_eboot_path(romfile_path)
    param_sfo_path = os.path.join(os.path.dirname(eboot_path), "sce_sys", "param.sfo")
    return _parse_psf(param_sfo_path).get("TITLE_ID")


def install_shadps4_dlc(entry, base_title_id, dlc_pkg_abs_paths):
    """Extracts each picked DLC/update .pkg (via the same pkgextract
    already used for the base game) into shadps4_addon_dir()'s own
    <base_title_id>/<pkg's own filename>/ -- matching shadPS4's real
    scan layout, so it needs no metadata/JSON registration of its own
    the way Ryubing's dlc.json is, similar in spirit to Eden's own
    directory-scan mechanism. Skips a pkg outright if its own output
    folder already has a real sce_sys/param.sfo (already installed --
    same "cheap once already done" convention as install_keys/
    install_firmware_zip)."""
    if not dlc_pkg_abs_paths:
        return
    addon_dir = shadps4_addon_dir(entry)
    title_dir = os.path.join(addon_dir, base_title_id)
    os.makedirs(title_dir, exist_ok=True)
    for pkg_path in dlc_pkg_abs_paths:
        out_dir = os.path.join(title_dir, os.path.splitext(os.path.basename(pkg_path))[0])
        if os.path.isfile(os.path.join(out_dir, "sce_sys", "param.sfo")):
            continue
        _run_pkgextract(pkg_path, out_dir)


def uninstall_shadps4_dlc(entry, base_title_id, removed_pkg_abs_paths):
    """The counterpart to install_shadps4_dlc: deletes the addcont
    extraction folder for a DLC .pkg that used to be in the DLC+Updates
    picker's own list but was just removed via its X button (see
    selfsteam_server.py's Create-time PS4 branch, which diffs the
    picker's current submission against shadps4_registered_dlc_and_
    updates' own previously-recorded list to find these). Safe to do
    outright -- unlike an update merge, DLC's own addcont install is a
    fully self-contained folder shadPS4 only scans at boot, so deleting
    it is a clean, complete removal with nothing left half-applied.
    update rows are never passed here -- see install_shadps4_update's
    own docstring on why an already-merged update isn't undone the same
    way."""
    if not removed_pkg_abs_paths:
        return
    addon_dir = shadps4_addon_dir(entry)
    for pkg_path in removed_pkg_abs_paths:
        out_dir = os.path.join(addon_dir, base_title_id, os.path.splitext(os.path.basename(pkg_path))[0])
        shutil.rmtree(out_dir, ignore_errors=True)


def _psf_version_tuple(version_str):
    # "01.09" -> (1, 9), for comparing two APP_VER strings numerically
    # rather than as text (plain string comparison would put "01.10"
    # before "01.9"). Tolerant of a missing/malformed value -- neither a
    # base install nor an update .pkg is ever guaranteed to have one.
    if not version_str:
        return (0,)
    try:
        return tuple(int(p) for p in str(version_str).split("."))
    except ValueError:
        return (0,)


def _shadps4_update_backup_dir(base_title_id):
    return _xdg_data_dir("selfsteam", "shadps4-update-backups", base_title_id)


def _backup_before_overlay(source_dir, dest_dir, backup_dir):
    """Copies every file source_dir is about to overlay onto dest_dir
    into backup_dir first, preserving relative paths -- the exact by-
    hand process confirmed live against a real Bloodborne v1.09 patch
    before this was ever automated (back up the ~400 files about to be
    touched, merge, then keep the backup around in case something needs
    undoing). A fresh backup replaces whatever backup_dir already held:
    only the most recent pre-merge state is ever meaningful to restore
    to -- once a newer update has applied cleanly on top, there's no
    reason to keep an older snapshot around too. Only files dest_dir
    actually already has get backed up (a file the update introduces
    for the first time has nothing to restore back to)."""
    if os.path.isdir(backup_dir):
        shutil.rmtree(backup_dir)
    for root, _dirs, files in os.walk(source_dir):
        rel_root = os.path.relpath(root, source_dir)
        for fname in files:
            rel_path = fname if rel_root == "." else os.path.join(rel_root, fname)
            dest_file = os.path.join(dest_dir, rel_path)
            if not os.path.isfile(dest_file):
                continue
            backup_file = os.path.join(backup_dir, rel_path)
            os.makedirs(os.path.dirname(backup_file), exist_ok=True)
            shutil.copy2(dest_file, backup_file)


def install_shadps4_update(base_eboot_path, update_pkg_abs_path):
    """Merges a real PS4 incremental-update .pkg (PARAM.SFO CATEGORY
    "gp") onto an already-extracted base game install. Unlike DLC
    (CATEGORY "ac", which shadPS4 itself scans from a separate addcont
    directory -- see install_shadps4_dlc), an update .pkg has no
    directory of its own shadPS4 scans for: it's the base game's own
    patch, same TITLE_ID, carrying a version-bumped eboot.bin plus a
    partial set of replacement dvdroot_ps4/sce_sys files meant to
    overlay directly on top of the base install. Confirmed live against
    a real Bloodborne v1.09 patch (extracted, then every one of its 440
    files copied over the matching path under the base game's own
    directory) -- boots cleanly afterward, real asset streaming, no
    crashes, PARAM.SFO's own APP_VER correctly reporting "01.09".

    Backs up every file about to be overwritten (see
    _backup_before_overlay) before merging -- this is what makes a full
    reset_shadps4_game_data possible later, and is otherwise the only
    safety net here: removing this update from the DLC+Updates picker
    does NOT itself restore these files (see _em_dlc_classify_ps4's own
    reasoning on why an update's already-merged content isn't unmerged
    that way -- selectively reverting *some* files out of a live install
    that real gameplay may have since touched elsewhere is exactly the
    kind of partial, easy-to-get-subtly-wrong operation not worth
    trusting blindly). The backup exists so a full, clean revert is
    still possible by deleting and re-adding the shortcut instead (see
    reset_shadps4_game_data).

    Skipped if the base install's own PARAM.SFO already reports an
    APP_VER at least as new as this update's -- same "cheap once
    already done" convention as install_bios_slot/install_keys, and
    also the right call on a re-Create/Edit that still has an older
    update file sitting in its own DLC+Updates list: redoing a several-
    hundred-file copy every single save would be wasted work, and
    blindly re-applying an older pick over a newer already-applied one
    would be a real downgrade, not a no-op."""
    base_dir = os.path.dirname(base_eboot_path)
    base_sfo_path = os.path.join(base_dir, "sce_sys", "param.sfo")
    update_meta = read_ps4_pkg_metadata(update_pkg_abs_path)
    update_ver = _psf_version_tuple(update_meta.get("APP_VER"))
    base_title_id = None
    if os.path.isfile(base_sfo_path):
        base_meta = _parse_psf(base_sfo_path)
        current_ver = _psf_version_tuple(base_meta.get("APP_VER"))
        if current_ver >= update_ver:
            return
        base_title_id = base_meta.get("TITLE_ID")
    with tempfile.TemporaryDirectory(dir=_shadps4_pkg_dir()) as staging_dir:
        out_dir = os.path.join(staging_dir, "update")
        _returncode, stderr = _run_pkgextract(update_pkg_abs_path, out_dir)
        if not os.path.isfile(os.path.join(out_dir, "eboot.bin")):
            raise RuntimeError(f"PS4 update extraction failed: {stderr or 'no eboot.bin in extracted output'}")
        if base_title_id:
            _backup_before_overlay(out_dir, base_dir, _shadps4_update_backup_dir(base_title_id))
        shutil.copytree(out_dir, base_dir, dirs_exist_ok=True)


def _shadps4_dlc_manifest_path():
    return _xdg_data_dir("selfsteam", "shadps4-dlc-manifest.json")


def _load_shadps4_dlc_manifest():
    path = _shadps4_dlc_manifest_path()
    if not os.path.isfile(path):
        return {}
    try:
        with open(path) as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return {}


def _save_shadps4_dlc_manifest(manifest):
    path = _shadps4_dlc_manifest_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        json.dump(manifest, f)


def set_shadps4_dlc_paths(base_title_id, pkg_abs_paths):
    """Replaces (not merges) the recorded original .pkg paths for this
    base game -- purely so a later Edit can show them again (see
    selfsteam_server.py's _em_dlc_seed_state). shadPS4 itself never
    needs this: its own addcont dir only ever keeps install_shadps4_
    dlc's *extracted* output, and install_shadps4_update merges an
    update straight onto the base game's own directory, so neither
    leaves anything behind pointing back at the original .pkg the way
    Ryubing's dlc.json or Eden's directory scan do. Replace, not
    append-and-dedup, on purpose: the caller always passes the DLC+
    Updates picker's own full current list, so a file no longer in it
    (removed via the picker's own X button) needs to actually stop
    being remembered too -- an additive-only version of this would
    have made every "removal" purely cosmetic, reappearing on the very
    next Edit."""
    manifest = _load_shadps4_dlc_manifest()
    if pkg_abs_paths:
        manifest[base_title_id] = list(dict.fromkeys(pkg_abs_paths))
    elif base_title_id in manifest:
        del manifest[base_title_id]
    else:
        return
    _save_shadps4_dlc_manifest(manifest)


def shadps4_registered_dlc_and_updates(base_title_id):
    """The original .pkg paths previously recorded for this base game
    via set_shadps4_dlc_paths -- may include paths that have since
    moved/been deleted, same as every other *_registered_dlc_and_updates/
    *_external_content_files seed source; callers already filter those
    out (see _em_dlc_seed_state)."""
    return _load_shadps4_dlc_manifest().get(base_title_id, [])


def reset_shadps4_game_data(entry, base_title_id):
    """Full reset of everything SelfSteam itself installed for this PS4
    game: the base game's own extraction (including any update merged
    onto it -- see install_shadps4_update), its DLC addcont folder, its
    update-merge backup, and its own entry in the DLC+Updates manifest.
    Meant to be called when a shadPS4 shortcut is removed, so re-adding
    the same base .pkg later gets a genuinely fresh extraction instead
    of the same (possibly patched) one left behind -- confirmed as the
    only real way to fully undo an applied update, since there's no
    reliable way to selectively "unmerge" specific files back out of a
    live install otherwise (see install_shadps4_update's own docstring).

    Never touches shadPS4's own save data -- confirmed live (a real
    Bloodborne save under shadPS4's Flatpak data dir) that it lives
    entirely separately, at home/<user>/savedata/<save dir id>/ under
    shadPS4's own data directory, nowhere near either the addcont
    folder or SelfSteam's own extraction cache this function touches."""
    # Base extraction (and anything merged onto it) -- _shadps4_pkg_dir()
    # subfolders are named after the original pkg's own filename, not
    # its title ID, so this has to open each one's own param.sfo to find
    # the right folder rather than compute its path directly.
    pkg_dir = _shadps4_pkg_dir()
    if os.path.isdir(pkg_dir):
        for name in os.listdir(pkg_dir):
            sfo_path = os.path.join(pkg_dir, name, "sce_sys", "param.sfo")
            if not os.path.isfile(sfo_path):
                continue
            try:
                title_id = _parse_psf(sfo_path).get("TITLE_ID")
            except Exception:  # noqa: BLE001 -- a corrupt/partial param.sfo just isn't a real match either way
                continue
            if title_id == base_title_id:
                shutil.rmtree(os.path.join(pkg_dir, name), ignore_errors=True)

    shutil.rmtree(os.path.join(shadps4_addon_dir(entry), base_title_id), ignore_errors=True)
    shutil.rmtree(_shadps4_update_backup_dir(base_title_id), ignore_errors=True)
    set_shadps4_dlc_paths(base_title_id, [])


def shadps4_pkg_extraction_needed(romfile):
    """True if Create would actually run extract_shadps4_pkg's own
    extraction step for this romfile -- lets the UI show "Extracting
    PKG" ahead of time (a real, sometimes-multi-minute blocking wait
    for a large game) without duplicating extract_shadps4_pkg's own
    eboot.bin-already-there short-circuit logic here."""
    if not romfile.lower().endswith(".pkg"):
        return False
    out_dir = os.path.join(_shadps4_pkg_dir(), os.path.splitext(os.path.basename(romfile))[0])
    return not os.path.isfile(os.path.join(out_dir, "eboot.bin"))


def _rpcs3_args(romfile):
    # --no-gui --fullscreen plus a bare positional romfile -- confirmed
    # real via RPCS3's own source (rpcs3/rpcs3.cpp: arg_no_gui/
    # arg_fullscreen QCommandLineOptions, "fullscreen ... Only used when
    # no-gui is set"; positionalArguments()[0] becomes the boot path).
    return ["--no-gui", "--fullscreen", shlex.quote(romfile)]


def _rpcs3_dev_flash_dir(entry):
    # $(EmulatorDir)dev_flash/ where EmulatorDir defaults to
    # fs::get_config_dir() -- confirmed via source (Emu/vfs_config.h,
    # Utilities/File.cpp's Linux branch: $XDG_CONFIG_HOME/rpcs3/, i.e.
    # ~/.var/app/<id>/config/rpcs3/ under Flatpak).
    return _flatpak_config_dir(entry["app_id"], "rpcs3", "dev_flash")


def _rpcs3_firmware_marker_path(entry):
    # Sibling of dev_flash itself, not inside it -- dev_flash is RPCS3's
    # own real, entirely-managed content, not somewhere this app should
    # be leaving extra files it might trip over.
    return os.path.join(os.path.dirname(_rpcs3_dev_flash_dir(entry)), ".selfsteam-firmware-source")


def rpcs3_firmware_installed(entry, slot_prefix):
    # vsh/etc/version.txt only exists once a real firmware install has
    # actually completed -- confirmed via source (util/sysinfo.cpp's
    # get_firmware_version(), the same file RPCS3 itself reads to know
    # its own installed firmware version).
    version_path = os.path.join(_rpcs3_dev_flash_dir(entry), "vsh", "etc", "version.txt")
    if not os.path.isfile(version_path):
        return None
    return _read_source_filename_marker(_rpcs3_firmware_marker_path(entry)) or "firmware installed"


# RPCS3's own fixed window titles for this whole flow, in the order
# they actually appear -- confirmed live (2026-08-25), not documented
# anywhere in its own source/docs, so these could in principle drift if
# a future RPCS3 release renames any of them (the foregrounding below
# would then just silently no-op for that step, same as any other
# "window not found" case -- not fatal, just back to invisible). Three
# separate windows, not one: "Welcome to RPCS3" is its first-run wizard
# (Quickstart guide/Show at startup checkboxes, Continue); once that's
# dismissed, "RPCS3 Firmware Installer" actually runs the install; once
# that finishes, a third, much smaller "Success!" window confirms it.
# Each one was a real, separate gap from the previous ones' own
# foregrounding fix -- a single one-time check at launch never looked
# for anything past whatever it first found, leaving every later window
# in the sequence just as invisible as the very first bug this was
# written to fix.
_RPCS3_INSTALLFW_WINDOW_TITLES = ["Welcome to RPCS3", "RPCS3 Firmware Installer", "Success!"]
_RPCS3_SUCCESS_WINDOW_TITLE = "Success!"

# Fully automates both real dialogs in the flow (nothing needs sending
# to "Success!" -- its mere appearance is the completion signal
# is_done already watches for) -- confirmed live (2026-08-25) on a
# real Steam Machine, both individually and back-to-back start to
# finish:
#   "Welcome to RPCS3": real gamepad button presses did nothing at all
#     on this window (gamescope apparently doesn't route them to
#     whatever it considers "active" the way it does for keyboard
#     input here), but this exact Tab/Space sequence reliably dismisses
#     it -- its own checkboxes already default to the wanted state
#     ("I have read the Quickstart guide" checked, "Show at startup"
#     unchecked), so nothing needs toggling, just landing on and
#     activating "Continue". Window closes partway through once that
#     fires -- see send_keys' own docstring on why the remaining
#     harmless X errors from that are expected, not a bug.
#   "RPCS3 Firmware Installer": alt+y is Qt's own standard accelerator
#     for a message box's "Yes" button -- confirmed instant.
_RPCS3_INSTALLFW_AUTO_KEYS = {
    "Welcome to RPCS3": [
        "Tab", "Tab", "Tab", "Tab", "space", "Tab", "space", "Tab", "Tab", "Tab", "Tab", "space",
    ],
    "RPCS3 Firmware Installer": ["alt+y"],
}


def install_rpcs3_firmware(entry, slot_prefix, file_path):
    """Firmware install isn't a plain file copy the way keys/BIOS are
    elsewhere in this module -- a PS3 PUP is a signed, encrypted
    package RPCS3 has to decrypt and unpack itself, no shortcut around
    that. RPCS3's own --installfw <path> flag does exactly this
    (confirmed via source: rpcs3.cpp calls main_window::InstallPup for
    it) -- run for real here rather than reimplementing PUP decryption
    ourselves. Real caveat, not swept under the rug: --installfw can't
    run in --no-gui mode (confirmed via source: report_fatal_error
    otherwise), so this genuinely pops up RPCS3's own install dialogs
    rather than staying silent.

    Completion is detected by the "Success!" window actually appearing
    on screen, NOT by polling for the real firmware version file this
    same install writes (rpcs3_firmware_installed) -- confirmed live
    (2026-08-25, real Steam Machine) that this file gets written
    *before* all of the firmware's actual content finishes extracting,
    so an earlier version of this function that treated the file's
    mere existence as "done" and killed RPCS3 right then left a real,
    genuinely invalid, partially-installed firmware behind (RPCS3's own
    log: "PS3 firmware is not installed or the installed firmware is
    invalid" on the very next game launch, despite the version file
    being right there). "Success!" is RPCS3's own explicit, final
    confirmation that the whole install actually finished -- killing it
    the moment that appears (not waiting for it to be dismissed) is
    safe precisely because RPCS3 itself doesn't show it until there's
    nothing left to do.

    Also not just waiting for the process to exit on its own -- RPCS3
    keeps its full main window open indefinitely once a firmware
    install finishes, rather than quitting, so that approach hung
    forever with nothing left for anyone to click even once the
    install had genuinely (and, before this fix, sometimes only
    partially) succeeded. RPCS3 is killed outright (flatpak kill, not
    a plain terminate() -- see gamescope_splash.
    launch_foregrounded_until's own docstring on why) once "Success!"
    is seen, since there's nothing left for it to do and leaving it
    running only blocks whatever queued behind this call (the actual
    shortcut creation).

    On a gamescope session, each dialog in the install flow
    ("Welcome to RPCS3", then "RPCS3 Firmware Installer", then
    "Success!") is foregrounded the same way auth_display.py's own
    pairing screen is (gamescope never auto-focuses a new X11 client
    the way a normal WM would) -- confirmed live as a real, separate
    bug from the auth screen's own crash: each one opened and
    genuinely sat there waiting for a click, just invisible behind
    Steam's own UI, which from the web UI's own perspective looked
    identical to the install being stuck forever (see
    _RPCS3_INSTALLFW_WINDOW_TITLES' own comment). The first two are
    then fully automated too (see _RPCS3_INSTALLFW_AUTO_KEYS' own
    comment) -- confirmed live nobody needs to touch a controller,
    keyboard, or mouse at all for a fresh RPCS3 firmware install to go
    from launch to a real, valid, fully-extracted firmware on disk.
    Plain desktop sessions skip both the foregrounding (a real WM
    already handles focus) and the auto-keys (a human can just click
    normally there) but still poll for the same completion condition."""
    flatpak = host_exec.which("flatpak")
    argv = host_exec.wrap([flatpak, "run", entry["app_id"], "--installfw", file_path])
    is_done = lambda: gamescope_splash.window_exists(_RPCS3_SUCCESS_WINDOW_TITLE)
    if steamos_session.is_gamescope_session():
        proc = gamescope_splash.launch_foregrounded_until(
            argv, _RPCS3_INSTALLFW_WINDOW_TITLES, is_done, auto_keys=_RPCS3_INSTALLFW_AUTO_KEYS,
        )
    else:
        proc = subprocess.Popen(argv)
        while not is_done() and proc.poll() is None:
            time.sleep(1)
    # Captured before the kill below -- "Success!" is RPCS3's own
    # window, so it vanishes the instant RPCS3 itself is killed, and
    # checking is_done() again afterward would always read as false.
    succeeded = is_done()
    if proc.poll() is None:
        subprocess.run(host_exec.wrap(["flatpak", "kill", entry["app_id"]]))
    if succeeded:
        _write_source_filename_marker(_rpcs3_firmware_marker_path(entry), file_path)


def _xenia_canary_args(romfile):
    # --fullscreen=true plus a bare positional romfile -- confirmed real
    # via xenia-canary's own source (src/xenia/app/emulator_window.cc:
    # DEFINE_bool(fullscreen, false, "Whether to launch the emulator in
    # fullscreen.", "Display") is a real cvar, overridable on the
    # command line the same way its own wiki documents
    # "xenia.exe path/to/game/default.xex --vsync=false" -- and that
    # same wiki page confirms the game path itself comes before any
    # flags as a bare positional argument).
    return [shlex.quote(romfile), "--fullscreen=true"]


def _vita3k_args(romfile):
    # --fullscreen,-F plus a positional content-path, both confirmed
    # real via Vita3K's own source (vita3k/config/src/config.cpp's
    # CLI11 setup: "content-path" is a positional option taking ".vpk/
    # .zip extension or folder of content to install & run",
    # "--fullscreen,-F" is a flag).
    return ["--fullscreen", shlex.quote(romfile)]


def _vita3k_fs_dir():
    # $XDG_DATA_HOME/Vita3K/Vita3K -- confirmed via Vita3K's own docs
    # (follows the XDG Base Directory spec; vita_fs defaults to
    # ~/.local/share/Vita3K/Vita3K on Linux).
    return _xdg_data_dir("Vita3K", "Vita3K")


def _vita3k_firmware_marker_path(slot_prefix):
    suffix = "-bios2" if slot_prefix == "bios2" else ""
    return os.path.join(_vita3k_fs_dir(), f".selfsteam-firmware-source{suffix}")


def vita3k_firmware_installed(entry, slot_prefix):
    # vs0/ is the Vita OS system partition -- only populated once a real
    # firmware .pup has actually been installed, same "real content
    # exists" check RPCS3's own firmware-installed check uses (though
    # unlike RPCS3, no single sentinel file with a version string inside
    # it is confirmed here, so this only reports a count, not a real
    # version number, as a fallback for firmware installed before the
    # marker below existed). sa0/ is the separate font-package partition
    # (see the Vita3K EMULATORS entry's own comment on bios2) -- checked
    # the same way, independently of vs0/, matching Vita3K's own source
    # (app.cpp's get_firmware_state checks each partition separately).
    subdir = "sa0" if slot_prefix == "bios2" else "vs0"
    label = "font package" if slot_prefix == "bios2" else "firmware"
    part_dir = os.path.join(_vita3k_fs_dir(), subdir)
    if not os.path.isdir(part_dir):
        return None
    count = len(os.listdir(part_dir))
    if not count:
        return None
    return _read_source_filename_marker(_vita3k_firmware_marker_path(slot_prefix)) or f"{label} ({count} items)"


def install_vita3k_firmware(entry, slot_prefix, file_path):
    """Unlike RPCS3, Vita3K has a real CLI flag for this --
    "--firmware <path>" (confirmed via source: config.cpp's own
    --firmware option feeds command_line.pup_path, which main.cpp
    checks for and calls install_pup() with, logging progress via a
    callback -- not gated behind opening a GUI dialog first the way
    RPCS3's --installfw is). Still a real, separate binary launch that
    blocks until it's done, same shape as RPCS3's own install call.
    Shared verbatim by both bios_slots ("bios" and "bios2") -- Vita3K's
    own install_pup() extracts whichever of vs0/sa0 the given PUP file
    actually contains (see pup.cpp), so a main-firmware PUP and a
    font-pack PUP both just go through --firmware, only the file
    differs."""
    path = _binary_path("Vita3K", EMULATORS["Vita3K"])
    subprocess.run(host_exec.wrap([path, "--firmware", file_path]))
    _write_source_filename_marker(_vita3k_firmware_marker_path(slot_prefix), file_path)


def install_vita3k_pkg(pkg_path, zrif):
    """Installs a .pkg via Vita3K's own --pkg/--zrif CLI flags (confirmed
    real via source: config.cpp's command-line handler calls
    install_pkg(pkg_path, pref_path, zrif) directly and returns
    QuitRequested -- genuinely headless like the firmware install
    above, unlike RPCS3's own --installfw which refuses to run at all
    without a GUI). --pkg only installs; it never launches, and the
    later launch needs a different flag entirely (--installed-path,
    the installed title's own folder name under ux0/app/, confirmed
    via source: CLI11's own IsMember check validates it against
    exactly that directory listing) -- Vita3K's CLI doesn't print or
    return that id anywhere, so this diffs ux0/app/ before and after
    the install to find it. Raises RuntimeError if no new title shows
    up (a bad zrif/pkg pair just fails the install silently from the
    CLI's own point of view, no distinct error exit code to check
    instead).

    Vita3K's own --pkg argument parsing silently truncates the path at
    its first space character -- confirmed live (2026-08-23) even when
    the full path is passed as a single, already-split argv element
    (no shell re-parsing involved), so this isn't a quoting issue on
    our end. Uploaded ROM filenames routinely contain spaces, so this
    hard-links pkg_path to a space-free scratch path first (same
    filesystem as the uploads dir, so a hard link is instant and free,
    unlike a real copy of a multi-GB file) and installs from that
    instead."""
    path = _binary_path("Vita3K", EMULATORS["Vita3K"])
    app_dir = os.path.join(_vita3k_fs_dir(), "ux0", "app")
    before = set(os.listdir(app_dir)) if os.path.isdir(app_dir) else set()
    scratch_path = os.path.join(tempfile.gettempdir(), f"selfsteam-vita3k-pkg-{uuid.uuid4().hex}.pkg")
    try:
        os.link(pkg_path, scratch_path)
    except OSError:
        shutil.copyfile(pkg_path, scratch_path)
    try:
        subprocess.run(host_exec.wrap([path, "--pkg", scratch_path, "--zrif", zrif]))
    finally:
        os.remove(scratch_path)
    after = set(os.listdir(app_dir)) if os.path.isdir(app_dir) else set()
    new_ids = after - before
    if not new_ids:
        raise RuntimeError("Vita3K didn't install anything -- check the pkg file and zRIF key and try again")
    return sorted(new_ids)[0]


def _xdg_data_dir(*parts):
    # Eden runs as a plain AppImage on the host, not inside a Flatpak
    # sandbox -- no ~/.var/app/<id> redirect the way _flatpak_data_dir
    # gives every other emulator here, just real $XDG_DATA_HOME (falling
    # back to ~/.local/share per the XDG basedir spec's own default,
    # same fallback Eden's own GetDataDirectory() uses).
    #
    # NOT os.environ.get("XDG_DATA_HOME") -- confirmed live (2026-08-23)
    # Flatpak automatically redirects that env var to SelfSteam's own
    # private ~/.var/app/<selfsteam-app-id>/data when SelfSteam itself
    # is running sandboxed, which is nowhere the real, unsandboxed Eden
    # AppImage would ever look. $HOME itself isn't redirected the same
    # way (confirmed live: os.path.expanduser("~") still resolves to
    # the real host home even inside the sandbox), so anchoring on that
    # instead reaches Eden's real data dir every time, sandboxed or
    # not -- this was a real bug, not a hardening measure: keys/
    # firmware installs for every AppImage-based emulator here were
    # silently landing in SelfSteam's own isolated sandbox storage
    # instead of where the actual unsandboxed emulator process reads
    # from, the whole time SelfSteam itself has been a packaged
    # Flatpak.
    base = os.path.expanduser("~/.local/share")
    return os.path.join(base, *parts)


def _eden_args(romfile):
    # -f (fullscreen) and -g <path> (launch game at path), both
    # confirmed real via Eden's own source (src/yuzu/main_window.cpp's
    # command-line arg loop -- inherited near-verbatim from yuzu, which
    # this is forked from).
    return ["-f", "-g", shlex.quote(romfile)]


def _xdg_config_dir(*parts):
    # Same real-host-path reasoning as _xdg_data_dir's own comment --
    # not os.environ.get("XDG_CONFIG_HOME"), confirmed live (2026-08-23)
    # to be Flatpak's own sandbox redirect to SelfSteam's private config
    # dir, not the real ~/.config the AppImage-based Ryujinx builds
    # (running unsandboxed) actually read from. This was the real,
    # confirmed cause of an AppImage Ryujinx build still asking for
    # firmware after SelfSteam reported it as installed -- the install
    # itself was silently landing in SelfSteam's own sandbox storage,
    # never reaching ~/.config/Ryujinx at all.
    base = os.path.expanduser("~/.config")
    return os.path.join(base, *parts)


EMULATORS = {
    "Dolphin": {
        "install_type": "flathub",
        "app_id": "org.DolphinEmu.dolphin-emu",
        "consoles": "Nintendo GameCube / Wii",
        "needs_bios": False,
        "needs_keys": False,
        "needs_firmware": False,
        "args": _dolphin_args,
        "configure_game_dir": _dolphin_configure_game_dir,
    },
    WHEEL_WIZARD_NAME: {
        "install_type": "flathub",
        "app_id": WHEEL_WIZARD_APP_ID,
        "consoles": "Load your Mario Kart Wii backup file for Mario Kart Retro Rewind shortcut",
        "needs_bios": False,
        "needs_keys": False,
        "needs_firmware": False,
        "args": _wheelwizard_args,
        "display_name": WHEEL_WIZARD_NAME,
    },
    EDEN_FLATHUB_NAME: {
        "install_type": "flathub",
        "app_id": EDEN_FLATHUB_APP_ID,
        "consoles": "Nintendo Switch",
        "needs_bios": False,
        "needs_keys": True,
        # Same as the AppImage variants: not confirmed to hard-require a
        # firmware install to boot at all, so not asserted either way.
        "needs_firmware": False,
        "args": _eden_args,
        "keys_installed": _switch_keys_installed,
        "install_keys": _switch_install_keys,
        "keys_tooltip": "Pick prod.keys -- if title.keys is sitting in the same folder, it'll be picked up automatically too.",
        # Confirmed by reading its own Flathub manifest (flathub/
        # dev.eden_emu.eden): its finish-args grant sockets, dri/input
        # devices and network, and exactly one filesystem entry -- a
        # read-only Discord socket path. No home, no host. So like
        # gopher64 (see grant_permissions' own docstring) it cannot read
        # a ROM from anywhere outside its sandbox until this is granted,
        # and the same applies to the DLC/updates directory SelfSteam
        # registers for it (see install_eden_dlc_and_updates).
        "grant_permissions": ["--filesystem=host:ro"],
    },
    "Ryubing": {
        "install_type": "flathub",
        "app_id": "io.github.ryubing.Ryujinx",
        "consoles": "Nintendo Switch",
        "needs_bios": False,
        "needs_keys": True,
        "needs_firmware": True,
        "args": _ryubing_args,
        "configure_game_dir": _ryubing_configure_game_dir,
        "keys_installed": _switch_keys_installed,
        "install_keys": _switch_install_keys,
        "keys_tooltip": "Pick prod.keys -- if title.keys is sitting in the same folder, it'll be picked up automatically too.",
    },
    "Cemu": {
        "install_type": "flathub",
        "app_id": "info.cemu.Cemu",
        "consoles": "Nintendo Wii U",
        # No traditional BIOS and no separate firmware dump needed --
        # unlike Ryubing/Switch, Cemu boots and runs games without any
        # official Wii U system files at all. keys.txt is needed for
        # most real commercial dumps (WUD/WUX are typically encrypted),
        # but is a single small text file, not a firmware install.
        "needs_bios": False,
        "needs_keys": True,
        "needs_firmware": False,
        "args": _cemu_args,
        "configure_game_dir": _cemu_configure_game_dir,
        "keys_installed": _cemu_keys_installed,
        "install_keys": _cemu_install_keys,
        "keys_tooltip": "Pick your keys.txt -- most real Wii U game dumps (WUD/WUX) are encrypted and need this to decrypt.",
    },
    "Flycast": {
        "install_type": "flathub",
        "app_id": "org.flycast.Flycast",
        "consoles": "Sega Dreamcast",
        # No BIOS gate -- confirmed via Flycast's own man page: "The
        # Dreamcast BIOS isn't needed in most cases but is recommended."
        # Genuinely optional (unlike Ryubing/Cemu's keys), same category
        # as Dolphin's own built-in GameCube/Wii IPL HLE, so this
        # doesn't block Create the way needs_bios=True would.
        "needs_bios": False,
        "needs_keys": False,
        "needs_firmware": False,
        "args": _flycast_args,
        "configure_game_dir": _flycast_configure_game_dir,
        "configure_renderer": _flycast_configure_vulkan,
    },
    "gopher64": {
        "install_type": "flathub",
        "app_id": "io.github.gopher64.gopher64",
        "consoles": "Nintendo 64",
        # No BIOS/PIF ROM needed -- N64 emulators HLE-emulate the boot
        # ROM's function (same reason retroarch_cores.py's own N64
        # console entry, mupen64plus_next, needs_bios=False too), and
        # gopher64's own README makes no mention of one at all.
        "needs_bios": False,
        "needs_keys": False,
        "needs_firmware": False,
        "args": _gopher64_args,
        # Confirmed live (see grant_permissions' own docstring): unlike
        # every other emulator here, gopher64's own Flathub manifest
        # grants zero filesystem access, so it can't read a ROM from
        # anywhere outside its own sandbox at all until this is granted.
        "grant_permissions": ["--filesystem=host:ro"],
    },
    "Rosalie's Mupen GUI": {
        "install_type": "flathub",
        "app_id": "com.github.Rosalie241.RMG",
        "consoles": "Nintendo 64",
        # Same reasoning as gopher64/mupen64plus_next -- N64 emulators
        # HLE-emulate the PIF boot ROM's function, no real BIOS dump
        # needed.
        "needs_bios": False,
        "needs_keys": False,
        "needs_firmware": False,
        "args": _rmg_args,
        # Confirmed via its own Flathub manifest: same gap as gopher64,
        # zero general filesystem access (only its own
        # xdg-pictures/RMG:rw screenshot folder is granted), so a ROM
        # picked from anywhere else crashes the same way until this is
        # granted.
        "grant_permissions": ["--filesystem=host:ro"],
    },
    "M64Py": {
        "install_type": "flathub",
        "app_id": "net.sourceforge.m64py.M64Py",
        "consoles": "Nintendo 64",
        "needs_bios": False,
        "needs_keys": False,
        "needs_firmware": False,
        "args": _m64py_args,
        "bootstrap_config": _m64py_configure_fullscreen,
        # Confirmed via its own Flathub manifest: same gap as gopher64/
        # RMG, zero filesystem access granted at all (only ipc/device/
        # pulseaudio/x11/wayland sockets), so a ROM picked from anywhere
        # crashes the same way until this is granted.
        "grant_permissions": ["--filesystem=host:ro"],
    },
    "melonDS": {
        "install_type": "flathub",
        "app_id": "net.kuribo64.melonDS",
        "consoles": "Nintendo DS",
        # Confirmed via source (Config.cpp): ExternalBIOSEnable defaults
        # to false -- melonDS's own built-in HLE BIOS is what a fresh
        # install actually boots with, same category as Dolphin's own
        # GameCube IPL HLE. Real BIOS/firmware dumps are an optional
        # accuracy upgrade the user can add later via melonDS's own
        # settings, not something Create needs to gate on.
        "needs_bios": False,
        "needs_keys": False,
        "needs_firmware": False,
        "args": _melonds_args,
        # Its own Flathub manifest only grants --filesystem=home, not
        # host -- upgraded to host:ro so a ROM picked from outside home
        # (the file picker's root was widened to the real filesystem
        # root) doesn't hit the same NotFound crash gopher64/RMG/M64Py
        # did before they got this same fix.
        "grant_permissions": ["--filesystem=host:ro"],
    },
    "xemu": {
        "install_type": "flathub",
        "app_id": "app.xemu.xemu",
        "consoles": "Original Xbox",
        # Original Xbox emulation has no HLE fallback -- confirmed via
        # xemu's own required-files docs and config_spec.yml, [sys.files]
        # requires a real MCPX bootrom, Xbox BIOS (flashrom), and a hard
        # disk image, no toggle anywhere to run without them (EEPROM is
        # the one exception -- see XEMU_BIOS_SLOTS' own comment). Four
        # separate files, not one, so needs_bios/bios_slots both point
        # at XEMU_BIOS_SLOTS rather than the single-file bios picker
        # every other emulator here uses.
        "needs_bios": True,
        "bios_slots": XEMU_BIOS_SLOTS,
        "bios_slot_installed": xemu_bios_slot_installed,
        "install_bios_slot": install_xemu_bios_slot,
        # xemu provides its own free, legal, copyright-clean HDD image
        # (an unsigned dashboard with no official Xbox software on it) --
        # same "here's where to legally get this" pattern as PS3/Vita's
        # own bios_slot_links, just linking xemu's own docs instead of
        # Sony's.
        "bios_slot_links": {"bios3": ("https://xemu.app/docs/required-files/", "Download from xemu")},
        "needs_keys": False,
        "needs_firmware": False,
        "args": _xemu_args,
        "configure_renderer": _xemu_configure_vulkan,
        # xemu's own Flathub manifest ships --filesystem=host:ro, which
        # is fine for the ROM/bootrom/flashrom/eeprom files (xemu only
        # ever reads those) but NOT for the hard disk image -- xemu
        # writes real save/partition data to it at runtime. Confirmed
        # live (2026-08-21): a real game failed with xemu's own
        # "could not open [...] read only filesystem" error against the
        # qcow2 HDD image with only host:ro granted; upgrading to a real
        # read-write --filesystem=host (verified live: a direct write-
        # mode open of the same qcow2 file from inside xemu's own
        # sandbox succeeds after this) fixes it.
        "grant_permissions": ["--filesystem=host"],
    },
    "PCSX2": {
        "install_type": "flathub",
        "app_id": "net.pcsx2.PCSX2",
        "consoles": "PlayStation 2",
        # PS2 emulation has no HLE fallback either -- confirmed via
        # source (Pcsx2Config.cpp expects a real BIOS file matched
        # against its own bios/ folder, no toggle to skip it). Single
        # slot (unlike xemu's three), but still routed through
        # bios_slots rather than the bare needs_bios flag so it
        # actually gets installed -- see install_pcsx2_bios_slot's own
        # docstring for why PCSX2 needs a real copy, not just a
        # referenced path the way xemu's does.
        "needs_bios": True,
        "bios_slots": [("bios", "Select BIOS", "BIOS")],
        "bios_slot_installed": pcsx2_bios_slot_installed,
        "install_bios_slot": install_pcsx2_bios_slot,
        "needs_keys": False,
        "needs_firmware": False,
        "args": _pcsx2_args,
        # Confirmed live on X1 (not just from the manifest, which was
        # misread earlier as already granting this): PCSX2's real
        # Flathub manifest grants NO general filesystem access at all
        # (`flatpak info --show-permissions` shows only
        # xdg-config/kdeglobals:ro and xdg-run/gamescope-0:ro, no home
        # or host) -- same "file not found" crash class as gopher64/
        # RMG/M64Py before they got this same fix.
        "grant_permissions": ["--filesystem=host:ro"],
    },
    "DuckStation": {
        "install_type": "binary",
        # Real GitHub, single x64 AppImage per release (also -x64-SSE2/
        # -arm64/-armhf builds for other CPUs, not applicable here) --
        # confirmed live via its own releases API. Ships a rolling
        # "latest" tag rather than numbered releases, same "newest-
        # first list still works the same way" case as Vita3K's own
        # "continuous" tag.
        "release_api": "https://api.github.com/repos/stenzek/duckstation/releases?per_page=1",
        "binary_asset_re": re.compile(r"^DuckStation-x64\.AppImage$"),
        "consoles": "PlayStation",
        # PS1 emulation has no HLE fallback -- confirmed via
        # DuckStation's own README ("A PS1 or PS2 'BIOS' ROM image is
        # required to start the emulator and to play games ... A ROM
        # image is not provided with the emulator for legal reasons").
        # Single slot, same "needs a real copy in its own folder"
        # reasoning as PCSX2's own entry.
        "needs_bios": True,
        "bios_slots": [("bios", "Select BIOS", "BIOS")],
        "bios_slot_installed": duckstation_bios_slot_installed,
        "install_bios_slot": install_duckstation_bios_slot,
        "needs_keys": False,
        "needs_firmware": False,
        "args": _duckstation_args,
        # Skips its own first-run Setup Wizard entirely -- see
        # _duckstation_bootstrap_config's own docstring.
        "bootstrap_config": _duckstation_bootstrap_config,
    },
    "Azahar": {
        "install_type": "flathub",
        "app_id": "org.azahar_emu.Azahar",
        "consoles": "Nintendo 3DS",
        # Citra/Azahar can boot many games without real system files
        # via HLE, same "optional accuracy upgrade, not required to
        # boot" category as Dolphin's GameCube IPL -- unlike PS2/Xbox/
        # PS3, which all hard-require real dumps.
        "needs_bios": False,
        "needs_keys": False,
        "needs_firmware": False,
        "args": _azahar_args,
        # No grant_permissions needed -- confirmed via its own Flathub
        # manifest, it already ships --filesystem=host:ro.
    },
    "RPCS3": {
        "install_type": "flathub",
        "app_id": "net.rpcs3.RPCS3",
        "consoles": "PlayStation 3",
        # PS3 emulation has no HLE fallback -- a real firmware (PUP)
        # install is mandatory. Routed through bios_slots (a single
        # slot) so the label reads "Select PS3 Firmware" rather than
        # the generic "Select BIOS" every needs_bios-only emulator
        # shows -- see install_rpcs3_firmware's own docstring for why
        # this can't be a plain file copy the way PCSX2's is.
        "needs_bios": True,
        "bios_slots": [("bios", "Select PS3 Firmware (PUP)", "firmware")],
        # Sony's own official download for the PUP -- linked directly
        # next to the picker since it's not obtainable any other
        # legitimate way (unlike PS1/PS2 BIOS dumps, which are commonly
        # sourced from a user's own console).
        "bios_slot_links": {"bios": ("https://www.playstation.com/en-gb/support/hardware/ps3/system-software/", "Get it from Sony")},
        "bios_slot_installed": rpcs3_firmware_installed,
        "install_bios_slot": install_rpcs3_firmware,
        "needs_keys": False,
        "needs_firmware": False,
        "args": _rpcs3_args,
        # Upgraded from its own Flathub manifest's --filesystem=home:ro
        # (+/media, /run/media) to host:ro -- same reasoning as
        # melonDS's own fix, the file picker's root was widened to the
        # real filesystem root, not just home/removable-media mounts.
        "grant_permissions": ["--filesystem=host:ro"],
    },
    "PPSSPP": {
        "install_type": "flathub",
        "app_id": "org.ppsspp.PPSSPP",
        "consoles": "PlayStation Portable",
        # PPSSPP's HLE covers PSP system calls without a real firmware
        # dump -- same "not required to boot" category as Azahar/Citra.
        "needs_bios": False,
        "needs_keys": False,
        "needs_firmware": False,
        "args": _ppsspp_args,
        # No grant_permissions needed -- confirmed LIVE via
        # `flatpak info --show-permissions org.ppsspp.PPSSPP` on X1
        # (filesystems=host:ro;xdg-run/gamescope-0:ro), not just read
        # from the manifest text.
    },
    "Play!": {
        "install_type": "flathub",
        "app_id": "org.purei.Play",
        "consoles": "PlayStation 2",
        # Play! ships its own built-in HLE BIOS -- confirmed via its own
        # README: "Play! uses a built-in high-level emulation BIOS.
        # Using an external BIOS file is not necessary or possible."
        # Unlike PCSX2/LRPS2, no real PS2 BIOS dump is needed at all.
        "needs_bios": False,
        "needs_keys": False,
        "needs_firmware": False,
        "args": _play_args,
        "bootstrap_config": _play_bootstrap_config,
        # Confirmed live on X1: its Flathub manifest only grants
        # home:ro (+ /media, /mnt, /run/media, all :ro) -- same gap as
        # melonDS/RPCS3 before their own fixes. Upgraded to host:ro so
        # the widened (real filesystem root) file picker works.
        "grant_permissions": ["--filesystem=host:ro"],
    },
    "shadPS4": {
        "install_type": "flathub",
        "app_id": "net.shadps4.shadPS4",
        "consoles": "PlayStation 4",
        # HLE of the PS4 system libraries -- confirmed via its own
        # README: real firmware .sprx modules are only optional (for
        # better compatibility on games that lean on them), never
        # required to boot, unlike RPCS3's mandatory real PUP.
        "needs_bios": False,
        "needs_keys": False,
        "needs_firmware": False,
        "args": _shadps4_args,
        # Confirmed live on X1: its manifest only grants home (full
        # read-write, not even :ro) + /media, /run/media -- no host:ro.
        # Same gap as melonDS/RPCS3/Play! before their own fixes.
        "grant_permissions": ["--filesystem=host:ro"],
    },
    "BigPEmu": {
        "install_type": "flathub",
        "app_id": "com.richwhitehouse.BigPEmu",
        "consoles": "Atari Jaguar",
        # Standard Jaguar cartridge games boot from their own on-cart
        # code -- no BIOS file is mentioned anywhere in BigPEmu's own
        # user manual (only Jaguar CD titles would need a CD BIOS, not
        # something this catalog entry covers).
        "needs_bios": False,
        "needs_keys": False,
        "needs_firmware": False,
        "args": _bigpemu_args,
        # No grant_permissions needed -- confirmed LIVE via
        # `flatpak info --show-permissions com.richwhitehouse.BigPEmu`
        # on X1 (filesystems=home;host:ro), not just read from the
        # manifest text.
    },
    "Eden (amd64 — Intel/AMD desktop)": {
        "install_type": "binary",
        # Gitea REST API (self-hosted, not GitHub -- Eden's own GitHub
        # mirror is DMCA-blocked by Nintendo as of 2026-02-12, confirmed
        # live via `gh api` returning a 451 with that exact takedown
        # notice). Confirmed reachable directly from X1's own Python
        # (urllib + a User-Agent header) at the time this was added, not
        # just from a browser.
        "release_api": "https://git.eden-emu.dev/api/v1/repos/eden-emu/eden/releases?limit=1",
        # amd64 (Intel/AMD desktop) + PGO build (~10-30% faster per
        # Eden's own release notes, "generally recommended for all
        # users") -- NOT the "legacy" (pre-Ryzen/Haswell), "steamdeck"
        # (Zen 2), "rog-ally"/Zen4, or "aarch64" variants also published
        # in every release, and not the bare .zsync delta-update files
        # sitting alongside each real .AppImage.
        "binary_asset_re": re.compile(r"^Eden-Linux-v[\d.]+-amd64-clang-pgo\.AppImage$"),
        "consoles": "Nintendo Switch",
        "needs_bios": False,
        "needs_keys": True,
        # Unlike Ryubing, not confirmed to hard-require a firmware
        # install to boot at all (yuzu-lineage emulators have
        # historically run many games keys-only, with system services
        # stubbed) -- leaving this False rather than asserting either
        # way without checking Eden's own NAND/firmware directory layout
        # first (it's a different codebase from Ryujinx's own
        # bis/system/Contents convention that install_firmware_zip is
        # built against).
        "needs_firmware": False,
        "args": _eden_args,
        "keys_installed": _switch_keys_installed,
        "install_keys": _switch_install_keys,
        "keys_tooltip": "Pick prod.keys -- if title.keys is sitting in the same folder, it'll be picked up automatically too.",
    },
    "Eden (Legacy amd64 — pre-Ryzen/pre-Haswell CPUs)": {
        "install_type": "binary",
        "release_api": "https://git.eden-emu.dev/api/v1/repos/eden-emu/eden/releases?limit=1",
        # "legacy" target -- pre-Ryzen/pre-Haswell CPUs, per Eden's own
        # release page ("Pre-Ryzen or Haswell CPUs (expect sadness)").
        "binary_asset_re": re.compile(r"^Eden-Linux-v[\d.]+-legacy-clang-pgo\.AppImage$"),
        "consoles": "Nintendo Switch",
        "needs_bios": False,
        "needs_keys": True,
        "needs_firmware": False,
        "args": _eden_args,
        "keys_installed": _switch_keys_installed,
        "install_keys": _switch_install_keys,
        "keys_tooltip": "Pick prod.keys -- if title.keys is sitting in the same folder, it'll be picked up automatically too.",
    },
    "Eden (Zen 2 — Steam Deck)": {
        "install_type": "binary",
        "release_api": "https://git.eden-emu.dev/api/v1/repos/eden-emu/eden/releases?limit=1",
        # "steamdeck" target -- Zen 2, per Eden's own release page.
        "binary_asset_re": re.compile(r"^Eden-Linux-v[\d.]+-steamdeck-clang-pgo\.AppImage$"),
        "consoles": "Nintendo Switch",
        "needs_bios": False,
        "needs_keys": True,
        "needs_firmware": False,
        "args": _eden_args,
        "keys_installed": _switch_keys_installed,
        "install_keys": _switch_install_keys,
        "keys_tooltip": "Pick prod.keys -- if title.keys is sitting in the same folder, it'll be picked up automatically too.",
    },
    "Eden (Zen 4 — AMD Z1/Z2, ROG Ally X, Legion Go S, Steam Machine)": {
        "install_type": "binary",
        "release_api": "https://git.eden-emu.dev/api/v1/repos/eden-emu/eden/releases?limit=1",
        # "rog-ally" target in Eden's own release naming -- Zen 4, per
        # its release page ("AMD Z1/Z2, ROG Ally X, Legion Go S").
        "binary_asset_re": re.compile(r"^Eden-Linux-v[\d.]+-rog-ally-clang-pgo\.AppImage$"),
        "consoles": "Nintendo Switch",
        "needs_bios": False,
        "needs_keys": True,
        "needs_firmware": False,
        "args": _eden_args,
        "keys_installed": _switch_keys_installed,
        "install_keys": _switch_install_keys,
        "keys_tooltip": "Pick prod.keys -- if title.keys is sitting in the same folder, it'll be picked up automatically too.",
    },
    "Ryubing (AppImage)": {
        "install_type": "binary",
        # Dropped from the dropdown's own display -- the AppImage/
        # Flathub toggle already disambiguates, so repeating it in the
        # name is just clutter (Eden's own entries don't repeat "Eden
        # (AppImage)" either).
        "display_name": "Ryubing",
        # Forgejo REST API, self-hosted (git.ryujinx.app) -- confirmed
        # live: the org's own repo listing (/api/v1/orgs/Ryubing/repos)
        # doesn't include the stable release repo at all; it actually
        # lives under a differently-cased owner ("projects", not
        # "Ryubing"), found via the real Flathub manifest's own source
        # link (git.ryujinx.app/ryubing/ryujinx) redirecting there, not
        # guessed.
        "release_api": "https://git.ryujinx.app/api/v1/repos/projects/Ryubing/releases?limit=1",
        # Single x64 AppImage per release -- no separate CPU-target/PGO
        # variants the way Eden publishes.
        "binary_asset_re": re.compile(r"^ryujinx-[\d.]+-x64\.AppImage$"),
        "consoles": "Nintendo Switch",
        "needs_bios": False,
        "needs_keys": True,
        # Same real firmware requirement as Flathub Ryubing -- was left
        # False here originally (a real bug, not a deliberate skip):
        # firmware_installed()/install_firmware_zip() used to be
        # hardcoded to entry["app_id"], which this install_type doesn't
        # have, so this entry could never have safely asked for it
        # until that got generalized (see _ryujinx_family_contents_dirs).
        "needs_firmware": True,
        "args": _ryubing_args,
        "keys_installed": _switch_keys_installed,
        "install_keys": _switch_install_keys,
        "keys_tooltip": "Pick prod.keys -- if title.keys is sitting in the same folder, it'll be picked up automatically too.",
    },
    "Ryubing Canary (AppImage)": {
        "install_type": "binary",
        "display_name": "Ryubing Canary",
        # Separate org/repo from stable -- confirmed via its own org
        # listing (/api/v1/orgs/Ryubing/repos includes "Canary").
        "release_api": "https://git.ryujinx.app/api/v1/repos/Ryubing/Canary/releases?limit=1",
        "binary_asset_re": re.compile(r"^ryujinx-canary-[\d.]+-x64\.AppImage$"),
        "consoles": "Nintendo Switch",
        "needs_bios": False,
        "needs_keys": True,
        "needs_firmware": True,
        "args": _ryubing_args,
        "keys_installed": _switch_keys_installed,
        "install_keys": _switch_install_keys,
        "keys_tooltip": "Pick prod.keys -- if title.keys is sitting in the same folder, it'll be picked up automatically too.",
    },
    NEXTENDO_NAME: {
        "install_type": "binary",
        "display_name": "Ryujinx Nextendo",
        # A Ryujinx fork with its own accounts and online play. Gitea,
        # self-hosted (also mirrored on GitHub under the same org name);
        # each release has one Linux tarball that unpacks to publish/,
        # with the real binary at publish/Ryujinx -- checked live
        # against v1.10.5, not assumed from the Windows zip.
        "release_api": "https://git.nextendo.network/api/v1/repos/NextendoNetwork/Ryujinx-Nextendo/releases?limit=1",
        "binary_asset_re": re.compile(r"^Nextendo-[\d.]+-linux-x64\.tar\.gz$"),
        "archive_binary": os.path.join("publish", "Ryujinx"),
        "consoles": "Nintendo Switch",
        "needs_bios": False,
        "needs_keys": True,
        "needs_firmware": True,
        "args": _ryubing_args,
        "keys_installed": _switch_keys_installed,
        "install_keys": _switch_install_keys,
        "keys_tooltip": "Pick prod.keys -- if title.keys is sitting in the same folder, it'll be picked up automatically too.",
        "bootstrap_config": _nextendo_bootstrap_config,
        "update_on_create": True,
    },
    NEXTENDO_CITRON_NAME: {
        "install_type": "binary",
        "display_name": "Citron Nextendo",
        # Citron with the Nextendo account system. Gitea publishes a
        # rolling "nightly-linux" release next to a Windows one; the
        # x86_64 AppImage without PGO runs on any x86-64 CPU.
        "release_api": "https://git.nextendo.network/api/v1/repos/NextendoNetwork/citron-nextendo/releases?limit=10",
        "binary_asset_re": re.compile(r"^citron_nightly-[0-9a-f]+-linux-x86_64-use-nopgo\.AppImage$"),
        "consoles": "Nintendo Switch",
        "needs_bios": False,
        "needs_keys": True,
        "needs_firmware": True,
        "args": _eden_args,
        "keys_installed": _switch_keys_installed,
        "install_keys": _switch_install_keys,
        "keys_tooltip": "Pick prod.keys -- if title.keys is sitting in the same folder, it'll be picked up automatically too.",
        "bootstrap_config": _nextendo_citron_bootstrap_config,
        "update_on_create": True,
    },
    "Vita3K": {
        "install_type": "binary",
        # Real GitHub, not DMCA-blocked -- confirmed live (unlike Eden's
        # own GitHub mirror). Ships continuous CI builds under a fixed
        # "continuous" tag rather than numbered releases, but the same
        # /releases list (newest first) still works the same way.
        "release_api": "https://api.github.com/repos/Vita3K/Vita3K/releases?per_page=1",
        "binary_asset_re": re.compile(r"^Vita3K-x86_64\.AppImage$"),
        "consoles": "PlayStation Vita",
        # No HLE -- a real PS Vita firmware (.pup) is mandatory, same as
        # RPCS3's PS3 firmware. Routed through bios_slots for the same
        # reason RPCS3's own entry is: the label reads "Select PS Vita
        # Firmware" instead of the generic "Select BIOS" every
        # needs_bios-only emulator shows.
        # Second slot is a real, separate thing -- confirmed via
        # Vita3K's own source (app.cpp's get_firmware_state checks sa0/
        # for font_package completely independently of vs0/ for
        # main_firmware, and has_firmware_installed -- what gates a
        # real launch -- only ever checks vs0/, never sa0/). Installed
        # via the exact same --firmware/install_pup() mechanism as the
        # main slot, just fed a different PUP file: Sony's main
        # firmware download bundles sa0 (font) data into the same PUP
        # in most modern versions, but not always, so this is a real
        # fallback for whoever's PUP doesn't -- optional (4th tuple
        # element False, same convention as xemu's own EEPROM slot)
        # since a missing font pack doesn't block a game from booting,
        # just non-Latin text rendering within it.
        "needs_bios": True,
        "bios_slots": [
            ("bios", "Select PS Vita Firmware (PUP)", "firmware"),
            ("bios2", "Select Font Package (optional)", "font", False),
        ],
        # Sony's own official download -- same reasoning as RPCS3's own
        # entry: not obtainable any other legitimate way.
        "bios_slot_links": {"bios": ("https://www.playstation.com/en-gb/support/hardware/psvita/system-software/", "Get it from Sony")},
        "needs_keys": False,
        "needs_firmware": False,
        "bios_slot_installed": vita3k_firmware_installed,
        "install_bios_slot": install_vita3k_firmware,
        "args": _vita3k_args,
    },
    "xbased": {
        "install_type": "binary",
        # Versioned name; Windows and Xbox builds sit beside it.
        "release_api": "https://api.github.com/repos/crazyriddler/xbased/releases?per_page=1",
        "binary_asset_re": re.compile(r"^xbased-[\d.]+-x86_64\.AppImage$"),
        "consoles": "Original Xbox",
        # It reimplements the Xbox kernel itself: no BIOS, MCPX ROM or
        # hard disk image, per its README.
        "needs_bios": False,
        "needs_keys": False,
        "needs_firmware": False,
        "args": _xbased_args,
    },
    LICHII_NAME: {
        "install_type": "binary",
        # releases/latest leaves out its rolling "nightly" pre-release.
        "release_api": "https://api.github.com/repos/zortos293/Lichii/releases/latest",
        # Not the -pgo one beside it: its own release workflow found that
        # one no faster in Mario Kart World.
        "binary_asset_re": re.compile(r"^lichii-linux-x86_64\.AppImage$"),
        "consoles": "Nintendo Switch / Switch 2",
        "needs_bios": False,
        "needs_keys": True,
        "needs_firmware": False,
        "args": _eden_args,
        "keys_installed": _switch_keys_installed,
        "install_keys": _switch_install_keys,
        "keys_tooltip": "Pick prod.keys -- if title.keys is sitting in the same folder, it'll be picked up automatically too. Not needed for a .nup game.",
        "bootstrap_config": _lichii_bootstrap_config,
        # Its own update prompt is turned off (_lichii_bootstrap_config).
        "update_on_create": True,
    },
    "Xenia Canary (AppImage)": {
        "install_type": "binary",
        # Official xenia-canary-releases only ships Linux as a
        # .tar.xz/.tar.gz archive, NOT an AppImage -- confirmed live via
        # its own releases API. This is the unofficial, actively-updated
        # (weekly, tracking upstream canary commits) AppImage repackaging
        # by pkgforge-dev/Samueru-sama instead, per explicit user choice
        # over building new tarball-extraction handling for the official
        # one. Dict key keeps "(AppImage)" for internal uniqueness (same
        # reasoning as the Ryubing/Ryubing Canary entries below) but
        # display_name drops it from what's actually shown -- the
        # package label beside it in the list already makes that
        # distinction visible on its own.
        "display_name": "Xenia Canary",
        "release_api": "https://api.github.com/repos/pkgforge-dev/xenia-canary-AppImage/releases?per_page=1",
        "binary_asset_re": re.compile(r"^Xenia_Canary-.+-anylinux-x86_64\.AppImage$"),
        "consoles": "Xbox 360",
        # No HLE gap to fill with a BIOS -- Xenia reimplements the Xbox
        # 360 kernel (Xboxkrnl/XAM) itself rather than requiring a real
        # firmware dump, confirmed via its own project site.
        "needs_bios": False,
        "needs_keys": False,
        "needs_firmware": False,
        "args": _xenia_canary_args,
    },
}


def package_label(name):
    """Where this emulator comes from: Flathub, or else the kind of file
    its own developer releases."""
    entry = EMULATORS[name]
    if entry["install_type"] == "flathub":
        return "Flathub"
    return ".tar.gz" if entry.get("archive_binary") else "AppImage"


def project_page(name):
    """The web page of what gets installed: its Flathub page, or the
    repository its releases come from."""
    entry = EMULATORS[name]
    if entry["install_type"] == "flathub":
        return f"https://flathub.org/apps/{entry['app_id']}"
    # https://api.github.com/repos/<owner>/<repo>/releases..., or on a
    # Forgejo server https://<host>/api/v1/repos/<owner>/<repo>/releases...
    server, _, rest = entry["release_api"].partition("/repos/")
    server = server.replace("://api.github.com", "://github.com").removesuffix("/api/v1")
    return f"{server}/{'/'.join(rest.split('/')[:2])}"


def _cpuinfo_vendor_family_flags():
    """(vendor_id, cpu family as an int, set of feature flags) read off
    /proc/cpuinfo's first processor block, or (None, None, set()) when
    it can't be read or carries none of them. Every core reports the
    same CPU, so the first block is enough.

    This is the real host CPU even under Flatpak -- the sandbox mounts
    the host's own /proc -- and it's the machine SelfSteam is running
    on, not the phone/laptop driving the web UI, which is exactly the
    one that has to run the emulator."""
    vendor, family, flags = None, None, set()
    try:
        with open("/proc/cpuinfo", "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if not line.strip():
                    if flags:
                        break
                    continue
                key, _, value = line.partition(":")
                key, value = key.strip(), value.strip()
                if key == "vendor_id" and vendor is None:
                    vendor = value
                elif key == "cpu family" and family is None:
                    try:
                        family = int(value)
                    except ValueError:
                        pass
                elif key == "flags" and not flags:
                    flags = set(value.split())
    except OSError:
        return None, None, set()
    return vendor, family, flags


def detect_eden_variant():
    """Which of the Eden CPU-target entries this machine should
    actually be running, or None when that can't be determined (not
    x86_64, or an unreadable/unparseable /proc/cpuinfo) -- callers fall
    back to offering all of them rather than guessing.

    Deliberately built so that every branch which could be *wrong* is
    wrong towards a slower-but-working build and never a crashing one.
    The only variant that can actually fault on the wrong hardware is
    the Zen 4 one, since it's the only build assuming AVX-512, and
    that's gated on the avx512f flag being present directly rather than
    on any family/model table that could go stale on a new part."""
    if platform.machine() != "x86_64":
        # Eden publishes an aarch64 AppImage too, but there's no
        # catalog entry for it, so there's nothing here to pick.
        return None
    vendor, family, flags = _cpuinfo_vendor_family_flags()
    if not flags:
        return None
    if vendor == "AuthenticAMD":
        if "avx512f" in flags:
            # Zen 4 and newer. Intel parts that have AVX-512 fall
            # through to the generic build on purpose: this one is
            # tuned -march=znver4, which is the wrong target for them.
            return _EDEN_CPU_TARGETS["rog-ally"]
        if family == 23 and "clwb" in flags:
            # Family 23 covers Zen/Zen+/Zen 2; CLWB is the Zen 2
            # addition that separates it from Zen 1. The Steam Deck's
            # own Van Gogh APU is family 23 as well, so it lands here,
            # which is what this build is named for.
            return _EDEN_CPU_TARGETS["steamdeck"]
    if {"avx2", "bmi2", "fma"} <= flags:
        # Haswell (2013) and Zen 1 onwards -- what the plain "amd64"
        # build assumes. Zen 1 and Zen 3 land here too: both run it
        # fine and neither has a target of its own in Eden's matrix.
        return _EDEN_CPU_TARGETS["amd64"]
    return _EDEN_CPU_TARGETS["legacy"]


# Not offered for new shortcuts any more. Their entries stay, so a
# shortcut made with one still launches and can still be edited.
RETIRED_EMULATORS = frozenset({"Ryubing"})  # the Flathub one; the AppImages stay


def picker_emulator_names():
    """Every emulator name, minus RETIRED_EMULATORS and the Eden
    CPU-target variants this machine
    can't use -- the Emulators tab's own picker listed all four on
    every visit even though which one is right is a fixed hardware
    fact, not a preference, so it was a re-decision every single time.

    Any variant that's already installed stays listed no matter what
    was detected, so a build picked before this existed never silently
    disappears out from under an existing shortcut."""
    names = [n for n in EMULATORS if n not in RETIRED_EMULATORS]
    wanted = detect_eden_variant()
    if wanted is None:
        return names
    return [
        n for n in names
        if n not in EDEN_EMULATORS or n == wanted or installed(n)
    ]


# Real per-emulator icons for the Emulators tab's own picker (see
# selfsteam_server._emulator_picker_html) -- Flathub's own appstream
# icon for every flathub-install entry (flathub.org/api/v2/appstream/
# <app_id>), and each AppImage-install project's own real packaging
# icon for the rest (confirmed via each project's own repo, not
# guessed: DuckStation ships on Flathub too even though it's installed
# here as an AppImage, so its icon comes from there same as any other
# Flathub entry; Eden's dist/dev.eden_emu.eden.svg and Vita3K's own
# dist/image/org.vita3k.vita3k.svg are each project's own .desktop
# icon; Xenia Canary's assets/icon/128.png is its own packaged app
# icon). Every Eden/Ryubing-family variant here is the same underlying
# project under a different CPU-target/channel name, so they
# deliberately share one slug rather than needing a separate icon per
# variant.
# Preflight has a backend for every emulator (its own BACKENDS table,
# checked against its repo 2026-12-15; Lichii goes through Eden's).
PREFLIGHT_EMULATORS = frozenset(EMULATORS)

EMULATOR_ICON_SLUGS = {
    "Dolphin": "dolphin",
    WHEEL_WIZARD_NAME: "wheelwizard",
    "Ryubing": "ryujinx",
    NEXTENDO_NAME: "nextendo",
    NEXTENDO_CITRON_NAME: "citron-nextendo",
    EDEN_FLATHUB_NAME: "eden",
    "Cemu": "cemu",
    "Flycast": "flycast",
    "gopher64": "gopher64",
    "Rosalie's Mupen GUI": "rmg",
    "M64Py": "m64py",
    "melonDS": "melonds",
    "xemu": "xemu",
    "PCSX2": "pcsx2",
    "DuckStation": "duckstation",
    "Azahar": "azahar",
    "RPCS3": "rpcs3",
    "PPSSPP": "ppsspp",
    "Play!": "play",
    "shadPS4": "shadps4",
    "BigPEmu": "bigpemu",
    "Eden (amd64 — Intel/AMD desktop)": "eden",
    "Eden (Legacy amd64 — pre-Ryzen/pre-Haswell CPUs)": "eden",
    "Eden (Zen 2 — Steam Deck)": "eden",
    "Eden (Zen 4 — AMD Z1/Z2, ROG Ally X, Legion Go S, Steam Machine)": "eden",
    "Ryubing (AppImage)": "ryujinx",
    "Ryubing Canary (AppImage)": "ryujinx",
    "Vita3K": "vita3k",
    "Xenia Canary (AppImage)": "xenia",
    "xbased": "xbased",
    LICHII_NAME: "lichii",
}


def emulator_icon_url(name):
    """The /vendor/emulator-icons/ URL for name's own icon, or "" for an
    unknown/future entry rather than a broken <img> src."""
    slug = EMULATOR_ICON_SLUGS.get(name)
    return f"/vendor/emulator-icons/{slug}.png" if slug else ""


def _binary_dir_name(name):
    # Catalog names are free-form display text (e.g. "Eden (Steam
    # Machine/Zen4)") -- "/" would otherwise be read as a real path
    # separator, splitting one emulator's folder into two nested ones.
    return name.replace("/", "-")


def _binary_dir(name):
    # One folder per binary-installed emulator, kept entirely separate
    # from anything Flatpak-related -- an AppImage here is just a file
    # SelfSteam downloaded and chmod +x'd, not a sandboxed app with its
    # own ~/.var/app/<id> tree.
    return os.path.join(_xdg_data_dir("selfsteam", "appimages"), _binary_dir_name(name))


def _binary_path(name, entry):
    # An entry shipped as a tarball names its binary inside the
    # unpacked tree; everything else is one AppImage file.
    if entry.get("archive_binary"):
        return os.path.join(_binary_dir(name), entry["archive_binary"])
    return os.path.join(_binary_dir(name), f"{_binary_dir_name(name)}.AppImage")


def binary_path(name):
    """Public wrapper around _binary_path -- used by
    create_webapp._extract_standalone_emulator_info to reverse-map a
    binary-install shortcut's own LaunchOptions (which starts with the
    AppImage's real path directly, not "flatpak run <app_id>" the way
    every flathub-install entry's does) back to which catalog entry it
    is. Returns None for a flathub-install (or unknown) name."""
    entry = EMULATORS.get(name)
    if not entry or entry["install_type"] != "binary":
        return None
    return _binary_path(name, entry)


def binary_launch_paths(name):
    """Every argv[0] a binary entry's shortcut can start with: the
    binary itself, plus Nextendo's launch wrapper."""
    path = binary_path(name)
    if path is None:
        return ()
    if name == NEXTENDO_NAME:
        return (path, os.path.join(_binary_dir(name), "publish", "Ryujinx-selfsteam.sh"))
    if name == NEXTENDO_CITRON_NAME:
        return (path, os.path.join(_binary_dir(name), "citron-selfsteam.sh"))
    return (path,)


def installed(name):
    # Callers (see _add_standalone_emulator_shortcut) check this first
    # and only call install() when it's False -- a real Flatpak app,
    # once present, is never reinstalled on a later shortcut for the
    # same emulator. Binary installs follow the same rule -- once the
    # AppImage is on disk and executable, later shortcuts for the same
    # emulator don't re-download it (updater.py keeps it up to date).
    entry = EMULATORS.get(name)
    if not entry:
        return False
    if entry["install_type"] == "binary":
        path = _binary_path(name, entry)
        return os.path.isfile(path) and os.access(path, os.X_OK)
    if entry["install_type"] != "flathub":
        return False
    flatpak = host_exec.which("flatpak")
    if not flatpak:
        return False
    result = subprocess.run(
        host_exec.wrap([flatpak, "info", entry["app_id"]]),
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    return result.returncode == 0


def _ensure_flathub_remote(flatpak):
    # --if-not-exists makes this safe to run every install unconditionally
    # -- a no-op on the common case (flathub's already configured, e.g.
    # SteamOS and most desktop distros ship it by default), a real
    # remote-add on a genuinely fresh machine that's never installed
    # anything from Flathub before.
    subprocess.run(
        host_exec.wrap([flatpak, "remote-add", "--if-not-exists", "--user", "flathub", FLATHUB_REPO_URL]),
        check=True,
    )


# A large Flatpak download failing partway through on a real "peer
# reset"/dropped-packet blip is common enough (confirmed live: "[56]
# Failure when receiving data from the peer" on X1, on an otherwise
# fine connection) to just retry rather than surface as a one-shot
# failure -- flatpak install itself is naturally resumable/idempotent
# (re-running it after a partial failure doesn't redownload objects it
# already has), so a retry here is cheap when it does help.
_INSTALL_ATTEMPTS = 3


def _newest_binary(name):
    """(release, asset) of an emulator installed from its own release page,
    read fresh. Takes the newest release with a file for this machine (a
    repo can publish one per platform) and says so when none has one, so a
    change in how its files are named doesn't get the wrong build."""
    entry = EMULATORS.get(name)
    if not entry or entry["install_type"] != "binary":
        raise ValueError(f"{name} is not a binary-install emulator")
    releases = release_files.fetch(entry["release_api"])
    found = release_files.pick(releases, entry["binary_asset_re"])
    if not found:
        tag = releases[0].get("tag_name", "?") if releases else "no releases"
        raise RuntimeError(f"{name} {tag}: no asset matching {entry['binary_asset_re'].pattern!r}")
    return found


def install_binary(name):
    """Installs the newest release, or replaces the installed one with it
    (see release_files: the old one works until the new one is whole)."""
    release, asset = _newest_binary(name)
    entry = EMULATORS[name]
    dest_path = _binary_path(name, entry)
    if not entry.get("archive_binary"):
        try:
            release_files.install(dest_path, release, asset)
        except (OSError, RuntimeError) as e:
            raise RuntimeError(f"{name}: {e}") from e
        return
    dest_dir = _binary_dir(name)
    os.makedirs(dest_dir, exist_ok=True)
    part = os.path.join(dest_dir, ".download.part")
    try:
        release_files.download(asset, part)
        _unpack_tarball(part, dest_dir)
    except (OSError, RuntimeError, tarfile.TarError) as e:
        raise RuntimeError(f"{name}: {e}") from e
    finally:
        if os.path.exists(part):
            os.remove(part)
    # Ryujinx only runs portable when this folder already exists at
    # startup; without it, it would quietly share ~/.config/Ryujinx with
    # the Ryubing AppImage builds.
    os.makedirs(os.path.join(os.path.dirname(dest_path), "portable"), exist_ok=True)
    os.chmod(dest_path, 0o755)
    release_files.note(dest_dir, release, asset)


def binary_update(name):
    """The newest release's version when it isn't the installed one, else
    None. Raises when the release page cannot be read."""
    release, asset = _newest_binary(name)
    if EMULATORS[name].get("archive_binary"):
        current = release_files.noted(_binary_dir(name), release, asset)
    else:
        current = release_files.is_current(_binary_path(name, EMULATORS[name]), release, asset)
    return None if current else release_files.version_of(release, asset)


def binary_update_available(name):
    """True when an entry marked update_on_create has a newer release than
    the one installed. Lichii's own update prompt is off, and Nextendo's
    builds refuse to run once a newer one is out (they send you to their
    download page instead), so those are brought up to date at Create. A
    failed check counts as no update: an offline Create still works with
    what is installed."""
    entry = EMULATORS.get(name) or {}
    if entry.get("install_type") != "binary" or not entry.get("update_on_create"):
        return False
    try:
        return binary_update(name) is not None
    except Exception:  # noqa: BLE001
        return False


def _unpack_tarball(path, dest_dir):
    """Unpacks a release tarball over dest_dir. Over, not in place of:
    a portable install keeps its user data (keys, saves, account) in a
    folder inside the same tree, and a tarball never ships that folder,
    so updating the program leaves it alone. The "data" filter refuses
    absolute paths, links out of the tree and device files."""
    with tarfile.open(path, mode="r:gz") as tar:
        tar.extractall(dest_dir, filter="data")


_INSTALL_TIMEOUT_SECONDS = 300


def install_flathub_app_id(app_id, remote="flathub", remote_url=None):
    """The actual retry-loop `flatpak install` -- factored out of
    install() below so a generic Flathub app (not one of the curated
    EMULATORS entries -- see the Apps tab's flathub_browse.py) can
    install through the exact same, already-proven mechanism instead
    of a second copy of this logic.

    Timeout (not just retries) matters here -- confirmed live
    (2026-08-24, X1): a stalled connection to Flathub's own CDN left
    `flatpak install` sitting at "Fetching summary index file" forever,
    genuinely zero bytes/sec (checked via /proc/<pid>/io), not just
    slow. Without a timeout, subprocess.run waits on that forever too,
    which is exactly what made the Apps tab's own "Installing…" button
    (and the whole loading round-trip behind it) look permanently
    stuck with no error, no retry, nothing -- the retry loop below
    never even got a chance to run a second attempt."""
    flatpak = host_exec.which("flatpak")
    _ensure_flathub_remote(flatpak)  # runtimes come from Flathub, whatever the app's own remote
    if remote_url:
        subprocess.run(
            host_exec.wrap([flatpak, "remote-add", "--if-not-exists", "--user", remote, remote_url]),
            check=True,
        )

    last_result = None
    last_error = None
    for _attempt in range(1, _INSTALL_ATTEMPTS + 1):
        try:
            # capture_output (not check=True) -- CalledProcessError's
            # own .stderr is None without this, which is exactly why
            # the actual flatpak error ("[56] Failure when receiving
            # data from the peer", "specified remote not found", etc.)
            # was getting lost behind a useless bare "returned non-zero
            # exit status 1".
            with host_exec.FLATPAK_LOCK:
                last_result = subprocess.run(
                    host_exec.wrap([flatpak, "install", "--user", "-y", remote, app_id]),
                    capture_output=True, text=True, timeout=_INSTALL_TIMEOUT_SECONDS,
                )
            last_error = None
        except subprocess.TimeoutExpired:
            last_result = None
            last_error = f"timed out after {_INSTALL_TIMEOUT_SECONDS}s (stalled network to Flathub's CDN?)"
            continue
        if last_result.returncode == 0:
            return
    raise RuntimeError(
        f"flatpak install failed after {_INSTALL_ATTEMPTS} attempts: "
        f"{last_error or last_result.stderr.strip() or last_result.stdout.strip()}"
    )


def flathub_app_id_installed(app_id):
    """Same real `flatpak info` check as installed() above, just for a
    bare app_id instead of a curated EMULATORS entry -- see
    install_flathub_app_id's own docstring for why this is split out."""
    flatpak = host_exec.which("flatpak")
    if not flatpak:
        return False
    result = subprocess.run(
        host_exec.wrap([flatpak, "info", app_id]),
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    return result.returncode == 0


def installed_flathub_app_ids():
    """Every installed Flatpak app id, in one `flatpak list` call --
    the Apps tab's own browse grid (flathub_browse.py) needs an
    installed/not-installed check per card, and a real subprocess spawn
    (flathub_app_id_installed's own `flatpak info`) per card on a
    24-app page would be 24 round trips through host_exec.wrap just to
    render one page. Empty set (not an exception) if flatpak isn't
    available at all -- same "just render as if nothing's installed"
    fallback flathub_app_id_installed's own `if not flatpak` branch
    already uses."""
    flatpak = host_exec.which("flatpak")
    if not flatpak:
        return set()
    result = subprocess.run(
        host_exec.wrap([flatpak, "list", "--app", "--columns=application"]),
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        return set()
    return {line.strip() for line in result.stdout.splitlines() if line.strip()}


def skip_gamescope_layer():
    """Turns gamescope's Vulkan layer (XWayland bypass) off for every
    installed Flatpak emulator SelfSteam supports, RetroArch included.
    Qt-based emulators present through swapchains the layer never saw
    created, and it then shows "QueuePresentKHR: Attempting to present
    to a non-hooked swapchain" before the game starts (seen on RPCS3,
    Ryubing and others on a Steam Machine). The layer's own manifest
    honours DISABLE_GAMESCOPE_WSI=1; frames then go through XWayland,
    which only costs HDR. A per-app user override, so shortcuts made
    before this change are covered too. Cheap and idempotent. An app
    whose switch the player set themselves is skipped (see
    _gamescope_layer_left_to_player)."""
    flatpak = host_exec.which("flatpak")
    if not flatpak:
        return
    ids = {e["app_id"] for e in EMULATORS.values() if e.get("install_type") == "flathub" and e.get("app_id")}
    ids.add("org.libretro.RetroArch")
    for app_id in sorted(ids & installed_flathub_app_ids()):
        if _gamescope_layer_left_to_player(flatpak, app_id):
            continue
        subprocess.run(host_exec.wrap([flatpak, "override", "--user", "--env=DISABLE_GAMESCOPE_WSI=1", app_id]),
                       capture_output=True)


def _gamescope_layer_left_to_player(flatpak, app_id):
    """True when the player has set the layer's switch for this app
    themselves: DISABLE_GAMESCOPE_WSI to anything but 1 (e.g.
    `flatpak override --user --env=DISABLE_GAMESCOPE_WSI=0 <app>`), or
    ENABLE_GAMESCOPE_WSI=1. SelfSteam then leaves that app alone."""
    result = subprocess.run(host_exec.wrap([flatpak, "override", "--user", "--show", app_id]),
                            capture_output=True, text=True)
    env = {}
    for line in result.stdout.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            env[key.strip()] = value.strip()
    disable = env.get("DISABLE_GAMESCOPE_WSI")
    return (disable is not None and disable != "1") or env.get("ENABLE_GAMESCOPE_WSI") == "1"


def fix_ryujinx_audio():
    """Ryujinx-family emulators save "Dummy" as their audio backend when
    sound fails to start on a first run, and keep it: games then run
    silent for good (the Ryubing AppImage's config had it since its
    first launch on a Steam Machine). SDL2 works on SteamOS, so a saved
    Dummy is switched to SDL2 in every Ryujinx-family config SelfSteam
    knows of. Only touches files that say Dummy; skipped while one of
    them is running, since Ryujinx writes its config on exit."""
    if _process_running("Ryujinx") or _process_running("Ryubing"):
        return
    paths = (
        _flatpak_config_dir("io.github.ryubing.Ryujinx", "Ryujinx", "Config.json"),
        _xdg_config_dir("Ryujinx", "Config.json"),
        os.path.join(nextendo_root(), "Config.json"),
    )
    for path in paths:
        try:
            with open(path) as f:
                data = json.load(f)
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or data.get("audio_backend") != "Dummy":
            continue
        data["audio_backend"] = "SDL2"
        tmp = path + ".selfsteam-tmp"
        with open(tmp, "w") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, path)


def _process_running(pattern):
    # "[R]yujinx", not "Ryujinx": the flatpak-spawn carrying this pgrep
    # has the pattern in its own command line and would match itself.
    pattern = f"[{pattern[0]}]{pattern[1:]}"
    result = subprocess.run(host_exec.wrap(["pgrep", "-f", pattern]), capture_output=True)
    return result.returncode == 0


def user_installed_flathub_app_ids():
    """The subset of installed_flathub_app_ids that this user can
    actually remove, i.e. the ones in the user installation rather than
    the system one. Same one-subprocess-for-the-whole-grid reasoning as
    installed_flathub_app_ids above -- per-card scope lookups would be
    a subprocess each.

    The two sets are genuinely different: a system-wide app is really
    installed (so it earns its installed marker) but cannot be removed
    without root, so offering Remove on it only ever produces flatpak's
    own "No installed refs found" (confirmed live on a Steam Deck)."""
    flatpak = host_exec.which("flatpak")
    if not flatpak:
        return set()
    result = subprocess.run(
        host_exec.wrap([flatpak, "list", "--user", "--app", "--columns=application"]),
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        return set()
    return {line.strip() for line in result.stdout.splitlines() if line.strip()}


def flathub_app_id_scope(app_id):
    """Which Flatpak installation an app_id actually lives in --
    "user", "system", or None when it is not installed at all.

    flathub_app_id_installed above answers a different question than it
    looks like: `flatpak info` finds an app in EITHER installation, so
    it says True for a system-wide app that this process has no way to
    remove. That mismatch is what made the Apps tab offer Remove on a
    system app and then fail with flatpak's own bare "No installed refs
    found for <id>" (confirmed live on a Steam Deck with
    ca.parallel_launcher.ParallelLauncher and net.shadps4.shadPS4).
    """
    flatpak = host_exec.which("flatpak")
    if not flatpak:
        return None
    for scope in ("user", "system"):
        result = subprocess.run(
            host_exec.wrap([flatpak, "list", f"--{scope}", "--app", "--columns=application"]),
            capture_output=True, text=True,
        )
        if result.returncode == 0 and app_id in result.stdout.split():
            return scope
    return None


def uninstall_flathub_app_id(app_id):
    """`flatpak uninstall` for a bare app_id -- the Apps tab's own
    Remove button. No retry loop the way install_flathub_app_id has
    one: uninstall doesn't hit the network at all (nothing to download,
    nothing to retry after a transient blip), so a real failure here is
    a real, immediate problem (e.g. another app still depends on a
    shared runtime it's part of) worth surfacing as-is rather than
    silently retried."""
    flatpak = host_exec.which("flatpak")
    if not flatpak:
        raise RuntimeError("flatpak isn't available on this host")
    scope = flathub_app_id_scope(app_id)
    if scope is None:
        raise RuntimeError(f"{app_id} isn't installed")
    if scope == "system":
        # Deliberately not attempted rather than tried and left to fail:
        # a system-wide uninstall needs root, which means a polkit
        # prompt on the machine's own screen -- unanswerable from a web
        # UI, and worse than useless in Game Mode where there is no
        # desktop to show it on. The Apps tab already hides Remove for
        # these (see _apps_card_html), so this is the backstop for a
        # request that arrives anyway.
        raise RuntimeError(
            f"{app_id} is installed system-wide, so removing it needs administrator rights. "
            f"Run this in a terminal on the machine itself: "
            f"sudo flatpak uninstall --system -y {app_id}"
        )
    result = subprocess.run(
        host_exec.wrap([flatpak, "uninstall", "--user", "-y", app_id]),
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        raise RuntimeError(f"flatpak uninstall failed: {result.stderr.strip() or result.stdout.strip()}")


def remove_unused_runtimes_in_background():
    """After apps are removed: the runtimes they shared (Platform, GL
    drivers, codecs), often over 1 GB each, once no installed app needs
    them. flatpak decides which, and keeps pinned ones. Only the user
    installation, where SelfSteam installs."""
    flatpak = host_exec.which("flatpak")
    if not flatpak:
        return

    def run():
        with host_exec.FLATPAK_LOCK:
            try:
                result = subprocess.run(
                    host_exec.wrap([flatpak, "uninstall", "--user", "--unused", "-y", "--noninteractive"]),
                    capture_output=True, text=True, timeout=600,
                )
            except (OSError, subprocess.TimeoutExpired) as e:
                print(f"Removing unused runtimes failed: {e}", flush=True)
                return
        said = (result.stderr if result.returncode else result.stdout).strip()
        print(f"Unused runtimes: {said or 'nothing to remove'}", flush=True)

    threading.Thread(target=run, daemon=True).start()


def install(name):
    entry = EMULATORS.get(name)
    if not entry:
        raise ValueError(f"No known standalone emulator: {name}")
    if entry["install_type"] == "binary":
        install_binary(name)
        return
    if entry["install_type"] != "flathub":
        raise NotImplementedError(f"install_type {entry['install_type']!r} not implemented yet")
    install_flathub_app_id(entry["app_id"])


def grant_permissions(name):
    """flatpak override --user <app_id> <perm>... for an entry's own
    "grant_permissions" list -- most emulators here (Dolphin, Cemu,
    Flycast, Ryubing) already ship --filesystem=host:ro or home:ro in
    their own Flathub manifest, so this is a no-op for them (empty/
    absent list). gopher64's own manifest grants no filesystem access
    at all (confirmed live: a ROM picked from anywhere outside its own
    Flatpak sandbox -- which is anywhere, since it declares zero
    filesystem permissions -- crashes with
    `std::fs::File::open(file_path).unwrap()` -> NotFound the instant
    it tries to actually read the file), so its own entry lists
    ["--filesystem=host:ro"] to grant read access the same way those
    other emulators' own manifests already do by default.

    Idempotent (flatpak override just rewrites a permissions file) and
    run every time a shortcut is created for this emulator, not just on
    a fresh install -- unlike install() itself, this needs to reach an
    emulator that was already installed (by SelfSteam or otherwise)
    before this permission gap was noticed, not just future installs."""
    entry = EMULATORS.get(name)
    if "Ryu" in name or name == LICHII_NAME or "Nextendo" in name:
        fix_ryujinx_audio()
    perms = list(entry.get("grant_permissions") or []) if entry else []
    if entry and entry.get("install_type") == "flathub":
        flatpak = host_exec.which("flatpak")
        if flatpak and not _gamescope_layer_left_to_player(flatpak, entry["app_id"]):
            perms.append("--env=DISABLE_GAMESCOPE_WSI=1")  # see skip_gamescope_layer
    if not perms:
        return
    flatpak = host_exec.which("flatpak")
    subprocess.run(
        host_exec.wrap([flatpak, "override", "--user", entry["app_id"], *perms]),
        capture_output=True,
    )


def nsz_conversion_applies(name):
    return name in (SWITCH_DLC_UPDATE_EMULATORS | EDEN_DLC_UPDATE_EMULATORS) and name != LICHII_NAME


def launch_args(name, romfile, zrif=None, preflight=False):
    entry = EMULATORS.get(name)
    if not entry:
        return None
    # NSZ->NSP conversion -- Ryubing and Eden alike, whichever install
    # type, so this has to happen before the per-entry argv is built.
    # Runs before the Preflight wrap below too, so a preflight-enabled
    # shortcut with an .nsz ROM still gets a real .nsp path handed to
    # preflight.sh, not the original .nsz.
    # Lichii opens an .nsz as it is.
    if nsz_conversion_applies(name) and romfile.lower().endswith(".nsz"):
        converted = convert_nsz_to_nsp(romfile)
        if not converted:
            return None
        romfile = converted

    args = _emulator_argv(name, entry, romfile, zrif)
    if args is None:
        return None

    # Preflight wraps the real launch command instead of replacing it,
    # per its own CLI: `preflight.sh -- <full command>` runs its own
    # controller-registration screen, then execs whatever follows `--`
    # verbatim, rather than (its older shape) building a Ryujinx-
    # specific `flatpak run` command internally. Applied here, once,
    # after both install types have built their own argv -- an earlier
    # version wrapped only inside the flathub branch, so the toggle
    # silently did nothing on either Ryubing AppImage entry even once
    # they were listed in PREFLIGHT_EMULATORS.
    if preflight and name in PREFLIGHT_EMULATORS:
        preflight_dir = ensure_preflight_installed()
        preflight_sh = os.path.join(preflight_dir, "preflight.sh")
        if not os.path.isfile(preflight_sh):
            return None
        return [shlex.quote(preflight_sh), "--", *args]
    return args


def _emulator_argv(name, entry, romfile, zrif):
    """The real launch argv for one emulator entry, before any Preflight
    wrapping -- split out of launch_args so both install types build
    their command through one path and the wrap can be applied once at
    the end, rather than each branch returning its own finished argv."""
    if entry["install_type"] == "binary":
        path = _binary_path(name, entry)
        if not os.path.isfile(path):
            return None
        if name == NEXTENDO_NAME:
            path = nextendo_launcher_path()
        elif name == NEXTENDO_CITRON_NAME:
            path = nextendo_citron_launcher_path()
        # Vita3K .pkg is a real, separate case, not just another
        # content-path -- see install_vita3k_pkg's own docstring for
        # why: --pkg/--zrif only installs, the actual launch afterward
        # needs --installed-path <title id> instead of the original
        # .pkg path at all. zrif is None for every other emulator/file
        # type, so this never affects them.
        if name == "Vita3K" and romfile.lower().endswith(".pkg"):
            if not zrif:
                return None
            title_id = install_vita3k_pkg(romfile, zrif)
            return [shlex.quote(path), "--installed-path", shlex.quote(title_id), "--fullscreen"]
        # shlex.quote the AppImage path itself, not just the romfile --
        # LaunchOptions is stored/joined as one shell-like string with a
        # plain " ".join (see register_steam_shortcut), so every element
        # needs to already be shell-safe going in. Confirmed live: an
        # unquoted path with spaces/parens/an em-dash in it (e.g. "Eden
        # (Legacy amd64 -- pre-Ryzen/pre-Haswell CPUs)") broke the
        # wrapper script's own shell parsing with a real "syntax error
        # near unexpected token" -- the flathub branch below never hit
        # this because `flatpak` and an app_id are never anything but
        # plain, space-free tokens.
        return [shlex.quote(path), *entry["args"](romfile)]

    if entry["install_type"] != "flathub":
        return None
    flatpak = host_exec.which("flatpak")
    if not flatpak:
        return None
    # shadPS4 .pkg -- see extract_shadps4_pkg's own docstring for why a
    # raw .pkg is never a valid boot path on its own; this swaps it for
    # the real extracted eboot.bin before building the launch args,
    # same "real content-path substitution" shape as Vita3K's own .pkg
    # case above, just without a title-id round trip.
    if name == "shadPS4" and romfile.lower().endswith(".pkg"):
        romfile = extract_shadps4_pkg(romfile)
    return [flatpak, "run", entry["app_id"], *entry["args"](romfile)]


def configure_game_dir(name, game_dir):
    """Registers game_dir as a watched ROM folder in the emulator's own
    settings, so games SelfSteam uploaded show up in the emulator's own
    game list too, not just as a Steam shortcut -- additive only (never
    removes/replaces anything already there), and each per-emulator
    configurator only ever touches an EXISTING config file (see their
    own docstrings for why bootstrapping one from scratch isn't safe in
    general, especially for a version-gated format like Ryubing's).

    Callers should only call this once, right after a fresh install()
    -- not on every shortcut creation -- so an emulator the user
    already had installed (and already configured however they like)
    never gets touched. No-op for an emulator with no
    configure_game_dir entry yet (not every emulator needs one, and
    none is required for the tab to otherwise work)."""
    entry = EMULATORS.get(name)
    configurator = entry.get("configure_game_dir") if entry else None
    if configurator:
        configurator(entry, game_dir)


def _flatpak_config_dir(app_id, *parts):
    # Same ~/.var/app/<app-id>/config/... layout every Flatpak app's
    # persistent data lives under (already confirmed live against
    # RetroArch's own real install -- see retroarch_cores._cores_dir's
    # own comment), not assumed fresh here.
    return os.path.join(os.path.expanduser(f"~/.var/app/{app_id}/config"), *parts)


def _flatpak_data_dir(app_id, *parts):
    # Flatpak's own separate redirect for XDG_DATA_HOME (~/.local/share
    # unsandboxed), distinct from _flatpak_config_dir's XDG_CONFIG_HOME
    # one -- needed because not every app keeps everything under config
    # the way RetroArch/Ryubing do (see Cemu's keys.txt, confirmed via
    # its own source to live under XDG_DATA_HOME specifically).
    return os.path.join(os.path.expanduser(f"~/.var/app/{app_id}/data"), *parts)


def bios_slots(name):
    """The (prefix, label, ...) list an entry's own "bios_slots" field
    declares, or None for an emulator with no BIOS requirement (or the
    single-file needs_bios case every other emulator here uses)."""
    entry = EMULATORS.get(name)
    return entry.get("bios_slots") if entry else None


def bios_slot_installed(name, slot_prefix):
    """Dispatches to the entry's own "bios_slot_installed" handler --
    see keys_installed's own comment for why there's no shared
    implementation across emulators."""
    entry = EMULATORS.get(name)
    handler = entry.get("bios_slot_installed") if entry else None
    return handler(entry, slot_prefix) if handler else None


def install_bios_slot(name, slot_prefix, file_path):
    """Dispatches to the entry's own "install_bios_slot" handler."""
    entry = EMULATORS.get(name)
    handler = entry.get("install_bios_slot") if entry else None
    return handler(entry, slot_prefix, file_path) if handler else None


def configure_resolution(name):
    """Set an emulator's internal resolution to the 1080p default (one
    step lower on a Deck), leaving any value a player chose alone. The
    table and the rules live in emu_resolution.py, shared with the
    launcher, which applies the same thing again just before each launch
    -- that pass is what reaches an emulator installed by this same
    Create, whose config does not exist until it first runs."""
    if name == WHEEL_WIZARD_NAME:
        # Plays in the real Dolphin, with Dolphin's own config.
        name = "Dolphin"
    emu_resolution.apply(name)


def configure_renderer(name):
    """Dispatches to the entry's own "configure_renderer" handler, if it
    has one -- a no-op for every emulator that doesn't (xemu so far is
    the only one SelfSteam has any reason to set a renderer preference
    for; see _xemu_configure_vulkan's own docstring)."""
    entry = EMULATORS.get(name)
    handler = entry.get("configure_renderer") if entry else None
    if handler:
        handler(entry)


def bootstrap_config(name):
    """Dispatches to the entry's own "bootstrap_config" handler, if it
    has one -- a no-op for every emulator that doesn't need this. No
    current user (Supermodel, the original reason this existed, was
    removed -- see its own removal for why); kept as a real, generic
    hook for whatever needs it next, same pattern as grant_permissions/
    configure_renderer."""
    entry = EMULATORS.get(name)
    handler = entry.get("bootstrap_config") if entry else None
    if handler:
        handler(entry)


def keys_installed(name):
    """Whether keys already exist for this emulator -- keys/firmware are
    a one-time install for the emulator itself, not per-shortcut state,
    so the Emulators tab's own Create-button gate (see render_page's
    em_ready) only requires freshly picking them when neither is
    present yet, letting an existing shortcut's own Edit link land back
    on the tab without permanently blocking Create just because the
    keys picker wasn't touched again. Returns a real, user-meaningful
    label (filename(s) for Ryubing, "keys.txt" for Cemu) or None -- the
    picker shows this directly rather than a vague "installed" label.

    Dispatches to each entry's own "keys_installed" handler (see
    EMULATORS) rather than a single shared implementation -- Ryubing's
    keys are a folder of *.keys files under its config dir, Cemu's is
    one keys.txt under its data dir with a real-key-vs-example-line
    distinction to make; there's no shared layout to generalize over."""
    entry = EMULATORS.get(name)
    handler = entry.get("keys_installed") if entry else None
    return handler(entry) if handler else None


def _ryujinx_family_contents_dirs():
    """Every real bis/system/Contents dir across the whole Ryujinx
    family: Flathub Ryubing (sandboxed) and the AppImage build (shared
    by stable and Canary -- see _switch_keys_dirs' own comment on why
    that's one directory, not two). Firmware installed via any one of
    these should already satisfy the other two, same reasoning as
    _switch_keys_dirs. Not Eden -- its own NAND/firmware directory
    layout isn't confirmed compatible with this NCA-zip-explosion
    format, unlike prod.keys/title.keys, which are a universal format
    regardless of emulator."""
    return [
        _flatpak_config_dir("io.github.ryubing.Ryujinx", "Ryujinx", "bis", "system", "Contents"),
        _xdg_config_dir("Ryujinx", "bis", "system", "Contents"),
        os.path.join(nextendo_root(), "bis", "system", "Contents"),
    ]


def _firmware_marker_path(contents_dir):
    return os.path.join(contents_dir, ".selfsteam-firmware-source")


def _old_firmware_marker_path(contents_dir):
    # Read-only fallback for a marker written before this app's SelfSteam
    # rename -- a real one already exists from prior firmware installs,
    # and losing it would silently regress firmware_installed()'s real-
    # filename display back to the generic "N titles" count-based label.
    return os.path.join(contents_dir, ".gridge-firmware-source")


def _write_source_filename_marker(marker_path, original_path):
    """Generic version of the Ryujinx-family firmware marker above, for
    every other keys/firmware/BIOS install that extracts or copies into
    a directory/config layout with no filename of its own to show back
    (RPCS3's own dev_flash, Vita3K's vs0/sa0 partitions, Cemu's fixed
    keys.txt) -- confirmed live (2026-08-25) that showing each of these
    already-installed pickers' own synthetic description ("firmware
    release:04.9300:...", "font package (3 items)") instead of the real
    file someone actually picked read as wrong/confusing, not just less
    specific. Overwritten on every real install, so picking a different
    file later naturally replaces it."""
    os.makedirs(os.path.dirname(marker_path), exist_ok=True)
    with open(marker_path, "w") as f:
        f.write(os.path.basename(original_path))


def _read_source_filename_marker(marker_path):
    if not os.path.isfile(marker_path):
        return None
    with open(marker_path) as f:
        name = f.read().strip()
    return name or None


def firmware_installed(name):
    """Same idea as keys_installed, for the registered firmware dir --
    but a firmware .zip install (see install_firmware_zip) explodes into
    a directory of NCA-id-named content folders with no real user-facing
    filename of its own, so this instead reads the real filename back
    from the sidecar marker install_firmware_zip writes next to it
    (works whether that zip was uploaded or picked locally, and
    naturally reflects whatever was installed *last*) -- falling back to
    a count-based label ("148 titles") only for firmware installed
    before that marker existed.

    Checks every dir in _ryujinx_family_contents_dirs(), not just
    whichever one this specific entry would itself use -- firmware
    installed via any one of the Ryujinx-family entries should already
    read as installed for the other two. Also backfills any sibling dir
    that's missing the real registered/ content -- see
    _switch_keys_installed's own comment for why this needs to actually
    copy the files here, not just report true: confirmed live, firmware
    installed before this sharing mechanism existed left Ryubing Canary
    AppImage's own directory empty despite this function reporting
    "installed" for it, so Ryujinx Canary itself still complained about
    missing firmware at launch."""
    entry = EMULATORS.get(name)
    if not entry:
        return None
    if name == NEXTENDO_CITRON_NAME:
        registered = _citron_registered_dir()
        if os.path.isdir(registered) and any(n.endswith(".nca") for n in os.listdir(registered)):
            try:
                with open(_firmware_marker_path(os.path.dirname(registered))) as f:
                    return f.read().strip() or "installed"
            except OSError:
                return f"{len(os.listdir(registered))} titles"
        # Copy over firmware another Switch emulator already has.
        for contents_dir in _ryujinx_family_contents_dirs():
            src = os.path.join(contents_dir, "registered")
            if os.path.isdir(src) and os.listdir(src):
                _citron_copy_registered(src, registered)
                marker = _firmware_marker_path(contents_dir)
                if os.path.isfile(marker):
                    shutil.copy2(marker, _firmware_marker_path(os.path.dirname(registered)))
                return firmware_installed(name)
        return None

    dirs = _ryujinx_family_contents_dirs()
    source_contents_dir = None
    for contents_dir in dirs:
        registered_dir = os.path.join(contents_dir, "registered")
        if os.path.isdir(registered_dir) and os.listdir(registered_dir):
            source_contents_dir = contents_dir
            break
    if not source_contents_dir:
        return None

    for contents_dir in dirs:
        if contents_dir == source_contents_dir:
            continue
        dest_registered = os.path.join(contents_dir, "registered")
        if not os.path.isdir(dest_registered):
            os.makedirs(contents_dir, exist_ok=True)
            shutil.copytree(os.path.join(source_contents_dir, "registered"), dest_registered)
            src_marker = _firmware_marker_path(source_contents_dir)
            if os.path.isfile(src_marker):
                shutil.copy2(src_marker, _firmware_marker_path(contents_dir))

    registered_dir = os.path.join(source_contents_dir, "registered")
    count = len(os.listdir(registered_dir))
    marker_path = _firmware_marker_path(source_contents_dir)
    if not os.path.isfile(marker_path):
        marker_path = _old_firmware_marker_path(source_contents_dir)
    if os.path.isfile(marker_path):
        with open(marker_path) as f:
            marker = f.read().strip()
        if marker:
            return marker
    return f"{count} titles"


def _citron_registered_dir():
    return os.path.join(nextendo_citron_root(), "nand", "system", "Contents", "registered")


def _citron_copy_registered(src_registered, dest_registered):
    """Ryujinx keeps firmware as <id>.nca/00 folders; yuzu-family
    emulators like Citron want flat <id>.nca files."""
    if os.path.isdir(dest_registered):
        shutil.rmtree(dest_registered)
    os.makedirs(dest_registered)
    for nca in os.listdir(src_registered):
        src = os.path.join(src_registered, nca)
        part = os.path.join(src, "00")
        shutil.copy2(part if os.path.isdir(src) else src, os.path.join(dest_registered, nca))


def install_keys(name, keys_path):
    """Copies a picked keys file into wherever this emulator actually
    keeps them -- dispatches to each entry's own "install_keys" handler
    (see EMULATORS and keys_installed's own comment for why there's no
    shared implementation). Returns whatever that handler returns (the
    list of files actually copied)."""
    entry = EMULATORS.get(name)
    if not entry:
        raise ValueError(f"No known standalone emulator: {name}")
    handler = entry.get("install_keys")
    if not handler:
        raise NotImplementedError(f"{name} has no install_keys handler")
    return handler(entry, keys_path)


def install_firmware_zip(name, zip_path):
    """Installs a Switch firmware .zip the same way Ryubing's own
    ContentManager.InstallFirmware/InstallFromZip do for a .zip package
    specifically (confirmed via its actual source, not guessed): each
    zip entry's own path already encodes its NCA content id (entries
    look like "<nca-id>.nca/00" or "<nca-id>.nca/<file>"), extracted
    once to a shared temp "<nca-id>.nca/00" layout, then propagated as
    the real "registered" directory into every dir in
    _ryujinx_family_contents_dirs() -- firmware installed via any one
    of the Ryujinx-family entries ends up satisfying all of them, not
    just the one used. Deliberately skips
    ContentManager.VerifyFirmwarePackage -- that's real NCA decryption
    (needs Ryubing's own loaded keyset/LibHac, not safely portable here)
    used only to show a nicer confirmation-dialog message in the GUI
    flow, not required for the install itself to be correct. An invalid
    zip here just means Ryubing finds no valid firmware at next launch,
    same failure mode as picking the wrong file in the GUI's own
    installer."""
    entry = EMULATORS.get(name)
    if not entry:
        raise ValueError(f"No known standalone emulator: {name}")

    extract_root = tempfile.mkdtemp(prefix="selfsteam-firmware-")
    try:
        with zipfile.ZipFile(zip_path) as z:
            for info in z.infolist():
                if info.is_dir():
                    continue
                cleaned = info.filename.replace(".cnmt", "")
                parts = [p for p in cleaned.split("/") if p]
                if not parts:
                    continue
                nca_id = parts[-1]
                # Fragmented NCA: the real file is one level up from a
                # literal "00" part-file name (same check
                # InstallFromZip's own C# does: ncaId.Equals("00") ->
                # use the previous path component instead).
                if nca_id == "00" and len(parts) >= 2:
                    nca_id = parts[-2]
                if ".nca" not in nca_id:
                    continue
                dest_dir = os.path.join(extract_root, nca_id)
                os.makedirs(dest_dir, exist_ok=True)
                with z.open(info) as src, open(os.path.join(dest_dir, "00"), "wb") as dst:
                    shutil.copyfileobj(src, dst)

        if name == NEXTENDO_CITRON_NAME:
            registered = _citron_registered_dir()
            _citron_copy_registered(extract_root, registered)
            with open(_firmware_marker_path(os.path.dirname(registered)), "w") as f:
                f.write(os.path.basename(zip_path))
            return registered
        last_registered_dir = None
        for contents_dir in _ryujinx_family_contents_dirs():
            os.makedirs(contents_dir, exist_ok=True)
            registered_dir = os.path.join(contents_dir, "registered")
            if os.path.isdir(registered_dir):
                shutil.rmtree(registered_dir)
            shutil.copytree(extract_root, registered_dir)
            # A sidecar marker, not anything Ryujinx itself reads --
            # registered/ only ever holds NCA-id-named content folders
            # with no filename of their own, so this is the one place
            # the real, human-readable name of whatever zip was
            # actually installed survives, for firmware_installed's own
            # display. Overwritten on every real install, so picking a
            # different firmware later naturally replaces it -- there's
            # nothing else to "reset" separately.
            with open(_firmware_marker_path(contents_dir), "w") as f:
                f.write(os.path.basename(zip_path))
            last_registered_dir = registered_dir
        return last_registered_dir
    finally:
        shutil.rmtree(extract_root, ignore_errors=True)
    return registered_dir
