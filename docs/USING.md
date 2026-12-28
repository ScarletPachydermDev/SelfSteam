# Using SelfSteam

## Pairing a device

1. In Game Mode, launch the **SelfSteam** shortcut (or open SelfSteam from
   the app menu in Desktop Mode).
2. The code screen shows the address to open, for example
   `http://192.168.1.20:8845`, and a 6-character code.
3. Open the address on your phone or computer and enter the code.

- A code works once, and expires after 10 minutes unused; the screen shows
  the new one by itself.
- A login lasts 12 hours. Tick **Remember this device** to stay logged in
  for 90 days, renewed each time you use it.
- Any controller button or key closes the code screen. It also closes by
  itself once you log in.

## Home

- **Add new shortcut** opens the tabs below.
- Your shortcuts are grouped into **Games** (RetroArch, emulator and recomp
  games in one grid, each kind after a line in its colour), **Sites**,
  **Apps**, and **Manually added** (shortcuts added in Steam itself).
- Each poster has **Edit** (back to the tab it was made with, filled in) and
  **Remove**. Hovering a poster shows its file and emulator, its site's
  address, or the app's package.

### Removing a shortcut

- Removing the last game that uses an emulator, RetroArch core or Helium
  removes that program too. Its settings and saves stay, so adding a game
  again brings everything back. The Remove page tells you before.
- A game you uploaded is deleted with its shortcut: the button reads
  **Remove shortcut and game file**.
- Removing an app's shortcut asks whether to uninstall the app too.
- Flatpak runtimes that no app needs any more are removed as well, to free
  their space.

### Several Steam accounts

Home shows the library of the account signed in to Steam, and new shortcuts go
to it. Emulators and apps are shared: one stays installed while a shortcut in
any account uses it. Removing a shortcut leaves the other accounts' own, and a
game file one of them uses is kept. Each account gets its own SelfSteam
shortcut, a few minutes after it first signs in; Steam restarts once for it.

## Updates

The flap on Home's right edge opens the Updates sidebar. It lists what
SelfSteam installed (emulators, apps, RetroArch and its cores, recomps,
Preflight) with the version installed, the new one when there is one, and
the games each one runs. **Update all**, **Check for updates** and an
**Automatic updates** switch (daily) are at the top. A recomp that has to be
recompiled for its update links to its setup page with your files already
picked.

**Update all** includes SelfSteam itself, last: it restarts, so the page is
away for a few seconds. Automatic updates leave SelfSteam to you.

## Tabs

- **URL**: a website or streaming service, opened fullscreen in Helium.
  Tick DRM for services that need it. A small SelfSteam extension lets any
  controller move around the site.
- **Apps**: Flathub, Flatpark and a few AppImages. Installed for you if
  needed.
- **RetroArch**: pick a console and upload or pick a ROM. SelfSteam installs
  RetroArch and the core, and any BIOS files you upload.
- **Emulators**: pick an emulator and a game. Upload keys and firmware where
  the emulator needs them, and DLC and updates for Switch and PS4 games.
  Optional **Preflight** toggle for controllers.
- **Recomp/decomp**: native PC versions of console games, from
  RecompLauncher's catalog. Pick a game and give it your copy: SelfSteam
  checks it is the right one (region and version), sets the recomp up and
  adds the shortcut. Each game's own settings can be changed from the page
  or the shortcut's Edit. Recomps without Easy Setup are on the Manual
  Setup tab.

When a ROM picked on the RetroArch or Emulators tab has a recomp, a card
under it links there.

Artwork comes from SteamGridDB; you can pick other images before creating
the shortcut.

## Saving

Changes are queued. **Save changes and restart Steam** writes them and
restarts Steam, since Steam only reads its shortcuts when it starts. A
"Restarting Steam…" screen covers the TV while Steam is down.

## Things SelfSteam does for you

- A plugged-in drive Game Mode does not mount by itself (NTFS, exFAT) gets
  a **Mount** button in the file browser. It has to be mounted again after
  a restart or after being unplugged before games on it can start.
- Archives (zip, 7z, rar) are unpacked next to themselves, and the archive
  goes to the bin.
- Switch `.nsz` games, updates and DLC are converted to `.nsp`.
- 3D consoles render at 1080p by default (one step lower on a Steam Deck);
  a resolution you set yourself is never changed.
- N64 games in RetroArch get their black borders cropped automatically.
- Dolphin builds a game's shaders before it starts, so effects do not
  stutter the first time they appear.
- Dolphin and PCSX2 games with a widescreen code or patch fill a 16:9
  screen. Turn one off in the emulator and it stays off.
- RetroArch keeps saves in one folder per console (`saves/Nintendo 64/`
  and so on), so same-named games on two consoles never share a save.
- Each emulator keeps one shader cache, so a new shortcut for a game does
  not build its shaders again.

### Emulator settings SelfSteam changes

So games start straight into play with a controller, SelfSteam sets a few
things in the emulators' own settings. Each one is set once or only when
missing, so a choice you make in the emulator stays.

- **Your game folder** is added to the game list of Dolphin, Ryubing,
  Cemu and Flycast.
- **Fullscreen**: Dolphin, M64Py and Nextendo open fullscreen.
- **Dolphin** no longer asks to send usage statistics. The answer is no.
- **Renderer**: xemu uses Vulkan, and so does Flycast when none is chosen.
- **Sound**: Cemu is moved to Cubeb when it is set to a Windows-only
  option. Ryujinx builds set to "Dummy" (no sound) are moved to SDL2.
- **RetroArch**, once only: a controller button combo opens the menu,
  and the game is saved when you quit and loaded when you start it.
- **Folder access**: emulators that ship without it (gopher64) can read
  your games.
- **Gamescope layer**: Flatpak emulators run with
  `DISABLE_GAMESCOPE_WSI=1`, which stops a "non-hooked swapchain" Vulkan
  dialog at start. It costs HDR. To keep the layer for one emulator, run
  `flatpak override --user --env=DISABLE_GAMESCOPE_WSI=0 <app id>` and
  SelfSteam leaves that emulator alone.
