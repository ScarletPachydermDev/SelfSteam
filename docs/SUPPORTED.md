# Supported

SelfSteam is made for Linux on x86_64 (x64) only: the Steam Deck, the
Steam Machine, and x86_64 Linux PCs with a Steam gamescope session. It does
not run on Windows or macOS. The Flatpak is built for x86_64,
and so are the emulators and AppImages it installs.

## Emulators tab

Installed from Flathub, or as AppImages from their developers:

Azahar, BigPEmu, Cemu, Dolphin, DuckStation, Eden, Flycast, gopher64,
Lichii, M64Py, melonDS, PCSX2, Play!, PPSSPP, Rosalie's Mupen GUI, RPCS3, Ryubing
(and Ryubing Canary), shadPS4, Vita3K, Wheel Wizard, xbased, xemu, Xenia Canary.

Every one of them can use [Preflight](https://github.com/ScarletPachydermDev/Preflight)
for controllers.

### Nextendo

Hidden since the Nextendo service shut down; shortcuts made with it still
open and edit. The Emulators tab's third source, beside Flathub and AppImage, installs the
[Nextendo Network](https://nextendo.network) builds, which have their own
accounts and online play: Ryujinx Nextendo and Citron Nextendo, both kept in
their own portable folders. On a game's first launch SelfSteam takes the
emulator straight to the Nextendo sign-in in a browser. The notice under the
pickers names the exact game version Nextendo needs for online play. Ryujinx
Nextendo also takes a shader cache (a zip or the cache files) for the game.

## RetroArch tab

Each console with the cores SelfSteam offers for it:

| Console | Cores |
|---|---|
| Atari 2600 | Stella |
| Atari 7800 | ProSystem |
| Atari Lynx | Beetle Lynx, Handy |
| ColecoVision | Gearcoleco |
| Commodore 64 | VICE x64, VICE x64sc |
| Commodore Amiga | PUAE |
| Game Boy | Gambatte, SameBoy |
| Game Boy Advance | mGBA, VBA-M |
| Game Boy Color | Gambatte, SameBoy |
| Intellivision | FreeIntv |
| MSX | blueMSX, fMSX |
| Neo Geo | FinalBurn Neo |
| Neo Geo Pocket | Beetle NeoPop |
| Nintendo (NES) | FCEUmm, Mesen, Nestopia, QuickNES |
| Nintendo 3DS | Azahar, Citra |
| Nintendo 64 | Mupen64Plus-Next, ParaLLEl N64 |
| Nintendo DS | DeSmuME, melonDS |
| PlayStation 1 | Beetle PSX HW, PCSX-ReARMed, SwanStation |
| PlayStation 2 | LRPS2 |
| PSP | PPSSPP |
| Sega 32X | PicoDrive |
| Sega CD | Genesis Plus GX |
| Sega Dreamcast | Flycast |
| Sega Game Gear | Genesis Plus GX |
| Sega Genesis | BlastEm, Genesis Plus GX |
| Sega Master System | Genesis Plus GX |
| Sega Saturn | Beetle Saturn, Kronos |
| Super Nintendo | bsnes, Mesen-S, Snes9x |
| TurboGrafx-16 / PC Engine | Beetle PCE, Beetle PCE Fast |
| Vectrex | vecx |
| WonderSwan | Beetle WonderSwan |

## Apps tab

Any app on Flathub or [Flatpark](https://flatpark.org), plus these
AppImages, installed from their own GitHub releases: 240-MP, Filepad, Infinity
Launcher, Lichii, Minigalaxy, Quiver Launcher, RecompLauncher, xbased, XJAUS, Xodus Nexus.
[Apotris](https://akouzoukos.com/apotris) and
[TETR.IO](https://tetr.io/about/desktop/) are listed there too, installed
from their own sites.

The Others source also has apps that are not on Flathub but ship a
`.flatpak` bundle on GitHub: Archivist (an archive.org browser) and Deck
Video Player. They install and run like any Flatpak.

## URL tab

Any website or streaming service, opened in Helium in its own fullscreen
window, usable with any controller.

## Recomp/decomp tab

Recomps and decomps listed by [RecompLauncher](https://recomplauncher.com)
that run on Linux, natively or through Proton when only a Windows build
exists. Ones that cannot run on Linux are greyed out as "Not Linux
compatible".

Also listed is a build RecompLauncher doesn't have, with online play on the
Infinity network: Need for Speed Underground 2
([Overbright](https://github.com/InfinityMP/overbright)). Signing in to
Infinity is done once in Infinity Launcher (Apps tab, Others).
