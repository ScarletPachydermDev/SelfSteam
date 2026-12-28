#!/usr/bin/env python3
"""SelfSteam: headless web UI for adding Steam shortcuts from another
device while the target machine is in Game Mode. No JavaScript by
design -- plain HTML forms, server-rendered, one request per step,
except two small deliberate exceptions (dark-mode toggle, login
auto-submit), both explicit user requests.

Reuses the exact same backend create_webapp.py/sgdb_client.py/
shortcuts_vdf.py already use for the GTK app; the only new pieces here
are the maintenance-window sequencing (see maintenance.py, needed
because a shortcuts.vdf write while Steam is running gets silently
clobbered) and screen-pairing auth (see auth.py).

Three-column layout: left (search + browser picker + Add button,
pinned to the bottom), middle (SGDB matches, or a direct-SGDB-search
override via the magnifying glass), right (artwork, all 5 categories
always shown). Styling mirrors the GTK desktop app's own MainWindow
(gui.py): same accent blue, boxed-list look, Helvetica. gui.py itself
isn't importable here -- it requires libadwaita at module level, not
available for this headless server's native Python on the host.

Browser note: every site opens in Helium (helium.py), downloaded when the
first shortcut is created.
"""
import html
import http.cookies
import json
import os
import re
import shlex
import socket
import subprocess
import threading
import tempfile
import time
import unicodedata
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import auth
import config
import create_webapp
import appimage_apps
import flatpak_bundle_apps
import flatpark_browse
import flathub_browse
import helium
import host_exec
import maintenance
import pending_queue
import recomp_manual
import recomp_match
import recomps
import recomp_settings
import release_files
import multipart_upload
import nsp_metadata
import archives
import disc_images
import drives
import shutil
import ra_overscan
import retroarch_cores
import standalone_emulators
import service_resolver
import sgdb_client as sgdb
import steam_paths
import updater

# Functions, grouped:
#
# Page chrome (header, badges, warnings):
#   _info_tooltip_icon_html/_sgdb_key_badge_html/_hostname/_steam_warning_html/
#     _queue_actions_html -- small HTML fragments shared across every page.
#   render(body, ...) -- wraps a body fragment in the full page shell (header, styles, scripts).
#
# Shared state/URL-building helpers (one flavor per tab: bare/ra_/em_):
#   _hidden_state_fields/_ra_hidden_fields -- hidden <input>s carrying a tab's own state forward.
#   _state_qs/_ra_qs/_em_qs -- state dict -> query string.
#   _ra_url/_em_url -- state dict -> a full /new URL for that tab.
#   _ra_state_from_params/_em_state_from_params -- request params -> a tab's own state dict.
#   _url_browser_html -- the URL tab's Helium card and its DRM checkbox.
#
# URL tab:
#   _url_tab_panel_html -- the tab's own left-column form.
#   _display_name/_sgdb_search_bar_html -- the SGDB override search box.
#   _match_list_html/_placeholder_matches_html/_middle_column_html -- the matches list/skeleton.
#   _resolve_matches/_fetch_candidates -- real SGDB search + artwork-candidate fetch.
#
# RetroArch tab (ra_ prefix):
#   _ra_resolve_relpath/_ra_safe_join -- local file-picker path resolution/sandboxing.
#   _ra_breadcrumbs_html/_ra_list_rows/_ra_picker_section -- the local file browser itself.
#   _ra_guess_name_from_filename -- cleans a ROM filename into a real game title (ported from
#       steam-rom-manager's own fuzzy-matcher.ts).
#   _retroarch_tab_panel_html -- the tab's own left-column form.
#   _ra_display_term/_ra_sgdb_search_bar_html/_ra_middle_column_html -- same as the URL tab's own.
#   _ra_loading_artwork_html -- the "searching..." skeleton shown mid-lookup.
#
# Emulators tab (em_ prefix) -- same shape as RetroArch's own:
#   _em_breadcrumbs_html/_em_list_rows/_em_picker_section
#   _em_dlc_classify/_em_dlc_picker_section -- DLC+updates picker,
#     Ryubing and Eden alike (see _DLC_UPDATE_EMULATORS).
#   _emulators_tab_panel_html
#   _em_display_term/_em_sgdb_search_bar_html/_em_middle_column_html
#
# Shared artwork/tab-bar/page assembly:
#   _artwork_picker_html -- the 5-category artwork grid, real results or skeleton.
#   _tab_bar_targets_html/_tab_bar_html -- the URL/Apps/RetroArch/Emulators tab strip.
#   render_page -- the single page-builder every state (home, loading, results) goes through.
#
# Whole-page renderers:
#   render_login/render_done/render_restarting/render_pending/render_settings/
#     render_remove_confirm/render_gallery -- top-level pages besides /new.
#   _queue_edit_rename_cleanup -- cleans up an old shortcut entry when an edit renames it.
#   _poster_card_html -- one shortcut's card on the gallery.
#   _updates_flap_html/_updates_list_html -- Home's Updates sidebar, what updater.py keeps up to date.
#
# Background commit:
#   _run_commit_in_background -- the actual Steam-stop/write/restart work, run off-thread.
#
# HTTP:
#   class Handler -- the request handler itself (do_GET/do_POST and every /route).
#   main() -- starts the ThreadingHTTPServer.
#
PORT = int(os.environ.get("SELFSTEAM_SERVER_PORT", "8845"))
SESSION_COOKIE = "selfsteam_session"
REMEMBER_COOKIE = "selfsteam_remember"
_DARKREADER_PATH = os.path.join(os.path.dirname(__file__), "vendor", "darkreader.js")
_POSTER_FRAME_PATH = os.path.join(os.path.dirname(__file__), "vendor", "poster-frame.webp")
_NAME_FIELD_WAND_PATH = os.path.join(os.path.dirname(__file__), "vendor", "name-field-wand.webp")
# Real screenshots of RPCS3's own first-install dialogs (its "Welcome"
# wizard and firmware-install confirmation) -- shown inline in the
# Emulators tab's own RPCS3 firmware warning (see
# _emulators_tab_panel_html's rpcs3_firmware_warning) so someone knows
# exactly what to look for on their server's screen, rather than
# guessing from text alone.
_RPCS3_WELCOME_SCREENSHOT_PATH = os.path.join(os.path.dirname(__file__), "vendor", "rpcs3-welcome.png")
_RPCS3_FIRMWARE_INSTALLER_SCREENSHOT_PATH = os.path.join(os.path.dirname(__file__), "vendor", "rpcs3-firmware-installer.png")
# RA tab's own console picker icons (retroarch_cores.CONSOLE_ICON_SLUGS)
# -- one directory, unlike every other /vendor/ file above (each its
# own explicit route), since there are 31 of them; served generically
# below with a basename-only (no path traversal) + real-file check.
_CONSOLE_ICONS_DIR = os.path.join(os.path.dirname(__file__), "vendor", "console-icons")
# Emulators tab's own picker icons (standalone_emulators.EMULATOR_ICON_SLUGS)
# -- same generic-directory-route reasoning as _CONSOLE_ICONS_DIR above.
_EMULATOR_ICONS_DIR = os.path.join(os.path.dirname(__file__), "vendor", "emulator-icons")
_ADD_FORM_ID = "selfsteam-add-form"
_SEARCH_ICON_SVG = (
    '<svg width="19" height="19" viewBox="0 0 24 24" fill="none" stroke="white" '
    'stroke-width="3" stroke-linecap="round"><circle cx="11" cy="11" r="7"></circle>'
    '<line x1="21" y1="21" x2="16.65" y2="16.65"></line></svg>'
)
# "Steam Deck" from Kenney's Input Prompts (kenney.nl, CC0), cropped, in the
# text's own colour.
_STEAM_DECK_ICON_SVG = (
    '<svg width="30" height="15" viewBox="8 20 48 24" fill="currentColor" aria-hidden="true"><path d="M51 24 L50.75 23.3 Q50.45 23 50 23 49.6 23 49.3 23.3 49 23.6 49 24 49 24.45 49.3 24.7 49.6 25 50 25 L50.75 24.7 51 24 M12 20 L52 20 Q56 20 56 24 L56 36 Q56 44 48 44 L16 44 Q8 44 8 36 L8 24 Q8 20 12 20 M12.95 30.7 Q11 30.7 11 32.65 L11 34.75 Q11 36.7 12.95 36.7 L15.05 36.7 Q17 36.7 17 34.75 L17 32.65 Q17 30.7 15.05 30.7 L12.95 30.7 M13 23 L13 25 11 25 11 27 13 27 13 29 15 29 15 27 17 27 17 25 15 25 15 23 13 23 M21 23 Q19 23 19 25 L19 39 Q19 41 21 41 L43 41 Q45 41 45 39 L45 25 Q45 23 43 23 L21 23 M49 26 L48.75 25.3 Q48.45 25 48 25 47.6 25 47.3 25.3 47 25.6 47 26 47 26.45 47.3 26.7 L48 27 48.75 26.7 49 26 M48.95 30.7 Q47 30.7 47 32.65 L47 34.75 Q47 36.7 48.95 36.7 L51.05 36.7 Q53 36.7 53 34.75 L53 32.65 Q53 30.7 51.05 30.7 L48.95 30.7 M51 28 L50.75 27.3 Q50.45 27 50 27 49.6 27 49.3 27.3 49 27.6 49 28 49 28.45 49.3 28.7 49.6 29 50 29 L50.75 28.7 51 28 M53 26 L52.75 25.3 Q52.45 25 52 25 51.6 25 51.3 25.3 51 25.6 51 26 51 26.45 51.3 26.7 51.6 27 52 27 L52.75 26.7 53 26"></path></svg>'
)
# RecompLauncher's own mark for a game with Easy Setup.
_EASY_SETUP_ICON_SVG = (
    '<svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.6" '
    'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M13 2 4 14h7l-1 8 9-12h-7z"/></svg>'
)
# Apps tab: links out to an app's own real homepage (Flathub's own
# listing, or the AppImage entry's own project page -- see
# appimage_apps.APPS' own "homepage" field).
_EXTERNAL_LINK_ICON_SVG = (
    '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
    'stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round">'
    '<path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"></path>'
    '<polyline points="15 3 21 3 21 9"></polyline><line x1="10" y1="14" x2="21" y2="3"></line></svg>'
)
# Apps tab: marks a card whose app already has a Steam shortcut (see
# create_webapp.list_gridge_shortcuts' own apps_app_id field).
_CHECK_ICON_SVG = (
    '<svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="#2ea04a" '
    'stroke-width="3" stroke-linecap="round" stroke-linejoin="round">'
    '<polyline points="20 6 9 17 4 12"></polyline></svg>'
)
# Original artwork (not copied from anywhere) -- same crescent-moon/sun
# toggle *concept* as sites like dekudeals.com use, but their actual
# icon is a Font Awesome 6 Pro glyph (a paid, licensed icon font), so
# it isn't something to copy/bundle here. currentColor picks up
# .icon-btn-round's color, so it matches the other header icons.
_MOON_ICON_SVG = (
    '<svg width="24" height="24" viewBox="0 0 24 24" fill="currentColor">'
    '<path d="M20.5 14.7A8.6 8.6 0 0 1 9.3 3.5a.6.6 0 0 0-.7-.9A10 10 0 1 0 21.4 15.4a.6.6 0 0 0-.9-.7Z"></path></svg>'
)
_SUN_ICON_SVG = (
    '<svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
    'stroke-width="2" stroke-linecap="round"><circle cx="12" cy="12" r="4.5"></circle>'
    '<path d="M12 2.5v2.5M12 19v2.5M4.6 4.6l1.8 1.8M17.6 17.6l1.8 1.8M2.5 12h2.5M19 12h2.5'
    'M4.6 19.4l1.8-1.8M17.6 6.4l1.8-1.8"></path></svg>'
)
_HEART_ICON_SVG = (
    '<svg width="22" height="22" viewBox="0 0 24 24" fill="currentColor">'
    '<path d="M12 21s-6.7-4.35-9.3-8.2C.8 9.9 1.8 6.3 4.7 5c2.2-1 4.6-.2 5.9 1.6C11.9 8.4 12 8.6 12 8.6'
    's.1-.2 1.4-2C14.7 4.8 17.1 4 19.3 5c2.9 1.3 3.9 4.9 2 7.8C18.7 16.65 12 21 12 21Z"></path></svg>'
)
_BACK_ICON_SVG = (
    '<svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" '
    'stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round">'
    '<path d="M15 5 7 12l8 7"></path></svg>'
)
# Standard "none/prohibited" pictograph (circle + diagonal slash) --
# generic enough it isn't anyone's particular icon set, safe to draw
# directly rather than needing to source one. Sized in % so it scales
# with whatever cell it lands in, from the small Icon category up to
# the much bigger Vertical Grid one.
_NO_ARTWORK_ICON_SVG = (
    '<svg viewBox="0 0 24 24" fill="none" stroke="#9a9a9a" stroke-width="2" '
    'stroke-linecap="round" style="width:35%;height:35%">'
    '<circle cx="12" cy="12" r="9"></circle><line x1="6" y1="18" x2="18" y2="6"></line></svg>'
)
# Poster overlay icons (gallery/home page): edit, remove -- exact path
# from the design handoff's own HTML source (steam-webapp-creator/
# "Copy of Three-column UI draft"), not reconstructed from scratch.
# stroke="currentColor" so it follows .poster-icon-btn's own color
# instead of a hardcoded white.
_EDIT_NAME_ICON_SVG = (
    '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">'
    '<path d="M12 20h9"></path><path d="M16.5 3.5a2.12 2.12 0 0 1 3 3L7 19l-4 1 1-4Z"></path></svg>'
)
_TRASH_ICON_SVG = (
    '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">'
    '<polyline points="3 6 5 6 21 6"></polyline>'
    '<path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"></path>'
    '<path d="M10 11v6"></path><path d="M14 11v6"></path>'
    '<path d="M9 6V4a1 1 0 0 1 1-1h4a1 1 0 0 1 1 1v2"></path></svg>'
)
# Real SVG (stroke-width/stroke-linecap control thickness and give
# exact centering) instead of the "x" text glyph used first -- a font
# glyph's own metrics/baseline made it look thin and slightly
# off-center inside the circle, not reliably fixable with CSS alone.
_X_ICON_SVG = (
    '<svg width="10" height="10" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="4" stroke-linecap="round">'
    '<path d="M5 5L19 19M19 5L5 19"></path></svg>'
)
# Same polyline shape/stroke as every <select>'s own CSS background-
# image chevron (see the select{} rule's own comment), just as a real
# element instead of a background-image -- the DLC+updates picker's own
# "+" add-row needs this to only exist when the picker's actually open,
# which a static background-image can't conditionally do. currentColor,
# not the select chevron's own hardcoded #888 -- this one needs to
# follow .dlc-add-row's own :hover color shift.
_CHEVRON_UP_ICON_SVG = (
    '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" '
    'stroke-linecap="round" stroke-linejoin="round"><polyline points="6 15 12 9 18 15"></polyline></svg>'
)
# Real icon (from info-circle-svgrepo-com.svg, fill swapped to
# currentColor so it follows .info-icon's own color) rather than a
# CSS circle + "i" glyph -- same reasoning as _X_ICON_SVG's own switch
# away from a text glyph, an italic "i" character's own metrics never
# sat centered in a small circle no matter how it was nudged.
_INFO_ICON_SVG = (
    '<svg width="16" height="16" viewBox="0 0 24 24" fill="currentColor">'
    '<path d="M12 2C6.486 2 2 6.486 2 12s4.486 10 10 10 10-4.486 10-10S17.514 2 12 2zm0 18c-4.411 0-8-3.589-8-8s3.589-8 8-8 8 3.589 8 8-3.589 8-8 8z"/>'
    '<path d="M11 11h2v6h-2zm0-4h2v2h-2z"/></svg>'
)


def _info_tooltip_icon_html(tooltip_text):
    """Default inline "hover for info" icon next to a label -- native
    title tooltip (no JS needed), _INFO_ICON_SVG sized/positioned to sit
    inline with surrounding label text rather than dropping to its own
    line or looking vertically off. Use this for any future info icon
    instead of re-deriving the styling each time."""
    return (
        '<span style="cursor:help;display:inline-flex;align-items:center;justify-content:center;'
        'vertical-align:middle;position:relative;top:-0.15rem;color:var(--text-dim)" '
        f'title="{html.escape(tooltip_text)}">{_INFO_ICON_SVG}</span>'
    )


# (basename, display title, candidate-fetcher, cell width, cell height)
# -- basenames and the *relative* proportions between categories match
# gui.py's own ARTWORK_CATEGORIES exactly (170x255, 260x121, 320x104,
# 160x100, 100x100); actual on-screen size is computed per category in
# _artwork_picker_html from the real viewport height, not a fixed scale.
ARTWORK_CATEGORIES = [
    ("grid_vertical", "Vertical Grid", sgdb.get_vertical_grid_candidates, 170, 255),
    ("grid_horizontal", "Horizontal Grid", sgdb.get_horizontal_grid_candidates, 260, 121),
    ("hero", "Hero", sgdb.get_hero_candidates, 320, 104),
    ("logo", "Logo", sgdb.get_logo_candidates, 160, 100),
    ("icon", "Icon", sgdb.get_icon_candidates, 100, 100),
]

PAGE_HEAD = """<!doctype html>
<html><head><meta charset="utf-8">
<script>
// Dark mode is applied by Dark Reader at the end of the page, so every
// real navigation would flash white first. When it's on, paint the page
// dark at once and keep the content hidden until Dark Reader has run
// (PAGE_TAIL removes the class; the timeout is a safety net).
if (localStorage.getItem("selfsteam-dark-mode") === "1") {
  document.documentElement.className += " ss-dark-pending";
  // Counted from when the page has fully arrived, so a slow page can't
  // show before Dark Reader runs.
  document.addEventListener("DOMContentLoaded", function () {
    setTimeout(function () { document.documentElement.classList.remove("ss-dark-pending"); }, 1500);
  });
}
</script>
<style>html.ss-dark-pending { background: #181a1b; } html.ss-dark-pending body { visibility: hidden; }</style>
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>SelfSteam</title>
<link rel="icon" type="image/png" href="/vendor/favicon.png">
<!--EXTRA_HEAD-->
<style>
/* Inter, bundled (vendor/fonts, OFL), so a page makes no request to
   Google Fonts and looks the same with no internet. One variable file
   covers every weight. */
@font-face {
  font-family: 'Inter'; font-style: normal; font-weight: 100 900; font-display: swap;
  src: url(/vendor/fonts/InterVariable.woff2) format('woff2');
}
</style>
<style>
/* Palette/spacing/radii lifted from the "Three-column UI draft" design
   handoff (Claude Design mockup) -- draft placeholder tokens per its
   own README, reconciled here as the real values rather than kept
   pixel-for-pixel, but the shape (pill inputs, flat cards, segmented
   tab bar, pastel accent) is the deliberate target look. */
:root {
  --accent: #0095ff;
  --accent-text: #ffffff;
  --success-bg: #eaf7ec; --success-border: #bfe3c4; --success-text: #2f7a3d;
  --bg: #f2f2f2;
  --card-bg: #ffffff;
  --border: #e6e6e6;
  --input-border: #ddd;
  --text: #1a1a1a;
  --text-dim: #8a8a8a;
  --skeleton: #e4e4e4;
}
* { box-sizing: border-box; }
html, body { height: 100%; }
body {
  font-family: 'Inter', system-ui, sans-serif;
  background: var(--bg); color: var(--text); margin: 0;
  display: flex; flex-direction: column; height: 100vh;
}
::placeholder { color: #9a9a9a; }
header.selfsteam-header {
  background: var(--card-bg); border-bottom: 1px solid var(--border);
  padding: 1.1rem 2rem; display: flex; align-items: center; justify-content: space-between;
  flex-wrap: wrap; gap: 1rem; flex: 0 0 auto;
}
.selfsteam-header-left { display: flex; align-items: center; gap: 1rem; }
/* Only meaningful inside the mobile header redesign (see its own CSS
   comment) -- a real, always-present element rather than a media-query
   trick alone, so it needs an explicit inert default here for desktop,
   where .selfsteam-header-left stays a real flex box and this would
   otherwise render as a bare zero-content flex item taking up space. */
.selfsteam-header-break { display: none; }
/* Type scale for the header and Home: 0.85rem for controls and labels
   (buttons, badge, counter), 1rem for group headings (in capitals),
   1.25rem for the page title, 1.5rem for Home's headings and add cards. */
.selfsteam-header-title strong { font-size: 1.25rem; font-weight: 700; letter-spacing: -0.01em; }
.selfsteam-header-actions { display: flex; gap: 0.6rem; align-items: center; }
.icon-btn-round {
  width: 3rem; margin: 0; padding: 0; height: 3rem; border-radius: 10px;
  border: none; background: var(--card-bg); color: var(--text-dim);
  display: flex; align-items: center; justify-content: center; font-size: 1.2rem; cursor: pointer;
  text-decoration: none;
}
/* Links back to the shortcut gallery (the real home page) from
   anywhere else in the app. */
.back-btn { width: 3.2rem; height: 3.2rem; }
/* The logo takes the back button slot on top-level pages. */
.selfsteam-logo { display: block; flex: 0 0 auto; object-fit: contain; }
.queue-actions { display: flex; align-items: center; gap: 0.6rem; }
/* The Save button and the SGDB badge share one pill: same height,
   padding, font and weight. */
.restart-btn, .sgdb-key-badge {
  box-sizing: border-box; height: 2.5rem; padding: 0 1.2rem; border-radius: 20px;
  display: inline-flex; align-items: center; font-family: inherit; font-size: 0.85rem;
  font-weight: 700; line-height: 1;
}
.restart-btn {
  width: auto; margin: 0;
  background: #1a1a1a; color: #fff; white-space: nowrap;
  /* A near-black fill on a light page is exactly the kind of color
     Dark Reader's inversion tends to map close to its own dark-mode
     background -- confirmed live, the button became indistinguishable
     from the page once dark mode was on. A border isn't dependent on
     that fill/background transform at all, so the button stays
     visible regardless of what Dark Reader does with the background
     color. */
  border: 1px solid #4a4a4a;
}
.restart-btn:disabled { background: #d8d8d8; color: #9a9a9a; border-color: #d8d8d8; cursor: not-allowed; }
.queue-counter {
  width: 1.9rem; height: 1.9rem; flex: 0 0 auto; border-radius: 50%;
  background: var(--accent); color: #fff; display: flex; align-items: center; justify-content: center;
  font-size: 0.85rem; font-weight: 700; text-decoration: none;
}
.queue-counter.empty { background: #d8d8d8; color: #9a9a9a; }
.sgdb-key-badge {
  width: auto; margin: 0; gap: 0.4rem; cursor: pointer; text-decoration: none;
  background: var(--success-bg); border: 1px solid var(--success-border); color: var(--success-text);
}
.sgdb-key-badge.unverified {
  background: #fdf3d9; border-color: #f0d68a; color: #8a6d1a;
}
.steam-warning-banner {
  background: #fdf3d9; border-bottom: 1px solid #f0d68a; color: #8a6d1a;
  padding: 0.7rem 2rem; font-size: 0.9rem; text-align: center; flex: 0 0 auto;
}
/* min-height:0 everywhere down this flex chain is load-bearing: flex
   items default to min-height:auto, which refuses to shrink below
   their content size and lets real content (e.g. many artwork
   thumbnails) push main/.selfsteam-columns/the cards taller than the
   viewport -- which then cascades into align-items:stretch handing
   every column that same inflated height, so a column with only one
   real content row (flex:1) stretches it to fill that whole inflated
   height instead of a sane share of the actual screen. Setting
   min-height:0 lets each level actually respect its bounded height
   and overflow internally (see .card's overflow-y:auto) instead. */
main { width: 100%; padding: 1.25rem; flex: 1; min-height: 0; display: flex; flex-direction: column; }
/* flex-wrap deliberately off here: with wrap enabled, a flex line's
   cross size gets computed from its items' content instead of the
   container's own (bounded) height, so align-items:stretch silently
   stopped capping the columns and one tall column's real content
   (e.g. the artwork column's images) pushed the whole page taller.
   Wrapping only ever matters for the stacked mobile layout below,
   which sets its own rules including flex-wrap. */
.selfsteam-columns { display: flex; gap: 1rem; align-items: stretch; flex-wrap: nowrap; flex: 1; min-height: 0; }
.selfsteam-left, .selfsteam-middle, .selfsteam-right { display: flex; flex-direction: column; min-height: 0; }
.selfsteam-left, .selfsteam-middle { flex: 1 1 300px; min-width: 280px; }
.selfsteam-right { flex: 1.4 1 400px; min-width: 320px; }
/* Pins the Add button to the bottom of the left column regardless of
   how much is above it, as long as the column has real height to grow
   into -- which align-items:stretch on .selfsteam-columns guarantees. */
.selfsteam-spacer { flex: 1 1 auto; }
.card {
  background: var(--card-bg); border: 1px solid var(--border);
  border-radius: 12px; padding: 0.85rem; display: flex; flex-direction: column; gap: 0.9rem;
  flex: 1; min-height: 0; overflow-y: auto;
}
.card h2 { font-size: 0.85rem; font-weight: 700; color: var(--text); margin: 0; }
/* Groups a label with its own field so the form's larger inter-field
   gap (0.9rem, set on the URL tab's <form>) doesn't also apply between
   a label and the input right below it -- that read as titles being
   too far from their fields. */
.field-group { display: flex; flex-direction: column; gap: 0.35rem; }
label.field-label {
  display: block; font-size: 1.05rem; font-weight: 700; color: var(--text);
  letter-spacing: 0.01em; margin: 0;
}
.required-asterisk { color: #c00; }
input[type=text], select {
  width: 100%; padding: 0.8rem 1.1rem; font-size: 0.9rem; font-family: inherit;
  border: 1px solid var(--input-border); border-radius: 20px; background: #fff; color: var(--text);
  appearance: none; outline: none;
}
/* select's own appearance:none (above) drops the native dropdown arrow
   entirely with nothing put back -- every <select> in the app (browser
   picker, emulator picker, Apps category picker) was silently missing
   one. A plain inline SVG chevron via background-image, not a real
   element -- text-dim so it's visible on both the light input
   background and (via currentColor not being used here) doesn't need
   a separate dark-mode variant. */
select {
  padding-right: 2.4rem;
  background-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24' fill='none' stroke='%23888' stroke-width='2.5' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpolyline points='6 9 12 15 18 9'%3E%3C/polyline%3E%3C/svg%3E");
  background-repeat: no-repeat;
  background-position: right 1rem center;
  background-size: 1rem;
}
input[type=text]:focus, select:focus { border-color: var(--accent); }
/* A real on/off pill, not a plain checkbox -- the standard CSS-only
   technique (hide the real checkbox, style its sibling <span> as the
   track, :checked drives both the track's fill color and the thumb's
   position), so no JS is needed and the underlying element stays a
   genuine checkbox for the form to submit. Introduced for the
   Emulators tab's own "Enable preflight" toggle -- every other on/off
   setting here (Couch Mode included) still renders as a plain
   checkbox, this isn't a global restyle. */
.toggle-switch { display: inline-flex; align-items: center; gap: 0.5rem; cursor: pointer; }
.toggle-switch input[type=checkbox] { position: absolute; opacity: 0; width: 0; height: 0; }
.toggle-switch:has(input:disabled) { opacity: 0.5; cursor: not-allowed; }
.toggle-switch-track {
  position: relative; flex: 0 0 auto; width: 2.2rem; height: 1.25rem; border-radius: 999px;
  background: var(--border); transition: background 0.15s ease;
}
.toggle-switch-track::after {
  content: ""; position: absolute; top: 2px; left: 2px; width: 1.05rem; height: 1.05rem;
  border-radius: 50%; background: #fff; box-shadow: 0 1px 2px rgba(0, 0, 0, 0.3);
  transition: transform 0.15s ease;
}
.toggle-switch input:checked + .toggle-switch-track { background: var(--accent); }
.toggle-switch input:checked + .toggle-switch-track::after { transform: translateX(0.95rem); }
/* Pairs the pill input with a separate circular search button beside
   it (not an icon glued inside the pill) -- a real type=submit, not
   just decoration, so there's now an explicit click target for
   searching instead of relying on Enter alone. */
.search-field-row { display: flex; align-items: center; gap: 0.6rem; }
.search-field-row .field-with-clear { flex: 1; min-width: 0; }
.field-with-clear {
  display: flex; align-items: center; background: #fff; border: 1px solid var(--input-border);
  border-radius: 20px; padding: 0 0.4rem 0 1.1rem;
}
.field-with-clear input[type=text] { flex: 1; min-width: 0; border: none; padding: 0.85rem 0; border-radius: 0; }
.field-with-clear input[type=text]:focus { border: none; }
/* Accent-filled circle, white icon -- not the bare emoji this used to
   be, since browsers render emoji glyphs in their own fixed colors
   regardless of CSS `color`, so an actual "white icon" needs a real
   SVG instead. */
.search-submit-btn {
  width: 2.9rem; height: 2.9rem; flex: 0 0 auto; margin: 0; padding: 0; border-radius: 50%;
  background: var(--accent); border: none; display: flex; align-items: center; justify-content: center;
  cursor: pointer;
}
.search-submit-btn:disabled { background: #d8d8d8; cursor: not-allowed; }
/* overflow:hidden on the pill container is the real fix here -- a
   disabled <input>'s own UA-drawn background is a plain rectangle that
   otherwise pokes out past the container's rounded corners at the two
   ends (confirmed live: showed up as small grey marks just outside the
   pill's left/right curve). appearance:none alone doesn't suppress it,
   since that swatch isn't part of the textfield "appearance" the
   property controls. */
.field-with-clear input[type=text]:disabled {
  color: var(--text-dim); cursor: not-allowed; background: transparent; border: none;
}
.field-with-clear:has(input[type=text]:disabled) { background: #f0f0f0; overflow: hidden; }
.field-clear-btn {
  width: 1.8rem; height: 1.8rem; flex: 0 0 auto; margin: 0; padding: 0; font-size: 0.9rem; line-height: 1;
  border-radius: 50%; background: transparent; color: #4a4a4a; border: none; text-decoration: none;
  display: flex; align-items: center; justify-content: center;
}
.name-field-icon {
  flex: 0 0 auto; width: 26px; height: 26px; margin-right: 0.5rem; object-fit: contain;
}
/* Hidden once the field actually has a name in it (typed or already
   auto-filled) -- it's a "this can be auto-filled" cue, not permanent
   decoration, so it'd just be clutter sitting next to real text.
   :placeholder-shown is false the moment there's a value, whether that
   value came from typing or from the server's own auto-fill. */
.field-with-clear:has(input:not(:placeholder-shown)) .name-field-icon { display: none; }
/* Information cards: blue, or orange for a warning. The recomp page's
   requirement cards (.rd-hint) look the same. */
.hint-row { display: flex; align-items: flex-start; gap: 0.5rem; font-size: 0.95rem; margin: 0; box-sizing: border-box;
  background: #e8f1fd; border: 1px solid #b6d2f7; border-left: 4px solid #1e88e5; border-radius: 8px;
  padding: 0.6rem 0.8rem; color: #33475b; }
.hint-row.warning { background: #fff3e6; border-color: #f3cda6; border-left-color: #e07b2a; color: #6b3d16; }
.hint-row > span:not(.info-icon) { min-width: 0; overflow-wrap: anywhere; }
.hint-list { margin: 0; padding-left: 1.1rem; }
.hint-list li + li { margin-top: 0.3rem; }
.info-icon {
  flex: 0 0 auto; border-radius: 50%; margin-top: 1px;
  flex-basis: 20px; width: 20px; height: 20px; box-sizing: border-box; border: 2px solid currentColor; color: #1e88e5;
  font: italic 700 0.75rem/1 Georgia, serif;
  display: flex; align-items: center; justify-content: center;
}
.hint-row.warning .info-icon { color: #e07b2a; font-style: normal; }
button, .btn {
  width: 100%; padding: 0.85rem 1.4rem; font-size: 0.9rem; margin-top: 0; font-family: inherit;
  border: none; border-radius: 10px; background: var(--accent); color: var(--accent-text);
  cursor: pointer; font-weight: 700; text-align: center; text-decoration: none; display: block;
}
button.secondary { background: var(--bg); color: var(--text); border: 1px solid var(--input-border); }
/* Fixed compact row height (not flex-grown per row -- that made a
   single real match balloon to fill the whole column). The list
   itself still flexes to fill the card; a generous placeholder row
   count (see _PLACEHOLDER_ROW_COUNT) is what actually keeps the empty
   state looking "full of zebra" rather than the row height doing it. */
.boxed-list { border-radius: 8px; overflow: hidden; display: flex; flex-direction: column; gap: 2px; flex: 1; }
.boxed-list a {
  display: flex; align-items: center; flex: 0 0 auto; height: 2.3rem; padding: 0 0.9rem;
  cursor: pointer; font-size: 0.9rem; color: var(--text); text-decoration: none;
}
.boxed-list a:nth-child(odd) { background: #ececec; }
.boxed-list a:nth-child(even) { background: #f3f3f3; }
.boxed-list a.selected { outline: 2px solid var(--accent); outline-offset: -2px; font-weight: 600; }
/* The list's own rounded corners (.boxed-list's overflow:hidden) clip
   flush against the first/last row -- without matching border-radius
   here too, a selected first/last row's square outline corners get cut
   off by that clip instead of following it. */
.boxed-list a:first-child { border-top-left-radius: 8px; border-top-right-radius: 8px; }
.boxed-list a:last-child { border-bottom-left-radius: 8px; border-bottom-right-radius: 8px; }
/* DLC+updates picker's own added-files list -- deliberately NOT
   .boxed-list (see _em_dlc_picker_section's own row-building comment):
   that class's own "a" rule matches any nested <a> regardless of
   depth, which silently clobbered .remove-file-btn's red-circle-with-X
   styling with a flat grey nth-child stripe and invisible-ish text
   color once it ended up nested a level deeper than a folder/file
   browser row ever is. Striping applied to the row div itself here,
   not to whatever anchor happens to be inside it. */
.dlc-added-list { border-radius: 8px; overflow: hidden; display: flex; flex-direction: column; gap: 2px; }
.dlc-added-row {
  display: flex; align-items: center; gap: 0.6rem; height: 2.3rem; padding: 0 0.9rem; font-size: 0.9rem;
}
.dlc-added-row:nth-child(odd) { background: #ececec; }
.dlc-added-row:nth-child(even) { background: #f3f3f3; }
.dlc-added-row:first-child { border-top-left-radius: 8px; border-top-right-radius: 8px; }
.dlc-added-row:last-child { border-bottom-left-radius: 8px; border-bottom-right-radius: 8px; }
/* The DLC+updates picker's own "add another" row -- a real trailing
   child of .dlc-added-list (not a separate element styled to merely
   resemble one), so it picks up the exact same striping/corner-
   rounding as every real added-item row above it for free, reading as
   "the last slot in this list is always the add action" rather than a
   separate control bolted on underneath. */
.dlc-add-row { position: relative; justify-content: center; cursor: pointer; color: var(--text-dim); font-size: 1.3rem; font-weight: 700; text-decoration: none; }
.dlc-add-row:hover { color: var(--accent); }
/* The open-state chevron -- same right inset as .remove-file-btn's own
   row position, absolutely placed rather than a flex sibling so the
   "+" itself stays perfectly centered whether or not this is present. */
.dlc-add-row-chevron { position: absolute; right: 0.9rem; top: 50%; transform: translateY(-50%); display: flex; }
/* Placeholder rows before any search -- reserves the middle column's
   space instead of it looking like an empty gap. */
.placeholder-row { flex: 0 0 auto; height: 2.3rem; }
.placeholder-row:nth-child(odd) { background: #ececec; }
.placeholder-row:nth-child(even) { background: #f3f3f3; }
/* Tightened chrome (padding/gaps/label size) vs the default .card,
   specifically to reclaim vertical space for the actual artwork --
   every pixel trimmed here is a pixel the category rows below get to
   flex-grow into instead, i.e. directly bigger tiles. */
/* Extra space here (between category blocks) only ever shows above
   the 2nd-5th categories -- flex gap doesn't add anything before the
   first item, so Vertical Grid stays flush with the card's own top
   padding while Horizontal Grid/Hero/Logo/Icon each get breathing
   room above their title. */
.artwork-card { gap: 0.65rem; padding: 0.7rem 1.15rem 0.35rem; }
/* Same title-to-content gap (0.35rem) as .field-group elsewhere, for
   consistency across all three columns -- gap instead of margin so it
   matches exactly rather than approximately. */
.artwork-category { display: flex; flex-direction: column; gap: 0.35rem; }
.artwork-category h3 { font-size: 0.85rem; font-weight: 700; margin: 0; color: var(--text); }
/* overflow-x set to anything but visible here (hidden normally, auto
   for .has-artwork below) has a real CSS Overflow spec consequence:
   the *computed* value of overflow-y gets silently forced to auto too
   -- confirmed live via actual computed styles that this can't be
   opted back out of by just also declaring overflow-y:visible (tried
   first; had no effect at all, the spec overrides the authored value
   at used-value computation time regardless). So overflow-y:auto here
   is unavoidable given overflow-x isn't visible -- the actual fix for
   "auto genuinely clipping/scrolling a row" is making sure no row's
   real content is ever taller than its own box in the first place
   (see the mobile @media block's own min-height:0 override, right
   next to this same row's --mobile-cell-height). */
.artwork-row { display: flex; gap: 0.7rem; overflow-x: hidden; padding-bottom: 0.05rem; }
/* Scrollable only once there's real artwork to scroll through -- the
   blank/skeleton state (no search run yet, or nothing found) has
   nothing behind the extra filler tiles (see _SKELETON_TILE_COUNTS'
   own comment on why there are more of them than typically fit), so
   letting that scroll just invited dragging through empty placeholder
   tiles for no reason. */
.artwork-row.has-artwork { overflow-x: auto; }
.artwork-cell { flex: 0 0 auto; }
.artwork-cell input[type=radio] { display: none; }
.artwork-cell label {
  display: flex; align-items: center; justify-content: center;
  border: 3px solid transparent; border-radius: 8px;
  cursor: pointer; overflow: hidden;
  /* Matches the blank-state skeleton color -- an earlier dark #3a3a3a
     version kept white/transparent logos visible more reliably, but
     read as "too black" against real (mostly non-white) artwork;
     explicit tradeoff accepted in favor of visual consistency with
     the skeleton placeholders. */
  background: var(--skeleton);
}
.artwork-cell input[type=radio]:checked + label { border-color: var(--accent); }
/* CONTAIN, not cover: cover crops to fill the box, which mangled
   irregularly-shaped artwork (logos especially -- a wide transparent
   logo showed up as a cropped square). gui.py's own picker uses
   Gtk.ContentFit.CONTAIN for exactly this reason; match it here. */
.artwork-cell img { display: block; width: 100%; height: 100%; object-fit: contain; }
/* Blank-state tiles before any search -- light gray skeletons (not the
   dark #3a3a3a real cells use, which exists specifically to keep white
   logos visible) matching the design handoff's own placeholder look. */
.artwork-skeleton { background: var(--skeleton); border-radius: 8px; }
/* Same font-size/color as .hint-row's own (the "Shortcut for X will be
   added" line right below these) -- confirmed live as a real
   inconsistency: this row's plain-label checkbox text, the next row's
   unstyled default-blue-underlined <a>, and .hint-row's own dimmed
   text all rendered at three visibly different sizes/weights stacked
   directly on top of each other. .switch-row a keeps its own accent
   color (still reads as clickable) without inheriting the browser's
   own default link size/underline-everywhere styling. */
.switch-row { display: flex; align-items: center; gap: 0.5rem; font-size: 0.95rem; color: var(--text-dim); }
.switch-row a { color: var(--accent); }
/* Segmented tab bar (URL / Apps / RetroArch / Emulators): CSS :target,
   not a radio hack -- no page reload needed to switch tabs (:target is
   driven purely by the URL's own #fragment), and unlike a radio's
   :checked state, no browser has any "helpful" previous-value
   restoration behavior for :target, since it isn't form state at all.
   (A radio-hack version of this shipped first and looked correct in
   every direct test, including this project's own Chromium-based
   testing tool, but still broke in real Firefox -- confirmed Firefox
   restores a checked radio's state across navigation more aggressively
   than autocomplete="off" reliably suppresses. :target sidesteps the
   whole category of bug rather than chasing it further.) */
.tab-bar { display: flex; gap: 4px; background: var(--bg); border-radius: 12px; padding: 4px; }
.tab-label {
  flex: 1; padding: 0.6rem 0.25rem; border-radius: 9px; font-size: 1rem; font-weight: 600;
  text-align: center; cursor: pointer; color: var(--text-dim); text-decoration: none; display: block;
}
/* URL is the default-active tab (also what Apps/Emulators, with no
   content of their own yet, still fall back to showing) -- only
   switches away when a *different* tab's own #target marker is
   actually the current URL fragment. ~ .selfsteam-columns (a descendant
   combinator after it, not a direct sibling) since the #tab-X marker
   spans sit just above .selfsteam-columns (see _tab_bar_targets_html),
   so this same :target state can also reach the middle/right columns
   below (see .middle-panel-retroarch etc.), not just the left
   column's own .tab-bar/.tab-panels. */
.tab-bar a[href="#tab-url"] { background: #fff; color: var(--text); box-shadow: 0 1px 3px rgba(0,0,0,0.12); }
#tab-apps:target ~ .selfsteam-columns .tab-bar a[href="#tab-url"],
#tab-retroarch:target ~ .selfsteam-columns .tab-bar a[href="#tab-url"],
#tab-emulators:target ~ .selfsteam-columns .tab-bar a[href="#tab-url"] {
  background: transparent; color: var(--text-dim); box-shadow: none;
}
#tab-apps:target ~ .selfsteam-columns .tab-bar a[href="#tab-apps"],
#tab-retroarch:target ~ .selfsteam-columns .tab-bar a[href="#tab-retroarch"],
#tab-emulators:target ~ .selfsteam-columns .tab-bar a[href="#tab-emulators"] {
  background: #fff; color: var(--text); box-shadow: 0 1px 3px rgba(0,0,0,0.12);
}
/* flex:1 on both so whichever tab is active can stretch to fill the
   card -- needed so a tab that wants its own content pinned to the
   bottom (RetroArch's Name field, right above Create Steam Shortcut)
   has real height to grow a spacer into. The URL tab doesn't use this
   (its own Name field sits near the top instead), so it just gets
   blank space below its content -- same net look as before, since the
   button was already being pushed to the card's bottom either way. */
.tab-panels { display: flex; flex-direction: column; flex: 1; min-height: 0; }
/* overflow-y:auto here (not just relying on .card's own) -- without
   it, content taller than the panel's flex-computed height doesn't
   get clipped, it just visually spills out past the panel's own box
   while the button (next sibling, outside .tab-panels) still lays out
   based on that box's short height -- confirmed live, the RetroArch
   tab's BIOS+ROM pickers together are tall enough to trigger exactly
   this, landing the button on top of/before its own Name field
   instead of below it. */
.tab-panel { display: none; flex-direction: column; gap: 0.9rem; flex: 1; min-height: 0; overflow-y: auto; overflow-x: hidden; scrollbar-width: thin; scrollbar-gutter: stable; }
/* Firefox's own scrollbar-width covers it there; Chromium/WebKit need
   this instead -- both together make the scrollbar an always-visible,
   easy-to-notice thin bar rather than the OS's own auto-hide/overlay
   style, which is easy to miss entirely once there's enough content
   (multiple file pickers stacked) to actually need scrolling. */
.tab-panel::-webkit-scrollbar { width: 8px; }
.tab-panel::-webkit-scrollbar-track { background: transparent; }
.tab-panel::-webkit-scrollbar-thumb { background: var(--text-dim); border-radius: 4px; }
.tab-panel-url { display: flex; }
/* The Name field stays in view, right above Create Steam Shortcut, however
   long the pickers above it get: it sticks to the bottom of whatever
   scrolls. (The URL tab's own Name field sits near the top; left alone.) */
.field-group:has(> .field-label[for$="-name-field"]:not([for="selfsteam-name-field"])) {
  position: sticky; bottom: 0; z-index: 2; background: var(--card-bg);
  padding-top: 0.5rem; margin-top: -0.5rem;
}
#tab-apps:target ~ .selfsteam-columns .tab-panels .tab-panel-url,
#tab-retroarch:target ~ .selfsteam-columns .tab-panels .tab-panel-url,
#tab-emulators:target ~ .selfsteam-columns .tab-panels .tab-panel-url { display: none; }
#tab-apps:target ~ .selfsteam-columns .tab-panels .tab-panel-apps,
#tab-retroarch:target ~ .selfsteam-columns .tab-panels .tab-panel-retroarch,
#tab-emulators:target ~ .selfsteam-columns .tab-panels .tab-panel-emulators { display: flex; }
/* Middle/right columns: URL's own content is the default (also what
   Apps falls back to showing, same as before RetroArch/Emulators had
   any content of their own) -- only switches away from it when that
   specific tab is the targeted one. */
.middle-panel-retroarch, .right-panel-retroarch,
.middle-panel-emulators, .right-panel-emulators,
.middle-panel-apps, .right-panel-apps { display: none; }
#tab-retroarch:target ~ .selfsteam-columns .middle-panel-url,
#tab-retroarch:target ~ .selfsteam-columns .right-panel-url { display: none; }
#tab-retroarch:target ~ .selfsteam-columns .middle-panel-retroarch,
#tab-retroarch:target ~ .selfsteam-columns .right-panel-retroarch { display: flex; }
#tab-emulators:target ~ .selfsteam-columns .middle-panel-url,
#tab-emulators:target ~ .selfsteam-columns .right-panel-url { display: none; }
#tab-emulators:target ~ .selfsteam-columns .middle-panel-emulators,
#tab-emulators:target ~ .selfsteam-columns .right-panel-emulators { display: flex; }
#tab-apps:target ~ .selfsteam-columns .middle-panel-url,
#tab-apps:target ~ .selfsteam-columns .right-panel-url { display: none; }
#tab-apps:target ~ .selfsteam-columns .middle-panel-apps,
#tab-apps:target ~ .selfsteam-columns .right-panel-apps { display: flex; }
.coming-soon { color: var(--text-dim); font-size: 0.85rem; padding: 1rem 0; text-align: center; }
/* Apps tab: the category dropdown + the Flathub app grid both live in
   the left column (browseable, protected from Install/Remove clicks by
   SELFSTEAM_APPS_SWAP_IDS never including it) -- the middle column is
   the SGDB search bar + matches, same shape as RA/Emulators' own
   middle column, once an app's installed. Cards reuse .boxed-list's
   own alternating-row look but aren't plain <a> rows (icon + two-line
   text + an Install/Remove button all in one row), so they get their
   own rule instead of .boxed-list a. */
.apps-card { display: flex; align-items: center; gap: 0.7rem; padding: 0.6rem 0.8rem; border-radius: 8px; background: #f3f3f3; }
.apps-card:nth-child(even) { background: #ececec; }
/* Applied/removed purely client-side (selfsteamAppsHighlightCard,
   PAGE_TAIL) -- the grid itself never re-renders after a selection
   (see _apps_card_html's own comment), so there's no server-side
   "selected" state to render this from in the first place. */
.apps-card.selected { outline: 2px solid var(--accent); outline-offset: -2px; }
/* Wraps icon+text (not the extras/Remove button, separate siblings) so
   clicking the card itself is how an app gets selected -- see
   _apps_card_html's own comment. flex:1 + min-width:0 (not
   .apps-card-text's own, now nested one level deeper) is what keeps
   .apps-card-summary's text-overflow:ellipsis working with a flex
   ancestor in between. */
.apps-card-link { display: flex; align-items: center; gap: 0.7rem; flex: 1; min-width: 0; color: inherit; text-decoration: none; }
.apps-card-icon { width: 40px; height: 40px; border-radius: 8px; flex: 0 0 auto; object-fit: contain; background: #fff; }
.apps-card-text { flex: 1; min-width: 0; }
.apps-card-name { font-weight: 600; font-size: 0.9rem; }
.apps-card-summary { font-size: 0.8rem; color: var(--text-dim); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
/* The format label shares the summary's line: beside the name it left
   no room for it once an app has its Remove button. */
.apps-card-line { display: flex; align-items: center; gap: 0.4rem; min-width: 0; }
.apps-card-line .apps-card-summary { flex: 1; min-width: 0; }
.apps-card-line .package-tag { margin: 0.1rem 0; }
.apps-card-install { flex: 0 0 auto; }
/* Sits before .apps-card-install in the markup (checkmark + homepage
   link to the left of Remove). */
.apps-card-extras { flex: 0 0 auto; display: flex; align-items: center; gap: 0.5rem; margin-right: 0.5rem; }
.apps-card-homepage { display: inline-flex; color: var(--text-dim); }
.apps-card-shortcut-check { display: inline-flex; }
/* URL tab: Helium's DRM checkbox. */
.helium-note { font-size: 0.78rem; line-height: 1.3; color: var(--text-dim); text-align: right; }
.drm-choice { display: flex; align-items: flex-start; gap: 0.6rem; margin-top: 0.7rem; font-size: 0.9rem; cursor: pointer; }
.drm-choice input { width: 18px; height: 18px; flex: 0 0 auto; margin: 0.1rem 0 0; cursor: pointer; }
.drm-choice small { display: block; margin-top: 0.2rem; font-size: 0.78rem; line-height: 1.4; color: var(--text-dim); }
.drm-choice a { color: var(--accent); }
.rd-create-error { color: #d93025; font-size: 0.9rem; line-height: 1.35; }
/* Updates page, and the link to it on Home. */
.freed-note { margin: 0 0 0.8rem; padding: 0.7rem 0.9rem; border-radius: 8px; background: #fff4e0; color: #7a4b00; font-size: 0.9rem; }
.upd-flap { position: fixed; right: 0; top: 50%; transform: translateY(-50%); z-index: 60; width: auto; padding: 0.9rem 0.45rem;
  border-radius: 10px 0 0 10px; background: var(--accent); color: var(--accent-text); font-size: 0.85rem; font-weight: 600;
  box-shadow: 0 2px 8px rgba(0,0,0,0.2); }
.upd-flap { transition: transform 0.25s ease; }
body.upd-open .upd-flap { z-index: 90; transform: translate(calc(-1 * min(22rem, 88vw)), -50%); }
.upd-flap-text { writing-mode: vertical-rl; transform: rotate(180deg); display: inline-flex; align-items: center; gap: 0.45rem; }
.upd-count { min-width: 1.3rem; padding: 0.35rem 0.1rem; border-radius: 999px; background: var(--accent-text); color: var(--accent);
  font-size: 0.75rem; text-align: center; }
.upd-flap.busy { background: #2f7a3d; }
.upd-dots::after { content: "…"; animation: upd-blink 1.2s infinite; }
@keyframes upd-blink { 50% { opacity: 0.2; } }
.upd-shade { position: fixed; inset: 0; z-index: 70; background: rgba(0,0,0,0.3); opacity: 0; pointer-events: none; transition: opacity 0.2s; }
.upd-panel { position: fixed; top: 0; bottom: 0; right: 0; z-index: 80; width: 22rem; max-width: 88vw; overflow-y: auto;
  background: var(--card-bg); box-shadow: -2px 0 16px rgba(0,0,0,0.25); padding: 1rem; box-sizing: border-box;
  transform: translateX(105%); transition: transform 0.25s ease; visibility: hidden; }
body.upd-open .upd-panel { transform: none; visibility: visible; }
body.upd-open .upd-shade { opacity: 1; pointer-events: auto; }
.upd-auto { display: flex; gap: 0.6rem; align-items: flex-start; font-weight: 600; cursor: pointer; }
.upd-auto input { width: auto; margin-top: 0.2rem; }
.upd-auto small { display: block; font-weight: 400; font-size: 0.75rem; color: var(--text-dim); }
.upd-actions { display: flex; gap: 0.5rem; margin-top: 0.8rem; }
.upd-actions button { flex: 1; padding-left: 0.5rem; padding-right: 0.5rem; }
.upd-panel button:disabled { opacity: 0.45; cursor: default; }
.upd-status { font-size: 0.75rem; color: var(--text-dim); margin: 0.4rem 0 0.2rem; }
.upd-status .bad, .upd-note.bad { color: #c0392b; }
.upd-group { font-size: 0.8rem; text-transform: uppercase; letter-spacing: 0.04em; color: var(--text-dim); margin: 1.1rem 0 0.3rem; }
.upd-item { padding: 0.45rem 0; border-bottom: 1px solid var(--border); }
.upd-row { display: flex; align-items: center; gap: 0.6rem; }
.upd-icon { width: 32px; height: 32px; flex: none; border-radius: 6px; object-fit: contain; }
.upd-text { flex: 1; min-width: 0; }
.upd-name { font-weight: 600; font-size: 0.9rem; overflow-wrap: anywhere; }
.upd-badge { margin-left: 0.4rem; padding: 0.05rem 0.4rem; border-radius: 999px; background: var(--bg); color: var(--text-dim);
  font-size: 0.65rem; font-weight: 600; vertical-align: middle; }
.upd-ver { font-size: 0.75rem; color: var(--text-dim); overflow-wrap: anywhere; }
.upd-new { color: var(--success-text); font-weight: 600; }
.upd-note { display: block; font-size: 0.75rem; color: var(--accent); }
.upd-btn { width: auto; padding: 0.35rem 0.8rem; font-size: 0.8rem; border-radius: 8px; }
.upd-subs { margin: 0.3rem 0 0 1rem; padding-left: 0.8rem; border-left: 2px solid var(--border); }
.upd-subs .upd-item:last-child { border-bottom: none; }
.upd-subs .upd-icon { width: 26px; height: 26px; }
.upd-games { list-style: none; margin: 0.3rem 0 0 1rem; padding: 0 0 0 0.8rem; border-left: 2px solid var(--border); }
.upd-games li { display: flex; align-items: center; gap: 0.5rem; padding: 0.15rem 0; font-size: 0.8rem; }
.upd-games img, .upd-games li > span:first-child { width: 22px; height: 22px; flex: none; border-radius: 4px; object-fit: cover; }
/* RA tab's own console picker -- a dropdown (click trigger, pick from
   an opened panel) rather than a whole-card click, but each row inside
   the panel is the same .apps-card markup as the Apps/URL-tab pickers
   above. The trigger's own fixed height (matching one .apps-card-icon
   row) never changes between the placeholder and a picked state --
   picking a console swaps its *content*, not its size. */
.console-picker { position: relative; }
.console-picker-trigger {
  width: 100%; display: flex; align-items: center; gap: 0.7rem; min-height: 56px;
  padding: 0.4rem 0.8rem; border: 1px solid var(--border); border-radius: 8px;
  background: #fff; cursor: pointer; font: inherit; text-align: left; color: inherit;
}
.console-picker-trigger:disabled { background: #f0f0f0; color: var(--text-dim); cursor: not-allowed; opacity: 0.7; }
.console-picker-trigger .apps-card-icon { width: 40px; height: 40px; flex: 0 0 auto; }
/* flex:1, matching .console-picker-name's own -- without it, the
   placeholder-only case (nothing picked yet) has no flexible element
   between the text and the caret, so they cluster at the left instead
   of the caret landing at the trigger's own right edge the way it does
   once something's actually picked. Confirmed live: this shared class
   backs both the RA tab's console picker and the Emulators tab's own
   emulator picker, so one fix here covers both. */
.console-picker-placeholder { flex: 1; min-width: 0; color: var(--text-dim); }
.console-picker-name { font-weight: 600; font-size: 0.9rem; flex: 1; min-width: 0; }
.console-picker-caret { flex: 0 0 auto; color: var(--text-dim); }
.console-picker-panel {
  position: absolute; top: 100%; left: 0; right: 0; z-index: 20; margin-top: 0.3rem;
  max-height: 340px; overflow-y: auto; background: #fff; border: 1px solid var(--border);
  border-radius: 8px; box-shadow: 0 6px 20px rgba(0, 0, 0, 0.18); padding: 0.4rem;
  display: flex; flex-direction: column; gap: 0.3rem;
}
/* This class's own "display: flex" above otherwise wins over the
   [hidden] attribute's browser-default "display: none" (an author
   style always beats a UA-stylesheet one, regardless of the order
   either rule is written in) -- confirmed live, the panel never
   actually collapsed at all without this explicit override. */
.console-picker-panel[hidden] { display: none; }
.console-picker-row { cursor: pointer; }
/* Which package an emulator comes as, at the right of its row in the
   Emulators tab's list and of the picked one. Same width for all, so
   they line up as a column. */
.package-tag { flex: 0 0 auto; width: 4.3rem; box-sizing: border-box; text-align: center;
  padding: 0.32rem 0; font-size: 0.72rem; line-height: 1; border-radius: 5px;
  font-weight: 700; color: #fff; background: var(--package); }
.package-tag.flathub { --package: #1e90ff; }
.package-tag.appimage { --package: #1fb85a; }
.package-tag.flatpak { --package: #1e90ff; }
.package-tag.archive { --package: #ff7a00; }
/* .apps-grid-list, not .boxed-list -- .boxed-list's own "a" rule
   (background/padding, meant for its plain <a> rows elsewhere on this
   page) is a class+type selector, higher specificity than a single
   class alone, so it silently overrode .apps-btn-remove's own
   background/padding below when these cards used to sit inside a
   .boxed-list wrapper -- confirmed live (grey background, squashed
   vertical padding) despite .apps-btn-remove's own rule looking
   correct in isolation. */
.apps-grid-list { display: flex; flex-direction: column; gap: 6px; }
/* Sized to match .apps-btn-remove below -- it stands
   in for that button on a system-wide app and sits in the same slot, so
   a 0.7rem pill next to 0.85rem buttons read as an afterthought rather
   than as the card's own installed state. Muted rather than red: it is
   a status, not an action. */
.apps-installed-tag { display: inline-flex; align-items: center; justify-content: center;
  padding: 0.5rem 0.9rem; font-size: 0.85rem; line-height: 1; border-radius: 6px;
  font-weight: 600; color: var(--text-dim); background: rgba(0,0,0,0.08);
  border: 1px solid rgba(0,0,0,0.12); cursor: default; }
.apps-btn-remove { display: inline-flex; align-items: center; justify-content: center;
  padding: 0.5rem 0.9rem; font-size: 0.85rem; line-height: 1; border-radius: 6px;
  text-decoration: none; color: #fff; font-weight: 600; border: none; cursor: pointer;
  background: #d64545; }
.apps-grid-sentinel { text-align: center; padding: 0.6rem 0; color: var(--text-dim); font-size: 0.85rem; }
/* RetroArch tab: BIOS/ROM source toggles + embedded server file picker.
   Plain links, not a CSS-radio-hack -- that trick is client-side only
   and can't survive a page reload, but this toggle needs to be
   *remembered* across every other click (console change, folder
   navigation), which only a real server-tracked value can do. */
.source-toggle { display: flex; gap: 4px; background: var(--bg); border-radius: 12px; padding: 4px; }
/* display:flex + align-items:center (not the old display:block +
   text-align:center) -- text-align only centers horizontally, so a
   plain-text pill (Flathub) and one carrying an inline info icon after
   its text (AppImage, see _apps_source_toggle_link) rendered at
   slightly different heights and never actually lined up vertically
   with each other, even though .source-toggle's own flex row stretched
   both pills to the same overall height. Confirmed live (2026-08-25). */
.source-label { flex: 1; padding: 0.55rem 0.25rem; border-radius: 9px; font-size: 0.85rem; font-weight: 600;
  text-align: center; cursor: pointer; color: var(--text-dim); text-decoration: none;
  display: flex; align-items: center; justify-content: center; gap: 0.3rem; }
.source-label.active { background: #fff; color: var(--text); box-shadow: 0 1px 3px rgba(0,0,0,0.12); }
.breadcrumbs { font-size: 0.8rem; color: var(--text-dim); margin-bottom: 0.5rem; }
.breadcrumbs a { color: var(--accent); text-decoration: none; }
.breadcrumbs a:hover { text-decoration: underline; }
.picker-location-row { display: flex; align-items: center; gap: 0.45rem; margin-bottom: 0.45rem; min-width: 0; }
.picker-location-row .breadcrumbs { flex: 1 1 auto; min-width: 0; margin-bottom: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
  font-size: 0.78rem; font-weight: 600; }
.picker-location-button { position: relative; display: inline-flex; align-items: center; justify-content: center;
  flex: 0 0 6rem; width: 6rem; height: 1.9rem; padding: 0 1.5rem 0 0.35rem; border: 1px solid #1976d2;
  border-radius: 5px; background: #1976d2; color: #fff; font-size: 0.78rem; font-weight: 600;
  text-align: center; text-decoration: none; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.drive-mount { display: flex; flex-wrap: wrap; align-items: center; gap: 0.3rem 0.5rem; margin-top: 0.45rem; font-size: 0.8rem; }
.drive-mount span:first-child { flex: 1 1 0; min-width: 0; }
.drive-mount button { width: auto; margin: 0; padding: 0.35rem 0.8rem; font-size: 0.78rem; border-radius: 5px; }
.drive-mount-error { flex: 1 1 100%; color: #d93025; }
.drive-mount-error:empty { display: none; }
.picker-location-button:hover { background: #1565b3; color: #fff; }
.picker-location-cycle-icon { position: absolute; right: 0.3rem; width: 1rem; height: 1rem; }
.folder-icon, .file-icon { flex: 0 0 auto; width: 1rem; text-align: center; margin-right: 0.45rem; }
/* Was tightened to 130px to avoid the tab itself needing to scroll --
   reverted taller now that scrolling in the tab is an accepted
   tradeoff (the panel itself scrolls cleanly, see .tab-panel's own
   overflow-y:auto), and a short list made browsing a real ROMs folder
   feel cramped. */
.picker-list { flex: 0 0 auto; max-height: 280px; overflow-y: auto; }
.recomp-hint { margin-top: 0.5rem; }
.recomp-hint a { color: #1565c0; font-weight: 600; }
.selected-file-name {
  color: var(--success-text); font-weight: 600; font-size: 0.85rem; flex: 1; min-width: 0;
  overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.remove-file-btn {
  flex: 0 0 auto; width: 1.4rem; height: 1.4rem; border-radius: 50%; background: #c00; color: #fff;
  display: flex; align-items: center; justify-content: center; text-decoration: none;
}
/* margin-left:auto pushes this to the far right of its label row
   regardless of what else is (or isn't) already there -- the required-
   asterisk row has nothing else claiming that space, and the selected-
   file row's own flex:1 filename span already eats the rest, so this
   still lands past the remove button either way. */
.upload-status.upload-error { color: #c0392b; white-space: normal; }
.upload-status {
  margin-left: auto; flex: 0 0 auto; align-items: center; gap: 0.3rem;
  color: var(--text-dim); font-size: 0.85rem; font-weight: 600; white-space: nowrap;
}
/* Pure CSS spinner (no JS needed for the animation) -- shown next to
   an artwork category's title while its SGDB search is still running
   (see the ra_resolved meta-refresh loading phase). */
@keyframes selfsteam-spin { to { transform: rotate(360deg); } }
.spinner {
  display: inline-block; width: 0.9rem; height: 0.9rem; margin-left: 0.4rem; vertical-align: -2px;
  border: 2px solid var(--skeleton); border-top-color: var(--accent); border-radius: 50%;
  animation: selfsteam-spin 0.8s linear infinite;
}
/* ::file-selector-button is a real, standard CSS pseudo-element for
   the browser's own "Choose File" button (Chromium/Firefox/Safari all
   support it) -- themed to match the app's pill inputs/buttons without
   any JS, unlike the native picker dialog itself (out of reach for any
   web page regardless). */
input[type=file] { width: 100%; padding: 0.5rem; font-size: 0.85rem; font-family: inherit; color: var(--text-dim);
  border: 1px solid var(--input-border); border-radius: 20px; background: #fff; }
input[type=file]::file-selector-button {
  padding: 0.55rem 1.1rem; margin-right: 0.7rem; border: none; border-radius: 20px;
  background: var(--accent); color: var(--accent-text); font-weight: 700; font-family: inherit;
  font-size: 0.85rem; cursor: pointer;
}
/* Shortcut gallery (the real home page: "/"). main's own flex column
   already scrolls the whole page here -- unlike the 3-column workspace,
   there's no reason to bound this to the viewport height, since a
   library of hundreds of shortcuts is expected to need real scrolling. */
.gallery-header { display: flex; align-items: center; justify-content: space-between; margin-bottom: 1.5rem; }
.gallery-header h2 { font-size: 1.3rem; margin: 0; }
/* Real grid, not flex-wrap -- auto-fill computes however many fixed-
   230px columns actually fit the viewport and reflows on resize, same
   behavior flex-wrap already gave for a normal left-to-right fill, but
   without flex-wrap's own quirk of leaving a short last row's items
   stretched/misaligned against the column grid the earlier rows
   established. minmax(230px, 230px), not (230px, 1fr) -- these cards
   are fixed-pixel-positioned inside (.poster-frame/.poster-art/
   .add-poster are all absolute-positioned to exact 230x270 coordinates,
   see .shortcut-poster's own comment), so letting the grid track
   stretch wider than 230px would leave the art not covering its own
   cell. */
.gallery-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(166px, 166px)); gap: 18px; justify-content: center; }
/* Fixed pixel sizes throughout this poster, not responsive/aspect-ratio
   based -- scaled up (195x229 -> 230x270, same ~0.852 aspect ratio) from
   the design handoff's own exact coordinates (steam-webapp-creator/
   "Copy of Three-column UI draft"), not invented. The frame itself is
   now a real image (vendor/poster-frame.webp, user-supplied PNG
   re-exported as WebP for transparency + size) instead of a CSS
   clip-path -- the clip-path version was technically applying
   correctly but read as no chamfer at all in practice, since the icon
   cluster sitting on that exact corner hid the one visual cue (page
   background through the cut) that would have shown it. The image
   approach has no such gap: it's just always visibly there. */
.shortcut-poster { position: relative; width: 166px; height: 249px; flex: 0 0 auto; }
/* Queued for removal (not yet committed) -- Edit/Remove stay clickable
   (still a real /pending item, cancelable there), this is purely a
   visible "this is going away" signal on the gallery itself. */
.shortcut-poster.pending-removal { opacity: 0.4; filter: grayscale(1); }
.poster-frame {
  position: absolute; left: 0; top: 0; width: 230px; height: 270px;
  background: url(/vendor/poster-frame.webp) no-repeat; background-size: 100% 100%;
}
.poster-art {
  position: absolute; left: 0; top: 0; width: 166px; height: 249px; border-radius: 8px;
  object-fit: cover; display: block; background: var(--skeleton);
}
.poster-art-noimg {
  display: flex; align-items: center; justify-content: center; text-align: center;
  padding: 12px; box-sizing: border-box;
}
.poster-art-noimg span { font-size: 0.95rem; font-weight: 600; color: var(--text-dim); word-break: break-word; }
/* Inside the artwork's bottom-right corner, so cards can sit close. */
.poster-icons { position: absolute; right: 6px; bottom: 6px; display: flex; flex-direction: column; gap: 6px; }
.poster-kind-icon {
  width: 33px; height: 33px; flex: 0 0 auto; display: flex; align-items: center; justify-content: center;
  color: #111; background: rgba(255,255,255,0.85); border-radius: 7px;
}
.poster-icon-btn {
  width: 33px; height: 33px; flex: 0 0 auto; margin: 0; padding: 0; border-radius: 7px;
  background: rgba(0,0,0,0.55); border: none; display: flex; align-items: center; justify-content: center;
  cursor: pointer; text-decoration: none; color: #fff;
}
.poster-icon-btn:disabled { opacity: 0.55; cursor: not-allowed; }
.add-poster-plus { font-size: 3.5rem; line-height: 1; font-weight: 300; }
/* The add button: a card of its own, centred above the gallery -- the
   grey "+" tile with its label beside it, clickable anywhere. */
.add-card-row { display: flex; justify-content: center; margin: 0.4rem 0 1.6rem; }
.add-card {
  display: flex; align-items: center; gap: 1.6rem; padding: 12px 2.4rem 12px 12px;
  background: var(--card-bg); border-radius: 14px; box-shadow: 0 2px 10px rgba(0,0,0,0.08);
  color: var(--text); text-decoration: none;
}
.add-card:hover { outline: 3px solid var(--accent); }
.add-card-tile {
  width: 166px; height: 249px; flex: 0 0 auto; border-radius: 8px; background: var(--skeleton);
  display: flex; align-items: center; justify-content: center; color: var(--text-dim);
}
.add-card-label { font-size: 1.5rem; font-weight: 700; line-height: 1.2; }
/* The add cards, one per kind of shortcut, each opening /new on its own
   tab (the tab bar is hidden there: Home is where the kind is picked).
   The same card as before, coloured, all the same width, all in one row
   down to a Steam Deck's 1280px: below about 1840px the tile and label
   shrink to fit. Narrower than a Deck, they wrap. */
.add-card-row-4 { display: grid; grid-template-columns: repeat(5, minmax(0, 340px)); justify-content: center; gap: 14px; padding: 0 16px; }
.add-card-colour { background: var(--c); color: #fff; box-sizing: border-box; width: 100%; min-width: 0; }
.add-card-colour:hover { outline-color: var(--c); outline-offset: 3px; }
.add-card-colour { position: relative; }
.add-card-info { position: absolute; top: 8px; right: 8px; width: 20px; height: 20px; border-radius: 50%; border: 2px solid #fff; color: #fff;
  font: italic 700 13px/16px Georgia, serif; text-align: center; box-sizing: border-box; cursor: help; z-index: 2; }
.add-card-info-text { display: none; position: absolute; top: 26px; right: 0; width: 240px; padding: 0.6rem 0.75rem; border-radius: 10px;
  background: #1f2430; color: #fff; font: 400 0.85rem/1.35 system-ui, sans-serif; text-align: left; box-shadow: 0 4px 16px rgba(0,0,0,0.3); }
.add-card-info:hover .add-card-info-text, .add-card-info:focus .add-card-info-text, .add-card-info.open .add-card-info-text { display: block; }
.add-card-colour .add-card-tile { background: rgba(255,255,255,0.25); color: #fff; }
/* Less space around the label than a card on its own, so "RetroArch"
   fits whole beside the full-size tile. */
.add-card-row-4 .add-card-colour { gap: 1.1rem; padding-right: 0.8rem; }
@media (max-width: 1840px) {
  .add-card-row-4 .add-card-colour { gap: 0.6rem; padding: 10px 0.5rem 10px 10px; }
  .add-card-row-4 .add-card-tile { width: 99px; height: 149px; }
  .add-card-row-4 .add-card-label { font-size: 1.25rem; }
}
@media (max-width: 1260px) { .add-card-row-4 { grid-template-columns: repeat(3, minmax(0, 300px)); } }
@media (max-width: 760px) { .add-card-row-4 { grid-template-columns: repeat(2, minmax(0, 300px)); } }
@media (max-width: 480px) { .add-card-row-4 { grid-template-columns: minmax(0, 300px); } }
/* Two cards across a phone: a smaller tile leaves room for "emulator". */
@media (min-width: 481px) and (max-width: 600px) {
  .add-card-row-4 { padding: 0; }
  .add-card-row-4 .add-card-tile { width: 80px; height: 120px; }
}
/* Title and group headings sit inside the poster grid, each spanning a
   whole row, so they line up with its first column at any width. */
.gallery-title, .gallery-category { grid-column: 1 / -1; margin: 0; }
.gallery-title { font-size: 1.5rem; }
.gallery-category {
  margin-top: 0.6rem; font-size: 1rem; font-weight: 700;
  text-transform: uppercase; letter-spacing: 0.06em; color: var(--text);
}
.gallery-sections { row-gap: 18px; padding-bottom: 2.5rem; }
/* Games: RetroArch, emulator and recomp games flow on in one grid; a
   thin vertical line in the next kind's colour sits in the gap before
   its first card. */
.shortcut-poster.kind-start::before { content: ""; position: absolute; left: -10px; top: 0; bottom: 0;
  width: 2px; border-radius: 1px; background: var(--c); }
@media (max-width: 600px) {
  .add-card { gap: 1rem; padding: 10px 1.4rem 10px 10px; }
  .add-card-tile { width: 99px; height: 149px; }
  .add-card-label { font-size: 1.25rem; }
}
/* Steam Deck-class widths (~1280px) still fit 3 columns side by side
   (the 960px breakpoint below is what actually stacks them), but
   min-width:280px/320px per column plus the base padding/gaps above
   left very little room for the cards' own content -- confirmed as
   the real complaint ("looked bad" on Deck specifically, not on a
   narrower phone-width screen where columns already stack). Tightens
   the same three paddings further without changing the layout itself. */
@media (max-width: 1400px) {
  main { padding: 0.75rem; }
  .selfsteam-columns { gap: 0.65rem; }
  .card { padding: 0.65rem; }
}
@media (max-width: 960px) {
  /* Stacked columns don't work with the bounded-height/internal-scroll
     trick above -- three independently-scrolling panels stacked
     vertically is worse than just letting the whole page scroll
     normally. Real mobile layout is still a later pass; this just
     keeps today's fix from making narrow viewports worse. */
  body { height: auto; min-height: 100vh; }
  main { min-height: auto; }
  .selfsteam-columns { align-items: flex-start; min-height: auto; flex-wrap: wrap; }
  .selfsteam-left, .selfsteam-middle, .selfsteam-right { flex-basis: 100%; min-height: auto; }
  .card { overflow-y: visible; }
  .selfsteam-spacer { flex: 0 0 0; }
  /* Two rows: back button + a bigger title on row 1, restart button
     (left) and badge/heart/dark-toggle (right) on row 2 -- see the
     .selfsteam-header-left/.selfsteam-header-break comments just below
     for how the split actually happens. gap is the space *between*
     the two wrapped rows, not just general breathing room -- kept
     tight deliberately, this is a header band, not page content. */
  header.selfsteam-header { flex-wrap: wrap; padding: 0.5rem 1rem; gap: 0.2rem; }
  /* Redesign (2026-09-08), not a tweak on the old 3-centered-rows
     layout: row 1 is back button + a bigger title, left-aligned; row 2
     is the restart button at the left edge and badge/heart/dark-toggle
     at the right edge of the same row.

     display:contents dissolves .selfsteam-header-left's own box
     (without touching the DOM) so its children -- the back button,
     title, and .queue-actions -- become direct flex items of header
     itself, sitting alongside .selfsteam-header-actions instead of
     being trapped inside a separate nested container. That's what
     lets .queue-actions and .selfsteam-header-actions share row 2 at
     all: two items nested in different parents can never share a row
     through CSS alone, only actual siblings can. Desktop is untouched
     -- .selfsteam-header-left stays a real flex box there. */
  .selfsteam-header-left { display: contents; }
  /* Forces everything after it onto a new flex line, regardless of
     whether the actual content widths would have wrapped there on
     their own -- the standard "N items on this line, rest go to the
     next" flexbox trick. Without it, .queue-actions would sit right
     after a short title on row 1 instead of starting row 2. Real,
     always-present element (see the header markup's own comment on
     why), inert on desktop via its own base-CSS display:none. */
  /* display:block, not just flex-basis:100% -- the base (desktop) rule
     is display:none, and leaving that unset here meant the break never
     actually became a flex item at all, so it did nothing: title and
     the restart button ended up sharing row 1 (both narrow enough to
     fit together) while badge/heart/toggle wrapped alone to row 2,
     confirmed live via screen recording as exactly this. */
  .selfsteam-header-break { display: block; flex-basis: 100%; height: 0; }
  .selfsteam-header-title { min-width: 0; overflow: hidden; flex: 1 1 auto; text-align: left; }
  .selfsteam-header-title strong {
    display: block; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-size: 1.35rem;
  }
  /* Row 2's own two remaining items after the break -- distributed by
     header's own justify-content:space-between, which (per the flex
     spec) applies *per wrapped line*, not just once across the whole
     container, so this falls out for free once these two are the only
     things left on line 2. */
  .queue-actions { flex: 0 1 auto; }
  .selfsteam-header-actions { flex: 0 1 auto; gap: 0.6rem; }
  .restart-btn { padding: 0.5rem 0.9rem; font-size: 0.8rem; }
  /* _PLACEHOLDER_ROW_COUNT (30 fixed rows) exists to fill a viewport-
     bound desktop column's real height -- once columns stack instead
     of sitting side by side, that column's height is just its own
     content, so the same 30 rows (30 * 2.3rem ≈ 69rem) turned into a
     genuinely excessive empty scroll before ever reaching the search
     box or real results below it. .placeholder-row only ever wraps
     empty skeleton rows (real match rows are <a> elements sharing the
     same .boxed-list, see _match_list_html/_em_list_rows/_ra_list_rows),
     so this hides only the placeholder skeleton, never real results. */
  .placeholder-row { display: none; }
  /* The desktop category/row flex-grow chain (see .artwork-category's
     own comment) needs *some* definite height upstream to distribute --
     .card's own flex:1 inside a viewport-bound .selfsteam-right no
     longer provides one once columns stack (flex-basis:100%;
     min-height:auto), so every category/row/cell in that chain
     collapsed to zero height. A fixed vh height + internal overflow-y
     scroll was tried here first, but that fights this project's own
     established mobile philosophy (see this block's very first comment
     above: "letting the whole page scroll normally" instead of nested
     independently-scrolling panels) and still cropped Logo/Icon in
     practice (confirmed live via screenshot -- min-height:60px per
     category pushing real content past whatever fixed vh was picked,
     no matter how generous).

     Simpler and more consistent instead: don't flex-grow at all here.
     !important overrides the inline flex/height styles those elements
     carry from the desktop render (category_style/row_style/cell_style
     in _artwork_picker_html) -- each category gets its own natural
     height (via --mobile-cell-height, a per-category CSS custom
     property set alongside data-artwork-ratio -- proportional to the
     same base_h weighting used everywhere else, not one flat height
     for every category, which flattened Vertical Grid down to Icon's
     own size instead of staying visibly the biggest/most prominent
     category the way it is in every other state), the row's real
     height comes from its tallest child the same way any other block
     content would, and the whole page scrolls to reach Logo/Icon like
     every other mobile card already does. selfsteamSizeArtworkCells
     still runs and still works correctly here -- it reads each row's
     real clientHeight (now content-driven instead of percentage-of-
     flex-parent) to set pixel widths, no changes needed there at all. */
  .artwork-card { height: auto; flex: none; overflow-y: visible; }
  .artwork-category { flex: none !important; min-height: auto !important; }
  .artwork-row { flex: none !important; height: auto !important; }
  /* .artwork-cell label too, not just .artwork-cell itself -- confirmed
     live via screenshot with real search results: only skeleton tiles
     (.artwork-skeleton) apply cell_style directly to .artwork-cell, so
     only those actually picked up the override above. The "none" cell
     and every real-candidate cell instead wrap their sizing in a child
     <label> (cell_style lives on the label, see none_cell/the real-
     candidates loop in _artwork_picker_html) -- invisible with an
     all-skeleton blank state (one mis-sized "none" cell blended in),
     but broke completely once real results loaded (every cell is
     label-wrapped, so none of them picked up --mobile-cell-height,
     all falling back to the old desktop height:100% of an ancestor
     that's no longer flex-grown, collapsing unpredictably). */
  /* min-height:0 too, not just height -- confirmed live via actual
     computed styles (getComputedStyle) that overflow-y:visible cannot
     actually be declared back in once overflow-x is non-visible
     (.artwork-row's own overflow-x:hidden/auto): per the CSS Overflow
     spec, the *computed* value of overflow-y is forced to auto
     whenever overflow-x isn't visible, regardless of what's explicitly
     authored for overflow-y -- fighting that coercion is a dead end.
     The actual fix is making sure content never overflows the row's
     box in the first place: cell_style's own inline min-height:60px
     (untouched by the height override above) was taller than the
     smaller categories' real mobile height (Logo/Icon at 55-57px),
     which is exactly what auto had real content to clip/scroll. */
  .artwork-cell, .artwork-cell label { height: var(--mobile-cell-height, 140px) !important; min-height: 0 !important; }
  /* Deliberate exception to this block's own "let the whole page
     scroll" philosophy (see its very first comment) -- that's the
     right call for a bounded set of real content (artwork candidates,
     a picked emulator's own BIOS pickers), but the Apps grid keeps
     loading more forever as you scroll it (see selfsteamAppsObserveScroll),
     so without a real cap here it never actually ends, and the SGDB
     matches/artwork columns below it become practically unreachable on
     a phone. flex:none (not the desktop flex:1;min-height:0, which has
     nothing to flex-grow against once columns stack) + a real bounded
     height gives it its own internal scroll instead. */
  .apps-grid-scroll { flex: none !important; max-height: 45vh; overflow-y: auto; }
}
/* Phones: the restart button and the SGDB badge each get a centred row
   of their own, the same width, one above the other. The counter sits
   right of the restart button, so an invisible twin of it on the left
   keeps the button itself on the centre line; the badge's row is already
   balanced by the heart and dark-mode buttons either side of it. */
@media (max-width: 600px) {
  .queue-actions, .selfsteam-header-actions { flex: 1 1 100% !important; justify-content: center; }
  .queue-actions::before { content: ""; width: 1.9rem; flex: 0 0 auto; }
  .queue-actions form { flex: 0 0 auto; }
  .restart-btn, .sgdb-key-badge { width: 15rem !important; justify-content: center; text-align: center; }
}
</style></head><body>
<header class="selfsteam-header">
  <div class="selfsteam-header-left">
    <!--BACK_BTN-->
    <div class="selfsteam-header-title">
      <strong><!--PAGE_TITLE--></strong>
    </div>
    <!-- Mobile-only line break -- see .selfsteam-header-break's own CSS
         comment for why this has to be a real element rather than a
         media-query trick alone. display:none on desktop, so it's
         inert there. -->
    <div class="selfsteam-header-break"></div>
    <!--QUEUE_ACTIONS-->
  </div>
  <div class="selfsteam-header-actions">
    <a class="icon-btn-round" href="https://github.com/ScarletPachydermDev/SelfSteam/tree/master#donate" target="_blank" rel="noopener" title="Support this project" style="color:#e0568c"><!--HEART_ICON--></a>
    <!--SGDB_KEY_BADGE-->
    <button id="selfsteam-dark-toggle" class="icon-btn-round" type="button" title="Toggle dark mode"><!--DARK_ICON--></button>
  </div>
</header>
<!--STEAM_WARNING-->
<main>
"""
# Dark Reader (vendor/darkreader.js, MIT, see vendor/DARKREADER-LICENSE.txt)
# is one of two deliberate exceptions to this app's no-JavaScript
# design -- explicit user requests, scoped narrowly. Preference
# persists via localStorage so it survives across page loads (every
# click here is a real navigation, not an SPA).
PAGE_TAIL = """</main>
<script src="/vendor/darkreader.js"></script>
<script>
(function () {
  var KEY = "selfsteam-dark-mode";
  var MOON_SVG = "<!--MOON_SVG_JS-->";
  var SUN_SVG = "<!--SUN_SVG_JS-->";
  var btn = document.getElementById("selfsteam-dark-toggle");
  var enable = function () { DarkReader.enable({brightness: 100, contrast: 100, sepia: 0}, {
    invert: [], ignoreImageAnalysis: [],
    // The kind colours (add cards, poster frames, package labels) stay as they are in dark mode.
    ignoreInlineStyle: [".add-card-colour"],
    css: ".add-card-colour { background: var(--c) !important; color: #fff !important; }"
      + " .add-card-colour .add-card-tile { background: rgba(255,255,255,0.25) !important; color: #fff !important; }"
      + " .rd-easy { background: #34f2e8 !important; color: #04201f !important; }"
      + " .package-tag { background: var(--package) !important; color: #fff !important; }"
      + " #rd-console-picker .apps-card-icon.rd-mono { filter: none !important; }"
  }); btn.innerHTML = SUN_SVG; document.documentElement.classList.remove("ss-dark-pending"); };
  var disable = function () { DarkReader.disable(); btn.innerHTML = MOON_SVG; document.documentElement.classList.remove("ss-dark-pending"); };
  if (localStorage.getItem(KEY) === "1") enable(); else disable();
  btn.addEventListener("click", function () {
    if (localStorage.getItem(KEY) === "1") {
      localStorage.setItem(KEY, "0");
      disable();
    } else {
      localStorage.setItem(KEY, "1");
      enable();
    }
  });
})();
</script>
<script>
// Pages without tabs (Custom, Recomp/decomp) swap their panels in place
// like the tab pages do: a link or search that stays on the same page
// fetches it and replaces #selfsteam-page-columns and the Add form,
// instead of reloading the whole page (no blink, no dark-mode flash).
var SELFSTEAM_PAGE_SWAP_IDS = ["selfsteam-page-columns", "selfsteam-add-form-slot"];
(function () {
  if (!document.getElementById("selfsteam-page-columns")) return;
  var samePage = function (url) { return url.origin === location.origin && url.pathname === location.pathname; };
  var busy = function () {
    var c = document.getElementById("selfsteam-page-columns");
    if (c) c.style.opacity = "0.85";
  };
  document.addEventListener("click", function (e) {
    var a = e.target.closest && e.target.closest("#selfsteam-page-columns a[href]");
    if (!a || a.getAttribute("onclick") || a.target || e.ctrlKey || e.metaKey || e.shiftKey) return;
    var href = a.getAttribute("href");
    if (!href || href.charAt(0) === "#" || href.indexOf("javascript:") === 0) return;
    var url = new URL(href, location.href);
    if (!samePage(url)) return;
    e.preventDefault();
    busy();
    // Picking another SGDB match only changes the artwork: what was
    // typed in the left column stays.
    var typed = [];
    if (a.hasAttribute("data-keep-fields")) {
      document.querySelectorAll('.selfsteam-left input[type="text"][id]').forEach(function (f) { typed.push([f.id, f.value]); });
    }
    selfsteamTabFetch(url.pathname + url.search, SELFSTEAM_PAGE_SWAP_IDS, function () {
      typed.forEach(function (t) { var f = document.getElementById(t[0]); if (f) f.value = t[1]; });
    });
  });
  document.addEventListener("submit", function (e) {
    var form = e.target;
    if (!form.closest || !form.closest("#selfsteam-page-columns")) return;
    if ((form.getAttribute("method") || "get").toLowerCase() !== "get") return;
    var url = new URL(form.getAttribute("action") || location.pathname, location.href);
    if (!samePage(url)) return;
    e.preventDefault();
    busy();
    selfsteamTabFetch(url.pathname + "?" + new URLSearchParams(new FormData(form)).toString(), SELFSTEAM_PAGE_SWAP_IDS);
  });
})();
</script>
<script>
// Fourth deliberate JS exception (after dark mode, login auto-submit,
// and the RetroArch console auto-submit): the RA Upload/host toggle
// used to be a real navigation link, which meant a full-page reload --
// and visible flicker -- just to flip which of two already-rendered
// panels is showing. The choice itself still lives in real server
// state (ra_romsource/ra_biossource, part of _RA_STATE_KEYS) so it
// survives an actual reload same as everything else on the tab; this
// only handles the *instant* visual flip for a same-page click.
function selfsteamToggleSource(prefix, mode, stateKey) {
  var upload = document.getElementById(prefix + "-upload-panel");
  var local = document.getElementById(prefix + "-local-panel");
  var uploadLabel = document.getElementById(prefix + "-upload-label");
  var localLabel = document.getElementById(prefix + "-local-label");
  upload.style.display = mode === "upload" ? "" : "none";
  local.style.display = mode === "upload" ? "none" : "";
  uploadLabel.className = mode === "upload" ? "source-label active" : "source-label";
  localLabel.className = mode === "upload" ? "source-label" : "source-label active";
  // Keeps the *next* real navigation (changing console/emulator, which
  // auto-submits its own <form> with hidden ...source fields baked in
  // at page-load time) in sync with a toggle click that happened after
  // that load -- without this, switching right after toggling would
  // silently submit the stale, pre-toggle source. prefix is always
  // "<tab>-<field>-source" (e.g. "ra-rom-source", "em-bios-source"),
  // so its own leading tab abbreviation picks the right console-form's
  // hidden field without this needing a tab-specific version of itself.
  var tabPrefix = prefix.split("-")[0];
  var hidden = document.getElementById(tabPrefix + "-console-form-" + stateKey);
  if (hidden) hidden.value = mode;
  // Folder links are server-rendered with the source state from the
  // previous request. Keep them in sync with a toggle made after that
  // render, otherwise the next folder click falls back to the default
  // source and can unexpectedly reopen the Upload panel.
  var paramsKey = stateKey;
  var encoded = encodeURIComponent(paramsKey);
  var localLinks = local.querySelectorAll("a[href], option");
  localLinks.forEach(function (item) {
    var attribute = item.tagName === "OPTION" ? "value" : "href";
    var value = item.getAttribute(attribute);
    if (!value) return;
    var hash = "";
    var hashIndex = value.indexOf("#");
    if (hashIndex >= 0) { hash = value.slice(hashIndex); value = value.slice(0, hashIndex); }
    var separator = value.indexOf("?") >= 0 ? "&" : "?";
    var pattern = new RegExp("([?&])" + encoded + "=[^&]*");
    value = pattern.test(value)
      ? value.replace(pattern, "$1" + encoded + "=" + encodeURIComponent(mode))
      : value + separator + encoded + "=" + encodeURIComponent(mode);
    item.setAttribute(attribute, value + hash);
  });
}

// Called directly from the file input's own onchange, right before it
// triggers the form's submit() -- a multi-hundred-MB ROM over real wifi
// can take a while, and the browser gives zero visible feedback of its
// own during that (the previous page just sits there). Runs
// synchronously before the browser starts navigating away, so it stays
// visible for the whole upload; the eventual redirect (see
// _handle_ra_upload) replaces the page outright once it's done.
function selfsteamShowUploading(prefix) {
  var status = document.getElementById(prefix + "-upload-status");
  if (status) status.style.display = "inline-flex";
  window.selfsteamUploadPrefix = prefix;
}

// Fires on the Add form's own submit (not the button's click -- see the
// form's own onsubmit comment in _emulators_tab_panel_html's caller for
// why) when an Emulators-tab shortcut is ready -- installing a Flathub/
// AppImage emulator on first use is a real, sometimes-slow blocking
// step inside /add (see _add_standalone_emulator_shortcut), and the
// button otherwise gives zero feedback that the click registered while
// that runs. Skipped entirely when data-installed says it's already
// there (set from a real standalone_emulators.installed() check at
// render time) -- /add still re-checks that for real regardless, but
// that check alone is fast (one `flatpak info`), not the actual
// multi-minute first-time download this spinner exists for. "Downloading"
// is the one phase actually shown -- a single `flatpak install` call is
// one opaque blocking step with no real download-vs-install boundary we
// can observe (confirming a real percentage was already ruled out for
// the same reason), and download is genuinely almost all of its wall-
// clock time. A future binary/AppImage-type emulator (download an
// archive, then extract/chmod it -- a real, distinct second phase, the
// same shape retroarch_cores.py's own core install already has) is
// where switching this to "Installing" partway through would actually
// mean something.
// Broadened from an Emulators-tab-only "Downloading <emulator>" spinner
// (still shown for a genuine fresh Flatpak install, that one real case
// where /add's own blocking work is a multi-minute download) into a
// spinner shown on every Create click regardless of tab -- the URL and
// RetroArch tabs' own /add work (SGDB artwork fetch, then the full
// Steam stop/splash/write/restart maintenance cycle) is real, visible-
// on-a-slow-connection-or-slow-Steam-restart blocking time too, and
// previously gave zero feedback that the click registered at all.
// Follows the server's own current step while Create's POST is still
// in flight -- same poll-a-JSON-status shape as render_restarting's own
// /commit/status loop. No stop condition on purpose: the POST's
// response navigates the page away, which ends this with it. A failed
// poll just retries, since a missed tick only costs one stale label.
function selfsteamPollInstallStep(button) {
  var tick = function () {
    fetch("/install/status").then(function (r) { return r.json(); }).then(function (s) {
      // textContent-equivalent care: s.step is server-built from
      // catalog names, but keep it out of innerHTML's reach anyway.
      if (s.step) {
        button.textContent = s.step;
        button.insertAdjacentHTML("beforeend", '<span class="spinner"></span>');
      }
      setTimeout(tick, 700);
    }).catch(function () { setTimeout(tick, 700); });
  };
  setTimeout(tick, 700);
}

// Coming back to a page with the browser's Back button restores it
// exactly as it was left -- after a failed Create, that means a
// disabled Create button still spinning, a locked page, and a status
// poll still running, with no way to try again. Everything this page
// shows comes from its URL, so a fresh load of the same URL loses
// nothing and gives a working page.
window.addEventListener("pageshow", function (event) {
  if (event.persisted) window.location.reload();
});

// While Create runs, everything but the back button is greyed out and
// can't be used: a different pick or artwork mid-run raced what the
// server was already doing with the old ones. Back stays usable and
// cancels Create (selfsteamCancelCreate, set by whichever tab started it).
function selfsteamLockPage(on) {
  var columns = document.querySelector(".selfsteam-columns");
  if (columns) {
    columns.style.pointerEvents = on ? "none" : "";
    columns.style.opacity = on ? "0.6" : "";
  }
  document.querySelectorAll(".selfsteam-header button:not(#selfsteam-dark-toggle), .selfsteam-header a:not(.back-btn)").forEach(function (el) {
    el.style.pointerEvents = on ? "none" : "";
    el.style.opacity = on ? "0.45" : "";
  });
}
document.addEventListener("click", function (e) {
  var back = e.target.closest && e.target.closest(".back-btn");
  if (back && window.selfsteamCancelCreate) { window.selfsteamCancelCreate(); window.selfsteamCancelCreate = null; }
}, true);
window.addEventListener("pagehide", function () {
  if (window.selfsteamCancelCreate) window.selfsteamCancelCreate();
});

function selfsteamSetDrm(box) {
  fetch("/url/drm", {method: "POST", body: new URLSearchParams({on: box.checked ? "1" : ""})}).then(function (r) {
    if (!r.ok) throw 0;
  }).catch(function () { box.checked = !box.checked; });
}

function selfsteamShowCreating(form) {
  var button = document.getElementById("selfsteam-add-button");
  if (!button) return;
  button.disabled = true;
  if (form.dataset.decompress) {
    // First, ahead of data-installing: Create unpacks archives before it
    // downloads anything, so leading with "Downloading" showed the
    // steps out of order -- Downloading, Decompressing, Downloading.
    // The server then names each archive, and every step after it (the
    // emulator download, a PKG extraction), in the order they happen.
    button.innerHTML = "Decompressing" + '<span class="spinner"></span>';
    selfsteamPollInstallStep(button);
  } else if (form.dataset.installing) {
    // data-installing is the whole list Create is about to fetch, in
    // the order the server installs it. Only the FIRST one is shown
    // here, as an immediate label so the button never sits blank, and
    // from then on /install/status drives it: a first Wheel Wizard
    // shortcut goes "Downloading Dolphin" then "Downloading Wheel
    // Wizard" then "Configuring Wheel Wizard", rather than naming
    // everything at once and saying nothing about what is running.
    button.innerHTML = "Downloading " + form.dataset.installing.split(", ")[0] + '<span class="spinner"></span>';
    selfsteamPollInstallStep(button);
  } else if (form.dataset.pkgExtract) {
    button.innerHTML = "Extracting PKG" + '<span class="spinner"></span>';
  } else if (form.dataset.nszConvert) {
    button.innerHTML = "Converting NSZ to NSP" + '<span class="spinner"></span>';

  } else if (form.dataset.appName && !form.dataset.installed) {
    button.innerHTML = "Installing " + form.dataset.appName + '<span class="spinner"></span>';
  } else {
    button.innerHTML = "Creating Shortcut" + '<span class="spinner"></span>';
  }
  // Locks every other control across all three columns (search boxes,
  // artwork picks, tab links, pickers) while this request is in
  // flight -- a first-time emulator download alone can take several
  // minutes (see _add_standalone_emulator_shortcut's own comment), and
  // picking different artwork or re-uploading a file mid-request raced
  // against whatever the server was already doing with the previous
  // state, which could genuinely conflict with it. pointer-events, not
  // disabling each element -- #selfsteam-add-form-slot (this form's
  // own hidden fields) is a sibling of .selfsteam-columns, not inside
  // it, so the submission already in flight is unaffected either way.
  selfsteamLockPage(true);
  // Leaving the page cancels this Create: the server drops it before
  // queueing the shortcut (see _add_cancelled).
  var token = String(Date.now()) + Math.random().toString(36).slice(2);
  var field = form.querySelector('input[name="create_token"]');
  if (!field) {
    field = document.createElement("input");
    field.type = "hidden"; field.name = "create_token";
    form.appendChild(field);
  }
  field.value = token;
  window.selfsteamCancelCreate = function () { navigator.sendBeacon("/add/cancel?token=" + token); };
}

// Fifth deliberate JS exception: every other RA-tab interaction that
// just changes which console/folder/file is picked (console select,
// breadcrumbs, folder/file rows, remove-file) was still a full-page
// reload -- a visible blink for what's conceptually a small in-place
// edit, same complaint the source toggle already got the no-reload
// treatment for. selfsteamTabFetch fetches the exact URL a real click
// would have navigated to, then swaps just the given ids' page regions
// in place instead of replacing the whole document -- shared by every
// tab that wants this (RA, then Emulators), parameterized by which
// element ids belong to that tab. Every element keeps its real href/
// onchange-driven navigation as a fallback -- if fetch ever fails (or
// JS is off entirely), it just behaves like a normal link/auto-submit
// again, nothing here is the only way to reach a URL.
// Shared by selfsteamTabFetch (GET, url known upfront) and selfsteamUploadFetch
// (POST, final url only known once fetch() has followed the upload's own
// redirect) -- both just want "swap these ids in from this HTML, then
// chase any <meta refresh> the same way a real browser would have".
// Splitting this out is what let the upload path below drop its real
// top-level navigation without duplicating the meta-refresh chase logic.
// Sets each artwork tile's width as a real pixel value computed from
// its row's own actual rendered height (data-artwork-ratio, set server-
// side per category) instead of leaving that derivation to CSS
// aspect-ratio -- see cell_style's own comment (selfsteam_server.py)
// for why: a flex item stretched to a percentage/flex-derived height
// with aspect-ratio deriving its width from that is a genuine cross-
// engine interop gap (Firefox/Zen showed a real gap after the "none"
// tile that Chromium-family browsers never did, on the exact same
// markup -- matches Mozilla bug 1658441 and the wider flexbugs history
// here). Once every cell has an explicit pixel width, aspect-ratio has
// no missing dimension left to derive, so it can't disagree anymore.
function selfsteamSizeArtworkCells() {
  document.querySelectorAll(".artwork-row[data-artwork-ratio]").forEach(function (row) {
    var ratio = parseFloat(row.getAttribute("data-artwork-ratio"));
    var h = row.clientHeight;
    if (!ratio || !h) return;
    var w = Math.round(h * ratio) + "px";
    row.querySelectorAll(".artwork-cell").forEach(function (cell) { cell.style.width = w; });
  });
}

function selfsteamApplySwap(htmlText, url, swapIds, onDone) {
  history.replaceState(null, "", url);
  var doc = new DOMParser().parseFromString(htmlText, "text/html");
  swapIds.forEach(function (id) {
    var next = doc.getElementById(id);
    var cur = document.getElementById(id);
    if (next && cur) cur.replaceWith(next);
  });
  // A freshly-picked ROM's response is the loading-skeleton page
  // (see the /new handler's ra_loading/em_loading branches) carrying
  // a <meta refresh> to the real, possibly-slow resolved URL -- a
  // real browser would follow that automatically; here the swap
  // above already showed its spinner, so this just fetches the
  // follow-up itself instead of waiting for an actual page reload.
  var meta = doc.querySelector('meta[http-equiv="refresh"]');
  var match = meta && /url=(.*)$/.exec(meta.getAttribute("content") || "");
  if (match) {
    selfsteamTabFetch(match[1], swapIds, onDone);
  } else if (onDone) {
    // onDone (optional -- every existing caller omits it) fires once
    // the whole chase is genuinely finished, no further meta-refresh
    // to follow.
    onDone();
  }
  if (window.selfsteamAfterSwap) window.selfsteamAfterSwap();
  selfsteamSizeArtworkCells();
}

// The Apps grid comes from Flathub: a page asked for without it is not
// held up by that (every folder click was).
function selfsteamSwapHeaders(swapIds) {
  return swapIds.indexOf("selfsteam-apps-tab-panel") < 0 ? {"X-SelfSteam-Without-Apps": "1"} : {};
}

function selfsteamTabFetch(url, swapIds, onDone) {
  fetch(url, {headers: selfsteamSwapHeaders(swapIds)})
    .then(function (r) { if (!r.ok) throw new Error("bad status"); return r.text(); })
    .then(function (htmlText) { selfsteamApplySwap(htmlText, url, swapIds, onDone); })
    .catch(function () { window.location.href = url; });
}

// Sixth deliberate JS exception: a file upload used to be a real
// this.form.submit() -- a genuine top-level navigation, since
// multipart/form-data with a real file needs a real request body fetch()
// can build too (via FormData), it just wasn't being used. That real
// navigation, followed by the upload handler's own 303 redirect and then
// (for a ROM) the loading page's own 0-delay meta-refresh, was three
// full-document loads back to back -- enough for a real, visible flash
// of the page's default tab before each one's :target CSS caught up,
// self-correcting a moment later but still visible. Routing the upload
// itself through fetch (which follows the 303 automatically, landing
// r.url on the real post-redirect page) collapses that to the same
// in-place swap every other tab interaction already gets, with the same
// graceful real-navigation fallback if fetch throws (JS half-broken,
// network weirdness) rather than leaving the picked file stuck nowhere.
// Asks the server how much room its upload folder has before sending
// anything: a file that cannot fit fails here, at once, with the sizes,
// instead of uploading for minutes into a full disk (seen on a Steam
// Machine: a 4.9 GB update stalled forever at 3.85 GB).
function selfsteamUploadFetch(input, swapIds, urlFn, onDone) {
  var size = 0;
  for (var i = 0; i < (input.files || []).length; i++) size += input.files[i].size;
  var status = document.getElementById((window.selfsteamUploadPrefix || "") + "-upload-status");
  fetch("/upload-space")
    .then(function (r) { return r.json(); })
    .then(function (space) {
      if (size + space.margin <= space.free) { selfsteamUploadSend(input, swapIds, urlFn, onDone); return; }
      var gb = function (n) { return (n / 1e9).toFixed(1) + " GB"; };
      var msg = "Not enough space: this upload needs " + gb(size) + ", " + gb(Math.max(0, space.free - space.margin)) + " is free.";
      if (space.trash > 1e9) msg += " The Trash holds " + gb(space.trash) + "; emptying it frees that.";
      if (status) { status.textContent = msg; status.classList.add("upload-error"); }
      input.value = "";
    })
    .catch(function () { selfsteamUploadSend(input, swapIds, urlFn, onDone); });
}

// RetroArch and Emulators: uploads run in the background, so other
// files can be picked meanwhile. Each shows its progress on its row
// (redrawn after every page change) and, once done, is applied to the
// page as it is then; kept and re-applied until the page shows it, in
// case a page change was already on its way.
window.selfsteamBg = window.selfsteamBg || {up: {}, landed: []};
function selfsteamBgShow() {
  Object.keys(window.selfsteamBg.up).forEach(function (k) {
    var u = window.selfsteamBg.up[k];
    var el = document.getElementById(u.prefix + "-upload-status");
    if (!el) return;
    el.style.display = "inline-flex";
    el.classList.toggle("upload-error", !!u.error);
    el.innerHTML = u.error ? u.error : "Uploading " + u.pct + "% <span class='spinner'></span>";
  });
}
function selfsteamBgLand() {
  var q = new URLSearchParams(location.search), tab = null;
  window.selfsteamBg.landed = window.selfsteamBg.landed.filter(function (j) {
    var cur = q.get(j.key) || "";
    var shown = j.append ? j.append.every(function (v) { return cur.split("\x1f").indexOf(v) >= 0; })
                         : cur === j.set[j.key];
    if (shown) return false;
    if (j.append) {
      var list = cur ? cur.split("\x1f") : [];
      j.append.forEach(function (v) { if (list.indexOf(v) < 0) list.push(v); });
      q.set(j.key, list.join("\x1f"));
    } else {
      Object.keys(j.set).forEach(function (k) { if (j.set[k]) q.set(k, j.set[k]); else q.delete(k); });
    }
    tab = j.tab;
    return true;
  });
  if (!tab) return;
  var url = location.pathname + "?" + q.toString() + location.hash;
  if (tab === "em") selfsteamEmFetch(url); else selfsteamRaFetch(url);
}
if (!window.selfsteamAfterSwap) window.selfsteamAfterSwap = function () { selfsteamBgShow(); selfsteamBgLand(); };
window.addEventListener("beforeunload", function (e) {
  if (Object.keys(window.selfsteamBg.up).some(function (k) { return !window.selfsteamBg.up[k].error; })) e.preventDefault();
});
function selfsteamBgUpload(input, prefix, tab) {
  var file = input.files[0];
  if (!file) return;
  var key = prefix + ":" + Date.now();
  var u = window.selfsteamBg.up[key] = {prefix: prefix, pct: 0};
  selfsteamBgShow();
  var data = new FormData();
  for (var i = 0; i < input.files.length; i++) data.append("file", input.files[i]);
  var action = input.form.getAttribute("action").split("#")[0] + "&json=1";
  var xhr = new XMLHttpRequest();
  xhr.open("POST", action);
  xhr.upload.onprogress = function (e) {
    if (e.lengthComputable) { u.pct = Math.floor(e.loaded * 100 / e.total); selfsteamBgShow(); }
  };
  var fail = function () { u.error = "Upload failed, try again"; selfsteamBgShow(); };
  xhr.onload = function () {
    var j = null;
    try { j = JSON.parse(xhr.responseText); } catch (err) {}
    if (xhr.status !== 200 || !j || !j.key) { fail(); return; }
    delete window.selfsteamBg.up[key];
    j.tab = tab;
    window.selfsteamBg.landed.push(j);
    selfsteamBgLand();
  };
  xhr.onerror = fail;
  xhr.send(data);
  input.value = "";
}

// Mounts a plugged-in drive, then opens the file browser on it.
function selfsteamMountDrive(button, device, href, nav) {
  var note = button.parentNode.querySelector(".drive-mount-error");
  var label = button.textContent;
  button.disabled = true; button.textContent = "Mounting"; note.textContent = "";
  var fail = function (text) { button.disabled = false; button.textContent = label; note.textContent = text; };
  fetch("/drives/mount", {method: "POST", body: new URLSearchParams({device: device})})
    .then(function (r) { return r.json(); })
    .then(function (j) {
      if (!j.ok) { fail(j.error); return; }
      document.querySelectorAll(".drive-mount").forEach(function (row) {
        if (row.dataset.device === device) row.remove();
      });
      var url = href.replace("__DRIVE__", encodeURIComponent(j.path));
      if (nav) nav(url); else window.location.href = url;
    })
    .catch(function () { fail("Could not mount this drive"); });
}

function selfsteamUploadSend(input, swapIds, urlFn, onDone) {
  var form = input.form;
  var data = new FormData(form);
  var action = form.getAttribute("action");
  if (urlFn) action = urlFn(action);
  fetch(action, { method: "POST", body: data, headers: selfsteamSwapHeaders(swapIds) })
    .then(function (r) { if (!r.ok) throw new Error("bad status"); return r.text().then(function (t) { return {text: t, url: r.url}; }); })
    .then(function (result) { selfsteamApplySwap(result.text, result.url, swapIds, onDone); })
    .catch(function () { form.submit(); });
}

var SELFSTEAM_URL_SWAP_IDS = [
  "selfsteam-url-tab-panel", "selfsteam-url-middle", "selfsteam-url-right",
  "selfsteam-add-form-slot", "selfsteam-add-button",
];

// Picking a different SGDB match used to be a plain <a href> -- a real
// full-page navigation, then that page's own url_loading branch (see
// render_page) doing its usual instant-placeholder-then-real-fetch
// dance, but as a second full page load instead of the in-place swap
// every other picker in the app already gets. Same fix as RA/Emulators'
// own selfsteamRaNav/selfsteamEmNav: route the click through fetch +
// selfsteamApplySwap instead, which already knows how to chase that
// same url_loading meta-refresh itself without a second full reload.
function selfsteamUrlNav(a) {
  selfsteamTabFetch(a.getAttribute("href"), SELFSTEAM_URL_SWAP_IDS);
  return false;
}

var SELFSTEAM_RA_SWAP_IDS = [
  "selfsteam-ra-tab-panel", "selfsteam-ra-middle", "selfsteam-ra-right",
  "selfsteam-add-form-slot", "selfsteam-add-button",
];

// Same problem, same fix as selfsteamEmPreflightUrl below: the overscan
// toggle only lives in the DOM, while every href on this tab was built
// server-side from the state of the request that rendered it. Folding
// its live value into each nav keeps a folder click or console change
// from quietly switching it back on.
function selfsteamRaOverscanUrl(href) {
  var box = document.getElementById("ra-overscan-toggle");
  if (!box) return href;
  var hash = "";
  var h = href.indexOf("#");
  if (h >= 0) { hash = href.slice(h); href = href.slice(0, h); }
  var q = href.indexOf("?");
  var base = q >= 0 ? href.slice(0, q) : href;
  var params = new URLSearchParams(q >= 0 ? href.slice(q + 1) : "");
  if (box.checked) params.delete("ra_overscan_off");
  else params.set("ra_overscan_off", "1");
  var qs = params.toString();
  return base + (qs ? "?" + qs : "") + hash;
}

function selfsteamRaFetch(url) { selfsteamTabFetch(selfsteamRaOverscanUrl(url), SELFSTEAM_RA_SWAP_IDS); }

function selfsteamRaNav(a) {
  selfsteamRaFetch(a.getAttribute("href"));
  return false;
}

function selfsteamRaFormNav(form) {
  var qs = new URLSearchParams(new FormData(form)).toString();
  var action = form.getAttribute("action").split("#")[0];
  selfsteamRaFetch(action + "?" + qs + "#tab-retroarch");
}

// Same reasoning as selfsteamEmEmulatorPicked's own comment -- a BIOS
// picked for the previously-selected console/core is tied to that
// core specifically, not the ROM, so it shouldn't show as "already
// selected" once a different console/core is chosen. Shared by both
// handlers below since either one can result in a genuinely different
// core being active.
function selfsteamRaClearBios(form) {
  var el = form.elements["ra_biosfile"];
  if (el) el.value = "";
}

// Picking a new console re-selects that console's own recommended
// core automatically (data-default on the chosen <option>, computed
// server-side -- see _retroarch_tab_panel_html's own comment) rather
// than leaving the core dropdown on whatever it last showed for a
// previous, unrelated console.
// Console picker: a click-to-open dropdown (see _console_picker_html)
// instead of a native <select>, so each option can show a real icon +
// "N cores" description like an Apps-tab card -- native <option>
// elements can't render anything but plain text. Picking a row sets
// the same ra_console value a native select's own onchange used to
// (that group's own recommended default core, via data-default),
// clears any stale BIOS pick, and re-uses the exact same
// selfsteamRaFormNav round-trip -- the swapped-in response re-renders
// the trigger itself from server state, so there's no separate client-
// side "update the trigger's icon/name" step needed here.
function selfsteamRaConsolePickerToggle(event) {
  event.stopPropagation();
  var panel = document.getElementById("ra-console-panel");
  if (panel) panel.hidden = !panel.hidden;
}

function selfsteamRaConsolePicked(row) {
  var form = row.closest("form");
  form.elements["ra_console"].value = row.dataset.default || "";
  selfsteamRaClearBios(form);
  var panel = document.getElementById("ra-console-panel");
  if (panel) panel.hidden = true;
  selfsteamRaFormNav(form);
}

// Closes the panel on any click outside it -- standard dropdown
// behavior. Safe to register once globally: a no-op on every other
// tab, since #ra-console-panel/#ra-console-picker simply don't exist
// there.
document.addEventListener("click", function (event) {
  var panel = document.getElementById("ra-console-panel");
  if (!panel || panel.hidden) return;
  var picker = document.getElementById("ra-console-picker");
  if (picker && !picker.contains(event.target)) panel.hidden = true;
});

// The core select's own options are just the bare core name (see
// _retroarch_tab_panel_html's own comment on why) -- the real value
// selfsteamRaFormNav needs to submit is built here by combining
// whatever console is currently selected with the newly picked core.
function selfsteamRaConsoleCoreChanged(select) {
  var form = select.form;
  // data-group on the picker container itself, not a native select's
  // own .value -- see selfsteamRaConsolePickerToggle's own comment on
  // why the console picker isn't a <select> anymore.
  var picker = document.getElementById("ra-console-picker");
  var group = picker ? picker.dataset.group : "";
  form.elements["ra_console"].value = group + " - " + select.value;
  selfsteamRaClearBios(form);
  selfsteamRaFormNav(form);
}

var SELFSTEAM_EM_SWAP_IDS = [
  "selfsteam-em-tab-panel", "selfsteam-em-middle", "selfsteam-em-right",
  "selfsteam-add-form-slot", "selfsteam-add-button",
];

// The Preflight toggle is a plain checkbox hung off the shared Add
// form and is never round-tripped on its own (see _EM_STATE_KEYS'
// em_preflight comment), so the DOM is the only place its real value
// lives -- while every href on this tab was built server-side from
// whatever state the *current* request carried. Clicking a folder in
// either file picker therefore re-rendered the checkbox from a state
// that had never heard of it, silently switching Preflight back off
// mid-browse. Folding the checkbox's live value into the URL here
// fixes that for every nav on the tab at once (folder clicks,
// breadcrumbs, remove buttons, the DLC add-row, the source pills)
// without introducing a nav of its own -- deliberately not solved by
// making the toggle round-trip on change, which would have wiped any
// name typed into em_match_name, another DOM-only field.
function selfsteamEmPreflightUrl(href) {
  var box = document.getElementById("em-preflight-toggle");
  if (!box) return href;
  var hash = "";
  var h = href.indexOf("#");
  if (h >= 0) { hash = href.slice(h); href = href.slice(0, h); }
  var q = href.indexOf("?");
  var base = q >= 0 ? href.slice(0, q) : href;
  var params = new URLSearchParams(q >= 0 ? href.slice(q + 1) : "");
  if (box.checked) params.set("em_preflight", "1");
  else params.delete("em_preflight");
  var qs = params.toString();
  return base + (qs ? "?" + qs : "") + hash;
}

// The Name field and the artwork radios are DOM-only too, and both
// live inside swapped regions, so adding a DLC file or opening a
// picker used to put back the server's defaults. Snapshot them before
// the fetch and restore them after, unless the nav changed what those
// defaults come from (ROM, SGDB search, the Name reset button).
var SELFSTEAM_EM_KEEP_UNLESS = ["em_romfile", "em_sgdb_q", "em_match", "em_resolved", "em_name_cleared", "em_emulator"];

function selfsteamEmSnapshot() {
  var snap = {name: null, radios: []};
  var field = document.getElementById("em-name-field");
  if (field) snap.name = field.value;
  document.querySelectorAll('input[type="radio"][name^="artwork_"]:checked').forEach(function (r) {
    snap.radios.push([r.name, r.value]);
  });
  return snap;
}

function selfsteamEmRestorer(url) {
  var snap = selfsteamEmSnapshot();
  var before = new URLSearchParams(window.location.search);
  return function () {
    var q = url.indexOf("?");
    var after = new URLSearchParams(q >= 0 ? url.slice(q + 1).split("#")[0] : "");
    var changed = SELFSTEAM_EM_KEEP_UNLESS.some(function (k) {
      return (before.get(k) || "") !== (after.get(k) || "");
    });
    if (changed) return;
    var field = document.getElementById("em-name-field");
    if (field && snap.name !== null) field.value = snap.name;
    snap.radios.forEach(function (pair) {
      document.querySelectorAll('input[type="radio"]').forEach(function (r) {
        if (r.name === pair[0] && r.value === pair[1]) r.checked = true;
      });
    });
  };
}

function selfsteamEmFetch(url) {
  url = selfsteamEmPreflightUrl(url);
  selfsteamTabFetch(url, SELFSTEAM_EM_SWAP_IDS, selfsteamEmRestorer(url));
}

function selfsteamEmUploadFetch(input) {
  selfsteamUploadFetch(input, SELFSTEAM_EM_SWAP_IDS, selfsteamEmPreflightUrl,
                       selfsteamEmRestorer(input.form.getAttribute("action")));
}

function selfsteamEmNav(a) {
  selfsteamEmFetch(a.getAttribute("href"));
  return false;
}

function selfsteamEmFormNav(form) {
  var qs = new URLSearchParams(new FormData(form)).toString();
  var action = form.getAttribute("action").split("#")[0];
  selfsteamEmFetch(action + "?" + qs + "#tab-emulators");
}

// Deliberately excludes selfsteam-apps-tab-panel, unlike RA/Emulators'
// own swap lists above -- the category pills and the app grid both
// live there now, and an Install click's whole point is to leave that
// browsing (scroll position included) exactly as it was, so someone
// can install several apps from the same browse session without
// losing their place. selfsteam-apps-middle (the SGDB search bar +
// matches) IS included though, unlike an earlier version of this list
// -- once it held part of the app grid too, but now it's the same
// "updates once resolved" shape as RA/Emulators' own middle column, so
// it needs the same treatment.
var SELFSTEAM_APPS_SWAP_IDS = [
  "selfsteam-apps-middle", "selfsteam-apps-right", "selfsteam-apps-name-slot",
  "selfsteam-add-form-slot", "selfsteam-add-button",
];

function selfsteamAppsPreflightUrl(href) {
  var box = document.getElementById("apps-preflight-toggle");
  if (!box) return href;
  var hash = "";
  var h = href.indexOf("#");
  if (h >= 0) { hash = href.slice(h); href = href.slice(0, h); }
  var q = href.indexOf("?");
  var base = q >= 0 ? href.slice(0, q) : href;
  var params = new URLSearchParams(q >= 0 ? href.slice(q + 1) : "");
  if (box.checked) params.set("apps_preflight", "1");
  else params.delete("apps_preflight");
  var qs = params.toString();
  return base + (qs ? "?" + qs : "") + hash;
}

function selfsteamAppsFetch(url) { selfsteamTabFetch(selfsteamAppsPreflightUrl(url), SELFSTEAM_APPS_SWAP_IDS); }

function selfsteamAppsNav(a) {
  selfsteamAppsFetch(a.getAttribute("href"));
  return false;
}

// The SGDB search box's own form -- pressing Enter/clicking Search
// previously submitted it as a real top-level GET navigation (no
// onsubmit at all), which reloads the whole page from scratch. That's
// exactly why searching while an app was already selected read as "the
// grid/left column got reset" -- a real page load, unlike every other
// Apps action, which all go through selfsteamAppsFetch's own AJAX swap
// that deliberately leaves the grid (selfsteam-apps-tab-panel) alone.
function selfsteamAppsFormNav(form) {
  var qs = new URLSearchParams(new FormData(form)).toString();
  var action = form.getAttribute("action").split("#")[0];
  selfsteamAppsFetch(action + "?" + qs + "#tab-apps");
  return false;
}

// Purely client-side (see .apps-card.selected's own comment) -- the
// grid never re-renders after a selection, so there's no server-side
// "which card is active" state to reflect otherwise.
function selfsteamAppsHighlightCard(el) {
  var card = el.closest(".apps-card");
  if (!card) return;
  var grid = document.getElementById("selfsteam-apps-grid-list");
  if (grid) {
    grid.querySelectorAll(".apps-card.selected").forEach(function (c) { c.classList.remove("selected"); });
  }
  card.classList.add("selected");
}

function selfsteamAppsCardClick(a) {
  selfsteamAppsHighlightCard(a);
  return selfsteamAppsNav(a);
}

// No page swap at all -- a plain fetch to /apps/uninstall plus hiding
// this one button (see _apps_card_html's own remove_btn markup: Remove
// only renders at all once already_installed) is the whole thing. If a
// Steam shortcut already existed for this app, the server has also
// queued its removal (see /apps/uninstall's own comment).
//
// That used to be announced with an alert(), which is the only modal
// in the app and reads as a confirmation nobody asked for. The queue
// counter in the header is already the place that says "there are
// changes waiting on a Steam restart", for every other queued action,
// so the removal just goes there and the counter is refreshed in
// place. Same destination as before, one less thing to dismiss.
// Re-reads just the header's queue block from the server. Needed
// because a fetch-only action (the Apps tab's Remove) never navigates
// or swaps a panel, so nothing else would notice the queue grew --
// every other queued action gets this for free from its own page load
// or panel swap. Failure is ignored on purpose: a stale counter until
// the next navigation is a far better outcome than an error dialog.
function selfsteamRefreshQueueCounter() {
  var slot = document.getElementById("selfsteam-queue-actions");
  if (!slot) return;
  fetch(window.location.pathname + window.location.search)
    .then(function (r) { return r.text(); })
    .then(function (text) {
      var doc = new DOMParser().parseFromString(text, "text/html");
      var fresh = doc.getElementById("selfsteam-queue-actions");
      if (fresh) slot.replaceWith(fresh);
    })
    .catch(function () {});
}

function selfsteamAppsUninstall(btn) {
  var appId = btn.getAttribute("data-app-id");
  var source = btn.getAttribute("data-source") || "flathub";
  btn.disabled = true;
  btn.textContent = "Removing…";
  fetch("/apps/uninstall", {
    method: "POST",
    headers: {"Content-Type": "application/x-www-form-urlencoded"},
    body: "apps_app_id=" + encodeURIComponent(appId) + "&apps_source=" + encodeURIComponent(source),
  })
    .then(function (r) { return r.json(); })
    .then(function (result) {
      if (result.ok) {
        btn.style.display = "none";
        if (result.shortcut_removed) {
          selfsteamRefreshQueueCounter();
        }
      } else {
        btn.disabled = false;
        btn.textContent = "Remove";
        alert(result.error || "Couldn't remove this app.");
      }
    })
    .catch(function () {
      btn.disabled = false;
      btn.textContent = "Remove";
      alert("Couldn't remove this app -- check the connection and try again.");
    });
  return false;
}

// Switching the Emulator picker to a different emulator, not just
// re-submitting the same one -- the bios/keys/firmware fields carried
// forward as hidden inputs in this same form are real file picks made
// for whichever emulator was previously selected (e.g. Ryubing's own
// prod.keys), which would otherwise show up as "already selected" for
// the new one too even when that's a completely different, wrong file
// format for it. ROM selection itself is left alone -- switching
// engines for the same already-picked game is the common case this is
// for, unlike the BIOS/keys/firmware picks, which really are tied to
// the specific emulator, not the game.
// Emulator picker: the same click-to-open dropdown as the RA tab's own
// console picker (selfsteamRaConsolePickerToggle/selfsteamRaConsolePicked
// -- see their own comments) instead of a native <select>, so each row
// can show a real icon + console-target description. Picking a row
// still clears every BIOS/keys/firmware pick the same way this
// function always did (they're tied to the specific emulator, not the
// game), then reuses the exact same selfsteamEmFormNav round-trip.
function selfsteamEmEmulatorPickerToggle(event) {
  event.stopPropagation();
  var panel = document.getElementById("em-emulator-panel");
  if (panel) panel.hidden = !panel.hidden;
}

function selfsteamEmEmulatorPicked(row) {
  var form = row.closest("form");
  form.elements["em_emulator"].value = row.dataset.value || "";
  ["em_biosfile", "em_bios2file", "em_bios3file", "em_bios4file", "em_keysfile", "em_firmwarefile"].forEach(function (name) {
    var el = form.elements[name];
    if (el) el.value = "";
  });
  var panel = document.getElementById("em-emulator-panel");
  if (panel) panel.hidden = true;
  selfsteamEmFormNav(form);
}

document.addEventListener("click", function (event) {
  var panel = document.getElementById("em-emulator-panel");
  if (!panel || panel.hidden) return;
  var picker = document.getElementById("em-emulator-picker");
  if (picker && !picker.contains(event.target)) panel.hidden = true;
});

// Initial pass on real page load (not just after an AJAX swap, which
// selfsteamApplySwap's own call already covers), plus on resize since
// the category rows' real heights are flex-grow-derived from the
// viewport (see .artwork-category's own comment) and therefore change
// whenever the window does. Debounced -- a resize fires continuously
// while dragging, not once at the end.
window.addEventListener("load", selfsteamSizeArtworkCells);
// The RA/Emulators tabs' own artwork columns were sized once at page
// load while display:none (0 height, since the URL tab is the default
// :target) and never recalculated after that -- switching to either
// tab is a plain #fragment change (see _tab_bar_targets_html's own
// comment on why that's deliberately not a JS click handler), which
// doesn't run any JS on its own, so nothing ever re-measured them once
// they actually became visible. hashchange covers every way the
// fragment can change (a tab click, back/forward, a pasted link) in
// one place without touching that link markup at all. setTimeout(…, 0)
// defers past the current tick so the browser has actually applied the
// :target-driven display change before clientHeight is read -- reading
// it synchronously inside the same handler that changed the fragment
// isn't guaranteed to see the new layout yet.
window.addEventListener("hashchange", function () { setTimeout(selfsteamSizeArtworkCells, 0); });
(function () {
  var resizeTimer;
  window.addEventListener("resize", function () {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(selfsteamSizeArtworkCells, 150);
  });
})();

// Apps tab: infinite scroll instead of Prev/Next clicks (see
// _apps_tab_panel_html's own sentinel comment). One IntersectionObserver
// set up at real page load -- the sentinel (and the whole Apps tab
// panel around it) is always rendered regardless of which tab is
// currently visible (see render_page's own "every column always
// populated" comment), so this works even set up while display:none;
// the observer just won't fire until the Apps tab is actually shown
// and scrolled to the bottom, same as it would if set up after. No
// hashchange re-init needed the way selfsteamSizeArtworkCells' own
// measurement does -- intersection state, unlike a real pixel height,
// keeps updating live as visibility/scroll change, it doesn't need a
// fresh read once something becomes visible.
// Splits a fetched page's cards between "installed" (inserted right
// before #selfsteam-apps-grid-boundary -- see _apps_tab_panel_html's
// own comment on why that marker exists) and "not installed" (appended
// at the very end, after the sentinel). Without this split, a later
// page's own installed app would land below an earlier page's entire
// not-installed batch instead of genuinely floating to the top of the
// whole grid -- each card's own installed/not-installed state is read
// straight off its already-rendered buttons (.apps-btn-remove visible
// means installed), same source of truth the server itself used to
// decide it.
function selfsteamAppsAppendCards(htmlText) {
  var grid = document.getElementById("selfsteam-apps-grid-list");
  var boundary = document.getElementById("selfsteam-apps-grid-boundary");
  var wrapper = document.createElement("div");
  wrapper.innerHTML = htmlText;
  Array.from(wrapper.children).forEach(function (card) {
    // An installed app already shown up front (see
    // _apps_hits_page1_with_installed's own comment -- it pulls
    // installed apps in from later pages onto page 1) can genuinely
    // show up again once scrolling actually reaches that later page
    // for real -- skip it rather than render a duplicate card.
    var appId = card.getAttribute("data-app-id");
    if (appId && grid.querySelector('.apps-card[data-app-id="' + CSS.escape(appId) + '"]')) return;
    var removeBtn = card.querySelector(".apps-btn-remove");
    var isInstalled = removeBtn && removeBtn.style.display !== "none";
    if (isInstalled && boundary) {
      grid.insertBefore(card, boundary);
    } else {
      grid.appendChild(card);
    }
  });
}

function selfsteamAppsToggleSearch() {
  var box = document.getElementById("apps-search-box");
  var input = document.getElementById("apps-search-input");
  var showing = box.style.display !== "none";
  box.style.display = showing ? "none" : "flex";
  if (!showing) input.focus();
}

// Replaces the whole grid (a fresh search query is a different result
// set entirely, not more of the current one -- unlike
// selfsteamAppsAppendCards' own scroll-continuation append) and
// refreshes the sentinel's own data-search-q/data-next-page/data-has-
// more so scrolling further still works, now in search-continuation
// mode (see selfsteamAppsObserveScroll's own data-search-q check).
function selfsteamAppsReplaceCards(result, query) {
  var grid = document.getElementById("selfsteam-apps-grid-list");
  grid.innerHTML = result.empty
    ? '<p class="coming-soon">No apps found for "' + query.replace(/</g, "&lt;") + '".</p>'
    : result.html;
  var sentinel = document.getElementById("selfsteam-apps-sentinel");
  if (sentinel) {
    sentinel.setAttribute("data-search-q", query);
    sentinel.setAttribute("data-next-page", result.next_page || 2);
    sentinel.setAttribute("data-has-more", result.has_more ? "1" : "");
    sentinel.textContent = result.has_more ? "Loading more…" : "";
    selfsteamAppsObserveScroll();
  }
}

var _selfsteamAppsSearchTimer = null;

function selfsteamAppsLiveSearch(query) {
  clearTimeout(_selfsteamAppsSearchTimer);
  _selfsteamAppsSearchTimer = setTimeout(function () {
    if (!query.trim()) {
      selfsteamAppsReplaceCards({html: "", empty: true, has_more: false}, query);
      return;
    }
    var sentinel = document.getElementById("selfsteam-apps-sentinel");
    var source = (sentinel && sentinel.getAttribute("data-source")) || "flathub";
    fetch("/apps/search?apps_search_q=" + encodeURIComponent(query) + "&apps_source=" + encodeURIComponent(source))
      .then(function (r) { if (!r.ok) throw new Error("bad status"); return r.json(); })
      .then(function (result) { selfsteamAppsReplaceCards(result, query); })
      .catch(function () {});
  }, 300);
}

function selfsteamAppsObserveScroll() {
  var sentinel = document.getElementById("selfsteam-apps-sentinel");
  // Disconnects any observer from a previous call -- selfsteamAppsReplaceCards
  // calls this again after every live search, and without this, each
  // call stacked another live IntersectionObserver on the same
  // sentinel node, firing the same /apps/more fetch multiple times at
  // once the next time it scrolled into view.
  if (sentinel && sentinel._selfsteamObserver) sentinel._selfsteamObserver.disconnect();
  if (!sentinel || sentinel.getAttribute("data-has-more") !== "1") return;
  var panel = sentinel.closest(".apps-grid-scroll");
  var observer = new IntersectionObserver(function (entries) {
    if (!entries[0].isIntersecting) return;
    observer.disconnect();
    var category = sentinel.getAttribute("data-category");
    var searchQ = sentinel.getAttribute("data-search-q");
    var page = sentinel.getAttribute("data-next-page");
    sentinel.textContent = "Loading more…";
    var moreUrl = searchQ
      ? "/apps/more?apps_search_q=" + encodeURIComponent(searchQ) + "&apps_page=" + encodeURIComponent(page)
      : "/apps/more?apps_category=" + encodeURIComponent(category) + "&apps_page=" + encodeURIComponent(page);
    moreUrl += "&apps_source=" + encodeURIComponent(sentinel.getAttribute("data-source") || "flathub");
    fetch(moreUrl)
      .then(function (r) { if (!r.ok) throw new Error("bad status"); return r.json(); })
      .then(function (result) {
        selfsteamAppsAppendCards(result.html);
        if (result.has_more) {
          sentinel.setAttribute("data-next-page", result.next_page);
          sentinel.textContent = "Loading more…";
          observer.observe(sentinel);
        } else {
          sentinel.setAttribute("data-has-more", "");
          sentinel.textContent = "";
        }
      })
      .catch(function () {
        sentinel.textContent = "Couldn't load more -- scroll to retry";
        observer.observe(sentinel);
      });
  }, {root: panel, rootMargin: "200px"});
  sentinel._selfsteamObserver = observer;
  observer.observe(sentinel);
}
window.addEventListener("load", selfsteamAppsObserveScroll);

// Highlights the already-resolved app's own card on a real page load
// (the gallery's own Edit link for an Apps-tab shortcut, or any other
// full navigation that lands with an app already resolved) -- the
// click-driven highlight (selfsteamAppsHighlightCard) only ever runs
// from an actual click, so a fresh page load needs its own pass. Only
// finds a match if that app happens to be on the currently-displayed
// grid page at all (see _apps_card_html's own comment on the grid
// never re-rendering to reflect a selection) -- silently does nothing
// otherwise, same as any other best-effort UI nicety.
function selfsteamAppsHighlightFromMarker() {
  var marker = document.getElementById("apps-resolved-app-id");
  if (!marker || !marker.value) return;
  var removeBtn = document.querySelector('.apps-btn-remove[data-app-id="' + CSS.escape(marker.value) + '"]');
  var card = removeBtn && removeBtn.closest(".apps-card");
  if (card) card.classList.add("selected");
}
window.addEventListener("load", selfsteamAppsHighlightFromMarker);
</script>
</body></html>"""


def _sgdb_key_badge_html():
    # Always a link to /key, verified or not -- letting it update
    # an already-configured key (not just add a missing one) is what a
    # user actually expects from a clickable status badge. Reverted back
    # to the original text-pill treatment (a circular icon-only version
    # using the key-lock artwork was tried and explicitly reverted --
    # the header's own mobile layout was fixed separately instead, see
    # the @media (max-width: 960px) block's own comment on the 3-row
    # header structure).
    if sgdb.has_api_key():
        return '<a href="/key" class="sgdb-key-badge">&#10003; SGDB API key verified</a>'
    return '<a href="/key" class="sgdb-key-badge unverified">&#9888; No SGDB API key</a>'


def _hostname():
    # Login and the shortcut gallery both show this instead of a fixed
    # title -- it's the fastest way to confirm from the login screen
    # alone that you've reached the right machine, useful the moment
    # there's more than one SelfSteam on the same network.
    name = socket.gethostname()
    # SELFSTEAM_DEV_TEST is only ever set by the throwaway unsandboxed
    # dev-test copy (see dev-test.sh) -- never by the real installed
    # Flatpak -- so this is purely a visual "this is a scratch test
    # instance, not your real one" marker, off by default.
    if os.environ.get("SELFSTEAM_DEV_TEST"):
        name += " \U0001F6A7"
    return name


def _selfsteam_version():
    """Best-effort version string, read from the same metainfo.xml the
    Flatpak package itself ships (its own <release> list is already the
    single source of truth for version numbers, updated once per
    release -- see packaging/*.metainfo.xml) rather than hardcoding a
    second copy here that could silently drift out of sync. Two
    different relative locations depending on how this is running: the
    packaged Flatpak installs metainfo.xml to /app/share/metainfo/, a
    sibling of this file's own /app/share/selfsteam/ directory; a plain
    dev-test checkout has it under packaging/ instead, right next to
    this file. Returns "" (rendered as nothing) if neither is found,
    rather than raising -- a missing version number isn't worth
    breaking the page over."""
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = [
        os.path.join(here, "..", "metainfo", "io.github.ScarletPachydermDev.SelfSteam.metainfo.xml"),
        os.path.join(here, "packaging", "io.github.ScarletPachydermDev.SelfSteam.metainfo.xml"),
    ]
    for path in candidates:
        try:
            with open(path, encoding="utf-8") as f:
                content = f.read()
        except OSError:
            continue
        match = re.search(r'<release version="([^"]+)"', content)
        if match:
            return match.group(1)
    return ""


def _steam_warning_html():
    # Sanity check, not a hard requirement -- on real SteamOS this can
    # never fire (Steam owns the machine), but SelfSteam itself is
    # plain Python with no dependency on Steam being installed at all,
    # so running it on a bare Linux box without Steam yet would
    # otherwise fail silently/late, deep inside /add or /commit instead
    # of up front where it's actually useful.
    try:
        steam_paths.find_steam_root()
        return ""
    except steam_paths.SteamNotFoundError:
        return '<div class="steam-warning-banner">&#9888; Steam not found on this machine -- shortcuts can\'t be created until it\'s installed.</div>'


def _queue_actions_html():
    # Always present, but disabled/greyed out with nothing queued --
    # native button[disabled] blocks the form submit itself, no JS
    # needed to keep an empty commit from doing anything. Also disabled
    # while a commit is already running in the background (see
    # _run_commit_in_background/render_restarting) -- pending_queue
    # isn't cleared until that background thread actually finishes, so
    # without this a second click on /restarting itself (still showing
    # a stale non-empty count) could fire a second, overlapping commit.
    with _commit_status_lock:
        commit_running = _commit_status["running"]
    n = 0 if commit_running else pending_queue.count()
    disabled = "" if n else " disabled"
    counter_class = "queue-counter" if n else "queue-counter empty"
    return f"""
<div class="queue-actions" id="selfsteam-queue-actions">
  <form action="/commit" method="post" style="margin:0">
    <button type="submit" class="restart-btn"{disabled}>Save changes and restart Steam</button>
  </form>
  <a href="/pending" class="{counter_class}" title="View queued changes">{n}</a>
</div>"""


def render(body, page_title="Add Steam Shortcut", show_back=True, extra_head="", title_html=""):
    # title_html: after the title, already HTML (the recomp page's logo).
    # Even when there's no back button (top-level pages), its slot in
    # the header still needs to take up the same space -- an invisible
    # placeholder of the same size, not an empty string, or the title
    # next to it shifts left to fill the gap instead of staying put.
    back_btn_html = (
        f'<a class="icon-btn-round back-btn" href="/" title="Back to shortcuts">{_BACK_ICON_SVG}</a>'
        if show_back else '<img class="back-btn selfsteam-logo" src="/vendor/selfsteam-logo.svg" alt="SelfSteam">'
    )
    head = PAGE_HEAD.replace("<!--EXTRA_HEAD-->", extra_head)
    head = head.replace("<!--SGDB_KEY_BADGE-->", _sgdb_key_badge_html())
    head = head.replace("<!--DARK_ICON-->", _MOON_ICON_SVG)
    head = head.replace("<!--BACK_BTN-->", back_btn_html)
    head = head.replace("<!--HEART_ICON-->", _HEART_ICON_SVG)
    head = head.replace("<!--QUEUE_ACTIONS-->", _queue_actions_html())
    head = head.replace("<!--STEAM_WARNING-->", _steam_warning_html())
    head = head.replace("<!--PAGE_TITLE-->", html.escape(page_title) + title_html)
    # json.dumps for a safe JS string literal (handles the SVG's own
    # quotes) rather than hand-escaping -- these two go inside a JS
    # "..." literal in PAGE_TAIL's <script>, not raw HTML.
    tail = PAGE_TAIL.replace("\"<!--MOON_SVG_JS-->\"", json.dumps(_MOON_ICON_SVG))
    tail = tail.replace("\"<!--SUN_SVG_JS-->\"", json.dumps(_SUN_ICON_SVG))
    return (head + body + tail).encode()


def _hidden_state_fields(query, couch_mode, ra_state=None, em_state=None):
    fields = f'<input type="hidden" name="q" value="{html.escape(query)}">'
    if couch_mode:
        fields += '<input type="hidden" name="couch_mode" value="1">'
    # Carries any in-progress RetroArch/Emulators pick across a URL-tab-
    # only navigation like a search submit -- without this, every normal
    # URL tab action (typing a URL and hitting Search, picking a
    # different SGDB match, the SGDB override search) silently wiped
    # whatever was chosen on another tab, since /search never knew ra_*/
    # em_* existed. Confirmed live (for ra_*) as the real root cause of
    # "SGDB search field gone" reports that survived an earlier Clear-
    # button-only fix -- em_* gets the same treatment from the start.
    fields += _ra_hidden_fields(ra_state)
    fields += _ra_hidden_fields(em_state)
    return fields


def _ra_hidden_fields(state):
    # Genuinely generic despite the name (built for the RA tab first) --
    # just turns any flat string-keyed dict into hidden inputs, reused
    # as-is by the Emulators tab's own state too.
    if not state:
        return ""
    return "".join(
        f'<input type="hidden" name="{k}" value="{html.escape(v)}">'
        for k, v in state.items() if v
    )


def _state_qs(query, couch_mode, ra_state=None, em_state=None, **extra):
    qs = f"q={urllib.parse.quote(query)}"
    if couch_mode:
        qs += "&couch_mode=1"
    for key, value in extra.items():
        if value:
            qs += f"&{key}={urllib.parse.quote(str(value))}"
    # Same reasoning as _hidden_state_fields -- links built from this
    # (Clear, match rows, name-reset) must not drop RetroArch/Emulators
    # state either.
    if ra_state:
        ra_qs = _ra_qs(ra_state)
        if ra_qs:
            qs += f"&{ra_qs}"
    if em_state:
        em_qs = _em_qs(em_state)
        if em_qs:
            qs += f"&{em_qs}"
    return qs


def _url_browser_html():
    """The URL tab's browser: always Helium, with the DRM question. The
    answer is saved on the click and applied when a shortcut is created."""
    checked = " checked" if config.get_helium_drm() else ""
    return f"""
  <div class="field-group">
    <label class="field-label">SelfSteam uses: {_info_tooltip_icon_html("Downloaded when the first shortcut is created. Logins are shared by all your sites.")}</label>
    <div class="apps-card">
      <div class="apps-card-link">
        <img class="apps-card-icon" src="{helium.ICON}" alt="" loading="lazy">
        <div class="apps-card-text"><div class="apps-card-name">{helium.NAME}</div></div>
      </div>
      <div class="apps-card-extras">
        <a class="helium-note" href="https://github.com/ScarletPachydermDev/SelfSteam/tree/master/vendor/helium-gamepad" target="_blank" rel="noopener" title="See its source on GitHub">With SelfSteam's<br>controller extension</a>
        <a class="apps-card-homepage" href="{helium.HOMEPAGE}" target="_blank" rel="noopener" title="Open its site">{_EXTERNAL_LINK_ICON_SVG}</a>
      </div>
    </div>
    <label class="drm-choice">
      <input type="checkbox" autocomplete="off"{checked} onchange="selfsteamSetDrm(this)">
      <span>Allow DRM, for Netflix, Disney+, Spotify and similar
        <small>Downloads Google's Widevine. By ticking this you accept <a href="https://policies.google.com/terms" target="_blank" rel="noopener">Google's terms</a>
        and <a href="https://helium.computer/terms" target="_blank" rel="noopener">Helium's</a>. Applies to all your sites.</small></span>
    </label>
  </div>"""


def _url_tab_panel_html(query="", couch_mode=False, chosen=None, name_reset_href="/", ra_state=None, em_state=None):
    resolved = service_resolver.resolve(query) if query else None

    # Couch Mode only makes sense for the plain youtube.com site --
    # hidden otherwise, matching gui.py's own couch_mode_row visibility
    # (Adw.SwitchRow(..., visible=False), only shown once the resolved
    # URL is youtube.com, not tv.youtube.com or a youtu.be link).
    couch_row = ""
    is_youtube = bool(resolved and resolved.url and resolved.url.removeprefix("https://").removeprefix("http://").removeprefix("www.") == "youtube.com")
    if is_youtube:
        checked = "checked" if couch_mode else ""
        # VacuumTube is a real, dedicated YouTube TV client (not just
        # another browser tab) -- a better fit for a couch/Big Picture
        # setup than Couch Mode's own browser-UA-spoof trick, so it's
        # offered right alongside it. Links straight into the Apps tab
        # with VacuumTube already resolved (same query shape a real
        # Apps-tab card click produces), a relative URL since this page
        # is served from wherever SelfSteam itself is running.
        couch_row = f"""
    <div class="switch-row">
      <label><input type="checkbox" name="couch_mode" {checked}> Couch Mode (YouTube TV interface)</label>
    </div>
    <div class="switch-row">
      <a href="/new?apps_category=audiovideo&apps_page=1&apps_source=flathub&apps_app_id=rocks.shy.VacuumTube&apps_app_name=VacuumTube&apps_preview=1&apps_resolved=1#tab-apps">Install VacuumTube (recommended)</a>
    </div>"""

    hint = ""
    if resolved:
        if resolved.warning:
            hint = f'<div class="hint-row warning"><span class="info-icon">!</span><span>{html.escape(resolved.warning)}</span></div>'
        elif resolved.url:
            shown = resolved.url.removeprefix("https://").removeprefix("http://")
            hint = f'<div class="hint-row"><span class="info-icon">i</span><span>Shortcut for <strong>{html.escape(shown)}</strong> will be added</span></div>'

    # Clear is a real link (not a type=reset button): reset only restores
    # a field to its HTML value attribute, which after a search *is* the
    # current query -- clicking it did nothing visible, reported as
    # "clear fields not working". A link back to / with the field
    # actually absent is a real clear, still zero-JS.
    # Cross-populated the same moment the SGDB search box is (both
    # ultimately come from resolved.name), then refined to the exact
    # match's own name once one is chosen -- but a real, separate,
    # directly editable field rather than that search box doing double
    # duty as the saved name. Owned by the standalone Add form (see
    # render_page) via form="..." rather than DOM nesting -- lets it
    # live here, under the URL field, while still submitting with
    # Create Steam Shortcut instead of this form's own GET search.
    # sgdb.clean_sgdb_name strips SGDB's own "(Website)"/"(Program)"-
    # style tags here (the actual saved name), but NOT from the match
    # list itself (see _match_list_html) -- there, the same tag is a
    # useful disambiguator between same-named entries.
    name_default = sgdb.clean_sgdb_name(chosen["name"]) if chosen else (resolved.name if resolved and resolved.name else "")
    name_field = f"""
  <div class="field-group">
    <label class="field-label" for="selfsteam-name-field">Name</label>
    <div class="field-with-clear">
      <img class="name-field-icon" src="/vendor/name-field-wand.webp" alt="">
      <input type="text" name="match_name" id="selfsteam-name-field" form="{_ADD_FORM_ID}"
             value="{html.escape(name_default)}" placeholder="Shortcut name">
      <a href="{name_reset_href}" class="field-clear-btn" title="Reset to guessed name">&#10005;</a>
    </div>
  </div>"""

    # Only drops the URL tab's own state (q and everything derived from
    # it) -- previously this went to a bare /new unconditionally, which
    # also wiped any in-progress RetroArch/Emulators pick sitting in the
    # same query string, even though "Clear" here only reads as "clear
    # the field I'm looking at." Confirmed live (for ra_*) as what left
    # a genuinely bare /new#tab-retroarch (no console, nothing) when
    # that tab was clicked back into afterward -- not a rendering bug,
    # the state really was gone. em_* gets the same preservation.
    other_qs = "&".join(q for q in (_ra_qs(ra_state) if ra_state else "", _em_qs(em_state) if em_state else "") if q)
    clear_href = f"/new?{other_qs}" if other_qs else "/new"
    return f"""
  <div class="field-group">
    <label class="field-label">Streaming service or URL <span class="required-asterisk">*</span></label>
    <div class="search-field-row">
      <div class="field-with-clear">
        <input type="text" name="q" value="{html.escape(query)}" placeholder="e.g. Netflix or www.arte.tv" required autofocus>
        <a href="{clear_href}" class="field-clear-btn" title="Clear">&#10005;</a>
      </div>
      <button type="submit" class="search-submit-btn" title="Search">{_SEARCH_ICON_SVG}</button>
    </div>
  </div>
  {couch_row}
  {hint}
  <div class="selfsteam-spacer"></div>
  {_url_browser_html()}
  {name_field}"""


# RetroArch tab: all its own state lives on /new's query string
# alongside (never colliding with) the URL tab's own q/sgdb_q/etc, all
# ra_-prefixed. Threaded through every link/form here so nothing resets
# on an unrelated click -- picking a ROM shouldn't forget you'd chosen
# "Upload" for BIOS, changing console shouldn't lose the folder you
# were browsing, etc.
_RA_STATE_KEYS = [
    "ra_console", "ra_rompath", "ra_romfile", "ra_biospath", "ra_biosfile",
    "ra_resolved", "ra_sgdb_q", "ra_match", "ra_romsource", "ra_biossource", "ra_bios_skip",
    "ra_sgdb_cleared", "ra_name_cleared",
    # "1" only when the N64 overscan toggle has been switched off. Kept
    # as an "off" flag so the default -- on -- needs nothing in the URL.
    # The checkbox itself is DOM-only (see selfsteamRaOverscanUrl in
    # PAGE_TAIL), so this is how its value survives a tab navigation.
    "ra_overscan_off",
    # Set only when this /new session started from the gallery's own
    # Edit link (see its own comment on edit_href) -- their presence is
    # what switches the Add button to "Save Shortcut" and, if the Name
    # field also changes before submitting, is what lets the submit
    # handler clean up the shortcut being replaced instead of leaving it
    # behind as a duplicate (add_shortcut's own appname-based dedup only
    # catches that automatically when the name stays the same).
    "ra_edit_appid", "ra_edit_name",
]
_HOME_DIR = os.path.expanduser("~")
# The local file-picker's sandbox boundary is the real filesystem root,
# not just the home dir -- deliberately widened (was os.path.expanduser
# ("~")) so ROMs on an external drive mounted under /mnt or /run (a USB
# stick or SD card, e.g. on a Steam Machine's removable media) are
# actually reachable, not just whatever lives under the user's own home.
# _ra_safe_join's realpath+containment check still runs (guards against
# ".." tricks), it just has nothing left to meaningfully exclude once
# the boundary itself is "/" -- that's the whole point.
_RA_ROOT = "/"
# Where a picker with no navigation state yet (state.get(path_key) is
# falsy -- never set, or explicitly cleared) actually starts looking --
# see _ra_resolve_relpath. Widening _RA_ROOT to "/" would otherwise mean
# a completely fresh picker landed on a bare "/" directory listing
# (system dirs, no games in sight) instead of the one place a user's own
# files actually are by default.
_RA_DEFAULT_RELPATH = os.path.relpath(_HOME_DIR, _RA_ROOT)


def _mountinfo_unescape(value):
    return re.sub(r"\\([0-7]{3})", lambda match: chr(int(match.group(1), 8)), value)


def _picker_locations():
    """Return Home plus mounted locations that are likely user media.

    Mount locations differ across Linux distributions.  The mountinfo
    source is more reliable than checking only /media or /run/media:
    removable filesystems may be mounted under /mnt, and SteamOS commonly
    uses /run/media.  Pseudo-filesystems are excluded so the picker does
    not become a list of kernel implementation details.
    """
    locations = [("home", _HOME_DIR)]
    seen = {_HOME_DIR}
    pseudo_filesystems = {
        "autofs", "cgroup", "cgroup2", "devpts", "fusectl", "mqueue",
        "proc", "pstore", "securityfs", "sysfs", "tmpfs", "tracefs",
    }
    try:
        with open("/proc/self/mountinfo", encoding="utf-8") as mounts:
            for line in mounts:
                fields = line.rstrip("\n").split(" - ", 1)
                if len(fields) != 2:
                    continue
                mount_fields = fields[0].split()
                filesystem_fields = fields[1].split()
                if len(mount_fields) < 5 or len(filesystem_fields) < 2:
                    continue
                filesystem = filesystem_fields[0]
                mountpoint = _mountinfo_unescape(mount_fields[4])
                source = _mountinfo_unescape(filesystem_fields[1])
                internal_prefixes = (
                    "/dev", "/proc", "/sys", "/run/host", "/run/user",
                )
                if (
                    mountpoint == "/"
                    or mountpoint in seen
                    or any(mountpoint == prefix or mountpoint.startswith(prefix + "/") for prefix in internal_prefixes)
                    or filesystem in pseudo_filesystems
                    or not os.path.isdir(mountpoint)
                    or not (
                        mountpoint.startswith("/media/")
                        or mountpoint.startswith("/mnt/")
                        or mountpoint.startswith("/run/media/")
                        or mountpoint.startswith("/var/mnt/")
                        or (
                            mountpoint in ("/media", "/mnt", "/run/media", "/var/mnt")
                            and source.startswith("/dev/")
                            and not source.startswith("/dev/mapper/")
                        )
                    )
                ):
                    continue
                try:
                    with os.scandir(mountpoint) as entries:
                        if next(entries, None) is None:
                            continue
                except OSError:
                    continue
                seen.add(mountpoint)
                label = os.path.basename(mountpoint.rstrip("/")) or mountpoint
                if re.fullmatch(r"[0-9A-Fa-f]{16}|[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}|[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}", label):
                    label = "USB drive"  # no name of its own: mounted under its id
                locations.append((label, mountpoint))
    except OSError:
        # The picker still works from Home when proc mount metadata is
        # unavailable in a restricted environment.
        return locations

    return locations


def _picker_location_html(state, path_key, url_builder, current_rel_path, nav_function):
    current_abs_path = _ra_safe_join(current_rel_path) or _HOME_DIR
    locations = _picker_locations()
    current_real = os.path.realpath(current_abs_path)
    active_index = 0
    active_depth = -1
    for index, (_label, mountpoint) in enumerate(locations):
        mount_real = os.path.realpath(mountpoint)
        if current_real == mount_real or current_real.startswith(mount_real.rstrip("/") + "/"):
            if len(mount_real) > active_depth:
                active_index = index
                active_depth = len(mount_real)
    next_index = (active_index + 1) % len(locations)
    active_label, _active_mountpoint = locations[active_index]
    next_label, next_mountpoint = locations[next_index]
    relative = os.path.relpath(next_mountpoint, _RA_ROOT)
    value = "/" if relative == "." else relative
    href = url_builder("/new", state, **{path_key: value})
    return (
        f'<a class="picker-location-button" href="{html.escape(href, quote=True)}" '
        f'title="Switch to {html.escape(next_label)}" onclick="return {nav_function}(this)">'
        f'{html.escape(active_label)}'
        '<svg class="picker-location-cycle-icon" viewBox="0 0 24 24" fill="none" '
        'stroke="white" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
        '<path d="M20 11a8 8 0 0 0-14.7-4L3 10"></path><path d="M3 5v5h5"></path>'
        '<path d="M4 13a8 8 0 0 0 14.7 4L21 14"></path><path d="M21 19v-5h-5"></path>'
        '</svg></a>'
    )


def _drive_mount_html(href, nav_function=""):
    """A line per plugged-in drive that is not mounted (Game Mode leaves
    NTFS and exFAT ones alone), with a Mount button. href opens the
    browser on it, "__DRIVE__" standing for its folder."""
    return "".join(
        f'<div class="drive-mount" data-device="{html.escape(d["path"], quote=True)}"><span>{html.escape(d["name"])} drive is not mounted</span>'
        f'<button type="button" onclick="{html.escape(f"selfsteamMountDrive(this, {json.dumps(d['path'])}, {json.dumps(href)}, {nav_function or 'null'})", quote=True)}">'
        f'Mount</button><span class="drive-mount-error"></span></div>'
        for d in drives.unmounted())


def _ra_resolve_relpath(raw):
    # raw == "" covers two different real cases that both want the same
    # default: a genuinely fresh picker (path_key was never set), and
    # _ra_qs's own serialization, which omits falsy values entirely --
    # so an explicitly-cleared path_key is indistinguishable from never-
    # set once it round-trips through a URL. Both should land on the
    # home dir, not literal "/".
    #
    # True root is reachable a different way on purpose: the root
    # breadcrumb (_ra_breadcrumbs_html) links with path_key="/" -- a
    # real, truthy, single-character rel_path that survives
    # serialization -- which _ra_safe_join's own rel_path.lstrip("/")
    # then resolves back to _RA_ROOT itself. Same "explicit override vs.
    # unset" pattern already used elsewhere in this file (ra_bios_skip,
    # ra_sgdb_cleared, etc.), just for a path instead of a flag.
    if not raw:
        return _RA_DEFAULT_RELPATH
    if raw == "/":
        return ""
    return raw


# Under _HOME_DIR (not the now-much-wider _RA_ROOT) on purpose --
# uploaded files just become another real path the existing local-picker
# sandbox (_ra_safe_join) already handles, no special-casing needed once
# they land here; there's no reason for SelfSteam's own upload landing
# spot to move just because browsing itself got wider.
#
# "selfsteam", not the old "gridge" -- renamed per explicit user choice
# (2026-08-21), accepting the tradeoff a past version of this comment
# was avoiding: existing shortcuts created before this change keep the
# old ~/.local/share/gridge/uploads/... absolute path baked into their
# own LaunchOptions (the ROM/BIOS/keys/firmware path RetroArch or the
# emulator was told to load) and keep working fine as-is (nothing here
# moves or deletes those files), but new uploads now land in a
# separate ~/.local/share/selfsteam/uploads/ instead of alongside them.
_RA_UPLOAD_DIR = os.path.join(_HOME_DIR, ".local", "share", "selfsteam", "uploads")
_OLD_UPLOAD_DIR = os.path.join(_HOME_DIR, ".local", "share", "gridge", "uploads")
# Room kept free on top of an upload's own size, so a disk is never
# filled to the last byte.
_UPLOAD_SPACE_MARGIN = 256 * 1024 * 1024


def _upload_free_bytes():
    os.makedirs(_RA_UPLOAD_DIR, exist_ok=True)
    return shutil.disk_usage(_RA_UPLOAD_DIR).free


def _trash_bytes():
    """Size of the files in the user's Trash, which SelfSteam itself
    fills: an uploaded archive goes there once it has been unpacked."""
    total = 0
    for root, _dirs, files in os.walk(os.path.join(_HOME_DIR, ".local", "share", "Trash", "files")):
        for name in files:
            try:
                total += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                pass
    return total


def _upload_space_error(length):
    """A message when an upload of length bytes cannot fit, else None.
    The browser checks first (see selfsteamUploadFetch); this catches a
    request that skipped that, before any of the body is read."""
    free = _upload_free_bytes()
    if length + _UPLOAD_SPACE_MARGIN <= free:
        return None
    msg = (f"Not enough space: this upload needs {length / 1e9:.1f} GB, "
           f"{max(0, free - _UPLOAD_SPACE_MARGIN) / 1e9:.1f} GB is free.")
    trash = _trash_bytes()
    if trash > 1e9:
        msg += f" The Trash holds {trash / 1e9:.1f} GB; emptying it frees that."
    return msg
# Where picked archives are unpacked (see archives.py). Beside uploads
# rather than inside it, so it never shows up as a folder in the
# "Uploaded" pickers, and under the same home-wide read access every
# emulator is already given for the uploads themselves.
_EXTRACT_DIR = os.path.join(_HOME_DIR, ".local", "share", "selfsteam", "extracted")

# Switch DLC and updates, and PS4 DLC and updates: the formats a DLC+
# updates picker takes, used to pick them back out of an unpacked archive.
_DLC_EXTENSIONS = frozenset({".nsp", ".xci", ".nsz", ".xcz", ".pkg"})


def _unpacked_folder_of(path):
    """What to remove with a shortcut whose ROM came out of an archive
    unpacked under _EXTRACT_DIR (a drive that could not be written to):
    the file itself, or the folder it shares with the rest of its
    archive. Files unpacked beside their archive are the player's own
    files now, like any ROM they picked, and are left to the usual rule."""
    root = os.path.join(_EXTRACT_DIR, "")
    if not path or not path.startswith(root):
        return None
    top = path[len(root):].split(os.sep, 1)[0]
    return os.path.join(_EXTRACT_DIR, top) if top else None


# Archives unpacked during one Create, sent to the rubbish bin only once
# the shortcut has actually been made: a Create that fails part way must
# leave the archive where it was. Per thread, because each request runs
# on its own thread (ThreadingHTTPServer).
_archive_batch = threading.local()


def _begin_archive_batch():
    _archive_batch.items = []
    _archive_batch.ok = False


def _archive_batch_succeeded():
    _archive_batch.ok = True


def _end_archive_batch():
    items = getattr(_archive_batch, "items", None) or []
    ok = getattr(_archive_batch, "ok", False)
    _archive_batch.items = None
    if not ok:
        return
    for archive in dict.fromkeys(items):
        try:
            if os.path.isfile(archive):
                # An upload is SelfSteam's own copy: gone for good. One
                # picked in the player's own folders goes to the bin.
                if archive.startswith(os.path.join(_RA_UPLOAD_DIR, "")):
                    os.remove(archive)
                else:
                    archives.trash(archive, _HOME_DIR)
        except OSError as e:
            print(f"Could not move {archive} to the rubbish bin: {e}", flush=True)


def _unpacked_archive(path):
    """Unpack an archive and note it for the bin, if its files went
    beside it. Returns where the files are: a file or a folder."""
    _set_install_step(f"Decompressing {os.path.basename(path)}")
    where = archives.extract(path, _EXTRACT_DIR)
    items = getattr(_archive_batch, "items", None)
    if items is not None and archives.went_beside(path, _EXTRACT_DIR):
        items.append(path)
    return where


def _unpacked(path, extensions=None):
    """The file to use in place of a picked archive, unpacking it first.
    Anything that is not an archive comes back unchanged."""
    if not path or not archives.is_archive(path):
        return path
    picked = archives.main_file(_unpacked_archive(path), extensions)
    if not picked:
        raise RuntimeError(f"Nothing usable found inside {os.path.basename(path)}")
    return picked


# What RetroArch opens itself when content arrives compressed. It also
# has to: arcade and Neo Geo ROM sets are zips by definition, and
# unpacking one would leave the core nothing it recognises.
_RA_NATIVE_ARCHIVES = (".zip", ".7z")


def _ra_unpacked_rom(path):
    if path and path.lower().endswith(_RA_NATIVE_ARCHIVES):
        return path
    return _unpacked(path)


def _ra_needs_unpacking(state):
    rom = state.get("ra_romfile", "")
    paths = [] if rom.lower().endswith(_RA_NATIVE_ARCHIVES) else [rom]
    if not state.get("ra_console", "").startswith("Neo Geo - "):
        paths.append(state.get("ra_biosfile", ""))
    return _needs_unpacking(paths)


def _em_needs_unpacking(state):
    firmware = state.get("em_firmwarefile", "")
    return _needs_unpacking([
        state.get("em_romfile", ""),
        state.get("em_biosfile", ""), state.get("em_bios2file", ""),
        state.get("em_bios3file", ""), state.get("em_bios4file", ""),
        state.get("em_keysfile", ""),
        # A firmware zip is used as it is; only other archives unpack.
        "" if firmware.lower().endswith(".zip") else firmware,
        # Nextendo's picker holds a shader cache, read as a zip as it is.
        *([] if state.get("em_emulator") in standalone_emulators.NEXT_EMULATORS
          else [p for p in state.get("em_extra_paths", "").split(_EM_DLC_SEP) if p]),
        *_em_dlc_paths_list(state),
    ])


def _em_dlc_state_unpacked(params):
    """The Emulators tab state for Create's DLC+updates handling, with
    any archive in the DLC list replaced by every DLC or update file
    inside it -- one archive often carries a game's whole set."""
    state = _em_state_from_params(params)
    rel_paths = _em_dlc_paths_list(state)
    if not any(archives.is_archive(p) for p in rel_paths):
        return state
    expanded = []
    for rel in rel_paths:
        abs_path = _ra_safe_join(rel)
        if not (abs_path and archives.is_archive(abs_path) and os.path.isfile(abs_path)):
            expanded.append(rel)
            continue
        folder = _unpacked_archive(abs_path)
        expanded += [os.path.relpath(p, _RA_ROOT) for p in archives.all_files(folder, _DLC_EXTENSIONS)]
    state["em_dlc_paths"] = _EM_DLC_SEP.join(expanded)
    return state


def _needs_unpacking(rel_paths):
    """True if Create will have to unpack any of these, so the button
    can say so. Relative to _RA_ROOT, like every picked path in state."""
    for rel in rel_paths:
        if not rel or not archives.is_archive(rel):
            continue
        abs_path = _ra_safe_join(rel)
        if abs_path and os.path.isfile(abs_path) and not archives.is_extracted(abs_path, _EXTRACT_DIR):
            return True
    return False


def _ra_state_from_params(params):
    return {key: (params.get(key) or [""])[0] for key in _RA_STATE_KEYS}


def _ra_qs(state, **overrides):
    merged = dict(state)
    merged.update(overrides)
    return "&".join(f"{k}={urllib.parse.quote(str(merged[k]))}" for k in _RA_STATE_KEYS if merged.get(k))


def _ra_url(path, state, **overrides):
    # #tab-retroarch at the very end -- a URL fragment always has to be
    # the last thing on the URL (anything appended after it becomes
    # part of the fragment text, not a new query param), so this is the
    # one place that appends it rather than baking it into _ra_qs
    # itself, which some callers (the upload form's action=) still need
    # to concatenate an extra query param onto afterward.
    return f"{path}?{_ra_qs(state, **overrides)}#tab-retroarch"


def _ra_safe_join(rel_path):
    candidate = os.path.realpath(os.path.join(_RA_ROOT, rel_path.lstrip("/")))
    root_real = os.path.realpath(_RA_ROOT)
    # root_real == "/" (os.sep) needs special-casing here -- root_real +
    # os.sep would otherwise double up into "//", which no real path
    # (other than a literal, never-occurring "//...") ever starts with,
    # so every subpath of true root would wrongly fail containment the
    # moment _RA_ROOT was widened to "/" instead of the home dir.
    root_prefix = root_real if root_real == os.sep else root_real + os.sep
    if candidate != root_real and not candidate.startswith(root_prefix):
        return None
    return candidate


def _ra_breadcrumbs_html(rel_path, state, path_key):
    # onclick="return selfsteamRaNav(this)" here and on every other RA
    # navigation link below: an in-place AJAX swap (see PAGE_TAIL) when
    # JS is available, falling back to this same href as a real
    # navigation otherwise -- the href is never just a decoy.
    parts = [p for p in rel_path.split("/") if p]
    # path_key="/" here on purpose, not "" -- see _ra_resolve_relpath's
    # own comment. "" round-trips through _ra_qs indistinguishably from
    # "never set", which would land back on the home-dir default instead
    # of true root.
    root_crumb = f'<a href="{_ra_url("/new", state, **{path_key: "/"})}" onclick="return selfsteamRaNav(this)">{html.escape(_RA_ROOT)}</a>'
    crumbs = []
    built = ""
    for part in parts:
        built += f"/{part}"
        crumbs.append(
            f'<a href="{_ra_url("/new", state, **{path_key: built.lstrip("/")})}" onclick="return selfsteamRaNav(this)">{html.escape(part)}</a>'
        )
    # root_crumb's own text is already "/" -- joining it with " / " like
    # every other crumb produced a visible "/ / part" double-slash right
    # at the start, since the separator duplicates what the root label
    # already shows.
    return root_crumb + (" " + " / ".join(crumbs) if crumbs else "")


def _ra_list_rows(abs_path, rel_path, state, path_key, file_key):
    try:
        entries = sorted(os.scandir(abs_path), key=lambda e: (not e.is_dir(), e.name.lower()))
    except PermissionError:
        return '<div class="row" style="color:var(--text-dim)">Permission denied</div>'
    # Dotfiles/dot-directories omitted -- not useful ROM/BIOS candidates,
    # and several (.ssh, .gnupg, .bash_history) shouldn't be casually
    # listed in a picker at all.
    entries = [e for e in entries if not e.name.startswith(".")]
    # Only files the picked core can open (see retroarch_cores.
    # supported_extensions), so a document or another console's ROM is
    # never offered as this console's game.
    if file_key == "ra_romfile" and state.get("ra_console"):
        entries = [e for e in entries
                   if e.is_dir() or retroarch_cores.accepts_file(state["ra_console"], e.name)]
    if not entries:
        return '<div class="row" style="color:var(--text-dim)">Nothing here.</div>'
    rows = []
    for entry in entries:
        entry_rel = f"{rel_path}/{entry.name}".lstrip("/")
        if entry.is_dir():
            href = _ra_url("/new", state, **{path_key: entry_rel})
            rows.append(f'<a href="{href}" onclick="return selfsteamRaNav(this)"><span class="folder-icon">&#128193;</span>{html.escape(entry.name)}</a>')
        else:
            overrides = {path_key: rel_path, file_key: entry_rel}
            if file_key == "ra_romfile":
                # A freshly-picked ROM needs a fresh SGDB search -- see
                # the /new handler's ra_loading branch, which only
                # skips straight to showing results when ra_resolved is
                # already set for this exact pick. ra_sgdb_q dropped too
                # -- otherwise a search term typed before any ROM was
                # even picked (which never did anything, since /new only
                # ever searches once a romfile exists) silently carried
                # forward and overrode the new ROM's own guessed-name
                # search once one was finally picked -- confirmed live,
                # typing "toy story" with no ROM yet, then picking Wave
                # Race 64, searched SGDB for "toy story" instead.
                overrides["ra_resolved"] = ""
                overrides["ra_sgdb_q"] = ""
                overrides["ra_match"] = ""
                # A brand new ROM gets its own fresh one-time auto-fill
                # (see _ra_display_term/name_default) -- any earlier
                # "user explicitly cleared this" flag belonged to the
                # *previous* ROM, not this one.
                overrides["ra_sgdb_cleared"] = ""
                overrides["ra_name_cleared"] = ""
            href = _ra_url("/new", state, **overrides)
            rows.append(f'<a href="{href}" onclick="return selfsteamRaNav(this)"><span class="file-icon">&#128190;</span>{html.escape(entry.name)}</a>')
    return "".join(rows)


def _ra_picker_section(prefix, label, state, already_installed=None):
    path_key = f"ra_{prefix}path"
    file_key = f"ra_{prefix}file"
    source_key = f"ra_{prefix}source"
    skip_key = f"ra_{prefix}_skip"
    rel_path = _ra_resolve_relpath(state.get(path_key, ""))
    # Same as the Emulators tab (see _em_start_relpath): until this
    # picker has been browsed, open it in the folder the ROM came from.
    if prefix != "rom" and not state.get(path_key):
        romfile = state.get("ra_romfile", "")
        rom_dir = os.path.dirname(romfile) if romfile else state.get("ra_rompath", "")
        if rom_dir and os.path.isdir(_ra_safe_join(rom_dir) or ""):
            rel_path = rom_dir
    selected_file = state.get(file_key, "")
    dom_prefix = f"ra-{prefix}-source"
    # A console's BIOS is a one-time install shared by every game that
    # uses it, not per-shortcut state (same idea as standalone_emulators.
    # keys_installed/firmware_installed) -- so a second/third game for a
    # console that's already got its BIOS in place shows it as already
    # provided instead of demanding it be picked again. skip_key is the
    # one, deliberate way back to the real picker: clicking its own
    # "Remove" doesn't delete anything on disk (nothing was freshly
    # picked to remove), it just says "let me choose a different one"
    # for this session.
    show_installed = bool(already_installed and not selected_file and not state.get(skip_key))
    # Real server state (part of _RA_STATE_KEYS), not just a same-page JS
    # toggle -- survives a real reload (console change, upload finishing)
    # the same way every other RA field does, instead of always resetting
    # back to "local" the moment the page actually navigates.
    source = state.get(source_key) or "local"

    # Same-line upload-in-progress indicator, to the right of the label
    # row -- a multi-hundred-MB ROM over real wifi can take a while, and
    # the browser otherwise gives zero feedback that the click even
    # registered. Hidden by default, shown by selfsteamShowUploading (see
    # PAGE_TAIL) the instant the upload form is actually submitted.
    upload_status = (
        f'<span id="{dom_prefix}-upload-status" class="upload-status" style="display:none">'
        f'Uploading<span class="spinner"></span></span>'
    )

    # Removing the ROM also clears ra_resolved -- the SGDB search/Name
    # field are entirely derived from ra_romfile (see the /new handler),
    # so an emptied romfile naturally means no more search on the next
    # render; removing this specific field doesn't need to reset
    # ra_resolved for BIOS (nothing there drives a search).
    if selected_file:
        remove_overrides = {file_key: ""}
        if prefix == "rom":
            remove_overrides["ra_resolved"] = ""
            remove_overrides["ra_match"] = ""
        remove_href = _ra_url("/new", state, **remove_overrides)
        # Same line as the label, not its own row -- filename is
        # allowed to just get cropped by the label row's own overflow
        # rather than reserving a second line for it.
        label_row = f"""
    <label class="field-label" style="display:flex;align-items:center;gap:0.4rem;min-width:0">
      <span style="flex:0 1 auto;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">{label} <span class="required-asterisk">*</span></span>
      <span class="selected-file-name">&#10003; {html.escape(os.path.basename(selected_file))}</span>
      <a href="{remove_href}" class="remove-file-btn" title="Remove file" onclick="return selfsteamRaNav(this)">{_X_ICON_SVG}</a>
      {upload_status}
    </label>"""
    elif show_installed:
        remove_href = _ra_url("/new", state, **{skip_key: "1"})
        label_row = f"""
    <label class="field-label" style="display:flex;align-items:center;gap:0.4rem;min-width:0">
      <span style="flex:0 1 auto;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">{label} <span class="required-asterisk">*</span></span>
      <span class="selected-file-name">&#10003; {html.escape(already_installed)}</span>
      <a href="{remove_href}" class="remove-file-btn" title="Pick a different file" onclick="return selfsteamRaNav(this)">{_X_ICON_SVG}</a>
      {upload_status}
    </label>"""
    else:
        label_row = f"""
    <label class="field-label" style="display:flex;align-items:center;gap:0.4rem;min-width:0">
      <span style="flex:0 1 auto;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">{label} <span class="required-asterisk">*</span></span>
      {upload_status}
    </label>"""

    # Both panels are always rendered, with plain JS (selfsteamToggleSource
    # in PAGE_TAIL) instantly swapping which is visible on a same-page
    # click -- no navigation, so no reload flicker. Initial visibility on
    # an actual page load still comes from real server state (source),
    # so which one's showing survives a real reload same as everything
    # else on the tab.
    #
    # The rest of the RA state (which console, the other picker's own
    # path/file, etc.) rides in the action URL's own query string, not as
    # sibling hidden fields inside this multipart body -- keeps the body
    # down to exactly one part (the file itself), which is all
    # multipart_upload.py is built to stream. slot isn't part of
    # _RA_STATE_KEYS (it's specific to this one upload action, not
    # carried across other navigation), so it's appended directly rather
    # than routed through _ra_qs's own state-key filtering -- and
    # appended *before* the #fragment (via _ra_qs directly, not _ra_url),
    # since anything after a URL fragment becomes part of the fragment
    # text, not a real query param the server could read.
    upload_action = f"/new/upload?{_ra_qs(state)}&slot={prefix}#tab-retroarch"
    # Auto-submits on pick, no separate Upload button -- a real
    # user-initiated change event, not scripted navigation.
    # selfsteamShowUploading and selfsteamUploadFetch both run from onchange
    # directly, not a form onsubmit handler -- HTMLFormElement.submit()
    # (unlike the newer requestSubmit()) never fires the form's own
    # submit event at all per spec, so an onsubmit handler here would
    # silently never run; selfsteamUploadFetch itself falls back to a real
    # this.form.submit() if fetch throws, same as every other nav helper.
    upload_panel = f"""
    <form method="post" enctype="multipart/form-data" action="{upload_action}">
      <input type="file" name="file" onchange="selfsteamBgUpload(this, '{dom_prefix}', 'ra')">
    </form>"""

    abs_path = _ra_safe_join(rel_path)
    if abs_path is None or not os.path.isdir(abs_path):
        rel_path = _RA_DEFAULT_RELPATH
        abs_path = _ra_safe_join(rel_path) or _RA_ROOT
    local_panel = (
        f'<div class="picker-location-row"><div class="breadcrumbs">{_ra_breadcrumbs_html(rel_path, state, path_key)}</div>'
        f'{_picker_location_html(state, path_key, _ra_url, rel_path, "selfsteamRaNav")}</div>'
        f'<div class="picker-list"><div class="boxed-list">{_ra_list_rows(abs_path, rel_path, state, path_key, file_key)}</div></div>'
        f'{_drive_mount_html(_ra_url("/new", state, **{path_key: "__DRIVE__"}), "selfsteamRaFetch")}'
    )

    upload_display = "" if source == "upload" else "none"
    local_display = "none" if source == "upload" else ""
    upload_active = "source-label active" if source == "upload" else "source-label"
    local_active = "source-label" if source == "upload" else "source-label active"

    # Once something's picked, the toggle + upload/local browsing UI is
    # dropped entirely rather than just left sitting there unused --
    # the picked file is the whole point once it exists, and "Remove
    # file" (the X on the label row above) is the one, deliberate way
    # back to picking again, not a second browsing UI competing for
    # attention alongside it.
    picker_ui = "" if (selected_file or show_installed) else f"""
    <div class="source-toggle">
      <a class="{upload_active}" href="javascript:void(0)" id="{dom_prefix}-upload-label" onclick="selfsteamToggleSource('{dom_prefix}', 'upload', '{source_key}')">Upload</a>
      <a class="{local_active}" href="javascript:void(0)" id="{dom_prefix}-local-label" onclick="selfsteamToggleSource('{dom_prefix}', 'local', '{source_key}')">{html.escape(_hostname())}</a>
    </div>
    <div id="{dom_prefix}-upload-panel" style="display:{upload_display};margin-top:0.6rem">{upload_panel}</div>
    <div id="{dom_prefix}-local-panel" style="display:{local_display}">{local_panel}</div>"""

    recomp_hint = (_recomp_hint_html(selected_file, recomp_match.ra_consoles(state.get("ra_console", "")),
                                     (state.get("ra_sgdb_q"), state.get("ra_edit_name")))
                   if prefix == "rom" and selected_file else "")
    return f"""
  <div class="field-group">
    {label_row}
    {recomp_hint}
    {picker_ui}
  </div>"""


def _queue_edit_rename_cleanup(params, prefix, new_name):
    """If this /add submit started from the gallery's own Edit link (see
    edit_href's own comment) AND the Name field was changed before
    submitting, queues removal of the shortcut being replaced -- without
    this, it would be left behind as an orphaned duplicate rather than
    actually replaced, since add_shortcut's own dedup only matches by
    appname, and a changed name means the old entry's appname no longer
    matches the new one at all. Not needed (a no-op) when the name
    stayed the same: add_shortcut's own dedup already removes the old
    entry by appname match in that case, appid included, regardless of
    whether the emulator/core (and therefore exe, and therefore appid)
    also changed."""
    edit_appid = (params.get(f"{prefix}_edit_appid") or [""])[0]
    edit_name = (params.get(f"{prefix}_edit_name") or [""])[0]
    if edit_appid and edit_name and edit_name != new_name:
        pending_queue.add_removal(int(edit_appid), edit_name)


_RA_LEADING_CATALOG_NUM_RE = re.compile(r"^\d+\s*[-.]\s*")
_RA_PAREN_BRACKET_RE = re.compile(r"\(.*?\)|\[.*?\]")
_RA_WHITESPACE_RE = re.compile(r"\s+")
_RA_DASH_SUBTITLE_RE = re.compile(r"\s+-\s+")
_RA_TRAILING_THE_RE = re.compile(r"^(.*?),\s*(the)\b(.*)$", re.IGNORECASE)
_RA_SMALL_WORDS = {"a", "an", "and", "as", "at", "but", "by", "for", "in", "nor", "of", "on", "or", "the", "to", "vs"}
_RA_ROMAN_NUMERAL_RE = re.compile(r"^(?=[MDCLXVI])M{0,4}(CM|CD|D?C{0,3})(XC|XL|L?X{0,3})(IX|IV|V?I{0,3})$", re.IGNORECASE)


def _ra_guess_name_from_filename(rel_path):
    # Port of the same core cleanup steam-rom-manager's own
    # fuzzy-matcher.ts modifyString() does (confirmed via its source):
    # strip every parenthetical/bracketed tag -- region, language,
    # revision, dump-verification flags like "[!]" -- rather than
    # matching against a hardcoded handful of literal tag strings,
    # which missed anything not exactly in that list (e.g. a real report:
    # "(En,Fr,De,Es,It)" was never stripped since only "(USA)"-style
    # single-region tags were listed). Two extra steps beyond SRM's own,
    # both aimed at No-Intro/Redump-numbered romsets specifically: strip
    # a leading catalog/serial number ("3092 - "), and turn a
    # " - " subtitle separator into ": " (the actual title's usual
    # punctuation) before title-casing.
    base = os.path.splitext(os.path.basename(rel_path))[0]
    base = _RA_LEADING_CATALOG_NUM_RE.sub("", base)
    base = _RA_PAREN_BRACKET_RE.sub("", base)
    # Same trailing-", The" reorder SRM's own fuzzy-matcher.ts does
    # (/(.*?),\s*(the)/i), e.g. "Game Title, The" -> "The Game Title"
    # -- run after brackets are stripped so a trailing region tag
    # doesn't shield the comma from the end-of-string match.
    the_match = _RA_TRAILING_THE_RE.match(base.strip())
    if the_match:
        base = f"{the_match.group(2)} {the_match.group(1)}{the_match.group(3)}".strip()
    base = base.replace("_", " ").replace(".", " ")
    base = _RA_WHITESPACE_RE.sub(" ", base).strip(" -")
    base = _RA_DASH_SUBTITLE_RE.sub(": ", base)

    words = [w for w in base.split(" ") if w]
    titled = []
    for i, word in enumerate(words):
        # A word right after a ":" starts a new clause (the subtitle),
        # same as the very first/last word -- "the" in "Kirby 64: The
        # Crystal Shards" should stay capitalized, not get treated as a
        # mid-sentence small word.
        at_boundary = i == 0 or i == len(words) - 1 or titled[-1].endswith(":")
        if _RA_ROMAN_NUMERAL_RE.match(word):
            titled.append(word.upper())
        elif word.lower() in _RA_SMALL_WORDS and not at_boundary:
            titled.append(word.lower())
        else:
            titled.append(word[:1].upper() + word[1:])
    return " ".join(titled)


def _console_picker_html(current_group):
    """RA tab's own console picker -- a click-to-open dropdown instead
    of a native <select>, since a native <option> can't render an icon
    or a description, only plain text (see retroarch_cores.
    CONSOLE_ICON_SLUGS for where the icons themselves come from). The
    trigger's own markup always includes the same icon+name structure
    (just empty/placeholder text when nothing's picked yet) so its
    height never changes between states -- picking a console swaps
    content, not size. data-group on the outer container is read back
    by selfsteamRaConsoleCoreChanged (PAGE_TAIL) since there's no
    native <select>.value for it to read anymore."""
    def _row(group):
        icon_url = retroarch_cores.console_icon_url(group)
        core_count = len(retroarch_cores.CORES_BY_GROUP.get(group, []))
        default_label = retroarch_cores.default_label_for_group(group)
        return f"""
      <div class="apps-card console-picker-row" data-default="{html.escape(default_label)}" onclick="selfsteamRaConsolePicked(this)">
        <img class="apps-card-icon" src="{html.escape(icon_url)}" alt="" loading="lazy">
        <div class="apps-card-text">
          <div class="apps-card-name">{html.escape(group)}</div>
          <div class="apps-card-summary">{core_count} core{"" if core_count == 1 else "s"}</div>
        </div>
      </div>"""

    rows = "".join(_row(g) for g in retroarch_cores.CONSOLE_GROUPS)

    if current_group:
        icon_url = retroarch_cores.console_icon_url(current_group)
        trigger_inner = f"""
        <img class="apps-card-icon" src="{html.escape(icon_url)}" alt="" loading="lazy">
        <span class="console-picker-name">{html.escape(current_group)}</span>"""
    else:
        trigger_inner = '<span class="console-picker-placeholder">Pick your console</span>'

    return f"""
    <div class="console-picker" id="ra-console-picker" data-group="{html.escape(current_group)}">
      <button type="button" class="console-picker-trigger" id="ra-console-trigger" onclick="selfsteamRaConsolePickerToggle(event)">
        {trigger_inner}
        <span class="console-picker-caret">&#9662;</span>
      </button>
      <div class="console-picker-panel" id="ra-console-panel" hidden>
        {rows}
      </div>
    </div>"""


def _retroarch_tab_panel_html(state, chosen=None):
    console = state.get("ra_console", "")
    needs_bios = console in retroarch_cores.CONSOLES_NEEDING_BIOS

    # console is still the one real stored/looked-up value everywhere
    # else (core_path/install_core/bios_installed/launch_args, none of
    # which changed) -- split back into its own group/core halves only
    # for rendering these two dropdowns. Matching by "starts with a
    # known group name" rather than a plain str.split(" - ", 1) since a
    # group name (e.g. "TurboGrafx-16 / PC Engine") could in principle
    # itself contain a literal " - " sequence some day.
    current_group = next((g for g in retroarch_cores.CONSOLE_GROUPS if console.startswith(g + " - ")), "")
    current_core_display = console[len(current_group) + 3:] if current_group else ""

    console_picker_html = _console_picker_html(current_group)
    # Only ever populated once a console is actually picked -- disabled
    # (not just empty) so it visibly reads as "not usable yet" rather
    # than an active dropdown that just happens to have nothing in it.
    if current_group:
        core_options = "".join(
            f'<option value="{html.escape(core_display)}"{" selected" if core_display == current_core_display else ""}>'
            f'{html.escape(core_display)}</option>'
            for core_display, _label, _is_default in retroarch_cores.CORES_BY_GROUP[current_group]
        )
        core_disabled = ""
    else:
        core_options = '<option value="">Pick a console first</option>'
        core_disabled = "disabled"
    # id="ra-console-form-{k}" lets selfsteamToggleSource (PAGE_TAIL) sync
    # ra_romsource/ra_biossource here the instant they're toggled --
    # otherwise a toggle click followed immediately by a console change
    # (this form's own auto-submit) would submit the stale, pre-toggle
    # value baked in when the page was first rendered.
    hidden_fields = "".join(
        f'<input type="hidden" name="{k}" id="ra-console-form-{k}" value="{html.escape(state.get(k, ""))}">'
        for k in _RA_STATE_KEYS if k != "ra_console"
    )

    bios_block = (
        _ra_picker_section("bios", "Select BIOS", state, already_installed=retroarch_cores.bios_installed(console))
        if needs_bios else ""
    )
    rom_block = _ra_picker_section("rom", "Select ROM", state)

    # Own Name field, own input name (ra_match_name, not match_name) --
    # both tabs' Name fields exist in the DOM at once (only one visible
    # via CSS at a time), so sharing a name would submit two values for
    # the same field to the Add form. Cross-populated from the parsed
    # ROM filename via SGDB (see _ra_guess_name_from_filename / the
    # /new handler), same wand-icon/clear-to-reset pattern as the URL
    # tab's own Name field.
    romfile = state.get("ra_romfile", "")
    # ra_name_cleared: the auto cross-population from the resolved
    # match/guessed filename is meant to be a one-time courtesy fill-in,
    # not something that keeps overwriting the field after the user's
    # done something with it -- confirmed live, "clearing" this used to
    # just re-show the exact same guessed name right back, which read as
    # the clear button doing nothing. The icon toggles between Clear
    # (blanks it, sets the flag) and Reset to guessed name (drops the
    # flag, goes back to auto-fill) depending on which state it's in.
    name_cleared = bool(state.get("ra_name_cleared"))
    # clean_sgdb_name strips SGDB's own trailing category tag ("Sober
    # (Program)", etc.) -- a useful disambiguator in a match list, but
    # not something that belongs in the actual shortcut name.
    name_default = "" if name_cleared else (sgdb.clean_sgdb_name(chosen["name"]) if chosen else (_ra_guess_name_from_filename(romfile) if romfile else ""))
    name_reset_href = _ra_url("/new", state, ra_name_cleared=("" if name_cleared else "1"))
    name_reset_title = "Reset to guessed name" if name_cleared else "Clear"
    # onclick=selfsteamRaNav -- routes through the AJAX fetch layer instead
    # of a plain navigation so the swap always happens even when only a
    # same-page state flag changed (a plain <a> click to an identical
    # URL+fragment is a real no-op in the browser otherwise).
    # Always on screen, not gated on a ROM being picked: this is how you
    # get out of a RetroArch game without a keyboard (and how you reach
    # core options, such as a core's graphics plugin), so it is worth
    # reading before a shortcut exists rather than being discovered
    # afterwards. SelfSteam sets this combo up on every RetroArch
    # install -- see retroarch_cores._SHORTCUT_SETTINGS.
    ra_menu_hint = """
  <div class="hint-row">
    <span class="info-icon">i</span>
    <span>In game you can click both sticks (L3 + R3) to open RetroArch's menu.</span>
  </div>"""
    name_field = f"""
  {ra_menu_hint}
  <div class="field-group">
    <label class="field-label" for="ra-name-field">Name</label>
    <div class="field-with-clear">
      <img class="name-field-icon" src="/vendor/name-field-wand.webp" alt="">
      <input type="text" name="ra_match_name" id="ra-name-field" form="{_ADD_FORM_ID}"
             value="{html.escape(name_default)}" placeholder="Shortcut name">
      <a href="{name_reset_href}" class="field-clear-btn" title="{name_reset_title}" onclick="return selfsteamRaNav(this)">&#10005;</a>
    </div>
  </div>"""

    # N64 only: those are the cores ra_overscan knows how to set, and
    # the system where the borders are bad enough to matter. On the Add
    # form, like the Emulators tab's Preflight toggle, so it submits
    # with Create rather than navigating on change.
    overscan_block = ""
    if console.partition(" - ")[0] == "Nintendo 64":
        overscan_checked = "" if state.get("ra_overscan_off") else "checked"
        overscan_tooltip = (
            "On first play it will not take effect. Screenshots are being taken in "
            "the background during gameplay, and black borders will be gone "
            "progressively on every game launch until you see a notification "
            "about calculations finished."
        )
        overscan_block = f"""
  <div class="field-group">
    <label class="toggle-switch">
      <input type="checkbox" name="ra_overscan" id="ra-overscan-toggle" form="{_ADD_FORM_ID}" {overscan_checked}>
      <span class="toggle-switch-track"></span>
      Automatic overscan cropping {_info_tooltip_icon_html(overscan_tooltip)}
    </label>
  </div>"""

    return f"""
  <form method="get" action="/new#tab-retroarch" style="margin:0;display:flex;flex-direction:column;gap:0.9rem">
    {hidden_fields}
    <input type="hidden" name="ra_console" id="ra-console-hidden" value="{html.escape(console)}">
    <!-- Third deliberate JS exception (after the dark-mode toggle and
         login auto-submit) -- a <select> can't submit itself on change
         without it, and this is what the approved/tested demo used
         once the "Set console" button was removed. Since this already
         depends on JS to submit at all, routing that submit through
         selfsteamRaFormNav (fifth exception, see PAGE_TAIL) for an
         in-place swap instead of a real navigation costs nothing extra
         -- a JS-off browser was never going to auto-submit this
         either way.

         Two selects, not one -- most consoles here now have more than
         one real core (see _CONSOLE_ENTRIES' own comment), so a flat
         "Console - Core" list got long enough that finding a specific
         system meant scanning past several of its own core variants
         first. ra_console (the hidden field above) stays the one real
         value everything else in this app looks up by -- these two
         selects are purely a friendlier way to build that same value,
         never submitted under their own name, and both live inside this
         one form so selfsteamRaFormNav can read select.form directly
         instead of needing an explicit form="..." attribute pointing
         elsewhere. Changing the console select re-picks that console's
         own recommended core automatically (data-default on each
         option, computed server-side from retroarch_cores.
         default_label_for_group) -- the core select's own onchange
         just swaps in whichever core was picked instead, keeping the
         currently-selected console. -->
    <div class="field-group">
      <label class="field-label">Console <span class="required-asterisk">*</span> <span style="color:var(--text-dim);font-weight:400;font-size:0.85rem">Flatpak RetroArch</span></label>
      {console_picker_html}
    </div>
    <div class="field-group">
      <label class="field-label" for="ra-console-core-select">Core <span class="required-asterisk">*</span></label>
      <select id="ra-console-core-select" onchange="selfsteamRaConsoleCoreChanged(this)" {core_disabled}>
        {core_options}
      </select>
    </div>
  </form>
  {overscan_block}
  {bios_block}
  {rom_block}
  <div class="selfsteam-spacer"></div>
  {name_field}"""


# Emulators tab: standalone (non-RetroArch) emulators, same picker/AJAX
# pattern as the RetroArch tab above -- state prefixed em_ instead of
# ra_ so the two never collide, same reasoning _RA_STATE_KEYS's own
# comment already gives for staying clear of the URL tab's q/sgdb_q/etc.
# The dropdown lists every package type together; em_install_source only
# matters as "nextendo", which lists Nextendo's own builds instead.
_EM_STATE_KEYS = [
    # em_next: "1" while the Nextendo source is picked (beside Flathub
    # and AppImage): only the emulator list and notices differ.
    "em_next", "em_install_source", "em_emulator",
    "em_rompath", "em_romfile", "em_romsource",
    "em_biospath", "em_biosfile", "em_biossource", "em_bios_skip",
    # bios2/bios3/bios4: extra BIOS-type file slots beyond the single
    # one above -- xemu is the first emulator here needing more than
    # one (MCPX bootrom, Xbox BIOS, hard disk image, EEPROM), see
    # standalone_emulators.XEMU_BIOS_SLOTS. Reuses the exact same
    # em_<prefix>path/file/source/_skip shape as every other picker,
    # just with "bios2"/"bios3"/"bios4" as the prefix.
    "em_bios2path", "em_bios2file", "em_bios2source", "em_bios2_skip",
    "em_bios3path", "em_bios3file", "em_bios3source", "em_bios3_skip",
    "em_bios4path", "em_bios4file", "em_bios4source", "em_bios4_skip",
    # Companion files that belong beside a disc image (.sbi, extra .bin
    # tracks, the discs an .m3u lists), shown only for DuckStation with
    # a disc image picked -- see standalone_emulators.
    # extra_files_picker_applies. Accumulates like em_dlc_paths rather
    # than holding one slot, and shares its separator and helpers.
    "em_extra_paths", "em_extrapath", "em_extrasource", "em_extra_picker_open",
    "em_keyspath", "em_keysfile", "em_keyssource", "em_keys_skip",
    "em_firmwarepath", "em_firmwarefile", "em_firmwaresource", "em_firmware_skip",
    "em_resolved", "em_sgdb_q", "em_match", "em_sgdb_cleared", "em_name_cleared",
    # DLC+updates picker (Ryubing and Eden, see _DLC_UPDATE_EMULATORS
    # below) -- em_dlc_paths
    # is every added file's path (relative to _RA_ROOT), joined by
    # _EM_DLC_SEP, accumulated across as many separate uploads/local
    # picks as the user makes rather than replaced by each one (see
    # _handle_em_dlc_upload/_em_dlc_list_rows). Every accumulated path
    # is applied at Create -- no per-file enable/disable, the only
    # control is adding or removing a file outright (see
    # _em_dlc_picker_section's own row rendering). em_dlcpath/
    # em_dlcsource are this picker's own breadcrumb-path/upload-vs-
    # local-browse state, same shape as every other picker's own
    # em_<prefix>path/em_<prefix>source, just without a single
    # em_dlcfile slot since this one accumulates instead of replacing.
    "em_dlc_paths", "em_dlcpath", "em_dlcsource",
    # Whether the DLC+updates picker's own Upload/local-browse UI is
    # currently shown -- default closed (just the "+" add-row, see
    # _em_dlc_picker_section), opened by clicking it, closed again the
    # moment a file's actually added (by a local-browse click or a
    # successful upload) so it never just sits open the way it used to
    # unconditionally. em_dlcpath is deliberately NOT reset alongside
    # this -- reopening the picker lands back on whatever folder was
    # last browsed, not the root, so adding several files from the same
    # folder doesn't mean re-navigating there every single time.
    "em_dlc_picker_open",
    # Only for the emulators Preflight supports (see standalone_
    # emulators.PREFLIGHT_EMULATORS) -- routes the shortcut through
    # github.com/ScarletPachydermDev/Preflight's own launch wrapper
    # instead of running the emulator's own command directly.
    # A plain checkbox tied straight to the Add form (form="{_ADD_FORM_
    # ID}", see _emulators_tab_panel_html's own preflight_block), not a
    # live-nav-triggered link the way most other em_ toggles here are --
    # nothing else on the page needs to react to it changing, so there's
    # no reason to round-trip the server just to flip it. It's still
    # listed here because a nav triggered by something *else* (a folder
    # click in either file picker, say) re-renders the checkbox from
    # server state, so the value has to survive the round trip even
    # though flipping it doesn't cause one -- selfsteamEmPreflightUrl
    # folds the live DOM value into every nav URL on the tab to make
    # that true.
    "em_preflight",
    # Same reasoning as _RA_STATE_KEYS' own ra_edit_appid/ra_edit_name.
    "em_edit_appid", "em_edit_name",
]

# Separator for the joined-list state field above -- not a comma (a
# real uploaded filename could contain one) and not URL-unsafe, so it
# survives _em_qs's own urllib.parse.quote round-trip unremarkable.
_EM_DLC_SEP = "\x1f"


def _em_dlc_paths_list(state):
    raw = state.get("em_dlc_paths", "")
    return [p for p in raw.split(_EM_DLC_SEP) if p]


def _em_dlc_join(paths):
    return _EM_DLC_SEP.join(paths)


def _em_state_from_params(params):
    return {key: (params.get(key) or [""])[0] for key in _EM_STATE_KEYS}


def _em_qs(state, **overrides):
    merged = dict(state)
    merged.update(overrides)
    return "&".join(f"{k}={urllib.parse.quote(str(merged[k]))}" for k in _EM_STATE_KEYS if merged.get(k))


def _em_fragment(state):
    return "#tab-emulators"


def _em_url(path, state, **overrides):
    merged = dict(state)
    merged.update(overrides)
    return f"{path}?{_em_qs(state, **overrides)}{_em_fragment(merged)}"


def _em_dlc_classify(state):
    """Classifies every accumulated DLC/updates-picker file (see
    em_dlc_paths) against the currently-picked ROM's own title ID,
    using Nintendo's own title-ID offset convention rather than needing
    to decode each file's Cnmt content type -- base game is offset 0,
    always exactly +0x800 is the update slot, +0x1000..+0x1FFF is DLC
    (one pack per index) -- confirmed against real base-game/update/DLC
    files (see nsp_metadata.py's own module docstring history).

    Returns (rom_title_id_base_or_None, rows, header_key_error) where
    each row is {"path", "filename", "kind", "detail"} (plus "title_id"
    once a real NSP has been read -- see below) and kind is one of
    "update"/"dlc"/"mismatch"/"unknown"/"error". Every listed row is
    implicitly applied at Create -- no separate enable/disable, only
    adding or removing a file outright (see _em_dlc_picker_section's
    own row rendering). header_key_error is a page-level message when
    prod.keys isn't installed at all yet (nothing here can be
    classified without it) -- distinct from a per-file "error" row,
    which still lets every other file in the same batch classify
    normally."""
    romfile = state.get("em_romfile", "")
    rom_abs = _ra_safe_join(romfile) if romfile else None
    paths = _em_dlc_paths_list(state)

    header_key_path = standalone_emulators.switch_prod_keys_path()
    if header_key_path is None:
        rows = [{"path": p, "filename": os.path.basename(p), "kind": "error", "detail": "Waiting on Keys"} for p in paths]
        return None, rows, "Install Keys above first -- DLC/updates can't be identified without prod.keys."

    try:
        header_key = nsp_metadata.read_header_key(header_key_path)
    except nsp_metadata.NspParseError:
        rows = [{"path": p, "filename": os.path.basename(p), "kind": "error", "detail": "Waiting on Keys"} for p in paths]
        return None, rows, "prod.keys is missing its header_key -- please re-pick a real key dump above."

    rom_title_id_base = None
    if rom_abs and os.path.isfile(rom_abs):
        try:
            rom_title_id_base = nsp_metadata.read_title_id(rom_abs, header_key).title_id_base
        except Exception:  # noqa: BLE001 -- an unreadable ROM just means "can't classify yet" here, not a crash
            rom_title_id_base = None

    rows = []
    for p in paths:
        abs_path = _ra_safe_join(p)
        filename = os.path.basename(p)
        if abs_path is None or not os.path.isfile(abs_path):
            rows.append({"path": p, "filename": filename, "kind": "error", "detail": "File not found"})
            continue
        # A zip/7z/rar is only unpacked at Create (_em_dlc_state_unpacked),
        # so its NSP inside cannot be read yet -- not the same as a file
        # that failed to read.
        if archives.is_archive(abs_path):
            rows.append({"path": p, "filename": filename, "kind": "unknown", "detail": "Checked at Create"})
            continue
        try:
            info = nsp_metadata.read_title_id(abs_path, header_key)
        except Exception:  # noqa: BLE001 -- one bad/unsupported file shouldn't block classifying the rest of the batch
            rows.append({"path": p, "filename": filename, "kind": "error", "detail": "Couldn't be read"})
            continue
        if rom_title_id_base is None:
            rows.append({"path": p, "filename": filename, "kind": "unknown", "detail": "Pick a ROM first"})
            continue
        if info.title_id_base != rom_title_id_base:
            rows.append({"path": p, "filename": filename, "kind": "mismatch", "detail": "Doesn't match this game"})
            continue
        offset = info.title_id - info.title_id_base
        # title_id (the DLC/update file's own, not the base game's) is
        # carried in every row from here on -- _add_standalone_emulator_
        # shortcut's own Create-time writer needs it (dlc.json's own
        # dlc_nca_list entries store it, see install_switch_dlc's own
        # docstring) without having to re-parse the file a second time.
        if offset == 0:
            rows.append({"path": p, "filename": filename, "kind": "mismatch", "detail": "This is the base game, not DLC/an update", "title_id": info.title_id})
        elif offset == 0x800:
            rows.append({"path": p, "filename": filename, "kind": "update", "detail": "Update", "title_id": info.title_id})
        elif 0x1000 <= offset <= 0x1FFF:
            rows.append({"path": p, "filename": filename, "kind": "dlc", "detail": f"DLC #{offset - 0x1000}" if offset > 0x1000 else "DLC", "title_id": info.title_id})
        else:
            rows.append({"path": p, "filename": filename, "kind": "mismatch", "detail": "Unrecognized content type", "title_id": info.title_id})

    return rom_title_id_base, rows, None


# Every emulator the DLC+updates picker is wired up for, regardless of
# which real mechanism actually applies the files at Create (Ryubing's
# per-title dlc.json/updates.json vs Eden's shared external-content
# directory vs shadPS4's own addcont directory -- see standalone_
# emulators.py's own docstrings on each).
_DLC_UPDATE_EMULATORS = (
    standalone_emulators.SWITCH_DLC_UPDATE_EMULATORS
    | standalone_emulators.EDEN_DLC_UPDATE_EMULATORS
    | standalone_emulators.PS4_DLC_UPDATE_EMULATORS
)


def _em_dlc_classify_ps4(state):
    """Classifies every accumulated DLC/update-picker file for shadPS4.
    Unlike the Switch-family classify above, there's no title-ID-based
    way to confirm a PS4 DLC/update actually belongs to the currently-
    picked ROM -- confirmed against a real Bloodborne DLC .pkg: its own
    TITLE_ID field (a distinct pseudo-title, e.g. "CUSA00900" for "The
    Old Hunters") is unrelated to the base game's own TITLE_ID
    ("CUSA03173"). So this just reads and shows each file's own real
    CATEGORY-derived label and TITLE for a human to judge -- no ROM
    needed at all for classification itself (the picker's own generic
    greyed-out-until-a-ROM's-picked gate still applies for UI
    consistency with the Switch-family picker, just isn't load-bearing
    here the way it is there)."""
    rows = []
    for p in _em_dlc_paths_list(state):
        abs_path = _ra_safe_join(p)
        filename = os.path.basename(p)
        if abs_path is None or not os.path.isfile(abs_path):
            rows.append({"path": p, "filename": filename, "kind": "error", "detail": "File not found"})
            continue
        try:
            meta = standalone_emulators.read_ps4_pkg_metadata(abs_path)
        except Exception:  # noqa: BLE001 -- one bad/unsupported .pkg shouldn't block classifying the rest of the batch
            rows.append({"path": p, "filename": filename, "kind": "error", "detail": "Couldn't be read"})
            continue
        label = standalone_emulators.ps4_category_label(meta.get("CATEGORY"))
        title = meta.get("TITLE") or ""
        detail = f"{label} -- {title}" if label and title else (label or title or "Unrecognized content")
        if label == "DLC":
            rows.append({"path": p, "filename": filename, "kind": "dlc", "detail": detail})
        elif label == "Update":
            rows.append({"path": p, "filename": filename, "kind": "update", "detail": detail})
        else:
            rows.append({"path": p, "filename": filename, "kind": "mismatch", "detail": detail})
    return rows


def _em_dlc_seed_state(state):
    """If em_dlc_paths is empty but the picked ROM already has real
    registered DLC/updates -- editing a previously-created shortcut for
    this game, or re-creating one after deleting it -- seeds the picker
    with those paths instead of starting blank. Not edit-specific on
    purpose: "this ROM already has registrations" is the real condition
    that matters, not how the page was reached.

    Branches by family for *where* to look: Ryubing keeps a real per-
    title dlc.json/updates.json (switch_registered_dlc_and_updates
    reads those directly); Eden keeps one shared external-content
    directory with no per-title index at all, so its own files here get
    filtered down to this ROM's title ID the same way _em_dlc_classify
    classifies any other pick (nsp_metadata.read_title_id) -- there's
    no Eden-specific metadata to read, just real files to check; shadPS4
    keeps no trace of the original .pkg in either its addcont dir
    (install_shadps4_dlc's own extracted output) or the base game's
    directory (install_shadps4_update merges straight onto it), so this
    reads back SelfSteam's own small manifest of what was picked instead
    (see standalone_emulators.record_shadps4_dlc_paths) -- there's
    nothing in shadPS4 itself to seed from otherwise.

    A no-op (returns state as-is) once the user has touched the picker
    at all this session, including down to zero files -- a genuinely-
    emptied em_dlc_paths is indistinguishable from "never seeded" here,
    the same accepted tradeoff every other picker's own plain-string
    state already has for a cleared-vs-never-set field."""
    emulator = state.get("em_emulator", "")
    if emulator not in _DLC_UPDATE_EMULATORS or state.get("em_dlc_paths"):
        return state
    if emulator in standalone_emulators.PS4_DLC_UPDATE_EMULATORS:
        romfile = state.get("em_romfile", "")
        rom_abs = _ra_safe_join(romfile) if romfile else None
        if not rom_abs or not os.path.isfile(rom_abs):
            return state
        try:
            base_title_id = standalone_emulators.shadps4_base_title_id(rom_abs)
        except Exception:  # noqa: BLE001 -- can't resolve a title ID yet just means nothing to seed
            return state
        if not base_title_id:
            return state
        registered_abs = standalone_emulators.shadps4_registered_dlc_and_updates(base_title_id)
        rel_paths = [os.path.relpath(p, _RA_ROOT) for p in registered_abs if os.path.isfile(p)]
        if not rel_paths:
            return state
        new_state = dict(state)
        new_state["em_dlc_paths"] = _em_dlc_join(rel_paths)
        return new_state
    romfile = state.get("em_romfile", "")
    rom_abs = _ra_safe_join(romfile) if romfile else None
    if not rom_abs or not os.path.isfile(rom_abs):
        return state
    header_key_path = standalone_emulators.switch_prod_keys_path()
    if not header_key_path:
        return state
    try:
        header_key = nsp_metadata.read_header_key(header_key_path)
        rom_title_id_base = nsp_metadata.read_title_id(rom_abs, header_key).title_id_base
    except Exception:  # noqa: BLE001 -- can't resolve a title ID yet just means nothing to seed
        return state

    if emulator in standalone_emulators.SWITCH_DLC_UPDATE_EMULATORS:
        entry = standalone_emulators.EMULATORS.get(emulator)
        registered_abs = standalone_emulators.switch_registered_dlc_and_updates(entry, f"{rom_title_id_base:016x}")
    else:
        registered_abs = []
        for candidate in standalone_emulators.eden_external_content_files():
            try:
                candidate_title_id_base = nsp_metadata.read_title_id(candidate, header_key).title_id_base
            except Exception:  # noqa: BLE001 -- one unreadable file in the shared directory shouldn't block the rest
                continue
            if candidate_title_id_base == rom_title_id_base:
                registered_abs.append(candidate)

    rel_paths = [os.path.relpath(p, _RA_ROOT) for p in registered_abs if os.path.isfile(p)]
    if not rel_paths:
        return state
    new_state = dict(state)
    new_state["em_dlc_paths"] = _em_dlc_join(rel_paths)
    return new_state


# apps_app_id/apps_app_name: the Flathub/AppImage app currently
# selected -- set by a card click (apps_preview, "just resolve SGDB
# artwork, never touch flatpak/AppImage installs" -- see
# _apps_card_html's own card_link_href). No install happens here at
# all: Create itself only ever installs (if not already) at the moment
# it's actually clicked (see _add_apps_shortcut) -- a preview of
# something not installed yet is harmless, it just can't produce a
# shortcut until Create is actually pressed.
#
# apps_resolved: same two-step meta-refresh flag as ra_resolved/
# em_resolved -- a preview goes through the loading page first (RA/
# Emulators' own "Searching for artwork…" spinner state) before the
# real SGDB lookup happens, even though that lookup alone is fast
# enough it wouldn't strictly need it -- confirmed live (2026-08-24)
# that skipping straight to a synchronous resolve for preview
# specifically felt inconsistent with every other tab's own visible
# "something is happening" feedback.
_APPS_STATE_KEYS = [
    "apps_category", "apps_page", "apps_source", "apps_search_q",
    "apps_app_id", "apps_app_name", "apps_preview", "apps_resolved",
    "apps_sgdb_q", "apps_match_index", "apps_name_cleared", "apps_match_name",
    "apps_preflight",
    # Same reasoning as _RA_STATE_KEYS' own ra_edit_appid/ra_edit_name --
    # carries an existing shortcut's identity forward from the gallery's
    # own Edit link (see _poster_card_html) so Create becomes "Save
    # Shortcut" and _add_apps_shortcut's own _queue_edit_rename_cleanup
    # call can remove the old entry if the Name field changes before
    # submitting.
    "apps_edit_appid", "apps_edit_name",
]

_PREFLIGHT_APP_IDS = {"io.github.TeamWheelWizard.WheelWizard"}


def _apps_preflight_supported(app_id):
    return app_id in _PREFLIGHT_APP_IDS


def _apps_state_from_params(params):
    return {key: (params.get(key) or [""])[0] for key in _APPS_STATE_KEYS}


def _curated_apps(source):
    """The hand-picked list behind a source: AppImages, or apps that
    ship a .flatpak bundle on GitHub. Flathub and Flatpark have none."""
    return {"flatpak": flatpak_bundle_apps.APPS, "appimage": appimage_apps.APPS}.get(source, {})


def _apps_browser(source):
    """The module whose catalog a browsable source reads: both offer
    CATEGORIES, search_category and search_apps."""
    return flatpark_browse if source == "flatpark" else flathub_browse


def _appimage_apps_hits():
    """The Others tab: both hand-picked lists (a .flatpak bundle comes
    from its developer's GitHub releases too), each hit naming its own
    source. appimage_apps.APPS reshaped to look like a Flathub API hit
    (app_id/name/summary/icon/homepage) -- so _apps_card_html and every
    caller downstream of it can treat both sources identically."""
    return [
        {
            "app_id": app_id, "name": entry["name"], "summary": entry["summary"],
            "icon": entry.get("icon", ""), "homepage": entry.get("homepage", ""), "source": source,
        }
        for source in ("appimage", "flatpak")
        for app_id, entry in _curated_apps(source).items()
    ]


def _apps_shortcut_app_ids():
    """Every app_id (Flathub or AppImage) that already has a real Steam
    shortcut *for that app itself* -- the Apps tab's own "already has a
    shortcut" checkmark (see _apps_card_html's own check_html). Reuses
    create_webapp.list_gridge_shortcuts (the same source the gallery
    itself renders from) rather than re-deriving this from
    shortcuts.vdf a second way.

    Deliberately only ever apps_app_id (an Apps-tab-created shortcut),
    never an em_emulator one -- an Emulators-tab shortcut always names
    one specific game (em_romfile is mandatory, see
    _add_standalone_emulator_shortcut's own "ROM file not found" check),
    it's never a bare launcher for the emulator app on its own. Counting
    it here would make Dolphin's own Apps-tab card show a checkmark
    just because *some* Dolphin-launched game has a
    shortcut, which reads as "Dolphin itself was added" when it wasn't
    -- confirmed wrong by the user (2026-08-25) after an earlier version
    of this function counted em_emulator shortcuts too."""
    return {s["apps_app_id"] for s in create_webapp.list_my_shortcuts() if s.get("apps_app_id")}


def _apps_hits_page1_with_installed(fetch_page, installed_ids, extra_pages=4):
    """Page 1 of a Flathub browse/search, topped up with any already-
    installed apps that Flathub's own ranking put further back -- a
    plain page-1 fetch only ever floats the *subset* of installed apps
    that happen to already be on page 1 (installed_ids ∩ page 1's own
    24 hits) to the top; the rest only ever surfaced once /apps/more
    happened to scroll far enough to fetch whichever later page they
    were actually on. Confirmed live (2026-08-25) that this read as "way
    fewer apps show as installed than are actually installed" on first
    load, only fixing itself once the user scrolled all the way down
    (fetching every intervening page) and back up. fetch_page(page) is
    search_category(category, page) or search_apps(query, page),
    whichever this call site is already using -- same shape either way.
    Bounded to extra_pages (default 4) additional real requests, and
    only even attempted once installed_ids has anything left to find,
    so a user with nothing installed (or everything already on page 1)
    costs nothing extra."""
    hits, total_pages = fetch_page(1)
    missing = installed_ids - {h.get("app_id") for h in hits}
    extra_hits = []
    page = 2
    while missing and page <= total_pages and page < 2 + extra_pages:
        more_hits, _ = fetch_page(page)
        for h in more_hits:
            aid = h.get("app_id")
            if aid in missing:
                extra_hits.append(h)
                missing.discard(aid)
        page += 1
    return extra_hits + hits, total_pages


def _apps_source_installed(source, app_id):
    """Real live installed-state check, dispatched to whichever source
    this app_id actually belongs to -- shared by _apps_card_html's own
    Remove-button visibility and _add_apps_shortcut's own install-if-
    needed check, so both agree on what "already installed" means for a
    given source without duplicating the dispatch logic."""
    if source == "appimage":
        return appimage_apps.installed(app_id)
    # A .flatpak bundle installs as an ordinary flatpak.
    return standalone_emulators.flathub_app_id_installed(app_id)


def _apps_source_install(source, app_id):
    if source == "appimage":
        appimage_apps.install(app_id)
    elif source == "flatpak":
        flatpak_bundle_apps.install(app_id)
    elif source == "flatpark":
        flatpark_browse.install(app_id)
    else:
        standalone_emulators.install_flathub_app_id(app_id)


def _apps_source_launch_args(source, app_id):
    """The real argv a shortcut for this app should launch -- a bare
    AppImage path for appimage_apps' own entries (no "flatpak run"
    prefix, same shape a binary-install emulator's own launch_args
    already uses), or "<flatpak> run <app_id>" for a real Flathub one."""
    if source == "appimage":
        return [appimage_apps.binary_path(app_id)]
    flatpak = host_exec.which("flatpak")
    if not flatpak:
        raise RuntimeError("flatpak isn't available on this host")
    return [flatpak, "run", app_id]


def _apps_qs(state, **overrides):
    merged = dict(state)
    merged.update(overrides)
    return "&".join(f"{k}={urllib.parse.quote(str(merged[k]))}" for k in _APPS_STATE_KEYS if merged.get(k))


def _apps_url(path, state, **overrides):
    return f"{path}?{_apps_qs(state, **overrides)}#tab-apps"


def _package_tag_html(package):
    """The coloured format label, the same in Apps and Emulators."""
    return f'<span class="package-tag {"archive" if package.startswith(".") else package.lower()}">{package}</span>'


def _apps_card_html(hit, state, category, page, installed_ids, source="flathub", shortcut_app_ids=frozenset(),
                    removable_ids=None):
    # One card's markup -- shared by _apps_tab_panel_html's own first
    # page and /apps/more's incremental scroll fetch (see
    # selfsteamAppsObserveScroll in PAGE_TAIL), so a page loaded via
    # scroll looks byte-for-byte identical to one rendered up front.
    # source ("flathub" or "appimage") only ever affects which URL
    # param round-trips (apps_source) and, via installed_ids, which
    # real install-state check already ran -- the markup itself is
    # identical either way, appimage_apps.APPS entries are pre-shaped
    # to look like a Flathub hit (app_id/name/summary/icon/homepage)
    # specifically so this one renderer covers both.
    app_id = hit.get("app_id", "")
    source = hit.get("source") or source  # the Others tab mixes two
    name = hit.get("name", app_id)
    summary = hit.get("summary", "")
    icon = hit.get("icon", "")
    homepage = hit.get("homepage") or f"https://flathub.org/apps/{app_id}"
    has_shortcut = app_id in shortcut_app_ids
    already_installed = app_id in installed_ids
    # No separate Install button anymore -- picking an app (a card
    # click) just resolves SGDB artwork, and Create itself now installs
    # (if not already) before queuing the shortcut (see
    # _add_apps_shortcut). apps_sgdb_q/apps_match_index are per-app
    # search state (a manual query, or a specific match picked from its
    # results) -- reset when switching to a genuinely different app
    # (otherwise they'd carry forward from whatever was selected
    # before, via _apps_url's own state merge, and get wrongly applied
    # to this different app's fresh resolve), but left alone when
    # re-clicking the SAME app that's already the active one, so a
    # manually-picked match/artwork survives re-selecting it.
    same_app = app_id == state.get("apps_app_id")
    card_link_href = _apps_url(
        "/new", state, apps_category=category, apps_page=page, apps_source=source,
        apps_app_id=app_id, apps_app_name=name, apps_preview="1",
        **({} if same_app else {
            "apps_sgdb_q": "", "apps_match_index": "", "apps_preflight": "",
        }),
    )
    # This slot is the ONLY thing on a card that says "installed" --
    # there is no separate installed marker (apps-card-shortcut-check
    # below means a Steam shortcut exists, which is a different
    # question). So an installed app must always render something here,
    # and which one depends on whether this user can actually remove it:
    #
    #   user-scope    -> a real Remove button
    #   system-scope  -> an "Installed" tag, and no button
    #
    # A system-wide Flatpak is genuinely installed but removing one
    # needs root, which means a polkit prompt on the machine's own
    # screen that nobody can answer from a web UI, and that is worse
    # than useless in Game Mode. Offering Remove anyway just produced
    # flatpak's own "No installed refs found for <id>" every time
    # (confirmed live on a Steam Deck, where 20 of 26 installed apps
    # are system-scope). Hiding the slot outright was worse still: it
    # made those 20 apps look uninstalled.
    #
    # removable_ids=None means the caller did not resolve scope, so fall
    # back to the old "installed implies removable" behaviour rather
    # than mislabelling everything. AppImage entries are always ours to
    # delete, so scope never applies to them.
    # data-source tells /apps/uninstall which real uninstall function to
    # call (see selfsteamAppsUninstall).
    removable = already_installed and (
        source not in ("flathub", "flatpark") or removable_ids is None or app_id in removable_ids
    )
    if removable:
        remove_btn = (
            f'<button type="button" class="apps-btn-remove" data-app-id="{html.escape(app_id)}" data-source="{html.escape(source)}" '
            f'onclick="return selfsteamAppsUninstall(this)">Remove</button>'
        )
    elif already_installed:
        remove_btn = (
            f'<span class="apps-installed-tag" title="Installed system-wide, so removing it needs administrator '
            f'rights. On the machine itself: sudo flatpak uninstall --system -y {html.escape(app_id)}">Installed</span>'
        )
    else:
        remove_btn = ""
    icon_html = f'<img class="apps-card-icon" src="{html.escape(icon)}" alt="" loading="lazy">' if icon else '<span class="apps-card-icon" style="background:transparent"></span>'
    # title on the link itself (not a separate icon) -- a native
    # browser tooltip on hover, same zero-JS mechanism
    # _info_tooltip_icon_html's own icons use, just without one here.
    check_html = f'<span class="apps-card-shortcut-check" title="A Steam shortcut already exists for this app">{_CHECK_ICON_SVG}</span>' if has_shortcut else ""
    # Only the Others tab mixes formats; Flathub and Flatpark are all Flatpaks.
    package = {"flatpak": "Flatpak", "appimage": appimage_apps.package(app_id) if app_id in appimage_apps.APPS else ""}.get(source, "")
    package_html = _package_tag_html(package) if package else ""
    homepage_link = (
        f'<a class="apps-card-homepage" href="{html.escape(homepage)}" target="_blank" rel="noopener" '
        f'title="Open its { {"flathub": "Flathub", "flatpark": "Flatpark"}.get(source, "project")} page" onclick="event.stopPropagation()">{_EXTERNAL_LINK_ICON_SVG}</a>'
    )
    return f"""
    <div class="apps-card" data-app-id="{html.escape(app_id)}">
      <a class="apps-card-link" href="{card_link_href}" onclick="return selfsteamAppsCardClick(this)" title="{html.escape(summary)}">
        {icon_html}
        <div class="apps-card-text">
          <div class="apps-card-name">{html.escape(name)}</div>
          <div class="apps-card-line">{package_html}<div class="apps-card-summary">{html.escape(summary)}</div></div>
        </div>
      </a>
      <div class="apps-card-extras">{check_html}{homepage_link}</div>
      <div class="apps-card-install">{remove_btn}</div>
    </div>"""


def _apps_tab_panel_html(state, hits, total_pages):
    # Left column: real Flathub categories (flathub_browse.CATEGORIES)
    # as a row of pills, and the app grid for the selected one, both
    # together -- browsing is meant to be uninterrupted by an Install/
    # Remove click elsewhere on this same panel, so the whole thing
    # (id="selfsteam-apps-tab-panel") is deliberately left out of
    # SELFSTEAM_APPS_SWAP_IDS (see PAGE_TAIL). Only the nested
    # selfsteam-apps-name-slot below (which needs to appear/update once
    # an install finishes) is in that swap list. The middle column is
    # the SGDB search bar + matches instead (see
    # _apps_middle_column_html), same shape RA/Emulators' own middle
    # column already has -- browsing/installing lives here instead of
    # there.
    apps_source = state.get("apps_source") or "flathub"
    browser = _apps_browser(apps_source)
    category = state.get("apps_category") or browser.CATEGORIES[0][0]
    page = int(state.get("apps_page") or 1)
    search_q = state.get("apps_search_q", "")
    # A plain <select onchange="location.href=this.value"> -- real
    # navigation, not selfsteamAppsNav, same reasoning as the pill list
    # this replaced: a category switch is supposed to visibly change
    # this same left column (new header, new grid), but that whole
    # column (id="selfsteam-apps-tab-panel") is deliberately excluded
    # from SELFSTEAM_APPS_SWAP_IDS precisely so Install/Remove clicks
    # elsewhere don't reset it -- an AJAX swap here would just silently
    # do nothing, fetching a page whose relevant content never gets
    # applied. apps_search_q="" on every option -- picking a category
    # always drops out of search mode back to browsing.
    category_options = "".join(
        f'<option value="{_apps_url("/new", state, apps_category=slug, apps_page=1, apps_search_q="")}"{" selected" if slug == category else ""}>'
        f'{html.escape(label)}</option>'
        for slug, label in browser.CATEGORIES
    )
    # source_toggle: AppImage is a small, hand-curated list
    # (appimage_apps.APPS), same spirit as the Emulators tab's own
    # AppImage entries but for general apps -- there's no equivalent
    # "browse every AppImage app" catalog the way Flathub has one, so
    # unlike the category dropdown this can't be arbitrarily large.
    # Switching source clears the current app pick (apps_app_id and
    # everything downstream of it), same reasoning as the Emulators
    # tab's own source toggle: Flathub app_ids and AppImage app_ids are
    # disjoint namespaces, so leaving one selected while viewing the
    # other list would just be wrong, not merely stale. The category goes
    # too: Flathub and Flatpark each have their own.
    # .source-label's own flexbox centering (align-items:center) gets
    # the pill-level alignment right regardless of what's inside, but
    # _info_tooltip_icon_html's own icon still carries a baked-in
    # top:-0.15rem (tuned for sitting next to plain text in a normal
    # line, elsewhere on this page) -- inside this flex-centered label
    # that reads as sitting too high relative to the text next to it.
    # top:0.05rem here mostly cancels that back out, just short of
    # dead-neutral -- 0.2rem (an earlier value) overshot and read as
    # sitting too low instead. Confirmed live (2026-08-25).
    apps_appimage_tooltip_text = "Curated apps that aren't on Flathub, downloaded directly from the developer's own GitHub releases or site."
    apps_appimage_tooltip = f'<span style="position:relative;top:0.05rem">{_info_tooltip_icon_html(apps_appimage_tooltip_text)}</span>'
    apps_flatpark_tooltip = (
        '<span style="position:relative;top:0.05rem">'
        f'{_info_tooltip_icon_html("Third-party Flatpak repo. Apps are downloaded from their developers and installed for your user only.")}</span>'
    )

    def _apps_source_toggle_link(value, text, extra=""):
        shown = "appimage" if apps_source == "flatpak" else apps_source
        active = "source-label active" if shown == value else "source-label"
        href = _apps_url(
            "/new", state, apps_source=value, apps_category="", apps_page="", apps_app_id="", apps_app_name="",
            apps_preview="", apps_resolved="", apps_sgdb_q="", apps_match_index="",
        )
        space = " " if extra else ""
        return f'<a class="{active}" href="{href}">{text}{space}{extra}</a>'

    source_toggle = f"""
    <div class="source-toggle" style="margin-bottom:0.6rem">
      {_apps_source_toggle_link("flathub", "Flathub")}
      {_apps_source_toggle_link("flatpark", "Flatpark", apps_flatpark_tooltip)}
      {_apps_source_toggle_link("appimage", "Others", apps_appimage_tooltip)}
    </div>"""
    # Search icon toggles #apps-search-box open/closed (selfsteamAppsToggleSearch,
    # PAGE_TAIL) -- typing live-searches (selfsteamAppsLiveSearch,
    # debounced) via /apps/search, Flathub's own real text-search API
    # (flathub_browse.search_apps), not the category browse one.
    # Search replaces the whole grid (selfsteamAppsReplaceCards) rather
    # than appending like /apps/more's own category-scroll continuation
    # does -- a fresh query is a fresh result set, not more of the same
    # one.
    search_clear_href = _apps_url("/new", state, apps_search_q="", apps_page=1)
    # Category dropdown/search box only mean anything for Flathub
    # browsing -- appimage_apps.APPS is a fixed, tiny, hand-picked list
    # with no categories or search of its own to offer.
    browser_name = "Flatpark" if apps_source == "flatpark" else "Flathub"
    category_picker = "" if apps_source in ("appimage", "flatpak") else f"""
  <div class="field-group" style="display:flex;flex-direction:row;align-items:center;gap:0.5rem">
    <select id="apps-category-select" onchange="location.href=this.value" style="flex:1">{category_options}</select>
    <button type="button" class="search-submit-btn" title="Search {browser_name}" onclick="selfsteamAppsToggleSearch()">{_SEARCH_ICON_SVG}</button>
  </div>
  <div class="field-with-clear" id="apps-search-box" style="display:{'flex' if search_q else 'none'}">
    <input type="text" id="apps-search-input" value="{html.escape(search_q)}" placeholder="Search {browser_name}"
           oninput="selfsteamAppsLiveSearch(this.value)">
    <a href="{search_clear_href}" class="field-clear-btn" title="Close">&#10005;</a>
  </div>"""
    category_select = f"""
  {source_toggle}
  {category_picker}"""

    # One `flatpak list` for the whole page instead of a `flatpak info`
    # subprocess per card -- see installed_flathub_app_ids' own
    # docstring. AppImage mode uses appimage_apps.installed() per entry
    # instead -- only ever 3 apps, not worth a matching batch helper.
    if apps_source in ("appimage", "flatpak"):
        installed_ids = {app_id for app_id in appimage_apps.APPS if appimage_apps.installed(app_id)}
        installed_ids |= set(flatpak_bundle_apps.APPS) & standalone_emulators.installed_flathub_app_ids()
    else:
        installed_ids = standalone_emulators.installed_flathub_app_ids()
    # Which of those this user can actually remove. Resolved once per
    # render, not per card (see user_installed_flathub_app_ids). An
    # AppImage is always ours to delete, so there installed and
    # removable are the same set.
    removable_ids = (
        installed_ids if apps_source in ("appimage", "flatpak")
        else standalone_emulators.user_installed_flathub_app_ids()
    )
    # Installed apps first -- sorted() is stable, so within "installed"
    # and "not installed" each keeps Flathub's own trending/relevance
    # order, this only ever reorders across that one boundary. Only
    # sorts *within* this one page's own hits on its own -- see
    # selfsteam-apps-grid-boundary below for how a later page's own
    # installed apps still end up ahead of an earlier page's
    # not-yet-installed ones once scrolled in.
    # Three tiers, not two: the apps SelfSteam can actually act on come
    # first, then ones that are installed but system-wide (it can only
    # report those, not remove them), then everything else. False sorts
    # before True, hence the negations.
    hits = sorted(hits, key=lambda hit: (
        hit.get("app_id") not in removable_ids,
        hit.get("app_id") not in installed_ids,
    ))
    shortcut_app_ids = _apps_shortcut_app_ids()
    cards = [
        _apps_card_html(hit, state, category, page, installed_ids, source=apps_source,
                        shortcut_app_ids=shortcut_app_ids, removable_ids=removable_ids)
        for hit in hits
    ]
    # A stable insertion point, always present once there's at least
    # one card, marking where this page's own "installed" cards end and
    # its "not installed" ones begin. selfsteamAppsAppendCards (PAGE_TAIL)
    # inserts each later page's own installed cards right before this
    # same marker (not just at the top of that page's own new batch),
    # and its not-installed ones after everything else -- without this,
    # only each individual page's own installed apps sorted ahead of
    # its own not-installed ones, but a later page's installed app still
    # landed below an earlier page's entire not-installed batch, which
    # didn't read as "installed apps first" once more than one page had
    # loaded.
    if cards:
        first_not_installed = next((i for i, hit in enumerate(hits) if hit.get("app_id") not in installed_ids), len(cards))
        cards.insert(first_not_installed, '<div id="selfsteam-apps-grid-boundary" style="display:none"></div>')
    list_html = "".join(cards) if cards else '<p class="coming-soon">No apps found in this category.</p>'

    # Infinite scroll, not Prev/Next clicks -- selfsteamAppsObserveScroll
    # (PAGE_TAIL) watches this sentinel with an IntersectionObserver and
    # fetches /apps/more for the next page once it's visible, appending
    # straight into #selfsteam-apps-grid-list without touching anything
    # already there (no full-column swap, same "don't disrupt browsing"
    # goal SELFSTEAM_APPS_SWAP_IDS already protects Install/Remove
    # clicks for). data-* carries what /apps/more needs to know which
    # category/next-page to fetch and whether one even exists.
    has_more = "1" if page < total_pages else ""
    # data-search-q: when set, selfsteamAppsObserveScroll (PAGE_TAIL)
    # fetches /apps/more in search-continuation mode instead of
    # category-browse mode -- carried here too (not just used by
    # selfsteamAppsLiveSearch's own direct sentinel update) so a page
    # reload while mid-search still scrolls the right way.
    sentinel = (
        f'<div class="apps-grid-sentinel" id="selfsteam-apps-sentinel" '
        f'data-source="{html.escape(apps_source)}" data-category="{html.escape(category)}" data-search-q="{html.escape(search_q)}" '
        f'data-next-page="{page + 1}" data-has-more="{has_more}">'
        f'{"Loading more…" if has_more else ""}</div>'
    )

    # Always rendered, not just once an app's picked -- same as the
    # RetroArch/Emulators tabs' own Name field (see
    # _emulators_tab_panel_html's own name_field, unconditional there
    # too), just empty until something's selected. Same em_name_cleared/
    # reset-to-guessed pattern, "guessed" here being the app's own real
    # Flathub name (apps_app_name) rather than a filename guess.
    name_cleared = bool(state.get("apps_name_cleared"))
    # Always the app's own real Flathub name -- never chosen["name"].
    # Unlike RA/Emulators/URL (where the SGDB match genuinely *is* the
    # best available real title, since all they start with is a
    # filename/URL guess), an app's own name here is already exact and
    # correct on its own; the SGDB match chosen alongside it exists
    # purely to pick artwork, and searching a *different* SGDB entry
    # just to find better art (see _apps_middle_column_html's own
    # per-item match selection) shouldn't ever rename the shortcut out
    # from under whatever the real app is. Confirmed live (2026-08-25):
    # searching SGDB for "youtube" to grab art for VacuumTube silently
    # renamed the shortcut to "Youtube VR" -- the exact bug this fixes.
    name_default = "" if name_cleared else state.get("apps_app_name", "")
    name_reset_href = _apps_url("/new", state, apps_name_cleared=("" if name_cleared else "1"))
    name_reset_title = "Reset to app name" if name_cleared else "Clear"
    apps_preflight_block = ""
    if _apps_preflight_supported(state.get("apps_app_id", "")):
        preflight_checked = "checked" if state.get("apps_preflight") else ""
        preflight_tooltip = (
            "Make your controller work without going into emulator settings and helpful "
            "for multiplayer games, helps you coordinate settings when multiple "
            "controllers are paired."
        )
        preflight_link = (
            f'<a href="https://github.com/ScarletPachydermDev/Preflight" target="_blank" rel="noopener" '
            f'style="display:inline-flex;align-items:center;justify-content:center;vertical-align:middle;'
            f'position:relative;top:-0.15rem;color:var(--text-dim)" title="Preflight on GitHub">{_EXTERNAL_LINK_ICON_SVG}</a>'
        )
        apps_preflight_block = f"""
  <div class="field-group" style="margin-bottom:0.55rem">
    <div style="display:flex;align-items:center;gap:0.5rem">
      <label class="toggle-switch">
        <input type="checkbox" name="apps_preflight" id="apps-preflight-toggle" form="{_ADD_FORM_ID}" {preflight_checked}>
        <span class="toggle-switch-track"></span>
        Enable preflight {_info_tooltip_icon_html(preflight_tooltip)}
      </label>
      {preflight_link}
    </div>
  </div>"""
    name_field = f"""
  <div class="field-group">
    <label class="field-label" for="apps-name-field">Name</label>
    <div class="field-with-clear">
      <img class="name-field-icon" src="/vendor/name-field-wand.webp" alt="">
      <input type="text" name="apps_match_name" id="apps-name-field" form="{_ADD_FORM_ID}"
             value="{html.escape(name_default)}" placeholder="Shortcut name">
      <a href="{name_reset_href}" class="field-clear-btn" title="{name_reset_title}" onclick="return selfsteamAppsNav(this)">&#10005;</a>
    </div>
  </div>"""

    # Grid gets its own scroll container (flex:1;min-height:0;overflow-
    # y:auto), separate from the outer field-group -- name_field below
    # is a sibling of that whole field-group, not nested inside the
    # scrolling part of it, so it stays pinned right above the (always-
    # present) Create button the same way RA/Emulators' own Name field
    # does, instead of requiring a scroll through the entire (possibly
    # long, infinite-scrolling) app grid to reach it.
    return f"""
  {category_select}
  <div class="field-group" style="flex:1;min-height:0;display:flex;flex-direction:column">
    <div class="apps-grid-scroll" style="flex:1;min-height:0;overflow-y:auto">
      <div class="apps-grid-list" id="selfsteam-apps-grid-list">{list_html}</div>
      {sentinel}
    </div>
  </div>
  <div id="selfsteam-apps-name-slot">{apps_preflight_block}{name_field}</div>
"""


def _apps_display_term(state, chosen=None):
    # Same override/cleared/resolved-match fallback chain as
    # _em_display_term -- see its own comment for the reasoning, just
    # keyed to apps_sgdb_q/apps_sgdb_cleared/apps_app_name (the app's
    # own real Flathub name) instead of a filename guess.
    if state.get("apps_sgdb_q"):
        return state["apps_sgdb_q"].lower()
    if state.get("apps_sgdb_cleared"):
        return ""
    if chosen and chosen.get("name"):
        return chosen["name"].lower()
    return (state.get("apps_app_name") or "").lower()


def _apps_sgdb_search_bar_html(state, chosen=None):
    display_term = _apps_display_term(state, chosen)
    # apps_match_index reset too, not just apps_sgdb_q -- confirmed live
    # (2026-08-25) that leaving a stale index (picked from whatever the
    # cleared search had returned) meant Clear could land on some other
    # leftover match instead of genuinely resetting to the app's own
    # default (index 0) result.
    clear_href = _apps_url("/new", state, apps_sgdb_q="", apps_sgdb_cleared="1", apps_match_index="")
    # apps_resolved dropped too (not just apps_sgdb_q) -- same reasoning
    # as _em_sgdb_search_bar_html's own em_resolved exclusion: without
    # it, a manual re-search would skip the loading branch entirely
    # (only triggers when apps_resolved is falsy) and run synchronously
    # with no visible feedback, not just the very first resolve.
    hidden = _ra_hidden_fields({k: v for k, v in state.items() if k not in ("apps_sgdb_q", "apps_resolved")})
    # Disabled until an app's actually been resolved (installed or
    # previewed) -- same reasoning as _em_sgdb_search_bar_html's own
    # disabled condition.
    disabled = "" if (state.get("apps_app_id") and state.get("apps_resolved") and sgdb.has_api_key()) else " disabled"
    return f"""
<form action="/new#tab-apps" method="get" onsubmit="return selfsteamAppsFormNav(this)">
  {hidden}
  <div class="search-field-row">
    <div class="field-with-clear">
      <input type="text" name="apps_sgdb_q" value="{html.escape(display_term)}" placeholder="SGDB search"{disabled}>
      <a href="{clear_href}" class="field-clear-btn" title="Clear" onclick="return selfsteamAppsNav(this)">&#10005;</a>
    </div>
    <button type="submit" class="search-submit-btn" title="Search"{disabled}>{_SEARCH_ICON_SVG}</button>
  </div>
</form>
"""


def _apps_middle_column_html(state, matches, match_index, extra_class=""):
    # matches: every real SGDB result for the current search (not just
    # the one chosen one) -- unlike RA/Emulators' own middle list
    # (whose rows all point at the same URL, since a filename guess's
    # own top SGDB result is trusted as-is), each row here is really
    # clickable via apps_match_index, same real per-item selection the
    # URL tab's own match list already has. Confirmed live (2026-08-25)
    # that hiding every result but the top one was the real bug behind
    # "searched for youtube, only youtube vr shows" -- SGDB had already
    # returned a real "YouTube" entry too, this just never surfaced it.
    if not sgdb.has_api_key():
        matches = []
    if not matches:
        list_html = _placeholder_matches_html()
    else:
        rows = []
        for i, m in enumerate(matches):
            cls = " selected" if i == match_index else ""
            href = _apps_url("/new", state, apps_match_index=str(i))
            rows.append(f'<a class="{cls.strip()}" href="{href}" onclick="return selfsteamAppsNav(this)">{html.escape(m["name"])}</a>')
        list_html = f'<div class="boxed-list">{"".join(rows)}</div>'
    # Always present, empty until a real resolve completes for this
    # exact app_id -- the one reliable client-side signal (see
    # selfsteamAppsHighlightFromMarker in PAGE_TAIL) for "has this app
    # already been previewed/resolved" that survives the grid itself never
    # re-rendering (selfsteam-apps-tab-panel is deliberately excluded
    # from SELFSTEAM_APPS_SWAP_IDS, so a card's own onclick baked in at
    # its original render can never update later to reflect a preview
    # that happened afterward -- this element, inside the middle column
    # which DOES get swapped on every resolve, can).
    resolved_marker = (
        f'<input type="hidden" id="apps-resolved-app-id" value="{html.escape(state.get("apps_app_id", ""))}">'
        if matches else '<input type="hidden" id="apps-resolved-app-id" value="">'
    )
    return f"""
<div class="card {extra_class}" id="selfsteam-apps-middle">
  {resolved_marker}
  {_apps_sgdb_search_bar_html(state, matches[match_index] if matches else None)}
  <div class="field-group" style="flex:1;min-height:0">
    <h2>SGDB matches</h2>
    {list_html}
  </div>
</div>
"""


def _em_breadcrumbs_html(rel_path, state, path_key):
    # _ra_safe_join/_RA_ROOT are reused as-is below -- the sandboxed
    # local-file-browsing logic they implement isn't actually RA-
    # specific despite the name, just built there first.
    parts = [p for p in rel_path.split("/") if p]
    # path_key="/" here on purpose, not "" -- see _ra_resolve_relpath's
    # own comment.
    root_crumb = f'<a href="{_em_url("/new", state, **{path_key: "/"})}" onclick="return selfsteamEmNav(this)">{html.escape(_RA_ROOT)}</a>'
    crumbs = []
    built = ""
    for part in parts:
        built += f"/{part}"
        crumbs.append(
            f'<a href="{_em_url("/new", state, **{path_key: built.lstrip("/")})}" onclick="return selfsteamEmNav(this)">{html.escape(part)}</a>'
        )
    # Same double-slash fix as _ra_breadcrumbs_html -- see its own comment.
    return root_crumb + (" " + " / ".join(crumbs) if crumbs else "")


def _em_list_rows(abs_path, rel_path, state, path_key, file_key):
    try:
        entries = sorted(os.scandir(abs_path), key=lambda e: (not e.is_dir(), e.name.lower()))
    except PermissionError:
        return '<div class="row" style="color:var(--text-dim)">Permission denied</div>'
    entries = [e for e in entries if not e.name.startswith(".")]
    # ROM extensions the current emulator doesn't actually support (e.g.
    # Ryubing/Eden and .nsp, per real testing -- see standalone_emulators.
    # EMULATORS's own rom_exclude_extensions) are hidden from the picker
    # entirely rather than left selectable and failing later at launch.
    if file_key == "em_romfile":
        entry = standalone_emulators.EMULATORS.get(state.get("em_emulator", ""))
        exclude = entry.get("rom_exclude_extensions") if entry else None
        if exclude:
            entries = [e for e in entries if e.is_dir() or os.path.splitext(e.name)[1].lower() not in exclude]
        # Documents, photos and the like: never a game, for any emulator
        # (see standalone_emulators.NEVER_ROM_EXTENSIONS).
        entries = [e for e in entries if e.is_dir() or not standalone_emulators.is_never_a_rom(e.name)]
    if not entries:
        return '<div class="row" style="color:var(--text-dim)">Nothing here.</div>'
    rows = []
    for entry in entries:
        entry_rel = f"{rel_path}/{entry.name}".lstrip("/")
        if entry.is_dir():
            href = _em_url("/new", state, **{path_key: entry_rel})
            rows.append(f'<a href="{href}" onclick="return selfsteamEmNav(this)"><span class="folder-icon">&#128193;</span>{html.escape(entry.name)}</a>')
        else:
            overrides = {path_key: rel_path, file_key: entry_rel}
            if file_key == "em_romfile":
                # A freshly-picked ROM needs a fresh SGDB search -- see
                # the /new handler's em_loading branch, mirroring the
                # RA tab's own ra_resolved reasoning exactly. em_sgdb_q
                # dropped too -- see _ra_list_rows's own comment on the
                # exact same fix, same root cause here.
                overrides["em_resolved"] = ""
                overrides["em_sgdb_q"] = ""
                overrides["em_match"] = ""
                # A brand new ROM gets its own fresh one-time auto-fill
                # -- see _ra_list_rows's own comment on the same reset,
                # same reasoning here.
                overrides["em_sgdb_cleared"] = ""
                overrides["em_name_cleared"] = ""
            href = _em_url("/new", state, **overrides)
            # ROM selection must force a full navigation: the response is
            # a loading page followed by an artwork-resolution refresh,
            # not a stable picker fragment for the AJAX swapper.
            nav = (
                ' onclick="window.location.href=this.href; return false;"'
                if file_key == "em_romfile"
                else ' onclick="return selfsteamEmNav(this)"'
            )
            rows.append(f'<a href="{href}"{nav}><span class="file-icon">&#128190;</span>{html.escape(entry.name)}</a>')
    return "".join(rows)


def _recomp_hint_html(romfile, consoles, names=()):
    """"Recomp available: ..." under a picked ROM, each name opening the
    recomp's own page with this copy already picked. With none SelfSteam
    can create, one link to the game's RecompLauncher page instead."""
    found = recomp_match.find(_ra_safe_join(romfile) if romfile else None, consoles, [n for n in names if n])
    if not found:
        return ""
    if found[0]["kind"] == "ready":
        links = []
        for m in found:
            app = m["app"]
            href = _rd_url({"rd_console": app.get("origin") or "other", "rd_game": app["id"]},
                           {m["input"]: m["path"]} if m["input"] else None)
            note = f' ({html.escape(m["problem"])})' if m["problem"] else ""
            links.append(f'<a href="{html.escape(href, quote=True)}">{html.escape(app.get("name") or app["id"])}</a>{note}')
        text = f'Recomp available: {", ".join(links)}'
    elif any(recomp_manual.is_manual(m["app"]) for m in found):
        links = []
        for m in found:
            app = m["app"]
            if recomp_manual.is_manual(app):
                href = _rd_url({"rd_console": app.get("origin") or "other", "rd_game": app["id"]})
                links.append(f'<a href="{html.escape(href, quote=True)}">{html.escape(app.get("name") or app["id"])}</a>')
        text = f'Recomp available (no Easy Setup): {", ".join(links)}'
    else:
        url = recomp_match.launcher_url(found[0]["app"])
        why = "no Easy Setup" if found[0]["kind"] == "manual" else "SS can't set it up yet"
        text = (f'<a href="{html.escape(url, quote=True)}" target="_blank" rel="noopener">'
                f"Recomp at RecompLauncher but {why} &#8599;</a>")
    return f'<div class="hint-row recomp-hint"><span class="info-icon">i</span><span>{text}</span></div>'


def _em_romfile_display_name(emulator, romfile_rel):
    """The filename to show/guess-a-search-term-from for a ROM pick --
    almost always just its own basename, except for two real content-
    path substitutions launch_args makes before ever writing
    LaunchOptions, both of which would otherwise leak the substituted
    path's own filename into Edit instead of the real game:

    shadPS4: em_romfile holds the *extracted* eboot.bin path, not the
    original .pkg (see shadps4_resolve_eboot_path's own docstring).
    Confirmed live as a real bug: a real Bloodborne shortcut's Edit
    page showed "eboot.bin" as its ROM and matched "eFootball PES 2020"
    as its SGDB guess -- SGDB's own fuzzy search landing on something
    plausible-sounding for "eboot" is exactly the kind of wrong-but-
    confident result a meaningless guess produces. Reconstructed from
    the eboot.bin's own parent directory name instead -- extract_
    shadps4_pkg names that directory after the original .pkg's own
    basename (minus extension).

    Ryubing/Eden: em_romfile holds the *converted* .nsp path for an
    originally-picked .nsz (see standalone_emulators.convert_nsz_to_
    nsp) -- a smaller version of the same problem (nsz_converted_
    display_name's own docstring on why it's "only" a wrong extension,
    not a meaningless name, but still wrong).

    Falls back to the plain basename for everything else."""
    abs_path = _ra_safe_join(romfile_rel)
    if not abs_path:
        return os.path.basename(romfile_rel)
    if emulator == "shadPS4" and os.path.basename(abs_path) == "eboot.bin":
        return os.path.basename(os.path.dirname(abs_path)) + ".pkg"
    nsz_name = standalone_emulators.nsz_converted_display_name(abs_path)
    if nsz_name:
        return nsz_name
    return os.path.basename(romfile_rel)


def _em_start_relpath(state, path_key):
    """Where a picker's local browser opens: its own folder once the user
    has browsed in it, otherwise the folder the ROM was picked from (so
    DLC, updates and caches on the same external drive are one click
    away), otherwise the usual home default."""
    raw = state.get(path_key, "")
    if not raw and path_key != "em_rompath":
        romfile = state.get("em_romfile", "")
        rom_dir = os.path.dirname(romfile) if romfile else state.get("em_rompath", "")
        if rom_dir and os.path.isdir(_ra_safe_join(rom_dir) or ""):
            return rom_dir
    return _ra_resolve_relpath(raw)


def _em_picker_section(prefix, label, state, already_installed=None, info_tooltip=None, info_link=None, optional=False):
    path_key = f"em_{prefix}path"
    file_key = f"em_{prefix}file"
    source_key = f"em_{prefix}source"
    skip_key = f"em_{prefix}_skip"
    rel_path = _em_start_relpath(state, path_key)
    selected_file = state.get(file_key, "")
    dom_prefix = f"em-{prefix}-source"
    source = state.get(source_key) or "local"
    # Keys/firmware are a one-time install for the emulator itself, not
    # per-shortcut state (see standalone_emulators.keys_installed/
    # firmware_installed) -- a second/third game for an emulator that's
    # already set up shows them as already provided instead of demanding
    # a re-pick every time. skip_key is the deliberate way back to the
    # real picker (see _ra_picker_section's own comment on the same
    # pattern for BIOS).
    show_installed = bool(already_installed and not selected_file and not state.get(skip_key))

    upload_status = (
        f'<span id="{dom_prefix}-upload-status" class="upload-status" style="display:none">'
        f'Uploading<span class="spinner"></span></span>'
    )
    label_text = label if optional else f'{label} <span class="required-asterisk">*</span>'
    if info_tooltip:
        label_text += f' {_info_tooltip_icon_html(info_tooltip)}'
    # Hidden once a file is either freshly picked or already installed --
    # at that point there's nothing left to download, so the link would
    # just be clutter next to the checkmark state.
    if info_link and not selected_file and not show_installed:
        link_url, link_text = info_link
        # Plain inline flow, no position/display override -- vertical-
        # align defaults to "baseline", which is what actually lines up
        # a smaller font-size run with the rest of the label; the
        # earlier position:relative;top:-0.2em hack was fighting that
        # default instead of relying on it, which is what threw the
        # underline off.
        label_text += (
            f' <a href="{html.escape(link_url)}" target="_blank" rel="noopener" '
            f'style="font-size:0.8em;color:var(--text-dim);white-space:nowrap">{html.escape(link_text)} &#8599;</a>'
        )

    if selected_file:
        remove_overrides = {file_key: ""}
        if prefix == "rom":
            remove_overrides["em_resolved"] = ""
            remove_overrides["em_match"] = ""
        remove_href = _em_url("/new", state, **remove_overrides)
        display_name = (
            _em_romfile_display_name(state.get("em_emulator", ""), selected_file)
            if prefix == "rom" else os.path.basename(selected_file)
        )
        abs_selected = _ra_safe_join(selected_file)
        # A real Switch key dump usually has title.keys sitting right
        # alongside the picked prod.keys -- install_keys already copies
        # it too automatically when it's there (see its own docstring),
        # so the display reflects that instead of only ever showing the
        # one file the user actually clicked. Ryubing-specific (Cemu's
        # own keys.txt has no sibling-file concept at all).
        if prefix == "keys" and state.get("em_emulator") == "Ryubing":
            if abs_selected:
                sibling = os.path.join(os.path.dirname(abs_selected), "title.keys")
                if os.path.basename(abs_selected) != "title.keys" and os.path.isfile(sibling):
                    display_name = f"{display_name}, title.keys"
        rom_validation_html = ""
        if prefix == "rom" and state.get("em_emulator") == standalone_emulators.WHEEL_WIZARD_NAME:
            valid_mkwii = bool(abs_selected and standalone_emulators.is_mario_kart_wii(abs_selected))
            if valid_mkwii:
                rom_validation_html = '<span style="flex:0 0 auto;padding:0.15rem 0.6rem;border-radius:10px;font-size:0.75rem;font-weight:700;color:var(--success-text);background:var(--success-bg);border:1px solid var(--success-border)">Verified</span>'
            else:
                rom_validation_html = '<span style="flex:0 0 auto;padding:0.15rem 0.6rem;border-radius:10px;font-size:0.75rem;font-weight:700;color:#8a6d1a;background:#fdf3d9;border:1px solid #f0d68a">Unverified</span>'
        label_row = f"""
    <label class="field-label" style="display:flex;align-items:center;gap:0.4rem;min-width:0">
      <span style="flex:0 1 auto;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">{label_text}</span>
      <span class="selected-file-name">&#10003; {html.escape(display_name)}</span>
      {rom_validation_html}
      <a href="{remove_href}" class="remove-file-btn" title="Remove file" onclick="return selfsteamEmNav(this)">{_X_ICON_SVG}</a>
      {upload_status}
    </label>"""
    elif show_installed:
        remove_href = _em_url("/new", state, **{skip_key: "1"})
        label_row = f"""
    <label class="field-label" style="display:flex;align-items:center;gap:0.4rem;min-width:0">
      <span style="flex:0 1 auto;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">{label_text}</span>
      <span class="selected-file-name">&#10003; {html.escape(already_installed)}</span>
      <a href="{remove_href}" class="remove-file-btn" title="Pick a different file" onclick="return selfsteamEmNav(this)">{_X_ICON_SVG}</a>
      {upload_status}
    </label>"""
    else:
        label_row = f"""
    <label class="field-label" style="display:flex;align-items:center;gap:0.4rem;min-width:0">
      <span style="flex:0 1 auto;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">{label_text}</span>
      {upload_status}
    </label>"""

    upload_action = f"/new/upload-em?{_em_qs(state)}&slot={prefix}{_em_fragment(state)}"
    upload_panel = f"""
    <form method="post" enctype="multipart/form-data" action="{upload_action}">
      <input type="file" name="file" onchange="selfsteamBgUpload(this, '{dom_prefix}', 'em')">
    </form>"""

    abs_path = _ra_safe_join(rel_path)
    if abs_path is None or not os.path.isdir(abs_path):
        rel_path = _RA_DEFAULT_RELPATH
        abs_path = _ra_safe_join(rel_path) or _RA_ROOT
    local_panel = (
        f'<div class="picker-location-row"><div class="breadcrumbs">{_em_breadcrumbs_html(rel_path, state, path_key)}</div>'
        f'{_picker_location_html(state, path_key, _em_url, rel_path, "selfsteamEmNav")}</div>'
        f'<div class="picker-list"><div class="boxed-list">{_em_list_rows(abs_path, rel_path, state, path_key, file_key)}</div></div>'
        f'{_drive_mount_html(_em_url("/new", state, **{path_key: "__DRIVE__"}), "selfsteamEmFetch")}'
    )

    upload_display = "" if source == "upload" else "none"
    local_display = "none" if source == "upload" else ""
    upload_active = "source-label active" if source == "upload" else "source-label"
    local_active = "source-label" if source == "upload" else "source-label active"

    # Once something's picked, the toggle + upload/local browsing UI is
    # dropped entirely rather than just left sitting there unused --
    # the picked file is the whole point once it exists, and "Remove
    # file" (the X on the label row above) is the one, deliberate way
    # back to picking again, not a second browsing UI competing for
    # attention alongside it.
    picker_ui = "" if (selected_file or show_installed) else f"""
    <div class="source-toggle">
      <a class="{upload_active}" href="javascript:void(0)" id="{dom_prefix}-upload-label" onclick="selfsteamToggleSource('{dom_prefix}', 'upload', '{source_key}')">Upload</a>
      <a class="{local_active}" href="javascript:void(0)" id="{dom_prefix}-local-label" onclick="selfsteamToggleSource('{dom_prefix}', 'local', '{source_key}')">{html.escape(_hostname())}</a>
    </div>
    <div id="{dom_prefix}-upload-panel" style="display:{upload_display};margin-top:0.6rem">{upload_panel}</div>
    <div id="{dom_prefix}-local-panel" style="display:{local_display}">{local_panel}</div>"""

    recomp_hint = (_recomp_hint_html(selected_file, recomp_match.em_consoles(state.get("em_emulator", "")),
                                     (state.get("em_sgdb_q"), state.get("em_edit_name")))
                   if prefix == "rom" and selected_file else "")
    return f"""
  <div class="field-group">
    {label_row}
    {recomp_hint}
    {picker_ui}
  </div>"""


# Per-row classification -> (badge color, badge background) -- same
# success/warning palette tokens the rest of the app already defines
# (see :root's own --success-*/the sgdb-key-badge's unverified state),
# not new one-off colors.
_EM_DLC_KIND_STYLE = {
    "update": ("var(--success-text)", "var(--success-bg)", "var(--success-border)"),
    "dlc": ("var(--success-text)", "var(--success-bg)", "var(--success-border)"),
    "mismatch": ("#8a1a1a", "#fdeaea", "#f0b8b8"),
    "unknown": ("#8a6d1a", "#fdf3d9", "#f0d68a"),
    "error": ("#8a6d1a", "#fdf3d9", "#f0d68a"),
}


def _em_dlc_list_rows(abs_path, rel_path, state):
    """Local-browse rows for the DLC+updates picker -- unlike every
    other picker's own _em_list_rows, clicking a file here *adds* it to
    em_dlc_paths rather than replacing a single file slot, then closes
    the picker back to its own "+" add-row (see em_dlc_picker_open's own
    comment) instead of leaving the browser sitting open. em_dlcpath
    itself isn't reset alongside that close, though -- reopening the
    picker (another "+" click) lands back on this exact same folder, so
    adding several files from one folder is still just as fast, one
    "+"-click-then-pick round trip at a time rather than the browser
    staying open across all of them. A file already in em_dlc_paths
    renders greyed out/unclickable instead of as a normal link, so it's
    obvious re-clicking it wouldn't do anything (it'd just add a
    second, indistinguishable entry pointing at the same real path)."""
    try:
        entries = sorted(os.scandir(abs_path), key=lambda e: (not e.is_dir(), e.name.lower()))
    except PermissionError:
        return '<div class="row" style="color:var(--text-dim)">Permission denied</div>'
    entries = [e for e in entries if not e.name.startswith(".")]
    if not entries:
        return '<div class="row" style="color:var(--text-dim)">Nothing here.</div>'
    already_added = set(_em_dlc_paths_list(state))
    rows = []
    for entry in entries:
        entry_rel = f"{rel_path}/{entry.name}".lstrip("/")
        if entry.is_dir():
            href = _em_url("/new", state, em_dlcpath=entry_rel)
            rows.append(f'<a href="{href}" onclick="return selfsteamEmNav(this)"><span class="folder-icon">&#128193;</span>{html.escape(entry.name)}</a>')
        elif entry_rel in already_added:
            rows.append(
                f'<span class="row" style="opacity:0.4;cursor:default">'
                f'<span class="file-icon">&#128190;</span>{html.escape(entry.name)} &#10003;</span>'
            )
        else:
            # em_dlc_picker_open="" -- closes the picker back to the
            # "+" add-row the moment a file's actually picked (see
            # _em_dlc_picker_section's own docstring), rather than
            # leaving the browser sitting open the way it used to
            # unconditionally.
            overrides = {
                "em_dlcpath": rel_path,
                "em_dlc_paths": _em_dlc_join(_em_dlc_paths_list(state) + [entry_rel]),
                "em_dlc_picker_open": "",
            }
            href = _em_url("/new", state, **overrides)
            rows.append(f'<a href="{href}" onclick="return selfsteamEmNav(this)"><span class="file-icon">&#128190;</span>{html.escape(entry.name)}</a>')
    return "".join(rows)


def _em_extra_paths_list(state):
    return [p for p in (state.get("em_extra_paths") or "").split(_EM_DLC_SEP) if p]


def _em_extra_list_rows(abs_path, rel_path, state):
    """Local-browse rows for the additional-files picker -- same
    add-then-close behaviour as _em_dlc_list_rows, just against
    em_extra_paths."""
    try:
        entries = sorted(os.scandir(abs_path), key=lambda e: (not e.is_dir(), e.name.lower()))
    except PermissionError:
        return '<div class="row" style="color:var(--text-dim)">Permission denied</div>'
    entries = [e for e in entries if not e.name.startswith(".")]
    if not entries:
        return '<div class="row" style="color:var(--text-dim)">Nothing here.</div>'
    already_added = set(_em_extra_paths_list(state))
    # Nextendo's shader cache box: only a zip or loose cache files, and
    # never a file the ROM or DLC+updates pickers already hold.
    shader_only = state.get("em_emulator") == standalone_emulators.NEXTENDO_NAME
    taken = set(_em_dlc_paths_list(state)) | {state.get("em_romfile") or ""}
    rows = []
    for entry in entries:
        entry_rel = f"{rel_path}/{entry.name}".lstrip("/")
        if shader_only and not entry.is_dir() and (
                entry_rel in taken or not entry.name.lower().endswith((".zip", ".data", ".toc"))):
            continue
        if entry.is_dir():
            href = _em_url("/new", state, em_extrapath=entry_rel)
            rows.append(f'<a href="{href}" onclick="return selfsteamEmNav(this)"><span class="folder-icon">&#128193;</span>{html.escape(entry.name)}</a>')
        elif entry_rel in already_added:
            rows.append(
                f'<span class="row" style="opacity:0.4;cursor:default">'
                f'<span class="file-icon">&#128190;</span>{html.escape(entry.name)} &#10003;</span>'
            )
        else:
            overrides = {
                "em_extrapath": rel_path,
                "em_extra_paths": _EM_DLC_SEP.join(_em_extra_paths_list(state) + [entry_rel]),
                "em_extra_picker_open": "",
            }
            href = _em_url("/new", state, **overrides)
            rows.append(f'<a href="{href}" onclick="return selfsteamEmNav(this)"><span class="file-icon">&#128190;</span>{html.escape(entry.name)}</a>')
    return "".join(rows)


def _em_extra_picker_section(state):
    """Companion files that belong beside the disc image, as a "+" list
    in the same shape as the DLC+updates picker (see
    _em_dlc_picker_section for why that shape rather than an always-open
    browser).

    Always present for an emulator that has one, greyed out until a game
    is picked -- same as the DLC+updates picker. Optional in every case:
    most games need nothing here.
    """
    emulator = state.get("em_emulator", "")
    if not standalone_emulators.extra_files_picker_applies(emulator):
        return ""
    # Greyed out and inert until a game is picked, exactly as the
    # DLC+updates picker is: there is nowhere to copy a companion file
    # to, and no name to give an .sbi, until then.
    has_rom = bool(state.get("em_romfile"))

    paths = _em_extra_paths_list(state)

    def _row_html(path):
        remove_href = _em_url("/new", state, em_extra_paths=_EM_DLC_SEP.join(p for p in paths if p != path))
        return f"""
      <div class="dlc-added-row">
        <span style="flex:1 1 auto;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">{html.escape(os.path.basename(path))}</span>
        <a href="{remove_href}" class="remove-file-btn" title="Remove file" onclick="return selfsteamEmNav(this)">{_X_ICON_SVG}</a>
      </div>"""

    rows_html = "".join(_row_html(p) for p in paths)
    picker_open = bool(state.get("em_extra_picker_open"))
    add_row_href = _em_url("/new", state, em_extra_picker_open=("" if picker_open else "1"))
    add_row_title = "Hide file picker" if picker_open else "Add a file"
    add_row_chevron = f'<span class="dlc-add-row-chevron">{_CHEVRON_UP_ICON_SVG}</span>' if picker_open else ""
    add_row_html = (
        f'<a href="{add_row_href}" class="dlc-added-row dlc-add-row" onclick="return selfsteamEmNav(this)" '
        f'title="{add_row_title}">+{add_row_chevron}</a>'
    )
    rows_block = f'<div class="picker-list"><div class="dlc-added-list">{rows_html}{add_row_html}</div></div>'

    picker_ui = ""
    if picker_open:
        dom_prefix = "em-extra-source"
        source = state.get("em_extrasource") or "local"
        upload_action = f"/new/upload-em-extra?{_em_qs(state)}{_em_fragment(state)}"
        upload_panel = f"""
    <form method="post" enctype="multipart/form-data" action="{upload_action}">
      <input type="file" name="file"
             onchange="selfsteamBgUpload(this, 'em-extra', 'em')">
    </form>"""
        extra_rel_path = _em_start_relpath(state, "em_extrapath")
        extra_abs_path = _ra_safe_join(extra_rel_path)
        if extra_abs_path is None or not os.path.isdir(extra_abs_path):
            extra_rel_path = _RA_DEFAULT_RELPATH
            extra_abs_path = _ra_safe_join(extra_rel_path) or _RA_ROOT
        local_panel = (
            f'<div class="picker-location-row"><div class="breadcrumbs">{_em_breadcrumbs_html(extra_rel_path, state, "em_extrapath")}</div>'
            f'{_picker_location_html(state, "em_extrapath", _em_url, extra_rel_path, "selfsteamEmNav")}</div>'
            f'<div class="picker-list"><div class="boxed-list">{_em_extra_list_rows(extra_abs_path, extra_rel_path, state)}</div></div>'
            f'{_drive_mount_html(_em_url("/new", state, **{"em_extrapath": "__DRIVE__"}), "selfsteamEmFetch")}'
        )
        upload_display = "" if source == "upload" else "none"
        local_display = "none" if source == "upload" else ""
        upload_active = "source-label active" if source == "upload" else "source-label"
        local_active = "source-label" if source == "upload" else "source-label active"
        picker_ui = f"""
    <div class="source-toggle">
      <a class="{upload_active}" href="javascript:void(0)" id="{dom_prefix}-upload-label" onclick="selfsteamToggleSource('{dom_prefix}', 'upload', 'em_extrasource')">Upload</a>
      <a class="{local_active}" href="javascript:void(0)" id="{dom_prefix}-local-label" onclick="selfsteamToggleSource('{dom_prefix}', 'local', 'em_extrasource')">{html.escape(_hostname())}</a>
    </div>
    <div id="{dom_prefix}-upload-panel" style="display:{upload_display};margin-top:0.6rem">{upload_panel}</div>
    <div id="{dom_prefix}-local-panel" style="display:{local_display}">{local_panel}</div>"""

    if emulator in standalone_emulators.NEXT_EMULATORS:
        label = "Shader cache (optional)"
        hint = (
            "A Ryujinx shader cache for this game: a zip, or its guest.data/guest.toc "
            "files. Some games stutter online without one. Nextendo also offers its own "
            "cache for games it has one for, after you sign in."
        )
    else:
        label = "Additional files (.sbi, .bin, .m3u) (optional)"
        hint = (
            "Files that belong next to the disc image: an .sbi for LibCrypt games "
            "(Crash Team Racing and other PAL discs), extra .bin tracks for a .cue, "
            "or the discs an .m3u lists. An .sbi is renamed to match the disc image, "
            "which is how DuckStation finds it."
        )
    body = f"""
    {rows_block}
    {picker_ui}"""
    if not has_rom:
        body = f'<div style="opacity:0.5;pointer-events:none">{body}</div>'

    return f"""
  <div class="field-group">
    <label class="field-label" style="display:flex;align-items:center;gap:0.4rem;min-width:0">
      <span style="flex:0 1 auto;min-width:0">{label} {_info_tooltip_icon_html(hint)}</span>
      <span id="em-extra-upload-status" class="upload-status" style="display:none">Uploading<span class="spinner"></span></span>
    </label>
    {body}
  </div>"""


def _em_dlc_picker_section(state):
    """DLC+updates picker -- Ryubing and Eden only (see
    _DLC_UPDATE_EMULATORS), always visible for one of those but greyed
    out/inert until a ROM is actually picked (classification has
    nothing to compare against yet, so letting someone add files before
    that just invites confusion about why everything shows "Pick a ROM
    first").

    The Upload/local-browse UI itself isn't shown by default -- unlike
    every single-file picker here (BIOS/Keys/Firmware/ROM), which
    always shows either its own selected-file row or its own browser,
    never neither, this one used to show its browser permanently
    alongside the added-items list, which read as cluttered/always-on
    next to every other picker's own show-or-hide behavior. A real
    trailing "+" row (styled as part of the added-items list itself,
    see its own CSS comment) is the default state instead, and it stays
    visible either way -- an accordion-style toggle, not a one-way
    reveal: clicking it flips em_dlc_picker_open, showing/hiding the
    real Upload/local-browse UI right underneath. Picking a file (see
    _em_dlc_list_rows) or a successful upload (see
    _handle_em_dlc_upload) also closes it automatically, same as
    clicking the "+" again manually would. Each accumulated file shows
    its own
    remove (x) button, the only per-file control now (no more enable/
    disable checkbox -- every listed file is simply applied at Create).
    Marked "(optional)", not a required asterisk -- unlike Keys/
    Firmware/ROM, a shortcut is perfectly valid with no DLC/updates at
    all."""
    emulator = state.get("em_emulator", "")
    if emulator not in _DLC_UPDATE_EMULATORS:
        return ""

    has_rom = bool(state.get("em_romfile"))
    if emulator in standalone_emulators.PS4_DLC_UPDATE_EMULATORS:
        rows = _em_dlc_classify_ps4(state)
        header_key_error = None
    else:
        _rom_title_id_base, rows, header_key_error = _em_dlc_classify(state)

    label_text = "DLC &amp; Updates (optional)"

    warning_html = ""
    if header_key_error:
        warning_html = f"""
    <div class="hint-row warning" style="margin-top:0.5rem">
      <span class="info-icon">!</span>
      <span>{html.escape(header_key_error)}</span>
    </div>"""
    # shadPS4-only: an Update row's X button can't actually undo its
    # already-merged content the way removing a DLC row deletes its own
    # self-contained addcont folder (see install_shadps4_update's own
    # docstring on why an automatic file-level unmerge isn't attempted).
    # Shown whenever an update is present, not just on hover/click, so a
    # user isn't surprised only after already clicking Remove and
    # expecting the patch to be gone.
    if emulator in standalone_emulators.PS4_DLC_UPDATE_EMULATORS and any(r["kind"] == "update" for r in rows):
        warning_html += """
    <div class="hint-row warning" style="margin-top:0.5rem">
      <span class="info-icon">!</span>
      <span>Removing an update here won't undo it -- shadPS4 has no way to
        cleanly revert an already-applied patch's files. To fully remove
        one, delete this shortcut entirely and add it again as new; this
        only resets SelfSteam's own extracted copy of the game, it never
        touches your actual save data (shadPS4 keeps that completely
        separately).</span>
    </div>"""

    def _row_html(row):
        color, bg, border = _EM_DLC_KIND_STYLE.get(row["kind"], _EM_DLC_KIND_STYLE["unknown"])
        remove_overrides = {"em_dlc_paths": _em_dlc_join([p for p in _em_dlc_paths_list(state) if p != row["path"]])}
        remove_href = _em_url("/new", state, **remove_overrides)
        return f"""
      <div class="dlc-added-row">
        <span style="flex:1 1 auto;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">{html.escape(row["filename"])}</span>
        <span style="flex:0 0 auto;padding:0.15rem 0.6rem;border-radius:10px;font-size:0.75rem;font-weight:700;
                     color:{color};background:{bg};border:1px solid {border}">{html.escape(row["detail"])}</span>
        <a href="{remove_href}" class="remove-file-btn" title="Remove file" onclick="return selfsteamEmNav(this)">{_X_ICON_SVG}</a>
      </div>"""

    rows_html = "".join(_row_html(r) for r in rows)

    # A persistent toggle, not a one-way reveal -- stays visible (and
    # clickable) whether the picker's open or closed, flipping em_dlc_
    # picker_open the other way each time, same "click again to
    # collapse" affordance an accordion header gives. Picking a file
    # (see _em_dlc_list_rows/_handle_em_dlc_upload) still auto-closes
    # it too, that's unchanged -- this only adds the *manual* close.
    picker_open = bool(state.get("em_dlc_picker_open"))
    add_row_href = _em_url("/new", state, em_dlc_picker_open=("" if picker_open else "1"))
    add_row_title = "Hide DLC/update picker" if picker_open else "Add DLC/update"
    add_row_chevron = f'<span class="dlc-add-row-chevron">{_CHEVRON_UP_ICON_SVG}</span>' if picker_open else ""
    add_row_html = (
        f'<a href="{add_row_href}" class="dlc-added-row dlc-add-row" onclick="return selfsteamEmNav(this)" '
        f'title="{add_row_title}">+{add_row_chevron}</a>'
    )
    # A dedicated class, not .boxed-list -- .boxed-list's own "a" rule
    # (see the Apps-tab-list comment on the exact same pitfall) matches
    # *any* nested <a> regardless of depth, including this row's own
    # .remove-file-btn -- confirmed live: that collapsed the button's
    # real red-circle-with-X into a flat grey nth-child stripe with no
    # visible X at all, since .boxed-list a's higher specificity (a
    # class+element selector beats .remove-file-btn's plain class one)
    # silently won over its color/sizing. The "+" add-row is a real
    # trailing child of this same list (not a separate element below
    # it) so it always picks up the exact same look -- see its own CSS
    # comment.
    rows_block = f'<div class="picker-list"><div class="dlc-added-list">{rows_html}{add_row_html}</div></div>'

    picker_ui = ""
    if picker_open:
        dom_prefix = "em-dlc-source"
        source = state.get("em_dlcsource") or "local"
        upload_action = f"/new/upload-em-dlc?{_em_qs(state)}{_em_fragment(state)}"
        upload_panel = f"""
    <form method="post" enctype="multipart/form-data" action="{upload_action}">
      <input type="file" name="file"
             onchange="selfsteamBgUpload(this, 'em-dlc', 'em')">
    </form>"""

        dlc_rel_path = _em_start_relpath(state, "em_dlcpath")
        dlc_abs_path = _ra_safe_join(dlc_rel_path)
        if dlc_abs_path is None or not os.path.isdir(dlc_abs_path):
            dlc_rel_path = _RA_DEFAULT_RELPATH
            dlc_abs_path = _ra_safe_join(dlc_rel_path) or _RA_ROOT
        local_panel = (
            f'<div class="picker-location-row"><div class="breadcrumbs">{_em_breadcrumbs_html(dlc_rel_path, state, "em_dlcpath")}</div>'
            f'{_picker_location_html(state, "em_dlcpath", _em_url, dlc_rel_path, "selfsteamEmNav")}</div>'
            f'<div class="picker-list"><div class="boxed-list">{_em_dlc_list_rows(dlc_abs_path, dlc_rel_path, state)}</div></div>'
            f'{_drive_mount_html(_em_url("/new", state, **{"em_dlcpath": "__DRIVE__"}), "selfsteamEmFetch")}'
        )

        upload_display = "" if source == "upload" else "none"
        local_display = "none" if source == "upload" else ""
        upload_active = "source-label active" if source == "upload" else "source-label"
        local_active = "source-label" if source == "upload" else "source-label active"
        picker_ui = f"""
    <div class="source-toggle">
      <a class="{upload_active}" href="javascript:void(0)" id="{dom_prefix}-upload-label" onclick="selfsteamToggleSource('{dom_prefix}', 'upload', 'em_dlcsource')">Upload</a>
      <a class="{local_active}" href="javascript:void(0)" id="{dom_prefix}-local-label" onclick="selfsteamToggleSource('{dom_prefix}', 'local', 'em_dlcsource')">{html.escape(_hostname())}</a>
    </div>
    <div id="{dom_prefix}-upload-panel" style="display:{upload_display};margin-top:0.6rem">{upload_panel}</div>
    <div id="{dom_prefix}-local-panel" style="display:{local_display}">{local_panel}</div>"""

    body = f"""
    {warning_html}
    {rows_block}
    {picker_ui}"""
    if not has_rom:
        body = f'<div style="opacity:0.5;pointer-events:none">{body}</div>'

    return f"""
  <div class="field-group">
    <label class="field-label" style="display:flex;align-items:center;gap:0.4rem;min-width:0">
      <span style="flex:0 1 auto;min-width:0">{label_text}</span>
      <span id="em-dlc-upload-status" class="upload-status" style="display:none">Uploading<span class="spinner"></span></span>
    </label>
    {body}
  </div>"""


def _picker_page_link(url, title):
    """The external link at the right of a dropdown's picked entry. A
    span, since a link can't sit inside the dropdown's button."""
    return (f'<span role="link" tabindex="0" class="apps-card-homepage" title="{html.escape(title, quote=True)}" '
            f'style="margin-left:auto;cursor:pointer;padding:0 0.3rem" '
            f'onclick="event.stopPropagation();window.open({html.escape(json.dumps(url), quote=True)},\'_blank\',\'noopener\')">'
            f'{_EXTERNAL_LINK_ICON_SVG}</span>')


def _emulator_picker_html(names, current_emulator):
    """Emulators tab's own picker -- same click-to-open dropdown as the
    RA tab's console picker (_console_picker_html), showing each
    emulator's own real icon and its console target(s) as the
    description, instead of a native <select>'s plain-text-only
    options. names is already filtered and sorted (see its own caller)."""
    def _package_tag(name):
        # Also what tells apart two packages shown under the same name
        # ("Ryubing" and "Ryubing (AppImage)" both display as "Ryubing").
        return _package_tag_html(standalone_emulators.package_label(name))

    def _row(name):
        icon_url = standalone_emulators.emulator_icon_url(name)
        consoles = standalone_emulators.EMULATORS.get(name, {}).get("consoles", "")
        return f"""
      <div class="apps-card console-picker-row" data-value="{html.escape(name)}" onclick="selfsteamEmEmulatorPicked(this)">
        <img class="apps-card-icon" src="{html.escape(icon_url)}" alt="" loading="lazy">
        <div class="apps-card-text">
          <div class="apps-card-name">{html.escape(_em_display_name(name))}</div>
          <div class="apps-card-summary">{html.escape(consoles)}</div>
        </div>
        {_package_tag(name)}
      </div>"""

    rows = "".join(_row(n) for n in names)

    if current_emulator:
        icon_url = standalone_emulators.emulator_icon_url(current_emulator)
        page = standalone_emulators.project_page(current_emulator)
        site = {"flathub.org": "Flathub", "github.com": "GitHub"}.get(urllib.parse.urlparse(page).netloc, "project")
        trigger_inner = f"""
        <img class="apps-card-icon" src="{html.escape(icon_url)}" alt="" loading="lazy">
        <span class="console-picker-name">{html.escape(_em_display_name(current_emulator))}</span>
        {_package_tag(current_emulator)}
        {_picker_page_link(page, f"Open its {site} page")}"""
    else:
        trigger_inner = '<span class="console-picker-placeholder">Pick your emulator</span>'

    return f"""
    <div class="console-picker" id="em-emulator-picker">
      <button type="button" class="console-picker-trigger" id="em-emulator-trigger" onclick="selfsteamEmEmulatorPickerToggle(event)">
        {trigger_inner}
        <span class="console-picker-caret">&#9662;</span>
      </button>
      <div class="console-picker-panel" id="em-emulator-panel" hidden>
        {rows}
      </div>
    </div>"""


def _emulators_tab_panel_html(state, chosen=None):
    # Seeds em_dlc_paths from any already-registered dlc.json/
    # updates.json for the picked ROM before anything else below reads
    # state -- both the hidden_fields carry-forward and the dlc_block
    # itself need to see the seeded value, not just the picker.
    state = _em_dlc_seed_state(state)
    install_source = state.get("em_install_source") or "flathub"
    emulator = state.get("em_emulator", "")
    entry = standalone_emulators.EMULATORS.get(emulator)
    needs_bios = bool(entry and entry.get("needs_bios"))
    needs_keys = bool(entry and entry.get("needs_keys"))
    needs_firmware = bool(entry and entry.get("needs_firmware"))

    # Sorted by emulator name -- unlike the RA tab's own "console - core"
    # picker (retroarch_cores.CONSOLES), where console is the meaningful
    # grouping, this tab's own label is "EmulatorName - Console", so
    # alphabetical-by-emulator is what the user actually asked for here.
    # The Nextendo source lists only Nextendo's own builds, whatever their
    # install type, and the main list never has them.
    # em_next marks it (kept so older links still land there).
    next_tab = bool(state.get("em_next")) or install_source == "nextendo"
    if not standalone_emulators.NEXTENDO_ENABLED:
        # Source hidden (service shut down): only an existing Nextendo
        # shortcut being edited still opens on its own list.
        next_tab = emulator in standalone_emulators.NEXT_EMULATORS
        if not next_tab and install_source == "nextendo":
            install_source = "flathub"
    if next_tab:
        install_source = "nextendo"
    if next_tab:
        names = list(standalone_emulators.NEXT_EMULATORS)
    else:
        names = sorted(
            (n for n in standalone_emulators.picker_emulator_names()
             if n not in standalone_emulators.NEXT_EMULATORS),
            key=lambda n: (_em_display_name(n).lower(), standalone_emulators.package_label(n) != "Flathub"),
        )
    emulator_picker_html = _emulator_picker_html(names, emulator)
    # Keyed on the emulator, not em_next, so a nav that drops em_next
    # can't move Nextendo's notices back to the top.
    notices_last = next_tab or emulator in standalone_emulators.NEXT_EMULATORS

    # id="em-console-form-{k}" mirrors the RA tab's own "ra-console-
    # form-{k}" -- see selfsteamToggleSource's own comment on why its
    # lookup only needs the leading tab prefix, not a separate function.
    hidden_fields = "".join(
        f'<input type="hidden" name="{k}" id="em-console-form-{k}" value="{html.escape(state.get(k, ""))}">'
        for k in _EM_STATE_KEYS if k != "em_emulator"
    )

    def _source_toggle_link(value, text, extra=""):
        active = "source-label active" if (install_source == "nextendo") == (value == "nextendo") else "source-label"
        # Switching clears the emulator pick (and anything downstream of
        # it): the two lists share no emulator.
        href = _em_url(
            "/new", state, em_install_source=value, em_next=("1" if value == "nextendo" else ""), em_emulator="",
            em_romfile="", em_biosfile="", em_bios2file="", em_bios3file="", em_bios4file="",
            em_keysfile="", em_firmwarefile="", em_resolved="", em_match="",
        )
        space = " " if extra else ""
        return f'<a class="{active}" href="{href}" onclick="return selfsteamEmNav(this)">{text}{space}{extra}</a>'

    # Same top:0.05rem counter-nudge as the Apps tab's own
    # apps_appimage_tooltip -- see its comment for why.
    nextendo_tooltip = f'<span style="position:relative;top:0.05rem">{_info_tooltip_icon_html("Nextendo builds of emulators, with their own accounts and online play.")}</span>'
    source_toggle = f"""
    <div class="source-toggle" style="margin-bottom:0.6rem">
      {_source_toggle_link("", "Emulators")}
      {_source_toggle_link("nextendo", "Nextendo", nextendo_tooltip)}
    </div>""" if standalone_emulators.NEXTENDO_ENABLED else ""

    # bios_slots (xemu so far): more than one required BIOS-type file,
    # rendered as its own picker per slot rather than the single generic
    # one every other needs_bios emulator uses -- see
    # standalone_emulators.XEMU_BIOS_SLOTS.
    bios_slots = entry.get("bios_slots") if entry else None
    if bios_slots:
        bios_slot_links = entry.get("bios_slot_links") or {}
        bios_block = "".join(
            _em_picker_section(
                prefix, label, state,
                already_installed=standalone_emulators.bios_slot_installed(emulator, prefix),
                info_link=bios_slot_links.get(prefix),
                # Same optional-4th-tuple-element convention as the
                # Create-button gating below (em_prereqs_ready) --
                # xemu's EEPROM slot and Vita3K's font-package slot so
                # far. The label text itself already says "(optional)"
                # for these, so the asterisk would be redundant/wrong.
                optional=bool(_rest and _rest[-1] is False),
            )
            for prefix, label, *_rest in bios_slots
        )
    else:
        bios_block = _em_picker_section("bios", "Select BIOS", state) if needs_bios else ""
    keys_block = (
        _em_picker_section(
            "keys", "Select Keys", state,
            already_installed=standalone_emulators.keys_installed(emulator),
            info_tooltip=standalone_emulators.EMULATORS.get(emulator, {}).get("keys_tooltip"),
            optional=not standalone_emulators.keys_required(emulator, state.get("em_romfile")),
        )
        if needs_keys else ""
    )
    firmware_block = (
        _em_picker_section("firmware", "Select Firmware", state,
                           already_installed=standalone_emulators.firmware_installed(emulator))
        if needs_firmware else ""
    )
    rom_block = _em_picker_section("rom", "Select ROM", state)
    dlc_block = _em_dlc_picker_section(state)

    romfile = state.get("em_romfile", "")
    extra_block = _em_extra_picker_section(state)
    # Vita3K .pkg needs a real zRIF license key alongside the package
    # itself to install at all -- see standalone_emulators.
    # install_vita3k_pkg's own docstring. form="{_ADD_FORM_ID}", not
    # part of the em_ picker form above, same as the Name field below:
    # it's a live-typed value only ever needed at Create/Save time, not
    # something a server round-trip needs to know about beforehand (the
    # Create button itself doesn't gate on this -- a missing/wrong key
    # is instead a real, specific error at submit time, same as any
    # other bad file pick here). Shown only for Vita3K + a .pkg pick --
    # everything else (.vpk/.zip/.vci) needs no key at all.
    zrif_block = ""
    if emulator == "Vita3K" and romfile.lower().endswith(".pkg"):
        zrif_tooltip = "Vita3K needs this license key to install a .pkg -- not needed for .vpk/.zip/.vci."
        zrif_block = f"""
  <div class="field-group">
    <label class="field-label" for="em-zrif-field">zRIF key <span class="required-asterisk">*</span>
      {_info_tooltip_icon_html(zrif_tooltip)}
    </label>
    <input type="text" name="em_zrif" id="em-zrif-field" form="{_ADD_FORM_ID}"
           value="{html.escape(state.get('em_zrif', ''))}" placeholder="Paste your zRIF key">
  </div>"""
    # RPCS3-only, and only until its firmware is actually installed --
    # see standalone_emulators.install_rpcs3_firmware's own docstring
    # on why this specific emulator (unlike every other needs_bios/
    # needs_firmware entry) genuinely pops its own on-screen dialog and
    # blocks Create until someone finishes it there, not just uploads a
    # file here. Without a heads up, that first Create click just looks
    # like it hung -- see the RPCS3-Skate-3 live troubleshooting session
    # (2026-08-25) this was written from.
    rpcs3_firmware_warning = ""
    if emulator == "RPCS3" and not standalone_emulators.bios_slot_installed("RPCS3", "bios"):
        rpcs3_firmware_warning = """
  <div class="hint-row warning" style="flex-direction:column;align-items:stretch;gap:0.6rem">
    <div style="display:flex;align-items:flex-start;gap:0.5rem">
      <span class="info-icon">!</span>
      <span>Heads up! SelfSteam automates first RPCS3 install prompt but if fails to do
        so please just finish setup at your server screen so shortcut creation finish.
        This is a one time process and wont show up on future game installs.</span>
    </div>
    <div style="display:flex;flex-direction:column;gap:0.6rem">
      <img src="/vendor/rpcs3-welcome.png" alt="RPCS3's own Welcome dialog"
           style="width:100%;border-radius:6px;border:1px solid var(--border)">
      <img src="/vendor/rpcs3-firmware-installer.png" alt="RPCS3's own firmware install confirmation"
           style="width:100%;border-radius:6px;border:1px solid var(--border)">
    </div>
  </div>"""
    # em_name_cleared -- see _retroarch_tab_panel_html's own comment on
    # the same flag/toggle, same reasoning here.
    name_cleared = bool(state.get("em_name_cleared"))
    # clean_sgdb_name strips SGDB's own trailing category tag ("Sober
    # (Program)", etc.) -- a useful disambiguator in a match list, but
    # not something that belongs in the actual shortcut name.
    name_default = "" if name_cleared else (
        standalone_emulators.WHEEL_WIZARD_SHORTCUT_NAME
        if emulator == standalone_emulators.WHEEL_WIZARD_NAME
        else (
            sgdb.clean_sgdb_name(chosen["name"]) if chosen
            else (_ra_guess_name_from_filename(_em_romfile_display_name(emulator, romfile)) if romfile else "")
        )
    )
    # Steam shortcuts are matched by name, so a second emulator's
    # shortcut for a game would replace the first one. Name it after its
    # emulator instead when the plain name is already another
    # emulator's shortcut (an Edit of that same shortcut keeps its name).
    if name_default and emulator and not state.get("em_edit_appid"):
        try:
            existing = create_webapp.list_my_shortcuts()
        except Exception:  # noqa: BLE001 -- only a naming hint
            existing = []
        if any(sc.get("name") == name_default and sc.get("em_emulator") and sc["em_emulator"] != emulator
               for sc in existing):
            entry = standalone_emulators.EMULATORS.get(emulator, {})
            display = entry.get("display_name", emulator)
            # Flathub and AppImage builds can share a display name
            # ("Ryubing"), so say which package; Nextendo builds already
            # carry it in their name.
            if emulator not in standalone_emulators.NEXT_EMULATORS:
                package = standalone_emulators.package_label(emulator)
                if package not in display:
                    display = f"{display} {package}"
            name_default = f"{name_default} ({display})"
    name_reset_href = _em_url("/new", state, em_name_cleared=("" if name_cleared else "1"))
    name_reset_title = "Reset to guessed name" if name_cleared else "Clear"
    # onclick=selfsteamEmNav -- see _retroarch_tab_panel_html's own comment
    # on the same fix, same identical-URL no-op bug here.
    name_field = f"""
  <div class="field-group">
    <label class="field-label" for="em-name-field">Name</label>
    <div class="field-with-clear">
      <img class="name-field-icon" src="/vendor/name-field-wand.webp" alt="">
      <input type="text" name="em_match_name" id="em-name-field" form="{_ADD_FORM_ID}"
             value="{html.escape(name_default)}" placeholder="Shortcut name">
      <a href="{name_reset_href}" class="field-clear-btn" title="{name_reset_title}" onclick="return selfsteamEmNav(this)">&#10005;</a>
    </div>
  </div>"""

    # Only for the emulators Preflight itself supports -- see
    # standalone_emulators.PREFLIGHT_EMULATORS's own comment. A plain
    # checkbox on the shared Add form (form="{_ADD_FORM_ID}"), same
    # "no reason to round-trip the server just to flip it" reasoning as
    # em_match_name/em_zrif -- nothing else on the page reacts to this.
    # Two things about Wheel Wizard that only bite after the shortcut is
    # created, so they have to be said before it is.
    #
    # The input one is NOT first-run-only, which is why it shows
    # whenever Wheel Wizard is picked: Wheel Wizard's window is the only
    # way to start the game at all. Its Program.Main hands argv straight
    # to Avalonia without parsing a launch flag of its own, and the one
    # wheelwizard:// URL command (mod install) is registered under
    # SOFTWARE\Classes behind #if WINDOWS, so it does not exist on
    # Linux. Every launch therefore goes through a desktop GUI that a
    # standard gamepad cannot drive. Deliberately not "fixed" by giving
    # the shortcut a mouse-emulation Steam Input config -- rebinding the
    # stick to a cursor would wreck the actual racing controls.
    #
    # The download one is first-run-only: Wheel Wizard ships no game
    # content and fetches the Retro Rewind distribution itself on first
    # launch (~2.0 GB on disk when measured here), outside SelfSteam
    # entirely, so without warning it just looks like a hang.
    # Every hint below shows as one bulleted list under the picker.
    notice_rows = []
    if emulator == "Vita3K":
        # Vita3K installs a game folder or .vpk itself on its first
        # launch (vita3k_launch.py) and, although it logs that it will
        # start the game afterwards, stops at its own library instead.
        # Every launch after that starts the game directly. A .pkg is
        # installed at Create, so this never applies to one.
        notice_rows.append(
            "The first launch of a game folder or .vpk installs it into Vita3K and "
            "stops at Vita3K's library. Quit and launch it again to play."
        )
    elif emulator in standalone_emulators.NEXT_EMULATORS:
        # Nextendo signs in through a browser on this machine, from its
        # own setup wizard (shown while portable/nextendo_setup_done is
        # missing), and only hands out online play and its shared
        # shader cache once signed in -- nothing SelfSteam can do from
        # this page.
        if emulator == standalone_emulators.NEXTENDO_CITRON_NAME:
            notice_rows.append(
                "Until you sign in, each launch opens the Nextendo sign-in in a browser. "
                "A mouse and keyboard (or a controller's touchpads) may be needed."
            )
        else:
            notice_rows.append(
                "The first launch opens Nextendo's setup, which signs in to your Nextendo "
                "account in a browser. A mouse and keyboard (or a controller's touchpads) may be needed."
            )
        version_row = (
            "Online play needs the exact game version Nextendo asks for. "
            "Discord account link will be needed too."
        )
        if state.get("em_romfile"):
            rom_tid, _rows, _err = _em_dlc_classify(state)
            online = standalone_emulators.nextendo_online_versions(rom_tid) if rom_tid else None
            if online and online[0]:
                wanted = " or ".join(f"<strong>{html.escape(v)}</strong>" for v in online[0])
                version_row = (
                    f"Online play needs version {wanted} of this game. "
                    "Discord account link will be needed too."
                )
            elif rom_tid is not None and online is None and standalone_emulators._nextendo_catalog["games"]:
                version_row = "Nextendo doesn't list this game for online play."
        notice_rows.append(version_row)
    elif emulator == "melonDS":
        notice_rows.append("L3 swaps screens")
    elif emulator == "Azahar":
        notice_rows.append("L3 swaps screens, R3 cycles layouts")
    elif emulator == standalone_emulators.WHEEL_WIZARD_NAME:
        if not standalone_emulators.installed(emulator):
            notice_rows.append(
                "First launch downloads Mario Kart Retro Rewind, roughly 1.8&nbsp;GB, "
                "inside Wheel Wizard itself. Leave it connected until it finishes."
            )
        notice_rows.append(
            "Wheel Wizard opens its own window to start the game, and a standard gamepad "
            "cannot navigate it. You may need a mouse and keyboard, or a controller with a "
            "trackpad."
        )
    wheelwizard_notice = ""
    if notice_rows:
        # One tip reads as a sentence, several as a list.
        items = (f"<span>{notice_rows[0]}</span>" if len(notice_rows) == 1 else
                 f'<ul class="hint-list">{"".join(f"<li>{r}</li>" for r in notice_rows)}</ul>')
        wheelwizard_notice = f"""
  <div class="field-group">
    <div class="hint-row"><span class="info-icon">i</span>{items}</div>
  </div>"""

    preflight_block = ""
    # Shown before an emulator is picked too, greyed out, so the page
    # does not jump when one is; it only becomes usable once one is.
    if not emulator or emulator in standalone_emulators.PREFLIGHT_EMULATORS:
        preflight_checked = "checked" if emulator and state.get("em_preflight") else ""
        preflight_disabled = "" if emulator else "disabled"
        preflight_tooltip = (
            "Make your controller work without going into emulator settings and helpful "
            "for multiplayer games, helps you coordinate settings when multiple "
            "controllers are paired."
        )
        # A real link, not folded into the tooltip's own text -- same
        # _EXTERNAL_LINK_ICON_SVG the Apps tab's own "Open its Flathub
        # page" link uses, for the exact same icon everywhere this app
        # links out to an external project page. Outside the <label>
        # on purpose -- inside it, a click here would also toggle the
        # checkbox underneath, not just follow the link.
        # Same inline-flex/vertical-align/top nudge as _info_tooltip_
        # icon_html's own -- without it, this icon and the tooltip one
        # right next to it don't actually line up on the same baseline.
        preflight_link = (
            f'<a href="https://github.com/ScarletPachydermDev/Preflight" target="_blank" rel="noopener" '
            f'style="display:inline-flex;align-items:center;justify-content:center;vertical-align:middle;'
            f'position:relative;top:-0.15rem;color:var(--text-dim)" title="Preflight on GitHub">{_EXTERNAL_LINK_ICON_SVG}</a>'
        )
        preflight_block = f"""
  <div class="field-group">
    <div style="display:flex;align-items:center;gap:0.5rem">
      <label class="toggle-switch">
        <input type="checkbox" name="em_preflight" id="em-preflight-toggle" form="{_ADD_FORM_ID}" {preflight_checked} {preflight_disabled}>
        <span class="toggle-switch-track"></span>
        Enable preflight {_info_tooltip_icon_html(preflight_tooltip)}
      </label>
      {preflight_link}
    </div>
  </div>"""

    status_link = "" if not next_tab else f"""
  <div class="field-group">
    <a href="https://nextendo.network/status" target="_blank" rel="noopener"
       style="display:inline-flex;align-items:center;gap:0.35rem">Nextendo status {_EXTERNAL_LINK_ICON_SVG}</a>
  </div>"""

    # Same line as the RetroArch tab's own, for an emulator whose menu
    # opens from the controller (its README: Back + Start).
    menu_hint = """
  <div class="hint-row">
    <span class="info-icon">i</span>
    <span>In game you can press Start + Select to open xbased's menu.</span>
  </div>""" if emulator == "xbased" else ""

    return f"""
  <div class="field-group">
    {source_toggle}
    <form method="get" action="/new{_em_fragment(state)}" style="margin:0">
      {hidden_fields}
      <input type="hidden" name="em_emulator" id="em-emulator-hidden" value="{html.escape(emulator)}">
      {emulator_picker_html}
    </form>
  </div>
  {"" if notices_last else wheelwizard_notice}
  {preflight_block}
  {status_link}
  {bios_block}
  {keys_block}
  {firmware_block}
  {rom_block}
  {dlc_block}
  {extra_block}
  {zrif_block}
  {wheelwizard_notice if notices_last else ""}
  <div class="selfsteam-spacer"></div>
  {rpcs3_firmware_warning}
  {menu_hint}
  {name_field}"""


def _em_display_term(state, chosen=None):
    # What's actually driving the current SGDB results: the explicit
    # override if there is one, else -- only if the user hasn't
    # explicitly cleared this box for the current ROM (em_sgdb_cleared,
    # set by the Clear link itself, dropped again the moment a genuinely
    # new ROM is picked -- see _em_list_rows) -- the real resolved
    # match's own name, else the raw filename guess. The cross-
    # population is meant to be a one-time courtesy fill-in, not
    # something that keeps overwriting whatever the user does with the
    # field afterward -- confirmed live: clearing this then had the
    # "cleared" search term stick, but the box's own displayed value
    # kept reverting to the freshly re-resolved game name anyway, which
    # read as "Clear doesn't actually clear it."
    if state.get("em_emulator") == standalone_emulators.WHEEL_WIZARD_NAME:
        return standalone_emulators.WHEEL_WIZARD_SHORTCUT_NAME.lower()
    if state.get("em_sgdb_q"):
        return state["em_sgdb_q"].lower()
    if state.get("em_sgdb_cleared"):
        return ""
    if chosen and chosen.get("name"):
        return chosen["name"].lower()
    romfile = state.get("em_romfile")
    if not romfile:
        return ""
    return _ra_guess_name_from_filename(_em_romfile_display_name(state.get("em_emulator", ""), romfile)).lower()


def _em_sgdb_search_bar_html(state, chosen=None):
    display_term = _em_display_term(state, chosen)
    # em_resolved dropped along with em_sgdb_q -- carrying it forward
    # would skip the /new handler's em_loading branch entirely (it only
    # triggers when em_resolved is falsy), meaning a real search term
    # change would run its whole SGDB search synchronously in one
    # request with zero loading feedback, not just the very first
    # search a fresh ROM pick already triggers on its own. em_sgdb_cleared
    # set alongside them -- see _em_display_term's own comment for why:
    # without it, the fresh re-search this triggers would just
    # re-populate the box's own display right back with the newly
    # resolved match's name.
    clear_href = _em_url("/new", state, em_sgdb_q="", em_match="", em_resolved="", em_sgdb_cleared="1")
    hidden = _ra_hidden_fields({k: v for k, v in state.items() if k not in ("em_sgdb_q", "em_match", "em_resolved")})
    # Disabled until a ROM actually exists -- /new never runs a search at
    # all without one (there's nothing to guess a name from), so typing
    # here beforehand silently did nothing except sit in state, which
    # then wrongly overrode the real search once a ROM was finally
    # picked (confirmed live: typing a term with no ROM yet, then
    # picking one, searched SGDB for the stale term instead of the new
    # ROM's own guessed name -- see _em_list_rows's own fix for the
    # other half of this). A disabled input isn't included in its own
    # form submission at all, so it can't leave a stale value behind.
    # Also disabled with no SGDB key configured at all -- there's
    # nothing a search here could actually return in that case (see
    # _em_middle_column_html's own matching guard), so an interactive-
    # looking box that can't do anything read as a real bug.
    disabled = "" if (state.get("em_romfile") and sgdb.has_api_key()) else " disabled"
    return f"""
<form action="/new{_em_fragment(state)}" method="get">
  {hidden}
  <div class="search-field-row">
    <div class="field-with-clear">
      <input type="text" name="em_sgdb_q" value="{html.escape(display_term)}" placeholder="SGDB search"{disabled}>
      <a href="{clear_href}" class="field-clear-btn" title="Clear">&#10005;</a>
    </div>
    <button type="submit" class="search-submit-btn" title="Search"{disabled}>{_SEARCH_ICON_SVG}</button>
  </div>
</form>
"""


def _em_middle_column_html(state, matches, extra_class=""):
    # No SGDB key -- _resolve_matches's own no-key fallback still
    # returns a truthy synthetic single "match" (so Create/Save stays
    # usable, see render_page's own em_ready), but showing that as if
    # it were a real SGDB result read as this column being falsely
    # "enabled" with nothing actually behind it. Forced back to the
    # same placeholder/disabled look as before a ROM is even picked.
    if not sgdb.has_api_key():
        matches = []
    if not matches:
        list_html = _placeholder_matches_html()
    else:
        list_html = _match_rows_html(matches, state.get("em_match"), lambda mid: _em_url("/new", state, em_match=mid),
                                     ' onclick="return selfsteamEmNav(this)"')
    return f"""
<div class="card {extra_class}" id="selfsteam-em-middle">
  {_em_sgdb_search_bar_html(state, matches[0] if matches else None)}
  <div class="field-group" style="flex:1;min-height:0">
    <h2>SGDB matches</h2>
    {list_html}
  </div>
</div>
"""


# /custom: a standalone page (not a /new tab -- there's no "blank"
# state for it, every visit arrives from the gallery's own Edit link
# for a shortcut this tool doesn't recognize as its own, see
# _poster_card_html) for editing a foreign non-Steam shortcut's raw
# Target/Start In/Launch Options directly. Same state-on-querystring /
# SGDB-search-by-name / artwork-picker pattern as the RetroArch/
# Emulators tabs, just without a tab bar or "Find Artwork" button --
# the search runs immediately from whatever cu_target's own basename
# guesses at (_ra_guess_name_from_filename is generic path-basename
# cleanup, not actually RA-specific), and Target/Start In/Launch
# Options/Name are plain fields owned by the Add form (form="...")
# rather than a form of their own, since editing them shouldn't
# re-trigger a fresh search -- only the SGDB search box itself does.
_CU_STATE_KEYS = [
    "cu_target", "cu_start_dir", "cu_launch_options",
    "cu_resolved", "cu_sgdb_q", "cu_match", "cu_sgdb_cleared",
    # Always set in practice (every /custom visit comes from an Edit
    # link) -- carried the same way ra_edit_appid/ra_edit_name are, to
    # swap the Add button to "Save Shortcut" and let /add clean up the
    # old entry if the Name field changes before submitting.
    "cu_edit_appid", "cu_edit_name",
]


def _cu_state_from_params(params):
    return {key: (params.get(key) or [""])[0] for key in _CU_STATE_KEYS}


def _cu_qs(state, **overrides):
    merged = dict(state)
    merged.update(overrides)
    return "&".join(f"{k}={urllib.parse.quote(str(merged[k]))}" for k in _CU_STATE_KEYS if merged.get(k))


def _cu_url(path, state, **overrides):
    return f"{path}?{_cu_qs(state, **overrides)}"


def _cu_display_term(state, chosen=None):
    # Same override/cleared/resolved-match/guessed-from-path fallback
    # chain as _ra_display_term -- see its own comment for the reasoning,
    # "path" here being cu_target instead of a ROM's romfile.
    if state.get("cu_sgdb_q"):
        return state["cu_sgdb_q"].lower()
    if state.get("cu_sgdb_cleared"):
        return ""
    if chosen and chosen.get("name"):
        return chosen["name"].lower()
    target = state.get("cu_target")
    return _ra_guess_name_from_filename(target).lower() if target else ""


def _cu_sgdb_search_bar_html(state, chosen=None):
    display_term = _cu_display_term(state, chosen)
    clear_href = _cu_url("/custom", state, cu_sgdb_q="", cu_match="", cu_resolved="", cu_sgdb_cleared="1")
    hidden = _ra_hidden_fields({k: v for k, v in state.items() if k not in ("cu_sgdb_q", "cu_match", "cu_resolved")})
    # No SGDB key -- same reasoning as _em_sgdb_search_bar_html's own
    # disabled condition.
    disabled = "" if sgdb.has_api_key() else " disabled"
    return f"""
<form action="/custom" method="get">
  {hidden}
  <div class="search-field-row">
    <div class="field-with-clear">
      <input type="text" name="cu_sgdb_q" value="{html.escape(display_term)}" placeholder="SGDB search"{disabled}>
      <a href="{clear_href}" class="field-clear-btn" title="Clear">&#10005;</a>
    </div>
    <button type="submit" class="search-submit-btn" title="Search"{disabled}>{_SEARCH_ICON_SVG}</button>
  </div>
</form>
"""


def _cu_middle_column_html(state, matches):
    # Same no-key placeholder guard as _em_middle_column_html's own.
    if not sgdb.has_api_key():
        matches = []
    if not matches:
        list_html = _placeholder_matches_html()
    else:
        list_html = _match_rows_html(matches, state.get("cu_match"), lambda mid: _cu_url("/custom", state, cu_match=mid),
                                     ' data-keep-fields')
    return f"""
<div class="card">
  {_cu_sgdb_search_bar_html(state, matches[0] if matches else None)}
  <div class="field-group" style="flex:1;min-height:0">
    <h2>SGDB matches</h2>
    {list_html}
  </div>
</div>
"""


def _custom_left_html(state, chosen=None):
    # No tab bar, no separate GET-triggered form for Target/Start In/
    # Launch Options -- unlike the RA/Emulators pickers, there's no
    # single-click "pick again" action to hook a re-search onto here,
    # so these are just plain fields on the shared Add form, submitted
    # (as currently typed) only when the user actually saves. The
    # search itself already ran the moment this page was first reached
    # (see the /custom GET handler's cu_target-gated branch), driven by
    # cu_target's own guessed name, not by these fields directly.
    target = state.get("cu_target", "")
    # Unlike RA/Emulators (whose Name field defaults to a fresh SGDB-
    # resolved guess even on Edit, see _ra_guess_name_from_filename's
    # own "not a perfect restore" comment), a /custom shortcut's real
    # appname is already known -- cu_edit_name, carried from the
    # gallery's own Edit link -- so there's no reason to show a re-
    # guessed name instead. Falls back to the guess/chosen-match name
    # only when there's no real name to restore (shouldn't normally
    # happen, every /custom visit comes from an existing shortcut).
    edit_name = state.get("cu_edit_name")
    name_default = edit_name or (sgdb.clean_sgdb_name(chosen["name"]) if chosen else (_ra_guess_name_from_filename(target) if target else ""))
    return f"""
  <div class="field-group">
    <label class="field-label" for="cu-target-field">Target <span class="required-asterisk">*</span></label>
    <input type="text" name="cu_target" id="cu-target-field" form="{_ADD_FORM_ID}"
           value="{html.escape(target)}" placeholder="/path/to/executable" required>
  </div>
  <div class="field-group">
    <label class="field-label" for="cu-startdir-field">Start In</label>
    <input type="text" name="cu_start_dir" id="cu-startdir-field" form="{_ADD_FORM_ID}"
           value="{html.escape(state.get('cu_start_dir', ''))}" placeholder="/path/to/">
  </div>
  <div class="field-group">
    <label class="field-label" for="cu-launchoptions-field">Launch options</label>
    <input type="text" name="cu_launch_options" id="cu-launchoptions-field" form="{_ADD_FORM_ID}"
           value="{html.escape(state.get('cu_launch_options', ''))}" placeholder="(optional)">
  </div>
  <div class="selfsteam-spacer"></div>
  <div class="field-group">
    <label class="field-label" for="cu-name-field">Name</label>
    <div class="field-with-clear">
      <img class="name-field-icon" src="/vendor/name-field-wand.webp" alt="">
      <input type="text" name="cu_match_name" id="cu-name-field" form="{_ADD_FORM_ID}"
             value="{html.escape(name_default)}" placeholder="Shortcut name">
    </div>
  </div>"""


def render_custom_page(cu_state, cu_candidates_by_category=None, cu_chosen=None, cu_matches=None, cu_loading=False):
    cu_state = cu_state or {}
    cu_candidates_by_category = cu_candidates_by_category or {}
    cu_edit_appid = cu_state.get("cu_edit_appid", "")

    extra_head = ""
    if cu_loading:
        refresh_url = _cu_url("/custom", cu_state, cu_resolved="1")
        extra_head = f'<meta http-equiv="refresh" content="0;url={html.escape(refresh_url)}">'
        middle_html = _cu_middle_column_html(cu_state, [])
        right_content = _ra_loading_artwork_html()
        add_button = (
            '<button type="button" id="selfsteam-add-button" disabled style="opacity:0.45;cursor:not-allowed">'
            'Searching for artwork...<span class="spinner"></span></button>'
        )
        add_form = ""
    else:
        middle_html = _cu_middle_column_html(cu_state, cu_matches or [])
        right_content = _artwork_picker_html(cu_candidates_by_category, prefix="cu_")
        add_form = f"""
<form id="{_ADD_FORM_ID}" action="/add" method="post" onsubmit="selfsteamShowCreating(this)">
  <input type="hidden" name="cu_edit_appid" value="{html.escape(cu_edit_appid)}">
  <input type="hidden" name="cu_edit_name" value="{html.escape(cu_state.get('cu_edit_name', ''))}">
</form>
"""
        add_button_text = "Save Shortcut" if cu_edit_appid else "Create Steam Shortcut"
        add_button = f'<button type="submit" id="selfsteam-add-button" form="{_ADD_FORM_ID}">{add_button_text}</button>'

    left = f"""
<div class="card">
  <div style="display:flex;flex-direction:column;gap:0.9rem;flex:1;min-height:0">
    {_custom_left_html(cu_state, cu_chosen)}
  </div>
  {add_button}
</div>
"""
    return render(f"""
<div id="selfsteam-add-form-slot">{add_form}</div>
<div class="selfsteam-columns" id="selfsteam-page-columns">
  <div class="selfsteam-left">{left}</div>
  <div class="selfsteam-middle">{middle_html}</div>
  <div class="selfsteam-right"><div class="card artwork-card">{right_content}</div></div>
</div>
""", extra_head=extra_head)


_FORM_TABS = [
    ("tab-url", "URL"), ("tab-apps", "Apps"), ("tab-retroarch", "RetroArch"),
    ("tab-emulators", "Emulators"),
]


def _tab_bar_targets_html():
    # Emitted just above .selfsteam-columns (see render_page) -- empty
    # :target anchor markers, not radio inputs. The radio-hack version
    # of this (an <input type=radio checked> per tab, server-picking
    # which one had "checked") looked right in every direct HTTP test
    # and in this project's own Chromium-based testing tool, but still
    # broke in real-world Firefox: Firefox restores a form control's
    # previous checked state across navigation more aggressively than
    # autocomplete="off" reliably suppresses (a known Firefox/Chromium
    # behavior gap, not something fixable by trying harder on the
    # attribute). :target sidesteps the whole category -- it's driven
    # purely by whether the URL's own #fragment matches this element's
    # id, nothing a browser could "helpfully" restore from a previous
    # page, since there's no form state involved at all.
    return "".join(f'<span id="{tab_id}"></span>' for tab_id, _label in _FORM_TABS)


def _tab_bar_html(em_state):
    # Plain links (#tab-url etc.), not radio-paired <label for=...> --
    # see _tab_bar_targets_html for why this moved off form controls.
    labels = "".join(
        f'<a href="#{tab_id}" class="tab-label">{label}</a>' for tab_id, label in _FORM_TABS
    )
    return f'<div class="tab-bar">{labels}</div>'


# Generous fixed count, not a computed fit: row height is fixed/compact
# (not flex-grown per row -- that was the earlier "one giant row" bug),
# so this just needs to be enough to fill any reasonably tall column;
# .card's own overflow-y:auto quietly clips/scrolls any excess.
_PLACEHOLDER_ROW_COUNT = 30


def _placeholder_matches_html():
    rows = ['<div class="placeholder-row"></div>' for _ in range(_PLACEHOLDER_ROW_COUNT)]
    return f'<div class="boxed-list">{"".join(rows)}</div>'


def _display_name(query, sgdb_q):
    # What's actually driving the current SGDB results: the explicit
    # override if there is one, else whatever the URL/service field
    # itself resolved to -- see _em_display_term's own comment for why
    # this fallback is safe (Clear drops the resolved state alongside
    # the override, so this never shows a stale term). Purely a search
    # term -- the separate Name field (see _url_tab_panel_html) is what
    # actually gets saved, so editing this doesn't rename anything on
    # its own.
    if sgdb_q:
        return sgdb_q.lower()
    resolved = service_resolver.resolve(query) if query else None
    return resolved.name.lower() if resolved and resolved.name else ""


def _sgdb_search_bar_html(query, couch_mode, sgdb_q, ra_state=None, em_state=None, has_matches=False):
    # Always-visible override search (matches the design handoff's
    # column-2 "SGDB search" pill) rather than the earlier magnifying-
    # glass reveal -- lets a user search SteamGridDB directly,
    # independent of whatever the URL/service field resolves to, while
    # /add still uses the original resolved URL for the shortcut itself.
    # Pre-filled with the term actually driving the current results
    # (the explicit override if there is one, else whatever the URL/
    # service field itself resolved to) rather than sitting empty until
    # touched -- same behavior planned for the Apps/RetroArch/Emulators
    # tabs once they're built out, not just the URL tab.
    display_term = _display_name(query, sgdb_q)
    clear_href = f"/search?{_state_qs(query, couch_mode, ra_state, em_state)}"
    # Disabled until the URL/service field has actually resolved to
    # something real -- same reasoning as the RA/Emulators tabs' own
    # search bars being disabled with no ROM picked yet (see
    # _ra_sgdb_search_bar_html): there's nothing to search SGDB for
    # otherwise, so a live-looking box that silently did nothing was the
    # same trap. has_matches (there's always at least one synthetic
    # match once resolution succeeds, see _resolve_matches) is this
    # tab's own version of "romfile picked."
    disabled = "" if (has_matches and sgdb.has_api_key()) else " disabled"
    return f"""
<form action="/search" method="get">
  {_hidden_state_fields(query, couch_mode, ra_state, em_state)}
  <div class="search-field-row">
    <div class="field-with-clear">
      <input type="text" name="sgdb_q" value="{html.escape(display_term)}" placeholder="SGDB search"{disabled}>
      <a href="{clear_href}" class="field-clear-btn" title="Clear">&#10005;</a>
    </div>
    <button type="submit" class="search-submit-btn" title="Search"{disabled}>{_SEARCH_ICON_SVG}</button>
  </div>
</form>
"""


def _match_list_html(query, couch_mode, sgdb_q, matches, match_index, ra_state=None, em_state=None):
    # Plain <a href>, not radio+submit-button (a radio selection alone
    # doesn't submit anything by itself, which read as "artwork doesn't
    # change when I pick a different match") -- but routed through
    # selfsteamUrlNav (see PAGE_TAIL), not a real navigation, so picking
    # a different match swaps in place the same way every other picker
    # in the app already does instead of a full-page flash. sgdb_q stays
    # whatever it already was across rows -- picking a match no longer
    # touches the search box, only which artwork/name is chosen (the
    # Name field, back in the left column, follows the picked match's
    # own name instead).
    rows = []
    qs = _state_qs(query, couch_mode, ra_state, em_state, sgdb_q=sgdb_q)
    for i, m in enumerate(matches):
        selected = " selected" if i == match_index else ""
        rows.append(
            f'<a class="{selected.strip()}" href="/search?{qs}&match_index={i}" onclick="return selfsteamUrlNav(this)">{html.escape(m["name"])}</a>'
        )
    return f'<div class="boxed-list">{"".join(rows)}</div>'


def _middle_column_html(query, couch_mode, sgdb_q, matches, match_index, extra_class="", ra_state=None, em_state=None):
    # Same no-key placeholder guard as _em_middle_column_html's own.
    if not sgdb.has_api_key():
        matches = []
    list_html = _match_list_html(query, couch_mode, sgdb_q, matches, match_index, ra_state, em_state) if matches else _placeholder_matches_html()
    return f"""
<div class="card {extra_class}" id="selfsteam-url-middle">
  {_sgdb_search_bar_html(query, couch_mode, sgdb_q, ra_state, em_state, has_matches=bool(matches))}
  <div class="field-group" style="flex:1;min-height:0">
    <h2>SGDB matches</h2>
    {list_html}
  </div>
</div>
"""


def _ra_display_term(state, chosen=None):
    # Same fallback chain (override -> resolved match's name -> filename
    # guess) as _em_display_term, with the same ra_sgdb_cleared guard --
    # see its own comment for the reasoning.
    if state.get("ra_sgdb_q"):
        return state["ra_sgdb_q"].lower()
    if state.get("ra_sgdb_cleared"):
        return ""
    if chosen and chosen.get("name"):
        return chosen["name"].lower()
    romfile = state.get("ra_romfile")
    return _ra_guess_name_from_filename(romfile).lower() if romfile else ""


def _ra_sgdb_search_bar_html(state, chosen=None):
    # Same override search as the URL tab's own _sgdb_search_bar_html --
    # a ROM's filename-derived guess (_ra_guess_name_from_filename) can
    # be wrong or unhelpfully generic ("rom (1)"), so this lets a search
    # term be typed directly, independent of the filename, same as
    # sgdb_q already does for the URL tab. ra_sgdb_q lives in
    # _RA_STATE_KEYS, so it's just another field carried by every
    # existing RA link/form for free -- no separate threading needed.
    display_term = _ra_display_term(state, chosen)
    # ra_resolved/ra_sgdb_cleared dropped alongside ra_sgdb_q -- see
    # _em_sgdb_search_bar_html's own comment on this exact same fix for
    # the reasoning.
    clear_href = _ra_url("/new", state, ra_sgdb_q="", ra_match="", ra_resolved="", ra_sgdb_cleared="1")
    hidden = _ra_hidden_fields({k: v for k, v in state.items() if k not in ("ra_sgdb_q", "ra_match", "ra_resolved")})
    # Disabled until a ROM exists, or with no SGDB key at all -- see
    # _em_sgdb_search_bar_html's own comment on this exact same fix for
    # the reasoning.
    disabled = "" if (state.get("ra_romfile") and sgdb.has_api_key()) else " disabled"
    return f"""
<form action="/new#tab-retroarch" method="get">
  {hidden}
  <div class="search-field-row">
    <div class="field-with-clear">
      <input type="text" name="ra_sgdb_q" value="{html.escape(display_term)}" placeholder="SGDB search"{disabled}>
      <a href="{clear_href}" class="field-clear-btn" title="Clear">&#10005;</a>
    </div>
    <button type="submit" class="search-submit-btn" title="Search"{disabled}>{_SEARCH_ICON_SVG}</button>
  </div>
</form>
"""


def _picked_match_index(picked_id, matches):
    """The SGDB match clicked in the list, by its id; None before a pick
    (or when the list no longer has it)."""
    return next((i for i, m in enumerate(matches) if picked_id and str(m.get("id")) == picked_id), None)


def _match_rows_html(matches, picked_id, url_for, attrs=""):
    """The match list of the RetroArch, Emulators and Custom pages:
    url_for(id) is the page with that match picked."""
    selected = _picked_match_index(picked_id, matches) or 0
    rows = "".join(
        f'<a class="{"selected" if i == selected else ""}" href="{html.escape(url_for(str(m.get("id") or "")), quote=True)}"{attrs}>'
        f'{html.escape(m["name"])}</a>' for i, m in enumerate(matches))
    return f'<div class="boxed-list">{rows}</div>'


def _ra_middle_column_html(state, matches, extra_class=""):
    # Same no-key placeholder guard as _em_middle_column_html's own.
    if not sgdb.has_api_key():
        matches = []
    if not matches:
        list_html = _placeholder_matches_html()
    else:
        list_html = _match_rows_html(matches, state.get("ra_match"), lambda mid: _ra_url("/new", state, ra_match=mid),
                                     ' onclick="return selfsteamRaNav(this)"')
    return f"""
<div class="card {extra_class}" id="selfsteam-ra-middle">
  {_ra_sgdb_search_bar_html(state, matches[0] if matches else None)}
  <div class="field-group" style="flex:1;min-height:0">
    <h2>SGDB matches</h2>
    {list_html}
  </div>
</div>
"""


# Sum of gui.py's own category heights (255+121+104+100+100) -- used
# below to give each category a real flex-grow share of the column's
# actual height, proportional to its own natural size. Deliberately not
# a vh-based pixel estimate (tried and reverted twice): any fixed guess
# at "how much of the viewport isn't available for artwork" inevitably
# drifts from reality (a padding change elsewhere, a different screen)
# and leaves visible empty space wherever that estimate came up short.
# Real flex-grow instead means the categories collectively fill
# .artwork-card's exact real height, whatever it actually renders to,
# with no guessing involved at all.
_ARTWORK_HEIGHT_WEIGHT_SUM = sum(base_h for _b, _t, _f, _w, base_h in ARTWORK_CATEGORIES)


# Skeleton tile counts per category before any search. The design
# handoff's own placeholder counts (4/2/2/4/6) assumed a narrower
# column than this card can actually be on a wide screen -- confirmed
# live: on a 1920px-class display each row's real tiles ran out well
# before the row's own available width did, leaving a visible blank
# gap between the last skeleton and the card's right edge instead of
# looking like content that's still loading. Bumped generously higher
# (each row is horizontally scrollable regardless, see .artwork-row's
# own overflow-x:auto, so a few extra off-screen tiles on a narrower
# window cost nothing) rather than trying to compute an exact count for
# an arbitrary, unknown-server-side viewport width.
_SKELETON_TILE_COUNTS = {
    "grid_vertical": 10,
    "grid_horizontal": 8,
    "hero": 8,
    "logo": 12,
    "icon": 16,
}


def _ra_loading_artwork_html():
    # Shown only during the ra_resolved meta-refresh loading phase (see
    # the /new handler) -- a real SGDB search can take a few seconds,
    # and the earlier version gave zero visible feedback during that
    # wait (the previous page just sat there until the new one loaded),
    # read as "did my click even register?". Same skeleton grid as the
    # real empty state, just with a spinner next to each category
    # title instead of nothing.
    #
    # Uses the exact same weighted flex-grow sizing (category_style/
    # row_style/cell_style) as _artwork_picker_html's own blank and
    # real-results states, not the old fixed design-handoff pixel sizes
    # (width:{w}px;height:{h}px) this used to have -- confirmed live as
    # a real bug: the column's own proportions visibly jumped between
    # blank -> searching -> results instead of staying put, since this
    # was the one state still sized completely differently from the
    # other two.
    sections = []
    for basename, title, _fetch, base_w, base_h in ARTWORK_CATEGORIES:
        weight = base_h / _ARTWORK_HEIGHT_WEIGHT_SUM
        category_style = f' style="flex:{weight:.4f} 1 0; min-height:0;"'
        # --mobile-cell-height: mobile's own !important override (see
        # the @media (max-width: 960px) block's own comment) reads this
        # per-category instead of one flat height for every category --
        # confirmed live: a flat height made Vertical Grid (base_h=255,
        # by far the biggest/most prominent category by design) look no
        # more prominent than Icon (base_h=100) on mobile, unlike every
        # other state where its real proportions show through. 0.55 is
        # just a scale factor keeping it a reasonable on-screen size on
        # a phone (255 * 0.55 ≈ 140px), not a load-bearing number.
        row_style = (
            f' style="flex:1; min-height:0; height:100%; --mobile-cell-height:{base_h * 0.55:.0f}px;" '
            f'data-artwork-ratio="{base_w / base_h:.6f}"'
        )
        cell_style = f"height:100%; min-height:60px; aspect-ratio: {base_w} / {base_h};"
        skeletons = "".join(
            f'<div class="artwork-cell artwork-skeleton" style="{cell_style}"></div>'
            for _ in range(_SKELETON_TILE_COUNTS[basename])
        )
        sections.append(f"""
<div class="artwork-category"{category_style}>
  <h3>{html.escape(title)}<span class="spinner"></span></h3>
  <div class="artwork-row"{row_style}>{skeletons}</div>
</div>""")
    return "".join(sections)


def _artwork_picker_html(candidates_by_category, prefix=""):
    # Always renders all 5 categories, even with zero candidates
    # (candidates_by_category can be {}) -- shown before any search
    # too, so the right column never collapses to a placeholder message
    # and always occupies its full share of the row.
    #
    # prefix ("" for URL, "ra_" for RetroArch, "em_" for Emulators) keeps
    # each tab's own radio group and ids from colliding with the other
    # two -- every flavor of right column is always rendered at once
    # (CSS decides which is visible, see render_page's own comment), and
    # all three shared the exact same name="artwork_{basename}" AND the
    # same form="{_ADD_FORM_ID}" until this existed, meaning they were
    # really just one radio group per category spanning all three tabs:
    # whichever tab's picker happened to render *last* in the DOM (with
    # its own default checked) silently won the real submitted value,
    # regardless of which tab was actually visible or what got clicked --
    # confirmed live as exactly why a freshly resolved RA search's own
    # first result never looked selected (the Emulators tab's own
    # always-"no artwork" default, rendered after it, was overriding it).
    sections = []
    for basename, title, _fetch, base_w, base_h in ARTWORK_CATEGORIES:
        candidates = candidates_by_category.get(basename) or []
        # Real flex-grow, not a vh-based estimate -- every category's
        # own .artwork-category/.artwork-row gets flex-grow proportional
        # to its natural size (base_h), with min-height:0 so it can
        # shrink below its own content size (the standard flex-child
        # requirement for this to work at all). Collectively they always
        # fill .artwork-card's *real* height exactly, whatever it
        # actually is, with zero guessing about viewport/header/padding
        # overhead -- a fixed vh-based calc there was inherently
        # approximate and left visible empty space under whichever
        # category happened to sit last once that estimate drifted from
        # reality (confirmed live, twice: once from a padding change
        # elsewhere going unaccounted for, and once from only fixing
        # this for the last category instead of all of them). Cells are
        # height:100% of their row's own real (flex-determined) height;
        # aspect-ratio still derives width from that, same as before.
        weight = base_h / _ARTWORK_HEIGHT_WEIGHT_SUM
        category_style = f' style="flex:{weight:.4f} 1 0; min-height:0;"'
        # aspect-ratio is only a first-paint fallback here (before
        # selfsteamSizeArtworkCells below runs and sets a real pixel
        # width) -- confirmed live, real cross-browser interop gap: a
        # flex item stretched to a percentage/flex-derived height with
        # aspect-ratio deriving its width is a genuinely different
        # calculation between engines (Firefox/Gecko vs Chromium/Blink;
        # matches Mozilla bug 1658441 and the wider "flexbugs" history
        # around percentage heights + aspect-ratio in flex children),
        # not something fixable by moving the style between the cell
        # and its label -- Chromium rendered this fine, Firefox/Zen
        # both showed a real, reproducible gap on the exact same markup.
        # data-artwork-ratio on the row (read by that JS) is what
        # actually settles this identically everywhere: once JS sets an
        # explicit pixel width, aspect-ratio no longer has a missing
        # dimension left to derive, so it can no longer disagree.
        # --mobile-cell-height: mobile's own !important override (see
        # the @media (max-width: 960px) block's own comment) reads this
        # per-category instead of one flat height for every category --
        # confirmed live: a flat height made Vertical Grid (base_h=255,
        # by far the biggest/most prominent category by design) look no
        # more prominent than Icon (base_h=100) on mobile, unlike every
        # other state where its real proportions show through. 0.55 is
        # just a scale factor keeping it a reasonable on-screen size on
        # a phone (255 * 0.55 ≈ 140px), not a load-bearing number.
        row_style = (
            f' style="flex:1; min-height:0; height:100%; --mobile-cell-height:{base_h * 0.55:.0f}px;" '
            f'data-artwork-ratio="{base_w / base_h:.6f}"'
        )
        cell_style = f"height:100%; min-height:60px; aspect-ratio: {base_w} / {base_h};"
        # Always the first cell. value="" already flows through
        # do_POST's existing "falsy selection -> skip this category"
        # logic untouched, so a shortcut can always be created with no
        # artwork picked -- either because there's no SGDB key at all
        # (real candidates never loaded, this is the only selectable
        # cell in the row) or because the user actively wants to skip
        # artwork for this one category despite real candidates being
        # available. Checked by default only when there ARE no real
        # candidates to default to instead -- once a search actually
        # finds artwork, the first real result is the more useful
        # default (one fewer click for the common case), same as
        # before "none" existed at all.
        none_id = f"art-{prefix}{basename}-none"
        none_checked = "" if candidates else " checked"
        none_cell = f"""
<div class="artwork-cell">
  <input type="radio" id="{none_id}" name="artwork_{prefix}{basename}" value="" form="{_ADD_FORM_ID}"{none_checked}>
  <label for="{none_id}" style="{cell_style}">{_NO_ARTWORK_ICON_SVG}</label>
</div>"""
        if not candidates:
            # One real cell less of filler now that the "none" cell
            # itself occupies the first slot -- keeps the same total
            # tile count as before per category.
            filler_count = max(_SKELETON_TILE_COUNTS[basename] - 1, 0)
            skeletons = "".join(
                f'<div class="artwork-cell artwork-skeleton" style="{cell_style}"></div>'
                for _ in range(filler_count)
            )
            sections.append(f"""
<div class="artwork-category"{category_style}>
  <h3>{html.escape(title)}</h3>
  <div class="artwork-row"{row_style}>{none_cell}{skeletons}</div>
</div>""")
            continue
        cells = [none_cell]
        for i, cand in enumerate(candidates):
            checked = " checked" if i == 0 else ""
            input_id = f"art-{prefix}{basename}-{i}"
            thumb = html.escape(cand.get("thumb") or cand["url"])
            url = html.escape(cand["url"])
            cells.append(f"""
<div class="artwork-cell">
  <input type="radio" id="{input_id}" name="artwork_{prefix}{basename}" value="{url}" form="{_ADD_FORM_ID}"{checked}>
  <label for="{input_id}" style="{cell_style}">
    <img src="{thumb}" loading="lazy" alt="">
  </label>
</div>""")
        sections.append(f"""
<div class="artwork-category"{category_style}>
  <h3>{html.escape(title)}</h3>
  <div class="artwork-row has-artwork"{row_style}>{''.join(cells)}</div>
</div>""")
    return "".join(sections)


def render_page(query="", couch_mode=False, sgdb_q="", matches=None, match_index=0,
                 candidates_by_category=None, resolved_url=None, chosen=None,
                 url_edit_appid="", url_edit_name="", url_loading=False,
                 ra_state=None, ra_candidates_by_category=None, ra_chosen=None, ra_matches=None, ra_loading=False,
                 em_state=None, em_candidates_by_category=None, em_chosen=None, em_matches=None, em_loading=False,
                 apps_state=None, apps_hits=None, apps_total_pages=1,
                 apps_candidates_by_category=None, apps_matches=None, apps_chosen=None, apps_loading=False):
    """Single page-builder for every state (home, unresolved input, no
    matches, a real workspace) -- all three columns are always present
    and always fully populated (placeholders when empty), rather than
    each state having its own bespoke partial layout.

    ra_*/em_*/apps_* cover the RetroArch/Emulators/Apps tabs' own
    flows, entirely separate from the URL tab's and each other
    (different state, different match_name fields -- ra_match_name/
    em_match_name/apps_match_name -- so none of the four ever collide
    as same-named inputs on the same Add form). Only one flow drives
    the single shared Add button/artwork column at a time: RetroArch,
    then Emulators, then Apps, take priority over the URL tab once
    their own required picks are complete, since that's the more
    specific signal one of them is actually in progress."""
    matches = matches or []
    candidates_by_category = candidates_by_category or {}
    apps_state = apps_state or {}
    apps_hits = apps_hits or []
    apps_matches = apps_matches or []
    apps_candidates_by_category = apps_candidates_by_category or {}
    ra_state = ra_state or {}
    ra_candidates_by_category = ra_candidates_by_category or {}
    em_state = em_state or {}
    em_candidates_by_category = em_candidates_by_category or {}

    ra_console = ra_state.get("ra_console", "")
    ra_needs_bios = ra_console in retroarch_cores.CONSOLES_NEEDING_BIOS
    # Same fallback as em_ready's own keys/firmware -- a console whose
    # BIOS is already in place (see retroarch_cores.bios_installed)
    # shouldn't block Create just because this particular game didn't
    # pick it again, unless the user explicitly asked to override it via
    # ra_bios_skip (see _ra_picker_section).
    #
    # Split into "prereqs" (console/rom/bios) and "resolved" (SGDB has
    # actually finished, real artwork candidates exist and one is
    # selected -- see _artwork_picker_html's own always-something-
    # checked default) on purpose: without requiring ra_resolved too,
    # Create was clickable the instant prereqs were met even while a
    # slow SGDB search was still in flight (the ra_loading meta-refresh
    # flash, or the real network call behind it) -- confirmed live as
    # exactly the case a poor connection made easy to hit, submitting
    # whatever artwork selection happened to still be on the page from
    # before this particular search even started.
    ra_prereqs_ready = bool(
        ra_console and ra_state.get("ra_romfile")
        and (
            (ra_state.get("ra_biosfile") or (retroarch_cores.bios_installed(ra_console) and not ra_state.get("ra_bios_skip")))
            if ra_needs_bios else True
        )
    )
    ra_ready = ra_prereqs_ready and bool(ra_state.get("ra_resolved"))
    ra_awaiting_artwork = ra_prereqs_ready and not ra_state.get("ra_resolved")

    em_emulator = em_state.get("em_emulator", "")
    em_entry = standalone_emulators.EMULATORS.get(em_emulator)
    # Keys/firmware presence falls back to a real on-disk check (see
    # standalone_emulators.keys_installed/firmware_installed) when
    # nothing's picked in this exact request -- they're a one-time
    # install for the emulator itself, not per-shortcut state, so
    # re-visiting the tab (e.g. via an existing shortcut's own Edit
    # link) shouldn't permanently block Create just because the picker
    # wasn't touched again this time. em_keys_skip/em_firmware_skip
    # override that fallback when the user explicitly asked to pick a
    # different one (see _em_picker_section). Same prereqs/resolved
    # split as ra_ready above, same reasoning.
    em_prereqs_ready = bool(
        em_entry and em_state.get("em_romfile")
        and (
            all(
                # A slot tuple's optional 4th element marks it not
                # required (defaults True when absent) -- xemu's own
                # EEPROM slot so far, see XEMU_BIOS_SLOTS' own comment
                # on why (xemu auto-generates a default one, unlike the
                # other BIOS-family files it needs).
                (rest and rest[-1] is False)
                or em_state.get(f"em_{prefix}file")
                or (standalone_emulators.bios_slot_installed(em_emulator, prefix) and not em_state.get(f"em_{prefix}_skip"))
                for prefix, _label, *rest in em_entry.get("bios_slots")
            )
            if em_entry.get("bios_slots")
            else (em_state.get("em_biosfile") if em_entry.get("needs_bios") else True)
        )
        and (
            (em_state.get("em_keysfile") or (standalone_emulators.keys_installed(em_emulator) and not em_state.get("em_keys_skip")))
            if standalone_emulators.keys_required(em_emulator, em_state.get("em_romfile")) else True
        )
        and (
            (em_state.get("em_firmwarefile") or (standalone_emulators.firmware_installed(em_emulator) and not em_state.get("em_firmware_skip")))
            if em_entry.get("needs_firmware") else True
        )
    )
    # Wheel Wizard drives a real Mario Kart Wii disc and nothing else,
    # so an unverified pick can only ever fail. /add already refuses one
    # (see _add_standalone_emulator_shortcut), but letting Create be
    # clicked first meant finding out via an error page instead of the
    # Unverified badge already sitting next to the filename.
    if em_state.get("em_emulator") == standalone_emulators.WHEEL_WIZARD_NAME:
        em_rom_abs = _ra_safe_join(em_state.get("em_romfile", "")) if em_state.get("em_romfile") else None
        if not (em_rom_abs and standalone_emulators.is_mario_kart_wii(em_rom_abs)):
            em_prereqs_ready = False

    em_ready = em_prereqs_ready and bool(em_state.get("em_resolved"))
    em_awaiting_artwork = em_prereqs_ready and not em_state.get("em_resolved")

    # No more real-install gate here -- Create no longer requires the
    # app to already be installed (that only ever happens once, at
    # Create-click time, inside _add_apps_shortcut); ready is purely
    # "an app is selected and its artwork has resolved."
    apps_app_id_state = apps_state.get("apps_app_id")
    apps_ready = bool(apps_app_id_state) and apps_chosen is not None
    apps_awaiting_artwork = bool(apps_app_id_state) and apps_chosen is None
    # apps_resolved is the same two-step meta-refresh flag as ra_resolved/
    # em_resolved (see _APPS_STATE_KEYS' own comment) -- apps_searching is
    # a preview's (card click's) own "still searching" moment, shown even
    # though that step alone is fast, for the same visible-feedback
    # consistency ra/em's own awaiting-artwork state already has.
    apps_searching = bool(apps_app_id_state) and bool(apps_state.get("apps_preview")) and not apps_state.get("apps_resolved")

    add_form = ""
    # Always present and pinned to the bottom, per the design handoff --
    # inert (not tied to any form) until a match/artwork exists to add.
    # id="selfsteam-add-button" is a stable AJAX-swap target (see
    # selfsteamTabFetch/SELFSTEAM_RA_SWAP_IDS/SELFSTEAM_EM_SWAP_IDS in PAGE_TAIL)
    # -- unlike add_form this element always exists in every render_page
    # code path, so it never needs a separately-wrapped placeholder the
    # way add_form does below.
    add_button = '<button type="button" id="selfsteam-add-button" disabled style="opacity:0.45;cursor:not-allowed">Create Steam Shortcut</button>'
    # The Add form is declared standalone (no visible children) and
    # everything that belongs to it -- the button, the artwork radios,
    # the active tab's own Name field -- is associated via form="..."
    # instead of DOM nesting. It must NOT visually wrap the URL tab
    # panel's own <form action="/search">: a <form> nested inside
    # another <form> is invalid HTML, and browsers resolve that by
    # silently merging the inner form's fields/buttons into the outer
    # one -- confirmed live, this made clicking "Search" submit /add
    # (with stale data) instead of actually searching.
    if ra_ready:
        ra_edit_appid = ra_state.get("ra_edit_appid", "")
        # Same data-installing contract as the Emulators tab's own form
        # below: RetroArch and the picked core, filtered to whichever is
        # actually missing. data-ra additionally marks this form so the
        # browser-radio branch in selfsteamShowCreating cannot claim it
        # (see its own comment -- the URL tab's always-present markup
        # means a :checked browser radio exists page-wide regardless of
        # which tab is being used).
        ra_pending_installs = retroarch_cores.pending_installs(ra_console)
        add_form = f"""
<form id="{_ADD_FORM_ID}" action="/add" method="post" onsubmit="selfsteamShowCreating(this)"
      data-ra="1" data-installing="{html.escape(", ".join(ra_pending_installs))}"
      data-decompress="{"1" if _ra_needs_unpacking(ra_state) else ""}">
  <input type="hidden" name="ra_console" value="{html.escape(ra_console)}">
  <input type="hidden" name="ra_romfile" value="{html.escape(ra_state.get('ra_romfile', ''))}">
  <input type="hidden" name="ra_biosfile" value="{html.escape(ra_state.get('ra_biosfile', ''))}">
  <input type="hidden" name="ra_edit_appid" value="{html.escape(ra_edit_appid)}">
  <input type="hidden" name="ra_edit_name" value="{html.escape(ra_state.get('ra_edit_name', ''))}">
</form>
"""
        add_button_text = "Save Shortcut" if ra_edit_appid else "Create Steam Shortcut"
        add_button = f'<button type="submit" id="selfsteam-add-button" form="{_ADD_FORM_ID}">{add_button_text}</button>'
    elif em_ready:
        # onsubmit here, not onclick on the button: disabling a submit
        # button synchronously inside its own onclick can stop that same
        # click's default action (the actual form submission) from ever
        # firing, in which case the button just sits showing "Installing
        # ..." forever with no request ever having gone out. onsubmit
        # fires as part of the submission itself, so disabling there is
        # always safe -- the submission already happened by that point.
        #
        # data-installed lets selfsteamShowCreating show the generic
        # "Creating Shortcut" spinner instead of "Downloading <emulator>"
        # when the emulator's already there -- Create still blocks
        # briefly on _add_standalone_emulator_shortcut's own already-
        # installed check either way, but that's fast (a single
        # `flatpak info`), not the multi-minute-first-time-only download
        # the more specific wording is for. Checked fresh at render
        # time; /add re-checks it again for real regardless of what
        # this says.
        # Names every entry Create will install, not just the picked
        # one -- Wheel Wizard also pulls in Dolphin (see
        # standalone_emulators.install_prerequisites). Empty once they
        # are all present, which is what makes the button fall through
        # to the generic "Creating Shortcut" spinner. Checked fresh at
        # render time; /add re-checks for real regardless.
        em_pending_installs = standalone_emulators.pending_installs(em_emulator)
        em_edit_appid = em_state.get("em_edit_appid", "")
        # shadPS4-only: a .pkg romfile that hasn't been extracted yet is
        # a real, sometimes-multi-minute blocking step inside /add (see
        # standalone_emulators.extract_shadps4_pkg) -- same "give real
        # feedback for a real slow step" reasoning as data-emulator's
        # own "Downloading <emulator>" case above, just a separate flag
        # since both can apply on a shadPS4 game's very first shortcut
        # (not yet installed AND not yet extracted).
        em_pkg_extract_needed = em_emulator == "shadPS4" and standalone_emulators.shadps4_pkg_extraction_needed(em_state.get("em_romfile", ""))
        # Ryubing/Eden-only: same "give real feedback for a real slow
        # step" reasoning as em_pkg_extract_needed above -- converting a
        # picked .nsz to .nsp (standalone_emulators.convert_nsz_to_nsp)
        # is a real, sometimes-multi-minute blocking step inside /add
        # too, not just a quick file-move.
        em_nsz_convert_needed = standalone_emulators.nsz_conversion_applies(em_emulator) and standalone_emulators.nsz_conversion_needed(em_state.get("em_romfile", ""))
        add_form = f"""
<form id="{_ADD_FORM_ID}" action="/add" method="post" onsubmit="selfsteamShowCreating(this)"
      data-emulator="{html.escape(em_emulator)}"
      data-installing="{html.escape(", ".join(standalone_emulators.EMULATORS.get(n, {}).get("display_name", n) for n in em_pending_installs))}"
      data-pkg-extract="{"1" if em_pkg_extract_needed else ""}"
      data-nsz-convert="{"1" if em_nsz_convert_needed else ""}"
      data-decompress="{"1" if _em_needs_unpacking(em_state) else ""}">
  <input type="hidden" name="em_emulator" value="{html.escape(em_emulator)}">
  <input type="hidden" name="em_romfile" value="{html.escape(em_state.get('em_romfile', ''))}">
  <input type="hidden" name="em_biosfile" value="{html.escape(em_state.get('em_biosfile', ''))}">
  <input type="hidden" name="em_bios2file" value="{html.escape(em_state.get('em_bios2file', ''))}">
  <input type="hidden" name="em_bios3file" value="{html.escape(em_state.get('em_bios3file', ''))}">
  <input type="hidden" name="em_bios4file" value="{html.escape(em_state.get('em_bios4file', ''))}">
  <input type="hidden" name="em_keysfile" value="{html.escape(em_state.get('em_keysfile', ''))}">
  <input type="hidden" name="em_firmwarefile" value="{html.escape(em_state.get('em_firmwarefile', ''))}">
  <input type="hidden" name="em_dlc_paths" value="{html.escape(em_state.get('em_dlc_paths', ''))}">
  <input type="hidden" name="em_extra_paths" value="{html.escape(em_state.get('em_extra_paths', ''))}">
  <input type="hidden" name="em_edit_appid" value="{html.escape(em_edit_appid)}">
  <input type="hidden" name="em_edit_name" value="{html.escape(em_state.get('em_edit_name', ''))}">
</form>
"""
        add_button_text = "Save Shortcut" if em_edit_appid else "Create Steam Shortcut"
        add_button = f'<button type="submit" id="selfsteam-add-button" form="{_ADD_FORM_ID}">{add_button_text}</button>'
    elif apps_ready:
        # Same data-app-name/data-installed split as em_ready's own
        # data-emulator/data-installed above -- Create's own work now
        # genuinely includes a real install (via _apps_source_install in
        # _add_apps_shortcut) the first time an app's picked, so
        # selfsteamShowCreating shows "Installing <name>..." for that
        # case and the generic "Creating Shortcut" once it's already
        # installed. Checked fresh at render time (same "not trusted,
        # /add re-checks it again for real regardless" caveat em_ready's
        # own comment already has).
        apps_app_id = apps_state.get("apps_app_id", "")
        apps_already_installed = _apps_source_installed(apps_state.get("apps_source") or "flathub", apps_app_id)
        apps_edit_appid = apps_state.get("apps_edit_appid", "")
        add_form = f"""
<form id="{_ADD_FORM_ID}" action="/add" method="post" onsubmit="selfsteamShowCreating(this)"
      data-app-name="{html.escape(apps_state.get('apps_app_name') or apps_app_id)}" data-installed="{"1" if apps_already_installed else ""}">
  <input type="hidden" name="apps_app_id" value="{html.escape(apps_app_id)}">
  <input type="hidden" name="apps_source" value="{html.escape(apps_state.get('apps_source', ''))}">
  <input type="hidden" name="apps_preflight" value="{html.escape(apps_state.get('apps_preflight', ''))}">
  <input type="hidden" name="apps_edit_appid" value="{html.escape(apps_edit_appid)}">
  <input type="hidden" name="apps_edit_name" value="{html.escape(apps_state.get('apps_edit_name', ''))}">
</form>
"""
        apps_add_button_text = "Save Shortcut" if apps_edit_appid else "Create Steam Shortcut"
        add_button = f'<button type="submit" id="selfsteam-add-button" form="{_ADD_FORM_ID}">{apps_add_button_text}</button>'
    elif chosen is not None:
        couch_field = '<input type="hidden" name="couch_mode" value="1">' if couch_mode else ""
        # The Name field itself (see _url_tab_panel_html) is what
        # actually carries match_name to /add -- it's a real visible
        # input tagged form="{_ADD_FORM_ID}" so its live value (whatever
        # was typed, not just whatever the server last rendered) is
        # what's submitted, without needing to nest it inside this form.
        add_form = f"""
<form id="{_ADD_FORM_ID}" action="/add" method="post" onsubmit="selfsteamShowCreating(this)"
      data-installing="{"" if helium.installed() else helium.NAME}">
  <input type="hidden" name="query" value="{html.escape(query)}">
  <input type="hidden" name="resolved_url" value="{html.escape(resolved_url or '')}">
  <input type="hidden" name="url_edit_appid" value="{html.escape(url_edit_appid)}">
  <input type="hidden" name="url_edit_name" value="{html.escape(url_edit_name)}">
  {couch_field}
</form>
"""
        add_button_text = "Save Shortcut" if url_edit_appid else "Create Steam Shortcut"
        add_button = f'<button type="submit" id="selfsteam-add-button" form="{_ADD_FORM_ID}">{add_button_text}</button>'
    elif ra_awaiting_artwork or em_awaiting_artwork or apps_awaiting_artwork or apps_searching or url_loading:
        # Everything else (console/rom/bios, or emulator/rom/keys/
        # firmware) is already picked -- just waiting on the SGDB fetch
        # itself (see ra_ready/em_ready's own comment on why this is
        # split out from the base disabled state below), which can
        # genuinely take a few seconds on a slow connection. url_loading
        # is the URL tab's own equivalent of ra_awaiting_artwork/
        # em_awaiting_artwork -- see this function's own url_loading
        # handling below for why it needed its own two-step meta-refresh
        # to exist at all (the URL tab previously had no loading
        # feedback whatsoever, unlike RA/Emulators).
        add_button = (
            '<button type="button" id="selfsteam-add-button" disabled style="opacity:0.45;cursor:not-allowed">'
            'Searching for artwork...<span class="spinner"></span></button>'
        )

    # Reloading with the exact same state discards whatever's currently
    # typed in the Name field and re-renders its default (chosen's own
    # name) -- same "clear means revert to default" meaning the SGDB
    # search box's own clear button already has, not a literal empty
    # field (there's no way to distinguish "explicitly cleared" from
    # "never touched" without JS to track that).
    name_reset_href = f"/search?{_state_qs(query, couch_mode, ra_state, em_state, sgdb_q=sgdb_q)}&match_index={match_index}"

    left = f"""
<div class="card">
  <!-- Tab bar hidden: the kind of shortcut is picked on Home now. -->
  <div style="display:none">{_tab_bar_html(em_state)}</div>
  <div class="tab-panels">
    <div class="tab-panel tab-panel-url" id="selfsteam-url-tab-panel">
      <form action="/search" method="get" style="display:flex;flex-direction:column;gap:0.9rem;flex:1;min-height:0">
        {_ra_hidden_fields(ra_state)}
        {_ra_hidden_fields(em_state)}
        {_url_tab_panel_html(query, couch_mode, chosen, name_reset_href, ra_state, em_state)}
      </form>
    </div>
    <div class="tab-panel tab-panel-apps" id="selfsteam-apps-tab-panel">
      {_apps_tab_panel_html(apps_state, apps_hits, apps_total_pages)}
    </div>
    <div class="tab-panel tab-panel-retroarch" id="selfsteam-ra-tab-panel">
      {_retroarch_tab_panel_html(ra_state, ra_chosen)}
    </div>
    <div class="tab-panel tab-panel-emulators" id="selfsteam-em-tab-panel">
      {_emulators_tab_panel_html(em_state, em_chosen)}
    </div>
  </div>
  {add_button}
</div>
"""
    # Every flavor of middle/right is always rendered, CSS (not this
    # branching) decides which one is visible -- the tab bar itself
    # switches tabs purely client-side with no reload, so a middle/
    # right column "chosen" server-side by which flow the *last actual
    # page load* happened to be about would silently stay wrong the
    # moment someone clicked a different tab label afterward without
    # reloading. Confirmed live: that's exactly what made the SGDB
    # search field "disappear" after visiting the RetroArch tab and
    # clicking back to URL without a fresh request.
    extra_head = ""
    if ra_loading:
        # Meta-refresh, not JS: an instant response (no SGDB call yet)
        # showing spinners, immediately followed by a second request
        # that does the real (possibly slow) search -- the zero-JS way
        # to give visible feedback during a request that would
        # otherwise just leave the previous page sitting there
        # unchanged while it runs.
        refresh_url = _ra_url("/new", ra_state, ra_resolved="1")
        extra_head = f'<meta http-equiv="refresh" content="0;url={html.escape(refresh_url)}">'
        ra_middle_html = _ra_middle_column_html(ra_state, [], extra_class="middle-panel-retroarch")
        ra_right_content = _ra_loading_artwork_html()
    else:
        ra_middle_html = _ra_middle_column_html(ra_state, ra_matches or [], extra_class="middle-panel-retroarch")
        ra_right_content = _artwork_picker_html(ra_candidates_by_category, prefix="ra_")

    if em_loading:
        em_refresh_url = _em_url("/new", em_state, em_resolved="1")
        # ra_loading and em_loading are never both true at once (each
        # only triggers from that tab's own /new request), so the plain
        # "last one wins" overwrite here never actually loses one.
        extra_head = f'<meta http-equiv="refresh" content="0;url={html.escape(em_refresh_url)}">'
        em_middle_html = _em_middle_column_html(em_state, [], extra_class="middle-panel-emulators")
        em_right_content = _ra_loading_artwork_html()
    else:
        em_middle_html = _em_middle_column_html(em_state, em_matches or [], extra_class="middle-panel-emulators")
        em_right_content = _artwork_picker_html(em_candidates_by_category, prefix="em_")

    if apps_loading:
        # Same two-step meta-refresh as ra_loading/em_loading above --
        # apps_resolved="1" marks the follow-up request as the one that
        # should actually do the real work: the SGDB lookup by the
        # app's own name (never a real install here -- that only ever
        # happens later, at Create-click time, inside
        # _add_apps_shortcut).
        apps_refresh_url = _apps_url("/new", apps_state, apps_resolved="1")
        extra_head = f'<meta http-equiv="refresh" content="0;url={html.escape(apps_refresh_url)}">'
        apps_right_content = _ra_loading_artwork_html()
    else:
        apps_right_content = _artwork_picker_html(apps_candidates_by_category, prefix="apps_")
    apps_match_index_state = int(apps_state.get("apps_match_index") or 0)
    apps_middle_html = _apps_middle_column_html(apps_state, apps_matches, apps_match_index_state, extra_class="middle-panel-apps")

    if url_loading:
        # Same two-step meta-refresh trick as ra_loading/em_loading
        # above -- the URL tab previously had none of this at all, so a
        # search just sat there unchanged for however long the real
        # SGDB round-trip took, easy to mistake for the click not
        # registering (same problem RA/Emulators already had a fix
        # for). url_loading_ack marks the follow-up request as the one
        # that should actually do the real resolve+search work (see the
        # /search GET handler) -- its own absence is what triggers this
        # branch in the first place.
        refresh_url = "/search?" + _state_qs(
            query, couch_mode, ra_state, em_state,
            sgdb_q=sgdb_q, url_loading_ack="1", match_index=match_index or None,
            url_edit_appid=url_edit_appid or None, url_edit_name=url_edit_name or None,
        )
        extra_head = f'<meta http-equiv="refresh" content="0;url={html.escape(refresh_url)}">'
        middle_url = _middle_column_html(query, couch_mode, sgdb_q, [], match_index, extra_class="middle-panel-url", ra_state=ra_state, em_state=em_state)
        right_url = f'<div class="card artwork-card right-panel-url" id="selfsteam-url-right">{_ra_loading_artwork_html()}</div>'
    else:
        middle_url = _middle_column_html(query, couch_mode, sgdb_q, matches, match_index, extra_class="middle-panel-url", ra_state=ra_state, em_state=em_state)
        right_url = f'<div class="card artwork-card right-panel-url" id="selfsteam-url-right">{_artwork_picker_html(candidates_by_category)}</div>'
    right_ra = f'<div class="card artwork-card right-panel-retroarch" id="selfsteam-ra-right">{ra_right_content}</div>'
    right_em = f'<div class="card artwork-card right-panel-emulators" id="selfsteam-em-right">{em_right_content}</div>'
    right_apps = f'<div class="card artwork-card right-panel-apps" id="selfsteam-apps-right">{apps_right_content}</div>'

    # id="selfsteam-add-form-slot" is a stable AJAX-swap target even when
    # add_form itself is empty (no id of its own to grab in that case) --
    # see selfsteamTabFetch/SELFSTEAM_RA_SWAP_IDS/SELFSTEAM_EM_SWAP_IDS in
    # PAGE_TAIL, and add_button's own comment above for why that one
    # didn't need the same wrapper treatment.
    return render(f"""
<div id="selfsteam-add-form-slot">{add_form}</div>
{_tab_bar_targets_html()}
<div class="selfsteam-columns">
  <div class="selfsteam-left">{left}</div>
  <div class="selfsteam-middle">{middle_url}{ra_middle_html}{em_middle_html}{apps_middle_html}</div>
  <div class="selfsteam-right">{right_url}{right_ra}{right_em}{right_apps}</div>
</div>
""", extra_head=extra_head)


def render_login(error=None):
    error_html = f'<p style="color:#c00;margin:0">{html.escape(error)}</p>' if error else ""
    # flex:none overrides the base .card rule's flex:1 -- that's meant
    # for the 3-column workspace where a card should stretch to fill a
    # bounded row height, but here (a lone card in main's flex column,
    # with nothing else sharing the row) it just stretched this card to
    # the full page height instead of sizing to its own content --
    # "very narrow and tall" for what should just be a compact box.
    return render(f"""
<div class="card" style="width:100%;max-width:360px;margin:2rem auto;flex:none">
  <h2 style="font-size:1.5rem">Enter code</h2>
  {error_html}
  <form id="selfsteam-login-form" action="/login" method="post">
    <input type="text" name="code" id="selfsteam-login-code" required autofocus maxlength="6"
           autocomplete="off"
           style="text-transform:uppercase; text-align:center; font-size:1.6rem; letter-spacing:0.4rem">
    <label style="display:flex;align-items:center;justify-content:center;gap:0.4rem;margin-top:0.9rem;font-size:0.9rem">
      <input type="checkbox" name="remember"> Remember this device
    </label>
  </form>
  <script>
  // Second deliberate JS exception (after the dark-mode toggle), same
  // reasoning: auto-submitting on the 6th character typed has no
  // pure-HTML equivalent. Wrong code -> the page reloads with an error
  // and an empty field (server-side, see render_login's error path)
  // -- so this naturally loops until the right code goes in, no extra
  // logic needed here.
  // Sent once: Enter after the 6th character used to send it again,
  // and that second try (the code now used up) showed "Wrong code"
  // although the first had signed in.
  var selfsteamLoginSent = false;
  var selfsteamLoginForm = document.getElementById("selfsteam-login-form");
  selfsteamLoginForm.addEventListener("submit", function (e) {{
    if (selfsteamLoginSent) e.preventDefault();
    selfsteamLoginSent = true;
  }});
  document.getElementById("selfsteam-login-code").addEventListener("input", function (e) {{
    e.target.value = e.target.value.toUpperCase();
    if (e.target.value.length === 6 && !selfsteamLoginSent) {{ selfsteamLoginSent = true; selfsteamLoginForm.submit(); }}
  }});
  </script>
</div>
""", page_title=_hostname(), show_back=False)


def render_done(name, ok, error=None):
    if ok:
        body = f"""
<div class="card" style="width:100%;max-width:420px;margin:2rem auto">
  <h2 style="color:var(--success-text)">Done</h2>
  <p><strong>{html.escape(name)}</strong> added. Steam has restarted -- it should
  show up in your library now.</p>
  <a class="btn" href="/new" style="display:inline-block;text-decoration:none">Add another</a>
</div>
"""
    else:
        body = f"""
<div class="card" style="width:100%;max-width:420px;margin:2rem auto">
  <h2 style="color:#c00">Failed</h2>
  <p>Couldn't add <strong>{html.escape(name)}</strong>: {html.escape(str(error))}</p>
</div>
"""
    return render(body, page_title=_hostname())


# Shared between the request thread that kicks off a commit and the
# background thread that actually runs it -- a commit blocks on Steam
# fully stopping and restarting (steam_restart.LAUNCH_POLL_TIMEOUT alone
# allows up to 150s), which used to mean the "Save changes and restart
# Steam" form's own POST just hung with a blank/spinning tab for that
# whole stretch. Running it in a background thread and polling this
# instead lets /commit redirect to /restarting immediately, which is
# what actually shows something (big "Restarting Steam..." text) for
# the duration instead of nothing.
_commit_status = {"running": False, "done": False, "ok": None, "label": "", "error": None}
_commit_status_lock = threading.Lock()

# What Create is doing right this second, for the button to show while
# its own POST is still blocked. Same shape as _commit_status above and
# polled the same way -- a first Wheel Wizard shortcut fetches two
# Flatpaks one after the other, and naming both at once ("Downloading
# Dolphin, Wheel Wizard") says nothing about which is actually running.
# Safe to read from another thread mid-POST because the server is a
# ThreadingHTTPServer, so the poll is handled on its own thread.
_install_status = {"step": ""}
_install_status_lock = threading.Lock()


def _set_install_step(step):
    with _install_status_lock:
        _install_status["step"] = step


def _em_display_name(name):
    return standalone_emulators.EMULATORS.get(name, {}).get("display_name", name)


def _as_nsp(path):
    """A Switch update or DLC as an emulator can load it: a .nsz
    (compressed) is converted to .nsp first, as the game itself already
    is at launch. Ryubing and Eden cannot read .nsz, and an update they
    cannot read stops the game from starting at all ("Couldn't find any
    application", ResultFsPathNotFound).
    Left as it is when conversion is not possible (no keys yet)."""
    if path and path.lower().endswith(".nsz"):
        return standalone_emulators.convert_nsz_to_nsp(path) or path
    return path


def _is_upload(path):
    """In SelfSteam's uploads folder, or the one it used under its old name."""
    return bool(path) and any(os.path.realpath(path).startswith(os.path.join(os.path.realpath(d), ""))
                              for d in (_RA_UPLOAD_DIR, _OLD_UPLOAD_DIR))


def _extras_manifest(romfile):
    return romfile + ".selfsteam-extras.json"


def _note_uploaded_extras(romfile, written, originals):
    """Companion files copied beside an uploaded ROM are noted beside it,
    so removing the shortcut with its files takes them too; their
    uploaded originals are not needed once copied."""
    if _is_upload(romfile):
        try:
            with open(_extras_manifest(romfile), "w") as f:
                json.dump(written, f)
        except OSError:
            pass
    for path in originals:
        if _is_upload(path) and path not in written and os.path.isfile(path):
            os.remove(path)


def _uploaded_files_of(shortcut):
    """Everything uploaded that belongs to this shortcut besides its ROM:
    companion files noted beside an uploaded ROM, and DLC and updates
    still registered for it that were uploaded. Looked up while the
    shortcut still exists."""
    found = []
    romfile = shortcut.get("ra_romfile") or shortcut.get("em_romfile")
    if romfile and _is_upload(romfile):
        try:
            with open(_extras_manifest(romfile)) as f:
                found += [p for p in json.load(f) if _is_upload(p)]
        except (OSError, ValueError):
            pass
        found.append(_extras_manifest(romfile))
    emulator = shortcut.get("em_emulator")
    if romfile and emulator in _DLC_UPDATE_EMULATORS:
        try:
            seeded = _em_dlc_seed_state({"em_emulator": emulator, "em_romfile": os.path.relpath(romfile, _RA_ROOT)})
            for rel in _em_dlc_paths_list(seeded):
                path = _ra_safe_join(rel)
                if path and _is_upload(path):
                    found.append(path)
        except Exception:  # noqa: BLE001 -- nothing found means nothing extra deleted
            pass
    return found


def _same_shortcut(a, b):
    """Two Steam accounts can each have a shortcut with the same appid."""
    return str(a.get("appid")) == str(b.get("appid")) and a.get("user_id") == b.get("user_id")


def _used_by_other_account(path):
    """Whether a shortcut of another Steam account on this device runs this file."""
    me = create_webapp.current_user_id()
    return any(s["user_id"] != me and path in (s.get("ra_romfile"), s.get("em_romfile"))
               for s in create_webapp.list_gridge_shortcuts())


def _remove_recomp_files(appid):
    """A recomp shortcut's removal takes the recomp's own folder (its
    release, unpacked or extracted games and setup output) and anything
    uploaded for it. Files picked from the user's own folders stay."""
    shortcuts = create_webapp.list_gridge_shortcuts()
    me = next((s for s in shortcuts if str(s.get("appid")) == str(appid)), None)
    if not me or not me.get("recomp"):
        return
    m = re.search(r"/selfsteam/recomps/([^/]+)", me.get("exe") or "")
    if not m:
        return
    rid = m.group(1)
    if any(not _same_shortcut(s, me) and f"/selfsteam/recomps/{rid}/" in (s.get("exe") or "") for s in shortcuts):
        return  # another shortcut still runs it
    recomp_manual.uninstall(recomps.install_dir({"id": rid}))
    for folder in (os.path.join(_HOME_DIR, ".local", "share", "selfsteam", "recomps", rid),
                   os.path.join(_HOME_DIR, ".local", "share", "selfsteam", "recomps", ".unpacked", rid),
                   os.path.join(_RA_UPLOAD_DIR, "recomps", rid)):
        if os.path.isdir(folder):
            shutil.rmtree(folder, ignore_errors=True)


def _apps_source_uninstall(source, app_id):
    if source == "appimage":
        appimage_apps.uninstall(app_id)
    else:
        standalone_emulators.uninstall_flathub_app_id(app_id)


# ---- what a shortcut runs on, removed with its last shortcut ----

def _runner_keys(s):
    """The emulators, RetroArch core and browser a shortcut runs on, as
    Updates keys. Apps and recomps are not runners: the Apps tab asks about
    its own app, and a recomp is the game itself."""
    key = _update_key_for_shortcut(s, set())
    if not key:
        return []
    kind, _, rest = key.partition(":")
    flatpak_emulators = {e["app_id"]: n for n, e in standalone_emulators.EMULATORS.items() if e["install_type"] == "flathub"}
    if kind == "flatpak" and rest not in flatpak_emulators:
        return []
    keys = [key]
    if kind == "core":
        keys.append(f"flatpak:{retroarch_cores.RETROARCH_APP_ID}")
    if s.get("em_emulator") == standalone_emulators.WHEEL_WIZARD_NAME:
        keys.append(f"flatpak:{standalone_emulators.EMULATORS['Dolphin']['app_id']}")
    return keys


def _runner_installed(key):
    kind, _, rest = key.partition(":")
    if kind == "flatpak":
        return standalone_emulators.flathub_app_id_scope(rest) == "user"
    if kind == "emulator":
        return standalone_emulators.installed(rest)
    if kind == "core":
        return os.path.isfile(os.path.join(retroarch_cores._cores_dir(), f"{rest}_libretro.so"))
    return key == "helium" and helium.installed()


def _runner_label(key):
    kind, _, rest = key.partition(":")
    if kind == "core":
        return f"{retroarch_cores.core_name(rest)} core"
    if key == "helium":
        return helium.NAME
    if key == f"flatpak:{retroarch_cores.RETROARCH_APP_ID}":
        return "RetroArch"
    if kind == "flatpak":
        rest = next((n for n, e in standalone_emulators.EMULATORS.items() if e.get("app_id") == rest), rest)
    return standalone_emulators.EMULATORS.get(rest, {}).get("display_name", rest)


def _freed_runners(shortcuts, removing):
    """Runners left with no shortcut once the appids in removing are gone
    from the signed-in account, that SelfSteam can remove (Flatpaks only from the user installation)."""
    removing = {str(a) for a in removing}
    me = create_webapp.current_user_id()

    def goes(s):
        return str(s.get("appid")) in removing and s.get("user_id") == me
    used = {k for s in shortcuts if not goes(s) for k in _runner_keys(s)}
    freed = {k for s in shortcuts if goes(s) for k in _runner_keys(s)} - used
    return sorted((k for k in freed if _runner_installed(k)), key=lambda k: (k.startswith("flatpak:org.libretro"), k))


def _remove_runner(key):
    """The program only: settings, saves and Helium's profile stay."""
    kind, _, rest = key.partition(":")
    if kind == "flatpak":
        standalone_emulators.uninstall_flathub_app_id(rest)  # flatpak keeps ~/.var/app/<id>
    elif kind == "emulator":
        path = standalone_emulators.binary_path(rest)
        folder = os.path.dirname(path)
        for f in (path, path + ".backup"):
            if os.path.isfile(f):
                os.remove(f)
        release_files.forget(path)
        if os.path.isdir(folder) and not os.listdir(folder):
            os.rmdir(folder)
    elif kind == "core":
        os.remove(os.path.join(retroarch_cores._cores_dir(), f"{rest}_libretro.so"))
    elif key == "helium":
        helium.uninstall()
    updater.forget(key)


def _freed_note_html(shortcut):
    """The confirm page's line on what goes with this shortcut."""
    pending = {str(i.get("appid")) for i in pending_queue.all_items() if i.get("type") == "remove"}
    freed = _freed_runners(create_webapp.list_gridge_shortcuts(), pending | {str(shortcut["appid"])})
    if not freed:
        return ""
    names = [html.escape(_runner_label(k)) for k in freed]
    names = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " and " + names[-1]
    return (f'<div class="freed-note"><strong>{names} will be removed too</strong>, as no other shortcut uses '
            f'{"it" if len(freed) == 1 else "them"}. Settings and saves stay, so adding a game for '
            f'{"it" if len(freed) == 1 else "them"} again picks up where you left off.</div>')


def _app_launched_by(text, source, app_id):
    """Whether a shortcut's launch command runs this app."""
    wanted = appimage_apps.binary_path(app_id) if source == "appimage" else app_id
    return re.search(rf"(?<![\w.-]){re.escape(wanted)}(?![\w.-])", text or "") is not None


def _app_of_shortcut(shortcut):
    """(source, app_id, removable, others) for an Apps-tab shortcut whose
    app is still installed, else None. removable is False for a
    system-wide one, others counts the other shortcuts running it."""
    app_id = (shortcut or {}).get("apps_app_id")
    source = (shortcut or {}).get("apps_source") or "flathub"
    if not app_id or app_id == _SELFSTEAM_APP_ID or not _apps_source_installed(source, app_id):
        return None
    removable = source == "appimage" or standalone_emulators.flathub_app_id_scope(app_id) == "user"
    others = sum(1 for s in create_webapp.list_gridge_shortcuts()
                 if not _same_shortcut(s, shortcut)
                 and _app_launched_by(s.get("launch_options"), source, app_id))
    return source, app_id, removable, others


def _run_commit_in_background(items, label):
    def apply():
        removing = {str(i["appid"]) for i in items if i.get("type") == "remove"}
        runners = set()
        if removing:
            before = create_webapp.list_gridge_shortcuts()
            runners = {k for sc in before if str(sc.get("appid")) in removing for k in _runner_keys(sc)}
        for item in items:
            if item.get("type") == "remove":
                if item.get("recomp_files"):
                    _remove_recomp_files(item["appid"])
                create_webapp.remove_gridge_shortcut(item["appid"])
                # Unless the same app was added again in this same batch.
                if item.get("uninstall") and not any(
                        _app_launched_by(" ".join(i.get("launch_args") or []), *item["uninstall"]) for i in items):
                    try:
                        _apps_source_uninstall(*item["uninstall"])
                    except (RuntimeError, OSError) as e:  # already gone, say: the shortcut still goes
                        print(f"Uninstall failed: {e}")
                romfile = item.get("romfile")
                if romfile and _used_by_other_account(romfile):
                    continue  # the game is theirs too: only this shortcut goes
                if romfile and os.path.isfile(romfile):
                    os.remove(romfile)
                for extra in item.get("extra_files") or []:
                    if _is_upload(extra) and os.path.isfile(extra):
                        os.remove(extra)
                # A ROM unpacked to SelfSteam's own folder, because its
                # archive sat on a drive that could not be written: take
                # the rest of what that archive unpacked to as well.
                unpacked = _unpacked_folder_of(romfile)
                if unpacked and os.path.isdir(unpacked):
                    shutil.rmtree(unpacked, ignore_errors=True)
                shadps4_base_title_id = item.get("shadps4_base_title_id")
                if shadps4_base_title_id:
                    standalone_emulators.reset_shadps4_game_data(
                        standalone_emulators.EMULATORS["shadPS4"], shadps4_base_title_id,
                    )
            elif item.get("type") == "launch_options":
                create_webapp.set_launch_options(item["appid"], item["launch_options"])
            elif item.get("type") == "add_custom":
                appid = create_webapp.register_custom_shortcut(
                    item["name"], item["target"], item["start_dir"], item["launch_options"], item["asset_paths"],
                )
                if item.get("compat_tool"):
                    create_webapp.set_compat_tool(appid, item["compat_tool"])
            else:
                create_webapp.register_steam_shortcut(
                    item["name"], item["url"], item["asset_paths"],
                    couch_mode=item["couch_mode"],
                    launch_args=item.get("launch_args"),
                    steam_input_enabled=item.get("steam_input_enabled"),
                )
        # Whatever the removed shortcuts ran on and nothing left uses,
        # shortcuts added in this same batch included.
        if runners:
            after = create_webapp.list_gridge_shortcuts()
            used = {k for sc in after for k in _runner_keys(sc)}
            for key in sorted(runners - used, key=lambda k: k.startswith("flatpak:org.libretro")):
                if _runner_installed(key):
                    try:
                        _remove_runner(key)
                    except (RuntimeError, OSError) as e:  # the shortcuts still go
                        print(f"Removing {key} failed: {e}")

    try:
        maintenance.run_with_steam_stopped(apply, message=f"Applying {label}…")
        if any(i.get("type") == "remove" for i in items):
            standalone_emulators.remove_unused_runtimes_in_background()
        pending_queue.clear()
        with _commit_status_lock:
            _commit_status.update(running=False, done=True, ok=True, error=None)
    except Exception as e:  # noqa: BLE001 -- surfaced to the polling page, not swallowed
        with _commit_status_lock:
            _commit_status.update(running=False, done=True, ok=False, error=str(e))


def render_restarting():
    # Big, minimal, on purpose -- this is what actually fills the gap
    # that used to be a blank/spinning tab for up to ~150s (Steam's own
    # stop+relaunch cycle, see steam_restart.LAUNCH_POLL_TIMEOUT). Polls
    # /commit/status every second; redirects to / the moment Steam is
    # confirmed back up (done && ok), or swaps in the error text in
    # place if the commit itself failed (done && !ok) rather than
    # bouncing anywhere.
    body = """
<div id="selfsteam-restarting-view" style="width:100%;height:70vh;display:flex;flex-direction:column;align-items:center;justify-content:center;text-align:center;gap:1rem">
  <div style="font-size:3rem;font-weight:700">Restarting Steam&hellip;</div>
</div>
<script>
(function poll() {
  fetch("/commit/status").then(function (r) { return r.json(); }).then(function (s) {
    if (s.done && s.ok) {
      window.location.href = "/";
      return;
    }
    if (s.done && !s.ok) {
      var view = document.getElementById("selfsteam-restarting-view");
      view.innerHTML =
        '<div style="font-size:2rem;font-weight:700;color:#c00">Something went wrong</div>'
        + '<div id="selfsteam-restarting-error" style="color:var(--text-dim);font-size:1.1rem"></div>'
        + '<a class="btn" href="/" style="display:inline-block;text-decoration:none;margin-top:1rem">Back to shortcuts</a>';
      // textContent, not innerHTML -- s.error is a raw exception
      // message from the server, not markup to trust.
      document.getElementById("selfsteam-restarting-error").textContent = s.error || "Unknown error";
      return;
    }
    setTimeout(poll, 1000);
  }).catch(function () { setTimeout(poll, 1000); });
})();
</script>
"""
    return render(body, page_title=_hostname(), show_back=False)


def render_pending():
    items = pending_queue.all_items()
    if not items:
        body = """
<div class="card" style="width:100%;max-width:800px;margin:2rem auto">
  <h2>No changes queued</h2>
  <p style="color:var(--text-dim)">Add a shortcut and it'll show up here, staged until you
  save changes and restart SteamOS.</p>
</div>
"""
        return render(body, page_title=_hostname())
    rows = []
    for i, item in enumerate(items):
        is_removal = item.get("type") == "remove"
        action_label = "Removing" if is_removal else ("Changing" if item.get("type") == "launch_options" else "Adding")
        # item["url"] is None for RetroArch/launch_args-based items (no
        # URL at all) -- html.escape(None) raises, which previously
        # killed the /pending request thread with no response sent at
        # all ("clicking the queue counter does nothing").
        detail = "" if is_removal or not item.get("url") else f'<div style="color:var(--text-dim);font-size:0.85rem">{html.escape(item["url"])}</div>'
        rows.append(f"""
<div class="card" style="width:100%;max-width:800px;margin:0 auto;flex-direction:row;align-items:center;justify-content:space-between">
  <div>
    <span style="color:var(--text-dim);font-size:0.8rem;text-transform:uppercase">{action_label}</span>
    <div><strong>{html.escape(item['name'])}</strong></div>
    {detail}
  </div>
  <form action="/pending/remove" method="post" style="margin:0">
    <input type="hidden" name="index" value="{i}">
    <button type="submit" class="secondary" style="width:auto;padding:0.5rem 1rem">Cancel</button>
  </form>
</div>""")
    body = f"""
<div style="width:100%;max-width:800px;margin:2rem auto;display:flex;flex-direction:column;gap:1rem">
  <h2>{len(items)} change{"s" if len(items) != 1 else ""} queued</h2>
  {"".join(rows)}
</div>
"""
    return render(body, page_title=_hostname())


_UPDATE_GROUPS = ("Emulators", "RetroArch", "Recomps and decomps", "Apps", "Browser", "SelfSteam")


def _update_key_for_shortcut(s, known):
    """Which Updates item a shortcut runs on, or None."""
    exe = (s.get("exe") or "").strip().strip('"')
    root = recomps.RECOMPS_DIR + os.sep
    if exe.startswith(root):
        return f"recomp:{exe[len(root):].partition(os.sep)[0]}"
    if s.get("em_emulator"):
        entry = standalone_emulators.EMULATORS.get(s["em_emulator"]) or {}
        if entry.get("install_type") == "flathub":
            return f"flatpak:{entry['app_id']}"
        return f"emulator:{s['em_emulator']}"
    if s.get("ra_console"):
        try:
            tokens = shlex.split(s.get("launch_options") or "")
            core = os.path.basename(tokens[tokens.index("-L") + 1])
        except (ValueError, IndexError):
            return None
        return f"core:{core.removesuffix('_libretro.so')}"
    if s.get("url"):
        return "helium"
    if s.get("apps_app_id"):
        for kind in ("bundle", "appimage", "flatpak"):
            if f"{kind}:{s['apps_app_id']}" in known:
                return f"{kind}:{s['apps_app_id']}"
    return None


_RETROARCH_ICON = f"https://dl.flathub.org/repo/appstream/x86_64/icons/128x128/{retroarch_cores.RETROARCH_APP_ID}.png"


def _update_badge(key):
    kind, _, rest = key.partition(":")
    if kind == "emulator":
        return standalone_emulators.package_label(rest) if rest in standalone_emulators.EMULATORS else ""
    if kind == "appimage" and rest in appimage_apps.APPS:
        return appimage_apps.package(rest)
    return {"flatpak": "Flathub", "bundle": "Flatpak", "appimage": "AppImage", "helium": "AppImage",
            "core": "Core"}.get(kind, "")


def _newer_label(item):
    """The new version, or "new build" when its number is not higher:
    Flathub sometimes lists a new build under a lower version (Wheel
    Wizard 2.6.9 offered as 2.6.4)."""
    def nums(v):
        return [int(n) for n in re.findall(r"\d+", v or "")]
    new, now = item["available"], item.get("installed") or ""
    if nums(new) and nums(now) and nums(new) <= nums(now):
        return "new build"
    return new


_UPDATE_ICONS = {updater.SELFSTEAM_KEY: "/vendor/selfsteam-logo.svg", "preflight": "/vendor/favicon.png"}


def _updates_item_html(item, games, status, subs=""):
    key = html.escape(item["key"], quote=True)
    src = _RETROARCH_ICON if item["key"].startswith("core:") else _UPDATE_ICONS.get(item["key"], item.get("icon"))
    icon = (f'<img class="upd-icon" src="{html.escape(src, quote=True)}" alt="" loading="lazy" '
            f'onerror="this.style.visibility=\'hidden\'">' if src else '<span class="upd-icon"></span>')
    badge = _update_badge(item["key"])
    badge = f'<span class="upd-badge">{badge}</span>' if badge else ""
    now = html.escape(item.get("installed") or ("Older version" if item.get("available") else "Up to date"))
    button = note = ""
    if status["running"] and status["key"] == item["key"]:
        version = f'{now} <span class="upd-new">updating&hellip;</span>'
    elif item.get("available"):
        version = f'{now} <span class="upd-new">&rarr; {html.escape(_newer_label(item))}</span>'
        if item.get("blocked"):
            rid = item["key"].partition(":")[2]
            query = {"rd_console": (recomps.find(rid) or {}).get("origin") or "", "rd_game": rid}
            if games:  # opened like its Edit button: the game's files already picked
                query.update(rd_edit_appid=str(games[0]["appid"]), rd_edit_name=games[0]["name"])
            href = html.escape("/recomps?" + urllib.parse.urlencode(query), quote=True)
            note = f'<a class="upd-note" href="{href}">Needs to be recompiled again for update</a>'
        else:
            busy = " disabled" if status["running"] else ""
            button = f'<button type="button" class="upd-btn" data-do="update" data-key="{key}"{busy}>Update</button>'
    else:
        version = now
    if item.get("error"):
        note += f'<div class="upd-note bad">{html.escape(item["error"])}</div>'
    kids = "".join(
        f'<li>{"<img src=/grid-icon/" + str(g["appid"]) + " alt loading=lazy onerror=this.style.visibility=&quot;hidden&quot;>" if g.get("appid") is not None else "<span></span>"}'
        f'<span>{html.escape(g["name"])}</span></li>' for g in games)
    kids = (f'<div class="upd-subs">{subs}</div>' if subs else "") + (f'<ul class="upd-games">{kids}</ul>' if kids else "")
    return (f'<div class="upd-item"><div class="upd-row">{icon}<div class="upd-text">'
            f'<div class="upd-name">{html.escape(item["name"])}{badge}</div><div class="upd-ver">{version}</div>{note}</div>'
            f'{button}</div>{kids}</div>')


def _updates_list_html():
    """The sidebar's contents: everything that changes while updates run."""
    items, checked, error = updater.items()
    status = updater.status()
    known = {i["key"] for i in items}
    games = {}
    for s in updater._shortcuts():
        k = _update_key_for_shortcut(s, known)
        if k in known:
            games.setdefault(k, []).append(s)
    n = sum(1 for i in items if updater._can_update(i))
    if status["running"]:
        line = html.escape(status["step"]) + "&hellip;"
    elif error:
        line = f'<span class="bad">{html.escape(error)}</span>'
    elif checked:
        line = f'Checked {time.strftime("%d %b, %H:%M", time.localtime(checked))}'
    else:
        line = "Not checked yet"
    none = " disabled" if status["running"] or not n else ""
    def order(rows):
        return sorted(rows, key=lambda i: (not i.get("available"), i["name"].lower()))

    def parent_of(i):
        if i["key"].startswith("core:"):
            return f"flatpak:{retroarch_cores.RETROARCH_APP_ID}"
        if i["key"] == "preflight":
            return updater.SELFSTEAM_KEY
        if i["key"] == dolphin:
            return wheel_wizard
        return None

    # Wheel Wizard plays Mario Kart Retro Rewind in the real Dolphin: that
    # is listed under it, with the game under Dolphin like any other of its.
    wheel_wizard, dolphin = (f"flatpak:{standalone_emulators.EMULATORS[n]['app_id']}"
                             for n in (standalone_emulators.WHEEL_WIZARD_NAME, "Dolphin"))
    if wheel_wizard in known and dolphin in known:
        games[dolphin] = games.pop(wheel_wizard, []) + games.get(dolphin, [])
    children = {}
    for i in items:
        if parent_of(i) in known:
            children.setdefault(parent_of(i), []).append(i)
    groups = ""
    for group in _UPDATE_GROUPS:
        mine = order(i for i in items if i["group"] == group and parent_of(i) not in known)
        if mine:
            groups += f'<h3 class="upd-group">{group}</h3>' + "".join(
                _updates_item_html(i, [] if group == "Apps" else games.get(i["key"], []), status,
                                   "".join(_updates_item_html(c, games.get(c["key"], []), status)
                                           for c in order(children.get(i["key"], []))))
                for i in mine)
    busy = " disabled" if status["running"] else ""
    return (f'<div class="upd-actions"><button type="button" data-do="all"{none}>Update all{f" ({n})" if n else ""}</button>'
            f'<button type="button" class="secondary" data-do="check"{busy}>Check for updates</button></div>'
            f'<div class="upd-status">{line}</div>{groups}')


def _updates_flap_label():
    if updater.status()["running"]:
        return 'Updating<span class="upd-dots"></span>'
    n = updater.waiting()
    return f'Updates<span class="upd-count">{n}</span>' if n else "Updates"


_UPDATES_JS = """<script>
(function () {
  var panel = document.getElementById("upd-panel"), list = document.getElementById("selfsteam-updates");
  var flap = document.getElementById("upd-flap"), timer = null;
  function show(s) {
    if (list.dataset.html !== s.html) { list.innerHTML = s.html; list.dataset.html = s.html; }
    flap.querySelector(".upd-flap-text").innerHTML = s.flap;
    flap.classList.toggle("busy", s.running);
    clearTimeout(timer);
    if (s.running) timer = setTimeout(poll, 1500);
  }
  function poll(opening) {
    fetch("/updates/status" + (opening ? "?open=1" : "")).then(function (r) { return r.json(); }).then(show)
      .catch(function () { timer = setTimeout(poll, 3000); });
  }
  function send(what, key, on) {
    fetch("/updates/do", {method: "POST", body: new URLSearchParams({what: what, key: key || "", on: on ? "1" : ""})})
      .then(function (r) { return r.json(); }).then(show).catch(poll);
  }
  function open(on) {
    document.body.classList.toggle("upd-open", on);
    panel.setAttribute("aria-hidden", on ? "false" : "true");
    if (on) { poll(true); var f = panel.querySelector("input,button:not([disabled])"); if (f) f.focus(); }
    else flap.focus();
  }
  flap.addEventListener("click", function () { open(!document.body.classList.contains("upd-open")); });
  document.getElementById("upd-shade").addEventListener("click", function () { open(false); });
  document.addEventListener("keydown", function (e) {
    if (e.key === "Escape" && document.body.classList.contains("upd-open")) open(false);
  });
  panel.addEventListener("click", function (e) {
    var b = e.target.closest("button[data-do]");
    if (b) { b.disabled = true; send(b.dataset.do, b.dataset.key); }
  });
  document.getElementById("selfsteam-updates-auto").addEventListener("change", function (e) {
    send("auto", "", e.target.checked);
  });
  if (location.hash === "#updates") open(true);
  else if (flap.classList.contains("busy")) poll();
})();
</script>"""


def _updates_flap_html():
    """Home's Updates flap on the right edge and the sidebar it opens over the page."""
    checked = " checked" if config.get_auto_updates() else ""
    busy = " busy" if updater.status()["running"] else ""
    return f"""
<button type="button" id="upd-flap" class="upd-flap{busy}" aria-controls="upd-panel"><span class="upd-flap-text">{_updates_flap_label()}</span></button>
<div id="upd-shade" class="upd-shade"></div>
<aside id="upd-panel" class="upd-panel" aria-hidden="true" aria-label="Updates">
  <label class="upd-auto"><input type="checkbox" id="selfsteam-updates-auto" autocomplete="off"{checked}>
    <span>Update automatically<small>Once a day, when no game is running</small></span></label>
  <div id="selfsteam-updates">{_updates_list_html()}</div>
</aside>
{_UPDATES_JS}"""


def _updates_status(opening=False):
    if opening:
        _, checked, _ = updater.items()
        if not updater.status()["running"] and time.time() - (checked or 0) > 3600:
            updater.check_now()
    status = updater.status()
    return {"running": status["running"], "html": _updates_list_html(), "flap": _updates_flap_label()}


def _handle_updates(params):
    what, key, on = ((params.get(k) or [""])[0] for k in ("what", "key", "on"))
    if what == "auto":
        config.set_auto_updates(on == "1")
    elif what == "all":
        updater.update_now()
    elif what == "check":
        updater.check_now()
    elif what == "update" and key in {i["key"] for i in updater.items()[0]}:
        updater.update_now([key])
    return _updates_status()


def render_settings(error=None):
    has_key = sgdb.has_api_key()
    current_key = config.get_sgdb_api_key() or ""
    status_html = (
        '<p style="color:var(--success-text);text-align:center">&#10003; A key is currently configured and verified.</p>'
        if has_key else
        '<p style="color:#8a6d1a;text-align:center">&#9888; No key configured yet -- shortcuts can still be '
        'added without artwork, but SGDB search/matching won\'t work until one is set.</p>'
    )
    error_html = f'<p style="color:#c00;text-align:center">{html.escape(error)}</p>' if error else ""
    return render(f"""
<div class="card" style="width:100%;max-width:480px;margin:2rem auto;flex:none">
  {status_html}
  {error_html}
  <form action="/key" method="post" style="display:flex;flex-direction:column;gap:0.9rem">
    <div class="field-group">
      <label class="field-label" for="selfsteam-sgdb-key">SteamGridDB API key</label>
      <div class="field-with-clear">
        <input type="text" name="sgdb_api_key" id="selfsteam-sgdb-key" value="{html.escape(current_key)}"
               placeholder="Paste your key here" autocomplete="off">
        <button type="submit" formaction="/key/remove" formnovalidate class="field-clear-btn" title="Remove key">&#10005;</button>
      </div>
      <a href="https://www.steamgriddb.com/profile/preferences/api" target="_blank" rel="noopener" style="font-size:0.85rem">Get a free key at steamgriddb.com</a>
    </div>
    <button type="submit">Save</button>
  </form>
</div>
<div class="card" style="width:100%;max-width:480px;margin:0 auto 2rem;flex:none">
  <p style="text-align:center;color:var(--text-dim);margin-top:0">
    Sign out from server every device that checked "Remember this
    device" at login.
  </p>
  <form action="/key/forget-devices" method="post">
    <button type="submit" class="secondary" style="width:100%">Forget all remembered devices</button>
  </form>
</div>
<div style="width:100%;max-width:480px;margin:0 auto;text-align:right;font-size:0.75rem;color:var(--text-dim)">
  {f"SelfSteam v{html.escape(version)}" if (version := _selfsteam_version()) else ""}
</div>
""", page_title=_hostname())


def _resolve_matches(query, resolved, sgdb_q=None):
    """SGDB matches for a resolved query, falling back to a single
    synthetic match (id=None, no artwork step -- see _fetch_candidates's
    own id=None guard) whenever there's no real match to offer: no SGDB
    key configured, or a real search that came back with zero results
    (a valid URL/service with nothing on SGDB, e.g. a niche site).
    Either way a resolved URL must always be addable -- previously an
    empty real search left the caller with chosen=None and a disabled
    Add button, and before that, sgdb.search()/get_game() with no key
    at all raised straight through uncaught here, silently killing the
    request thread with no response sent at all ("the page didn't
    respond")."""
    name = resolved.name or create_webapp.clean_shortcut_name(query)
    if not sgdb.has_api_key():
        return [{"id": None, "name": name}]
    # Lowercased -- keeps what's actually sent to SGDB's search matching
    # what the search box displays (_display_name/_ra_display_term), so
    # the box is a true record of the term that produced these results.
    if sgdb_q:
        matches = sgdb.search(sgdb_q.lower())
    elif resolved.sgdb_id is not None:
        matches = [sgdb.get_game(resolved.sgdb_id)]
    else:
        matches = sgdb.search(name.lower())
    return matches or [{"id": None, "name": name}]


def _poster_hover(shortcut):
    """What a poster shows under the mouse: the game file and what runs
    it, a site's address, an app's Flatpak id or AppImage, or the program."""
    em = shortcut.get("em_emulator")
    if shortcut.get("ra_romfile"):
        return f'{shortcut["ra_romfile"]} - RetroArch Flatpak'
    if em and shortcut.get("em_romfile"):
        entry = standalone_emulators.EMULATORS.get(em) or {}
        package = "Flatpak" if entry.get("install_type") == "flathub" else (
            "AppImage" if (standalone_emulators.binary_path(em) or "").lower().endswith(".appimage") else "")
        return f'{shortcut["em_romfile"]} - {_em_display_name(em)} {package}'.strip()
    if shortcut.get("url"):
        return shortcut["url"]
    if shortcut.get("apps_app_id"):
        if shortcut.get("apps_source") == "appimage":
            return appimage_apps.binary_path(shortcut["apps_app_id"])
        return shortcut["apps_app_id"]
    exe = (shortcut.get("exe") or "").strip().strip('"')
    options = (shortcut.get("launch_options") or "").strip()
    if os.path.basename(exe) == "flatpak":  # a Flatpak added in Steam: its id
        return next((t.strip('"') for t in options.split() if re.fullmatch(r'"?[A-Za-z][\w-]*(\.[\w-]+){2,}"?', t)), exe)
    if os.path.basename(exe) == "launch.sh":  # the real program is in its launch options
        return options
    return exe


def _poster_card_html(shortcut, pending_removal_appids, design="a", sole_users=frozenset()):
    appid = shortcut["appid"]
    name = shortcut["name"]
    grid_source = create_webapp.find_grid_image_for_appid(appid) if appid is not None else None
    has_artwork = grid_source is not None
    if has_artwork:
        # ?v=<source mtime> -- lets the browser cache the thumbnail
        # aggressively (see _serve_grid_image's own long max-age) while
        # still fetching a fresh one the moment the real artwork actually
        # changes (re-picking on Edit), since that's a different URL
        # rather than the same one now pointing at different bytes.
        cache_bust = int(os.path.getmtime(grid_source))
        art_html = f'<img class="poster-art" src="/grid-image/{appid}?v={cache_bust}" loading="lazy" alt="{html.escape(name)}">'
    else:
        # No grid image on disk -- rather than a broken <img> or a blank
        # panel, show the shortcut's own name so the poster still reads
        # as *that* shortcut instead of an empty tile.
        art_html = f'<div class="poster-art poster-art-noimg"><span>{html.escape(name)}</span></div>'
    # Reuses the exact same entry point real shortcut creation goes
    # through for whichever tab actually made it -- /search for a URL
    # tab shortcut, /new#tab-retroarch (with its console+romfile) for a
    # RetroArch one, /new#tab-emulators (with its emulator+romfile) for
    # a standalone-emulator one -- so Edit always lands back on the
    # right tab, pre-populated, instead of always dumping every
    # shortcut into the URL tab regardless of how it was really
    # created. Searching by the
    # shortcut's own already-known URL/ROM runs SGDB matching
    # immediately (no re-typing), and picking new artwork or editing the
    # Name field there and hitting Create Steam Shortcut replaces this
    # shortcut in place rather than duplicating it: add_shortcut's own
    # appid is deterministic from exe+name, and it already dedups any
    # existing entry with the same name before writing. One "Edit" icon,
    # not separate name/artwork ones -- both would point at this exact
    # same page anyway.
    if shortcut.get("ra_console"):
        # ra_romfile state is a path *relative* to _RA_ROOT (see
        # _ra_safe_join/_ra_list_rows), but LaunchOptions stores the
        # absolute path RetroArch actually needs -- feeding the absolute
        # path back in as-is would double-join against _RA_ROOT inside
        # _ra_safe_join and resolve to a bogus, always-missing path.
        romfile_rel = os.path.relpath(shortcut["ra_romfile"], _RA_ROOT)
        edit_href = _ra_url("/new", {
            "ra_console": shortcut["ra_console"],
            "ra_romfile": romfile_rel,
            "ra_overscan_off": "" if ra_overscan.is_enabled(shortcut["ra_romfile"]) else "1",
            # See _RA_STATE_KEYS' own comment on ra_edit_appid/
            # ra_edit_name -- carries this shortcut's current identity
            # forward so the Add form knows it's editing (swap the
            # button to "Save Shortcut") and can clean up the old entry
            # itself if the Name field changes before submitting.
            "ra_edit_appid": str(appid), "ra_edit_name": name,
        })
    elif shortcut.get("em_emulator"):
        # Same relative-vs-absolute reasoning as ra_romfile above.
        romfile_rel = os.path.relpath(shortcut["em_romfile"], _RA_ROOT)
        edit_href = _em_url("/new", {
            "em_emulator": shortcut["em_emulator"],
            **({"em_next": "1", "em_install_source": "nextendo"}
               if shortcut["em_emulator"] in standalone_emulators.NEXT_EMULATORS else {}),
            "em_romfile": romfile_rel,
            "em_preflight": "1" if shortcut.get("em_preflight") else "",
            "em_edit_appid": str(appid), "em_edit_name": name,
        })
    elif shortcut.get("apps_app_id"):
        # apps_preview="1" -- same SGDB-resolve-only path a card's own
        # preview click uses (see _apps_card_html); a real install only
        # ever happens again if Create is actually clicked, and this app
        # is already installed anyway (that's the only way an Apps-tab
        # shortcut for it could exist at all). apps_app_name is this
        # shortcut's own current display name, not necessarily still
        # the app's real Flathub name if the user renamed it after
        # creating it -- close enough to guess a reasonable SGDB search
        # from, same as every other tab's own edit_href does with
        # whatever name it already has on hand.
        edit_href = _apps_url("/new", {
            "apps_app_id": shortcut["apps_app_id"], "apps_app_name": name, "apps_preview": "1",
            "apps_source": shortcut.get("apps_source") or "flathub",
            "apps_preflight": "1" if shortcut.get("apps_preflight") else "",
            "apps_edit_appid": str(appid), "apps_edit_name": name,
        })
    elif shortcut.get("recomp"):
        m = re.search(r"/selfsteam/recomps/([^/\"]+)", shortcut.get("exe") or "")
        rid = m.group(1) if m else ""
        rapp = recomps.find(rid) if rid else None
        edit_href = "/recomps?" + urllib.parse.urlencode(
            {"rd_console": (rapp or {}).get("origin") or "", "rd_game": rid, "rd_tab": "settings",
             "rd_edit_appid": str(appid), "rd_edit_name": name})
    elif shortcut.get("managed"):
        edit_href = (
            f"/search?q={urllib.parse.quote(shortcut['url'] or name)}"
            f"&url_edit_appid={urllib.parse.quote(str(appid))}&url_edit_name={urllib.parse.quote(name)}"
        )
    else:
        # Not created by this tool (or not recognized as such) and not
        # a RetroArch/Emulators shortcut either -- there's no tab that
        # knows how this shortcut's own exe/LaunchOptions were built,
        # so it edits via /custom instead, with its actual raw Target/
        # Start In/Launch Options carried over as-is (see
        # create_webapp.list_gridge_shortcuts' own docstring on why
        # these shortcuts are listed here at all).
        edit_href = _cu_url("/custom", {
            "cu_target": shortcut.get("exe") or "",
            "cu_start_dir": shortcut.get("start_dir") or "",
            "cu_launch_options": shortcut.get("launch_options") or "",
            "cu_edit_appid": str(appid), "cu_edit_name": name,
        })
    # A RetroArch/Emulators-tab shortcut's ROM might be a local pick
    # (referenced in place, wherever it already lives -- see the local
    # file browser) rather than something SelfSteam uploaded itself, so
    # "delete on remove" isn't automatically safe the way it'd be for a
    # copy SelfSteam owns: it could be the user's own real ROM sitting
    # somewhere in their existing library. A real confirmation page
    # (see render_remove_confirm) asks which they actually want instead
    # of ever silently deleting a file SelfSteam doesn't own the lifecycle
    # of. URL-tab shortcuts have no file at stake at all, so they skip
    # straight to the one-click removal below, same as before.
    romfile = shortcut.get("ra_romfile") or shortcut.get("em_romfile")
    if not romfile and shortcut.get("recomp"):
        # A recomp: its own folder (release, unpacked games, setup
        # output) is what the confirm page offers to delete.
        m = re.search(r"^.*?/selfsteam/recomps/[^/]+", (shortcut.get("exe") or "").strip('"'))
        romfile = m.group(0) if m else None
    has_romfile = bool(romfile)
    if has_romfile:
        remove_control = (
            f'<a href="/shortcuts/remove-confirm?appid={urllib.parse.quote(str(appid))}&name={urllib.parse.quote(name)}'
            f'&romfile={urllib.parse.quote(romfile)}" '
            f'class="poster-icon-btn" title="Remove shortcut">{_TRASH_ICON_SVG}</a>'
        )
    elif (shortcut.get("apps_app_id") and shortcut["apps_app_id"] != _SELFSTEAM_APP_ID) or str(appid) in sole_users:
        # An app: the same page asks whether the app itself goes too.
        remove_control = (
            f'<a href="/shortcuts/remove-confirm?appid={urllib.parse.quote(str(appid))}&name={urllib.parse.quote(name)}" '
            f'class="poster-icon-btn" title="Remove shortcut">{_TRASH_ICON_SVG}</a>'
        )
    else:
        remove_control = f"""
    <form action="/shortcuts/remove" method="post" style="margin:0">
      <input type="hidden" name="appid" value="{html.escape(str(appid))}">
      <input type="hidden" name="name" value="{html.escape(name)}">
      <button type="submit" class="poster-icon-btn" title="Remove shortcut">{_TRASH_ICON_SVG}</button>
    </form>"""
    # Greyed out once queued for removal (not yet committed -- see
    # _commit_pending/the "Save changes and restart Steam" button) so
    # the gallery visibly reflects a pending change instead of looking
    # like nothing happened until the next actual commit.
    pending_class = " pending-removal" if str(appid) in pending_removal_appids else ""
    return f"""
<div class="shortcut-poster{pending_class}" title="{html.escape(_poster_hover(shortcut), quote=True)}">
  {art_html}
  <div class="poster-icons">
    {f'<span class="poster-kind-icon" title="{_KIND_TITLES.get(_shortcut_kind(shortcut), "")}">{_KIND_ICONS[_shortcut_kind(shortcut)]}</span>' if design == "b" and _shortcut_kind(shortcut) else ""}
    <a href="{edit_href}" class="poster-icon-btn" title="Edit">{_EDIT_NAME_ICON_SVG}</a>
    {remove_control}
  </div>
</div>"""


def render_remove_confirm(appid, name, romfile):
    # Only reachable for shortcuts that actually have a romfile (see
    # _poster_card_html's has_romfile branch) -- URL-tab shortcuts skip
    # this page entirely and go straight to the one-click POST, since
    # there's no file to ask about. delete_file is opt-in, not the
    # default action, because a locally-picked ROM is referenced in
    # place wherever it already lives on disk, not copied into a
    # SelfSteam-owned folder -- deleting it by default could destroy a
    # file the user never asked SelfSteam to own.
    appid_html = html.escape(str(appid))
    name_html = html.escape(name)
    if not romfile:
        shortcut = next((s for s in create_webapp.list_gridge_shortcuts() if str(s["appid"]) == str(appid)), None)
        app = _app_of_shortcut(shortcut)
        note, uninstall = "", ""
        if app:
            _source, _app_id, removable, others = app
            if removable:
                uninstall = ('<button type="submit" name="uninstall_app" value="1" class="btn" style="background:#c00;color:#fff">'
                             'Remove shortcut and uninstall app</button>')
                if others:
                    note = f"{others} other shortcut{'s' if others > 1 else ''} also use{'' if others > 1 else 's'} this app."
            else:
                note = "App is installed system-wide, so SS can only remove its shortcut."
        note = f'<p style="color:var(--text-dim)">{note}</p>' if note else ""
        if shortcut:
            note += _freed_note_html(shortcut)
        return render(f"""
<div class="card" style="width:100%;max-width:420px;margin:2rem auto">
  <h2>Remove {name_html}</h2>
  {note}
  <form action="/shortcuts/remove" method="post" style="display:flex;flex-direction:column;gap:0.6rem">
    <input type="hidden" name="appid" value="{appid_html}">
    <input type="hidden" name="name" value="{name_html}">
    <button type="submit" class="btn">Remove shortcut only</button>
    {uninstall}
  </form>
</div>
""", page_title=_hostname())
    romfile_html = html.escape(romfile)
    what = "game files" if "/selfsteam/recomps/" in romfile else "ROM file"
    shortcut = next((s for s in create_webapp.list_gridge_shortcuts() if str(s["appid"]) == str(appid)), None)
    freed = _freed_note_html(shortcut) if shortcut else ""
    if _is_upload(romfile):
        buttons = '<button type="submit" name="delete_file" value="1" class="btn" style="background:#c00;color:#fff">Remove shortcut and game file</button>'
    else:
        buttons = ('<button type="submit" class="btn">Remove shortcut only</button>'
                   f'<button type="submit" name="delete_file" value="1" class="btn" style="background:#c00;color:#fff">Remove shortcut and delete {what}</button>')
    return render(f"""
<div class="card" style="width:100%;max-width:420px;margin:2rem auto">
  <h2>Remove shortcut</h2>
  <p style="word-break:break-all;color:var(--text-dim)">{romfile_html}</p>
  {freed}
  <form action="/shortcuts/remove" method="post" style="display:flex;flex-direction:column;gap:0.6rem">
    <input type="hidden" name="appid" value="{appid_html}">
    <input type="hidden" name="name" value="{name_html}">
    {buttons}
  </form>
</div>
""", page_title=_hostname())


def _gallery_heading_html(name, design="a"):
    """Group heading underlined in its kind's colour: Games mixes
    RetroArch and emulator games, so its line is half yellow, half blue;
    shortcuts added in Steam itself get orange."""
    kind = {v: k for k, v in _KIND_TITLES.items()}.get(name)
    if name == "Games":
        line = (f"linear-gradient(to right, {_KIND_COLOURS['retroarch']} 33.3%, "
                f"{_KIND_COLOURS['emulators']} 33.3% 66.6%, {_KIND_COLOURS['recomp']} 66.6%)")
    elif name == "Manually added":
        line = "linear-gradient(#fb8c00, #fb8c00)"
    elif kind:
        line = f"linear-gradient({_KIND_COLOURS[kind]}, {_KIND_COLOURS[kind]})"
    else:
        return f'<h3 class="gallery-category">{name}</h3>'
    return (f'<h3 class="gallery-category"><span style="display:inline-block;padding-bottom:0.25rem;'
            f'background:{line} no-repeat left bottom / 100% 3px">{name}</span></h3>')


# One colour per kind of shortcut, the same as Home's add cards.
_KIND_COLOURS = {"url": "#e53935", "apps": "#43a047", "retroarch": "#f9b800", "emulators": "#1e88e5", "recomp": "#7e57c2"}


def _shortcut_kind(shortcut):
    """url, apps, retroarch or emulators, or None for a shortcut SelfSteam
    did not make."""
    if shortcut.get("recomp"):
        return "recomp"
    if shortcut.get("ra_console"):
        return "retroarch"
    if shortcut.get("em_emulator"):
        return "emulators"
    if shortcut.get("url"):
        return "url"
    if shortcut.get("apps_app_id") or shortcut.get("managed"):
        return "apps"
    return None


# Design B (try it at /?design=b): black kind icons beside plain posters.
_KIND_ICONS = {
    "url": '<svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2"><circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3c2.5 2.8 2.5 15.2 0 18M12 3c-2.5 2.8-2.5 15.2 0 18"/></svg>',
    "apps": '<svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2"><rect x="3" y="3" width="7" height="7" rx="1.5"/><rect x="14" y="3" width="7" height="7" rx="1.5"/><rect x="3" y="14" width="7" height="7" rx="1.5"/><rect x="14" y="14" width="7" height="7" rx="1.5"/></svg>',
    "retroarch": '<svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2"><path d="M6 8h12a3 3 0 0 1 3 3v3a3 3 0 0 1-3 3H6a3 3 0 0 1-3-3v-3a3 3 0 0 1 3-3z"/><path d="M8 11v3M6.5 12.5h3"/></svg>',
    "emulators": '<svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2"><rect x="4" y="5" width="16" height="11" rx="2"/><path d="M9 20h6M12 16v4"/></svg>',
    "recomp": '<svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2"><path d="M8 7l-5 5 5 5M16 7l5 5-5 5M13.5 5l-3 14"/></svg>',
}
_KIND_TITLES = {"url": "Sites", "apps": "Apps", "retroarch": "RetroArch", "emulators": "Emulators", "recomp": "Recomp/decomp"}


_RECOMP_CSS = """<style>
.recomp-page { max-width: 1500px; margin: 0 auto; padding: 0 16px 40px; }
.recomp-tools { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin: 8px 0 18px; }
.recomp-search { flex: 1 1 260px; height: 2.5rem; padding: 0 1rem; border-radius: 999px; border: 2px solid #7e57c2; font-size: 0.85rem; }
.recomp-chip { height: 2.5rem; padding: 0 1rem; border-radius: 999px; border: 0; background: rgba(126,87,194,0.15); color: inherit; font: inherit; font-size: 0.85rem; font-weight: 700; cursor: pointer; }
.recomp-chip.on { background: #7e57c2; color: #fff; }
.recomp-grid { display: grid; grid-template-columns: repeat(auto-fill, 166px); gap: 18px; justify-content: center; }
.recomp-card { display: block; text-decoration: none; color: inherit; font-size: 0.85rem; }
.recomp-card img { width: 166px; height: 249px; object-fit: cover; border-radius: 8px; background: #ccc; display: block; }
.recomp-card:focus img, .recomp-card:hover img { outline: 3px solid #7e57c2; outline-offset: 3px; }
.recomp-card.off img { filter: grayscale(1); opacity: 0.45; }
.recomp-card .recomp-name { margin-top: 6px; font-weight: 700; }
.recomp-card .recomp-note { opacity: 0.7; }
.recomp-detail { display: flex; gap: 28px; flex-wrap: wrap; }
.recomp-detail > img { width: 240px; border-radius: 10px; align-self: flex-start; }
.recomp-detail-body { flex: 1 1 420px; }
.recomp-files { list-style: none; padding: 0; margin: 8px 0; max-height: 50vh; overflow: auto; border-radius: 8px; border: 1px solid rgba(128,128,128,0.35); }
.recomp-files a { display: block; padding: 8px 12px; text-decoration: none; color: inherit; }
.recomp-files a:hover, .recomp-files a:focus { background: rgba(126,87,194,0.18); }
.recomp-msg { padding: 10px 14px; border-radius: 8px; margin: 10px 0; font-weight: 700; }
.recomp-msg.ok { background: rgba(67,160,71,0.18); }
.recomp-msg.bad { background: rgba(229,57,53,0.18); }
.recomp-score { display: inline-block; padding: 1px 7px; border-radius: 999px; color: #fff; font-weight: 700; font-size: 0.75rem; margin-right: 4px; }
.recomp-bar { display: flex; height: 10px; border-radius: 999px; overflow: hidden; margin: 6px 0; max-width: 420px; }
.recomp-bar span { display: block; }
.recomp-legend { font-size: 0.85rem; display: flex; gap: 14px; flex-wrap: wrap; }
.recomp-create { height: 2.5rem; padding: 0 1.4rem; border: 0; border-radius: 999px; background: #7e57c2; color: #fff; font-weight: 700; font-size: 0.85rem; cursor: pointer; }
</style>"""


_VERDICT_COLOURS = {"runs": "#43a047", "issues": "#f9b800", "broken": "#e53935"}


def _score_colour(score):
    return _VERDICT_COLOURS["runs"] if score >= 80 else _VERDICT_COLOURS["issues"] if score >= 50 else _VERDICT_COLOURS["broken"]


def _score_badge(report):
    if not report or not report.get("n"):
        return '<span style="opacity:0.6">No reports yet</span>'
    score = int(report.get("score") or 0)
    return (f'<span class="recomp-score" style="background:{_score_colour(score)}">{score}%</span>'
            f'<span style="opacity:0.7">{report["n"]} report{"s" if report["n"] != 1 else ""}</span>')


def _reports_html(report):
    """Player reports on the game page: the runs/issues/broken split, the
    Linux and Steam Deck scores, and common problems."""
    if not report or not report.get("n"):
        return '<p style="opacity:0.7">No player reports yet on RecompLauncher.</p>'
    v = report.get("verdicts") or {}
    bar = "".join(f'<span style="flex:{v[k]};background:{c}"></span>' for k, c in _VERDICT_COLOURS.items() if v.get(k))
    labels = {"runs": "Runs well", "issues": "Has issues", "broken": "Broken"}
    legend = "".join(f'<span><b style="color:{c}">●</b> {labels[k]} {v.get(k, 0)}</span>' for k, c in _VERDICT_COLOURS.items())
    systems = report.get("sys") or {}
    sys_bits = []
    for key, name in (("linux", "Linux"), ("deck", "Steam Deck"), ("windows", "Windows")):
        if systems.get(key, {}).get("n"):
            sc = int(systems[key]["score"])
            sys_bits.append(f'{name} <span class="recomp-score" style="background:{_score_colour(sc)}">{sc}%</span>'
                            f'<span style="opacity:0.7">({systems[key]["n"]})</span>')
    problems = report.get("problems") or {}
    problem_text = ", ".join(k for k, _ in sorted(problems.items(), key=lambda kv: -kv[1])[:4]) if isinstance(problems, dict) else ""
    cur = report.get("cur") or {}
    cur_text = (f' · this version ({html.escape(str(cur.get("version")))}): {int(cur.get("score") or 0)}% from {cur.get("n")}'
                if cur.get("n") else "")
    return (f'<div style="margin:12px 0"><b>Player reports</b> {_score_badge(report)}'
            f'<span style="opacity:0.7">{cur_text}</span>'
            f'<div class="recomp-bar">{bar}</div><div class="recomp-legend">{legend}</div>'
            + (f'<div class="recomp-legend" style="margin-top:6px">{" · ".join(sys_bits)}</div>' if sys_bits else "")
            + (f'<div style="font-size:0.85rem;opacity:0.8;margin-top:6px">Reported problems: {html.escape(problem_text)}</div>' if problem_text else "")
            + '<div style="font-size:0.75rem;opacity:0.6;margin-top:4px">From RecompLauncher players.</div></div>')


_RD_KEYS = ["rd_console", "rd_game", "rd_hold", "rd_pick", "rd_dir", "rd_source", "rd_sgdb_q", "rd_match", "rd_resolved", "rd_sgdb_cleared",
            "rd_tab", "rd_edit_appid", "rd_edit_name"]

# RecompLauncher console ids to SelfSteam's console icons (same icon set
# as the RetroArch tab). Consoles with no icon show their name alone.
_RD_CONSOLE_ICONS = {
    "n64": "nintendo-64", "snes": "super-nintendo", "nes": "nintendo-nes", "gb": "game-boy",
    "gbc": "game-boy-color", "gba": "game-boy-advance", "ds": "nintendo-ds", "3ds": "nintendo-3ds",
    "ps1": "playstation-1", "ps2": "playstation-2", "psp": "psp",
    "genesis": "sega-genesis", "saturn": "sega-saturn", "dc": "sega-dreamcast",
    "amiga": "commodore-amiga", "pce": "turbografx-16-pc-engine", "atari2600": "atari-2600",
    "s32x": "sega-32x", "gg": "sega-game-gear", "vb": "virtual-boy", "cdi": "philips-cdi",
    # Symbol only (cut from the same set's full logos), and PC's own.
    "gc": "gamecube-iso", "switch": "switch-iso", "x360": "x360-iso", "xbox": "xbox-iso",
    "mobile": "android-iso", "pc": "pc", "switch2": "switch2-iso",
    # White monochrome logos (mono-*): shown black in light mode.
    "ps3": "mono-ps3", "ps4": "mono-ps4", "ps5": "mono-ps5", "wii": "mono-wii",
    "wiiu": "mono-wiiu", "vita": "mono-vita", "arcade": "mono-arcade",
    "xseries": "mono-xbox-series",
}


def _rd_icon(origin):
    slug = _RD_CONSOLE_ICONS.get(origin)
    return f"/vendor/console-icons/{slug}.png" if slug else ""


def _rd_icon_img(origin):
    icon = _rd_icon(origin)
    if not icon:
        return '<span class="apps-card-icon" style="background:transparent"></span>'
    slug = _RD_CONSOLE_ICONS[origin]
    cls = " rd-mono" if slug.startswith("mono-") else " rd-fill" if slug in ("pc", "philips-cdi") else ""
    return f'<img class="apps-card-icon{cls}" src="{icon}" alt="" loading="lazy">'


def _rd_state(params):
    return {k: (params.get(k) or [""])[0] for k in _RD_KEYS}


def _rd_url(state, picked=None, **over):
    merged = {**state, **over}
    qs = [(k, merged[k]) for k in _RD_KEYS if merged.get(k)]
    qs += [(f"inp_{k}", v) for k, v in (picked or {}).items() if v]
    return "/recomps?" + urllib.parse.urlencode(qs)


def _rd_picked(app, params):
    picked = {}
    # Opened from Edit or Updates: the files its setup was given last time.
    noted = recomps.noted_inputs(app) if params.get("rd_edit_appid") else {}
    for item in recomps.shown_inputs(app):
        value = (params.get(f"inp_{item.get('id', 'game')}") or [""])[0]
        if value == "-":
            continue  # keys taken off: the picker shows, not the installed ones
        if value:
            picked[item.get("id", "game")] = value
        elif item.get("id", "game") in noted:
            picked[item.get("id", "game")] = noted[item.get("id", "game")]
        elif item.get("switch_keys"):
            # The keys Ryubing or Eden already use, until another is picked.
            installed = recomps.installed_switch_keys(item["switch_keys"])[0]
            if installed:
                picked[item.get("id", "game")] = installed
    return picked


def _rd_dropdown(dom_id, trigger_inner, rows_html, disabled=False):
    """Same click-to-open dropdown as the RetroArch console picker
    (icons and a second line, which a native <select> cannot show)."""
    return f"""
    <div class="console-picker" id="{dom_id}-picker">
      <button type="button" class="console-picker-trigger" onclick="selfsteamRdToggle(event, '{dom_id}')"{" disabled" if disabled else ""}>
        {trigger_inner}
        <span class="console-picker-caret">&#9662;</span>
      </button>
      <div class="console-picker-panel" id="{dom_id}-panel" hidden>{rows_html}</div>
    </div>"""


def _rd_games():
    """Every recomp the page lists: the Easy Setup ones ("easy"), and the
    ones SelfSteam only downloads and starts."""
    return ([{**g, "easy": True} for g in recomps.easy_setup_games()]
            + [{**g, "easy": False} for g in recomp_manual.games()])


def _rd_console_html(state, games):
    counts = {}
    for g in games:
        if not g["reason"]:
            counts[g["origin"]] = counts.get(g["origin"], 0) + 1
    rows = []
    counts.pop("other", None)
    for origin, n in sorted(counts.items(), key=lambda kv: recomps.CONSOLE_NAMES.get(kv[0], kv[0]).lower()):
        img = _rd_icon_img(origin)
        href = _rd_url({"rd_console": origin})
        rows.append(f"""
      <a class="apps-card console-picker-row" href="{html.escape(href, quote=True)}" style="text-decoration:none;color:inherit">
        {img}
        <div class="apps-card-text">
          <div class="apps-card-name">{html.escape(recomps.CONSOLE_NAMES.get(origin, origin.upper()))}</div>
          <div class="apps-card-summary">{n} game{"" if n == 1 else "s"}</div>
        </div>
      </a>""")
    current = state.get("rd_console")
    if current:
        trigger = ((_rd_icon_img(current) if _rd_icon(current) else "")
                   + f'<span class="console-picker-name">{html.escape(recomps.CONSOLE_NAMES.get(current, current))}</span>')
    else:
        trigger = '<span class="console-picker-placeholder">Pick your console</span>'
    return _rd_dropdown("rd-console", trigger, "".join(rows))


def _rd_dot(report):
    if not report or not report.get("n"):
        return '<span class="rd-dot" style="background:#9e9e9e"></span>'
    return f'<span class="rd-dot" style="background:{_score_colour(int(report.get("score") or 0))}"></span>'


def _rd_report_text(report):
    if not report or not report.get("n"):
        return "No reports"
    # The words in .rd-wide go when the list is narrow.
    n = report["n"]
    return (f'{int(report.get("score") or 0)}%<span class="rd-wide"> working</span> · '
            f'{n}<span class="rd-wide"> report{"" if n == 1 else "s"}</span>')


_RD_DOTS = {"runs": "🟢", "issues": "🟡", "broken": "🔴"}


def _rd_dot_char(report):
    if not report or not report.get("n"):
        return "⚪"
    score = int(report.get("score") or 0)
    return _RD_DOTS["runs"] if score >= 80 else _RD_DOTS["issues"] if score >= 50 else _RD_DOTS["broken"]


def _rd_game_img(g):
    if g.get("icon"):
        return f'<img class="apps-card-icon" src="{html.escape(g["icon"], quote=True)}" alt="" loading="lazy">'
    return '<span class="apps-card-icon" style="background:transparent"></span>'


def _rd_shortcut_name(app):
    """A game is named after the original game; a collection (several
    games in one launcher) after the project."""
    if recomps.collection_games(app):
        return app.get("name") or app["id"]
    return app.get("game") or app.get("name") or app["id"]


def _rd_game_title(g):
    return g.get("game") or g["name"]


def _rd_badges(g):
    """RecompLauncher's Easy Setup badge and the Steam Deck icon."""
    easy = (f'<span class="rd-easy">{_EASY_SETUP_ICON_SVG}Easy Setup</span>'
            if g.get("easy") else "")
    deck = (f'<span class="rd-deck" role="img" aria-label="Steam Deck compatible" title="Steam Deck compatible">{_STEAM_DECK_ICON_SVG}</span>'
            if g.get("deck") else "")
    return f'<span class="rd-badges">{easy}{deck}</span>' if easy or deck else ""


def _rd_game_row(g, reports, show_console=False):
    """One game of the list or the search: the original game's name, the
    project's (the console before it, in the search), and a last line
    with the badges and the player reports."""
    name = _rd_game_title(g)
    below = [recomps.CONSOLE_NAMES.get(g["origin"], g["origin"].upper())] if show_console else []
    if g["name"] != name:
        below.append(g["name"])
    if g["reason"]:
        status, full = html.escape(g["reason"]), g["reason"]
    else:
        report = reports.get(g["id"])
        full = re.sub("<[^>]+>", "", _rd_report_text(report))
        status = f'{_rd_dot(report)}<span>{_rd_report_text(report)}</span>'
    inner = (f'{_rd_game_img(g)}<div class="apps-card-text">'
             f'<div class="apps-card-name" title="{html.escape(name, quote=True)}">{html.escape(name)}</div>'
             + (f'<div class="apps-card-summary">{html.escape(" · ".join(below))}</div>' if below else "") +
             f'<div class="rd-line">{_rd_badges(g)}<span class="rd-status" title="{html.escape(full, quote=True)}">{status}</span></div></div>')
    if g["reason"]:
        # Known not to work here: shown greyed out, not pickable.
        return f'<div class="apps-card console-picker-row rd-game-row rd-off">{inner}</div>'
    href = _rd_url({"rd_console": g["origin"], "rd_game": g["id"]})
    return f'<a class="apps-card console-picker-row rd-game-row" href="{html.escape(href, quote=True)}">{inner}</a>'


def _rd_listed(g):
    return g["reason"] in (None, recomps.NOT_LINUX)


def _rd_game_html(state, games, reports):
    """Same dropdown as the console picker, listed by the game's name."""
    console = state.get("rd_console")
    if not console:
        return _rd_dropdown("rd-game", '<span class="console-picker-placeholder">Pick a console first</span>', "", disabled=True)
    in_console = sorted((g for g in games if g["origin"] == console and _rd_listed(g)),
                        key=lambda g: (_rd_game_title(g).lower(), g["name"].lower()))
    rows = [_rd_game_row(g, reports) for g in in_console]
    current = next((g for g in in_console if g["id"] == state.get("rd_game")), None)
    if current:
        # Picked: icon, name and badges.
        trigger = _rd_game_img(current) + (f'<span class="rd-picked"><span class="console-picker-name">'
                                           f'{html.escape(_rd_game_title(current))}</span>{_rd_badges(current)}</span>')
        trigger += _picker_page_link(f"https://recomplauncher.com/game/{current['id']}",
                                     "Open its RecompLauncher page")
    else:
        trigger = '<span class="console-picker-placeholder">Pick a game</span>'
    return _rd_dropdown("rd-game", trigger, "".join(rows))


_RD_SEARCH_MAX = 60


def _rd_search_key(text):
    """Lower case, without accents or punctuation ("Pokemon" finds
    "Pokémon", "spider man" finds "Spider-Man")."""
    text = unicodedata.normalize("NFKD", text.replace("'", "").replace("’", ""))
    text = "".join(c for c in text if not unicodedata.combining(c))
    return re.sub(r"[^\w]+", " ", text.lower()).strip()


def _rd_search_html(query):
    """Rows for the page's search box, over every console: each word has
    to be in the game's, the project's or the console's name (or its id:
    "ps2", "n64", "x360")."""
    key = _rd_search_key(query)
    if not key:
        return ""
    words = key.split()
    found = []
    for g in _rd_games():
        if not _rd_listed(g):
            continue
        title = _rd_search_key(_rd_game_title(g))
        both = f'{title} {_rd_search_key(g["name"])}'
        everything = f'{both} {_rd_search_key(recomps.CONSOLE_NAMES.get(g["origin"], ""))} {g["origin"]}'
        if all(w in everything for w in words):
            # Best first: named like that, then containing it, then the rest.
            rank = 0 if title.startswith(key) else 1 if key in both else 2
            found.append((bool(g["reason"]), rank, title, g))
    if not found:
        return f'<div class="rd-search-note">No games found for "{html.escape(query.strip())}"</div>'
    found.sort(key=lambda f: f[:3])
    reports = recomps.scores()
    rows = "".join(_rd_game_row(f[3], reports, show_console=True) for f in found[:_RD_SEARCH_MAX])
    if len(found) > _RD_SEARCH_MAX:
        rows += f'<div class="rd-search-note">{len(found) - _RD_SEARCH_MAX} more, type more to narrow it down</div>'
    return rows


def _rd_search_bar_html():
    """Finds a game without picking its console first. Same row as the
    SGDB search beside it."""
    return f"""
  <div class="console-picker" id="rd-search-picker">
    <form class="search-field-row" onclick="event.stopPropagation()" onsubmit="selfsteamRdSearch(0); return false">
      <div class="field-with-clear">
        <input type="text" id="rd-search-input" placeholder="Search games" autocomplete="off" oninput="selfsteamRdSearch(300)"
               onfocus="selfsteamRdSearchOpen()" onkeydown="if (event.key === 'Escape') selfsteamRdSearchClose()">
        <a href="javascript:void(0)" class="field-clear-btn" title="Clear" onclick="selfsteamRdSearchClear()">&#10005;</a>
      </div>
      <button type="submit" class="search-submit-btn" title="Search">{_SEARCH_ICON_SVG}</button>
    </form>
    <div class="console-picker-panel" id="rd-search-panel" hidden></div>
  </div>"""


def _rd_expected_text(app, item):
    if item.get("needs"):
        return item["needs"]
    expected = recomps.expected_copy(app, item)
    if expected:
        return " or ".join(expected)
    # The recomp's own description, cut to what to bring: its first
    # sentence, without "Your own".
    label = re.sub(r"^(your\s+)?(own\s+)?", "", (item.get("label") or "").strip(), flags=re.I)
    label = re.split(r"(?<=[^.\s]{2})\.\s", label, maxsplit=1)[0].rstrip(".")
    return (label[:1].upper() + label[1:]) if label else (item.get("id") or "Game")


def _rd_breadcrumbs(state, picked, pick, folder):
    parts = [p for p in folder.split("/") if p]
    crumbs = [f'<a href="{html.escape(_rd_url(state, picked, rd_pick=pick, rd_dir="/"), quote=True)}">/</a>']
    built = ""
    links = []
    for part in parts:
        built += "/" + part
        links.append(f'<a href="{html.escape(_rd_url(state, picked, rd_pick=pick, rd_dir=built), quote=True)}">{html.escape(part)}</a>')
    return crumbs[0] + (" " + " / ".join(links) if links else "")


def _rd_location_button(state, picked, pick, folder):
    """The same Home / drive cycling button as the other tabs' pickers."""
    locations = _picker_locations()
    real = os.path.realpath(folder)
    active, depth = 0, -1
    for i, (_label, mount) in enumerate(locations):
        m = os.path.realpath(mount)
        if (real == m or real.startswith(m.rstrip("/") + "/")) and len(m) > depth:
            active, depth = i, len(m)
    nxt = (active + 1) % len(locations)
    href = _rd_url(state, picked, rd_pick=pick, rd_dir=locations[nxt][1])
    return (f'<a class="picker-location-button" href="{html.escape(href, quote=True)}" title="Switch to {html.escape(locations[nxt][0])}">'
            f'{html.escape(locations[active][0])}'
            '<svg class="picker-location-cycle-icon" viewBox="0 0 24 24" fill="none" stroke="white" stroke-width="2.4" '
            'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20 11a8 8 0 0 0-14.7-4L3 10"></path>'
            '<path d="M3 5v5h5"></path><path d="M4 13a8 8 0 0 0 14.7 4L21 14"></path><path d="M21 19v-5h-5"></path></svg></a>')


def _rd_list_rows(state, picked, item, folder):
    exts, takes_file, takes_folder = recomps.input_kinds(item)
    pick = item.get("id", "game")
    try:
        entries = sorted(os.scandir(folder), key=lambda e: (not e.is_dir(), e.name.lower()))
    except OSError:
        return '<div class="row" style="color:var(--text-dim)">Permission denied</div>'
    rows = []
    if takes_folder:
        href = _rd_url(state, {**picked, pick: folder}, rd_pick="", rd_dir="")
        rows.append(f'<a href="{html.escape(href, quote=True)}"><span class="folder-icon">&#10003;</span>Use this folder</a>')
    for e in entries:
        if e.name.startswith("."):
            continue
        if e.is_dir():
            href = _rd_url(state, picked, rd_pick=pick, rd_dir=e.path)
            rows.append(f'<a href="{html.escape(href, quote=True)}"><span class="folder-icon">&#128193;</span>{html.escape(e.name)}</a>')
        elif (takes_file and (not exts or os.path.splitext(e.name)[1].lower() in exts or archives.is_archive(e.name))) or \
                (item.get("disc_images") and (disc_images.is_disc_image(e.name) or archives.is_archive(e.name))):
            href = _rd_url(state, {**picked, pick: e.path}, rd_pick="", rd_dir="")
            rows.append(f'<a href="{html.escape(href, quote=True)}"><span class="file-icon">&#128190;</span>{html.escape(e.name)}</a>')
    return "".join(rows) or '<div class="row" style="color:var(--text-dim)">Nothing here.</div>'


def _rd_browser(state, app, picked, item):
    """The Upload / this-device picker body, the same as every tab's."""
    iid = item.get("id", "game")
    # Opens where the last game file was picked (not the keys' folder).
    keys = {i.get("id") for i in recomps.inputs(app) if i.get("switch_keys")}
    folder = state.get("rd_dir") or next((os.path.dirname(p.rstrip("/")) for k, p in picked.items()
                                          if p and p != "-" and k not in keys), "") or _HOME_DIR
    if not os.path.isdir(folder):
        folder = _HOME_DIR
    dom = f"rd-{iid}-source"
    source = state.get("rd_source") or "local"
    exts, takes_file, _folder = recomps.input_kinds(item)
    accept = ",".join(sorted(set(exts) | {".zip", ".7z", ".rar", ".tar", ".gz", ".xz"})) if exts else ""
    if item.get("disc_images"):  # a game folder: uploaded as its disc
        takes_file, accept = True, ".iso,.bin,.img,.zip,.7z,.rar"
    upload_action = _rd_url(state, picked, rd_pick=iid).replace("/recomps?", f"/recomps/upload?slot={urllib.parse.quote(iid)}&", 1)
    upload_panel = (f'<form method="post" enctype="multipart/form-data" action="{html.escape(upload_action, quote=True)}">'
                    f'<input type="file" name="file"{f" accept={chr(34)}{accept}{chr(34)}" if accept else ""} '
                    f'onchange="selfsteamRdUpload(this, \'{iid}\')"></form>') if takes_file else \
                   (f'<form method="post" enctype="multipart/form-data" action="{html.escape(upload_action, quote=True)}">'
                    f'<input type="file" name="file" multiple onchange="selfsteamShowUploading(\'{dom}\'); selfsteamRdUploadMany(this)"></form>'
                    '<div style="font-size:0.85rem;color:var(--text-dim);margin-top:0.4rem">Pick every file it needs at once: they go into one folder.</div>')
    up_on = source == "upload"
    return f"""
    <div class="source-toggle">
      <a class="{"source-label active" if up_on else "source-label"}" href="javascript:void(0)" id="{dom}-upload-label" onclick="selfsteamToggleSource('{dom}', 'upload', 'rd_source')">Upload</a>
      <a class="{"source-label" if up_on else "source-label active"}" href="javascript:void(0)" id="{dom}-local-label" onclick="selfsteamToggleSource('{dom}', 'local', 'rd_source')">{html.escape(_hostname())}</a>
    </div>
    <div id="{dom}-upload-panel" style="display:{"" if up_on else "none"};margin-top:0.6rem">{upload_panel}</div>
    <div id="{dom}-local-panel" style="display:{"none" if up_on else ""}">
    <div class="picker-location-row"><div class="breadcrumbs">{_rd_breadcrumbs(state, picked, iid, folder)}</div>
      {_rd_location_button(state, picked, iid, folder)}</div>
    <div class="picker-list"><div class="boxed-list">{_rd_list_rows(state, picked, item, folder)}</div></div>
    {_drive_mount_html(_rd_url(state, picked, rd_pick=iid, rd_dir="__DRIVE__"))}
    </div>"""


def _rd_title(item, fallback="Select file"):
    """The recomp's own short name for an input ("Your Angry Birds
    Trilogy disc image"), or a plain fallback when its label is a long
    sentence."""
    if item.get("title"):
        return item["title"]
    label = re.sub(r"^your\s+", "", (item.get("label") or "").strip().rstrip("."), flags=re.I)
    label = label[:1].upper() + label[1:]
    if len(label) > 60:
        # A long label's first sentence often names it ("Sega Saturn BIOS
        # (512 KB .bin). A Japanese one is recommended...").
        first = label.split(". ", 1)[0]
        if len(first) <= 40 and ":" not in first:
            label = first
    return label if label and len(label) <= 60 else fallback


def _rd_check_line(ok, message):
    """Only warnings and errors get a line under a picked file: an error
    (red) or an accepted copy that is not the listed one (amber)."""
    if not message:
        return ""
    if not ok:
        return f'<div style="font-size:0.8rem;margin-top:0.3rem;color:#e53935">{html.escape(message)}</div>'
    if "may refuse" in message:
        return f'<div style="font-size:0.8rem;margin-top:0.3rem;color:#ef6c00">{html.escape(message)}</div>'
    return ""


_RL_WORDMARK = None


def _rd_rl_title():
    """After the page title: "from RecompLauncher", their own wordmark
    linking to their site."""
    global _RL_WORDMARK
    if _RL_WORDMARK is None:
        with open(os.path.join(os.path.dirname(__file__), "vendor", "recomplauncher-wordmark.svg")) as f:
            _RL_WORDMARK = f.read().strip()
    return (f' from <a class="rd-rl-head" href="https://recomplauncher.com/" target="_blank" rel="noopener" '
            f'title="Open RecompLauncher site">{_RL_WORDMARK}</a>')


def _rd_start_html(app, found, picked=None):
    """Which of the release's files the shortcut starts, for a manual
    recomp whose program does not clearly stand out."""
    options = '<option value="">Pick a file</option>' if not picked else ""
    options += "".join(f'<option value="{html.escape(rel, quote=True)}"{" selected" if rel == picked else ""}>{html.escape(rel)}</option>'
                       for rel, _score in found)
    return (f'<div class="field-group"><label class="field-label" for="rd-start">File that starts the game '
            f'<span class="required-asterisk">*</span></label>'
            f'<select id="rd-start" name="rd_start" form="{_ADD_FORM_ID}">{options}</select></div>')


_RD_MAX_STARTS = 12


def _rd_manual_html(app):
    needs = recomp_manual.needs(app)
    parts = []
    if needs:
        # Same card as Easy Setup's (_rd_hint).
        versions = "".join(f"<li><b>{html.escape(c)}</b></li>" for c in recomp_manual.copies(app))
        region = recomp_manual.region_note(app)
        foot = (f"{html.escape(region)}<br>" if region else "") + "Requirement listed on RecompLauncher."
        parts.append('<div class="rd-hint"><span class="rd-hint-i">i</span><div>Needs:'
                     f'<ul class="rd-hint-list"><li><b>{html.escape(needs)}</b></li>{versions}</ul>'
                     f'<div class="rd-hint-help">{foot}</div></div></div>')
    start = ""
    if recomps.installed_tag(app):
        found = recomp_manual.candidates(app, recomps.install_dir(app))
        if len(found) > 1:
            start = _rd_start_html(app, found[:_RD_MAX_STARTS], recomp_manual.chosen(app) or recomp_manual.automatic(found))
    parts.append(f'<div id="rd-start-slot">{start}</div>')
    return "".join(parts)


def _rd_hint(app, item):
    """One copy inline; several as a bullet list under "Needs one of";
    a folder's several games under "Needs folder with"."""
    together = recomps.folder_contents(item)
    copies = together or recomps.expected_copy(app, item) or [_rd_expected_text(app, item)]
    if together:
        items = "".join(f"<li><b>{html.escape(c)}</b></li>" for c in together)
        body = f'<div>Needs folder with:<ul class="rd-hint-list">{items}</ul></div>'
    else:
        items = "".join(f"<li><b>{html.escape(c)}</b></li>" for c in copies)
        body = f'<div>{"Needs:" if len(copies) == 1 else "Needs one of:"}<ul class="rd-hint-list">{items}</ul></div>'
    # Where the wording comes from, and what SS can do with it. (The
    # developer's own longer help text is left out: too much here.)
    notes = []
    # Only where it matters: a required folder with nothing to check it
    # by ("your game folder"). Named files and optional extras are clear.
    if (not item.get("optional") and recomps.input_kinds(item)[2]
            and not recomps.is_checked(app, item)):
        notes.append("SS can't verify your pick before Create, developer listed no files.")
    if item.get("disc_images"):
        notes.append("SS can try to work out build with .iso, .bin/.cue or compressed file.")
    if item.get("by_selfsteam"):  # an input SS adds itself: nothing to attribute
        return f'<div class="rd-hint"><span class="rd-hint-i">i</span>{body}</div>'
    foot = "Requirement listed by recomp developer."
    if notes:
        foot += "<br>" + " ".join(notes)
    body = f'<div>{body}<div class="rd-hint-help">{foot}</div></div>'
    return f'<div class="rd-hint"><span class="rd-hint-i">i</span>{body}</div>'


def _rd_optional_html(state, app, picked, item):
    """An optional input (add-on discs, DLC), shown like the Emulators
    tab's DLC & Updates list: picked files as rows with an X, and a
    trailing "+" row that opens and closes the picker."""
    iid = item.get("id", "game")
    path = picked.get(iid)
    title = _rd_title(item, "DLC" if item.get("role") == "dlc" else "Extra file")
    rows, ok, message = "", True, ""
    if path and os.path.exists(path):
        ok, message = recomps.check_input(app, item, path)
        remove = _rd_url(state, {k: v for k, v in picked.items() if k != iid}, rd_pick="", rd_dir="")
        # Picked: shown on its title row with a tick, like a required one.
        name = html.escape(os.path.basename(path.rstrip("/")))
        mark = "&#10003; " if ok else ""
        picked_html = (f'<span class="selected-file-name" style="min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="{name}">{mark}{name}</span>'
                       f'<a href="{html.escape(remove, quote=True)}" class="remove-file-btn" title="Remove file" style="margin-left:auto">{_X_ICON_SVG}</a>')
        rows = picked_html
    is_open = state.get("rd_pick") == iid and not rows
    add = ""
    if not rows:  # one file per input: the "+" goes once it's filled
        href = _rd_url(state, picked, rd_pick=("" if is_open else iid), rd_dir="")
        chevron = f'<span class="dlc-add-row-chevron">{_CHEVRON_UP_ICON_SVG}</span>' if is_open else ""
        add = (f'<a href="{html.escape(href, quote=True)}" class="dlc-added-row dlc-add-row" '
               f'title="{"Hide picker" if is_open else "Add " + title}">+{chevron}</a>')
    check = _rd_check_line(ok, message)
    return f"""
  <div class="field-group">
    <label class="field-label" style="display:flex;align-items:center;gap:0.4rem;min-width:0">
      <span style="flex:0 0 auto;white-space:nowrap">{title} (optional)</span>
      {rows}
      <span id="rd-{html.escape(iid, quote=True)}-progress" class="upload-status rd-upload-progress" style="display:none"></span>
    </label>
    {f'<div class="picker-list"><div class="dlc-added-list">{add}</div></div>' if add else ""}
    {check}
    {_rd_browser(state, app, picked, item) if is_open else ""}
    {"" if rows else _rd_hint(app, item)}
  </div>""", ok


def _rd_inputs_html(state, app, picked):
    """Required inputs: one picker each, like the RetroArch tab's; once
    a file is picked, its name and an X replace the browser. Optional
    ones are lists like the Emulators tab's DLC & Updates. Returns
    (html, every input picked is ok and every required one is given)."""
    out, all_ok = [], True
    per_game = recomps.per_game_inputs(app)
    required = [i for i in recomps.shown_inputs(app) if not i.get("optional")]
    pending = [i.get("id", "game") for i in required
               if not (picked.get(i.get("id", "game")) and os.path.exists(picked[i.get("id", "game")]))]
    # One picker open at a time: the one asked for, else the first still missing.
    held = set((state.get("rd_hold") or "").split(","))  # uploading: no picker for them
    waiting = [i for i in pending if i not in held]
    open_id = state.get("rd_pick") if state.get("rd_pick") in pending else (waiting[0] if waiting else "")
    for item in recomps.shown_inputs(app):
        iid = item.get("id", "game")
        if item.get("optional"):
            parent = item.get("disc_for")
            if parent and not picked.get(iid):
                # Disc 2: only once the picked disc is found incomplete.
                base = next((i for i in recomps.shown_inputs(app) if i.get("id", "game") == parent), {})
                if not recomps.needs_other_disc(base, picked.get(parent)):
                    continue
            block, ok = _rd_optional_html(state, app, picked, item)
            out.append(block)
            all_ok = all_ok and ok
            continue
        path = picked.get(iid)
        title = html.escape(_rd_title(item))
        star = ' <span class="required-asterisk">*</span>'
        label_span = (f'<span style="flex:0 1 auto;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" title="{title}">'
                      f'{title}{star}</span>'
                      f'<span id="rd-{html.escape(iid, quote=True)}-progress" class="upload-status rd-upload-progress" style="display:none"></span>')
        if path and os.path.exists(path):
            ok, message = recomps.check_input(app, item, path, picked)
            all_ok = all_ok and ok
            rest = {k: v for k, v in picked.items() if k != iid}
            if item.get("switch_keys"):
                rest[iid] = "-"
            remove = _rd_url(state, rest, rd_pick="", rd_dir="")
            shown = os.path.basename(path.rstrip("/"))
            out.append(f"""
  <div class="field-group">
    <label class="field-label" style="display:flex;align-items:center;gap:0.4rem;min-width:0">
      {label_span}
      <span class="selected-file-name" title="{html.escape(path, quote=True)}">&#10003; {html.escape(shown)}</span>
      <a href="{html.escape(remove, quote=True)}" class="remove-file-btn" title="Remove file">{_X_ICON_SVG}</a>
    </label>
    {_rd_check_line(ok, message)}
  </div>""")
            continue
        if iid not in per_game:  # in a collection, each game needs only its own
            all_ok = False
        dom = f"rd-{iid}-source"
        if iid in held:  # uploading: its row shows the progress only
            out.append(f"""
  <div class="field-group">
    <label class="field-label" style="display:flex;align-items:center;gap:0.4rem;min-width:0">{label_span}</label>
  </div>""")
            continue
        if iid != open_id:
            href = _rd_url(state, picked, rd_pick=iid, rd_dir="")
            out.append(f"""
  <div class="field-group">
    <label class="field-label" style="display:flex;align-items:center;gap:0.4rem;min-width:0">{label_span}</label>
    <div class="picker-list"><div class="dlc-added-list"><a href="{html.escape(href, quote=True)}" class="dlc-added-row dlc-add-row" title="Pick this file">+</a></div></div>
    {_rd_hint(app, item)}
  </div>""")
            continue
        out.append(f"""
  <div class="field-group">
    <label class="field-label" style="display:flex;align-items:center;gap:0.4rem;min-width:0">{label_span}
      <span id="{dom}-upload-status" class="upload-status" style="display:none">Uploading<span class="spinner"></span></span></label>
    {_rd_browser(state, app, picked, item)}
    {_rd_hint(app, item)}
  </div>""")
    return "".join(out), all_ok


def _rd_left_html(state, games, reports, app, picked):
    manual = bool(app) and recomp_manual.is_manual(app)
    name_html = ""
    search_html = "" if state.get("rd_edit_appid") else _rd_search_bar_html()
    parts = [f'<div class="field-group"><label class="field-label">Console <span class="required-asterisk">*</span></label>{_rd_console_html(state, games)}</div>']
    ready = False
    parts.append(f'<div class="field-group"><label class="field-label">Game <span class="required-asterisk">*</span></label>'
                 f'{_rd_game_html(state, games, reports)}</div>')
    if app and manual:
        parts.append(_rd_manual_html(app))
        ready = True
    elif app:
        inputs_html, ready = _rd_inputs_html(state, app, picked)
        dest, ctx = _rd_settings_target(app, state)
        settings_html = _rd_settings_html(app, dest, ctx, open_all=True)
        tab = "settings" if settings_html and state.get("rd_tab") == "settings" else "files"
        if settings_html:
            # Two tabs, like the Upload/local toggle: the files, and the
            # game's own settings.
            files_href = html.escape(_rd_url(state, picked, rd_tab=""), quote=True)
            set_href = html.escape(_rd_url(state, picked, rd_tab="settings"), quote=True)
            parts.append(f'<div class="rd-tabs">'
                         f'<a class="rd-tab{" active" if tab == "files" else ""}" href="{files_href}">Files</a>'
                         f'<a class="rd-tab{" active" if tab == "settings" else ""}" href="{set_href}">Game Settings</a></div>')
        if tab == "settings":
            parts.append(settings_html)
        else:
            parts.append(inputs_html)
        collection = recomps.collection_games(app)
        if collection:
            # One shortcut to the recomp's own launcher; the games whose
            # files are picked are the ones playable there.
            ready_ids = {g["id"] for g in recomps.ready_games(app, picked)}
            ready = ready and bool(ready_ids)
    if app:
        # The shortcut is named after the game, not the project.
        name = state.get("rd_edit_name") or _rd_shortcut_name(app)
        name_html = f"""<div class="field-group">
    <label class="field-label" for="rd-name-field">Name</label>
    <div class="field-with-clear">
      <img class="name-field-icon" src="/vendor/name-field-wand.webp" alt="">
      <input type="text" name="rd_match_name" id="rd-name-field" form="{_ADD_FORM_ID}" value="{html.escape(name, quote=True)}" placeholder="Shortcut name">
      <a href="javascript:void(0)" class="field-clear-btn" title="Clear name" onclick="var f=document.getElementById('rd-name-field'); f.value=''; f.focus()">&#10005;</a>
    </div>
  </div>"""
    parts.append('<div class="selfsteam-spacer"></div>')
    if manual:
        parts.append('<div class="hint-row"><span class="info-icon">i</span>'
                     '<span>Launcher will ask for game file and might not be game mode or controller friendly</span></div>')
    parts.append('<div id="rd-create-error" class="rd-create-error" hidden></div>')  # Create's failure, said in red
    parts.append(name_html)
    if app and ready:
        label = "Save Shortcut" if state.get("rd_edit_appid") else "Create Steam Shortcut"
        button = f'<button type="button" id="selfsteam-add-button" onclick="selfsteamRdCreate(this)">{label}</button>'
    else:
        button = ('<button type="button" id="selfsteam-add-button" disabled style="opacity:0.45;cursor:not-allowed">'
                  'Create Steam Shortcut</button>')
    return f"""
<div class="card">{search_html}
  <div class="rd-left-scroll" style="display:flex;flex-direction:column;gap:0.9rem;flex:1;min-height:0;min-width:0;overflow-y:auto;overflow-x:hidden;padding:2px">{"".join(parts)}</div>
  {button}
</div>"""


def _rd_middle_html(state, picked, matches, app):
    term = state.get("rd_sgdb_q") or ("" if state.get("rd_sgdb_cleared") else
                                      (matches[0]["name"] if matches else _rd_shortcut_name(app) if app else ""))
    hidden = "".join(f'<input type="hidden" name="{k}" value="{html.escape(v, quote=True)}">'
                     for k, v in state.items() if v and k not in ("rd_sgdb_q", "rd_match", "rd_resolved", "rd_sgdb_cleared"))
    hidden += "".join(f'<input type="hidden" name="inp_{html.escape(k, quote=True)}" value="{html.escape(v, quote=True)}">'
                      for k, v in picked.items())
    disabled = "" if (app and sgdb.has_api_key()) else " disabled"
    clear_href = _rd_url(state, picked, rd_sgdb_q="", rd_match="", rd_resolved="", rd_sgdb_cleared="1")
    if matches and sgdb.has_api_key() and matches[0].get("id") is not None:
        selected = _picked_match_index(state.get("rd_match"), matches) or 0
        rows = "".join(f'<a class="{"selected" if i == selected else ""}" href="{html.escape(_rd_url(state, picked, rd_match=str(m["id"])), quote=True)}" data-keep-fields>{html.escape(m["name"])}</a>'
                       for i, m in enumerate(matches))
        list_html = f'<div class="boxed-list">{rows}</div>'
    else:
        list_html = _placeholder_matches_html()
    return f"""
<div class="card">
<form action="/recomps" method="get">
  {hidden}
  <div class="search-field-row">
    <div class="field-with-clear">
      <input type="text" name="rd_sgdb_q" value="{html.escape(term.lower())}" placeholder="SGDB search"{disabled}>
      <a href="{html.escape(clear_href, quote=True)}" class="field-clear-btn" title="Clear">&#10005;</a>
    </div>
    <button type="submit" class="search-submit-btn" title="Search"{disabled}>{_SEARCH_ICON_SVG}</button>
  </div>
</form>
  <div class="field-group" style="flex:1;min-height:0">
    <h2>SGDB matches</h2>
    {list_html}
  </div>
</div>"""


_RD_ART_FIELDS = {"grid_vertical": "cover", "grid_horizontal": "grid", "hero": "hero", "logo": "logo", "icon": "icon"}

_RD_JS = """<script>
// A folder input from uploads: each file sent on its own into the same
// folder, then the page follows the last answer.
// Uploads run in the background: the page can be used meanwhile (pick
// an update while the base game uploads). Each file lands in its slot
// when done, merged into whatever the page shows by then.
window.selfsteamRdUploads = window.selfsteamRdUploads || {};
function selfsteamRdShowUploads() {
  document.querySelectorAll(".rd-upload-progress").forEach(function (el) { el.style.display = "none"; });
  Object.keys(window.selfsteamRdUploads).forEach(function (slot) {
    var u = window.selfsteamRdUploads[slot];
    var el = document.getElementById("rd-" + slot + "-progress");
    if (!el) return;
    el.style.display = "inline-flex";
    el.innerHTML = u.error ? u.error : "Uploading " + u.pct + "%%" + '<span class="spinner"></span>';
    el.classList.toggle("upload-error", !!u.error);
  });
}
// Finished uploads, kept until the page shows them: a page change that
// was already on its way when one finished would otherwise drop it.
window.selfsteamRdLanded = window.selfsteamRdLanded || {};
function selfsteamRdLand() {
  var q = new URLSearchParams(location.search), missing = false;
  Object.keys(window.selfsteamRdLanded).forEach(function (slot) {
    if (q.get("inp_" + slot) === window.selfsteamRdLanded[slot]) { delete window.selfsteamRdLanded[slot]; return; }
    q.set("inp_" + slot, window.selfsteamRdLanded[slot]);
    selfsteamRdHold(q, slot, false);
    if (q.get("rd_pick") === slot) { q.delete("rd_pick"); q.delete("rd_dir"); }
    missing = true;
  });
  if (missing) selfsteamTabFetch(location.pathname + "?" + q.toString(), SELFSTEAM_PAGE_SWAP_IDS);
}
window.selfsteamAfterSwap = function () { selfsteamRdShowUploads(); selfsteamRdLand(); };
window.addEventListener("beforeunload", function (e) {
  if (Object.keys(window.selfsteamRdUploads).some(function (k) { return !window.selfsteamRdUploads[k].error; })) e.preventDefault();
});
// rd_hold: slots uploading, so the page doesn't open their pickers.
function selfsteamRdHold(q, slot, on) {
  var held = (q.get("rd_hold") || "").split(",").filter(function (s) { return s && s !== slot; });
  if (on) held.push(slot);
  if (held.length) q.set("rd_hold", held.join(",")); else q.delete("rd_hold");
}
function selfsteamRdUpload(input, slot) {
  var file = input.files[0];
  if (!file) return;
  var action = input.form.action + "&many=1";
  var u = window.selfsteamRdUploads[slot] = {pct: 0};
  var data = new FormData();
  data.append("file", file);
  var xhr = new XMLHttpRequest();
  xhr.open("POST", action);
  xhr.upload.onprogress = function (e) {
    if (e.lengthComputable) { u.pct = Math.floor(e.loaded * 100 / e.total); selfsteamRdShowUploads(); }
  };
  xhr.onload = function () {
    var j = null;
    try { j = JSON.parse(xhr.responseText); } catch (err) {}
    if (xhr.status !== 200 || !j || !j.path) { u.error = "Upload failed, try again"; selfsteamRdShowUploads(); return; }
    delete window.selfsteamRdUploads[slot];
    // Into the page as it is now, not as it was when the upload began.
    window.selfsteamRdLanded[slot] = j.path;
    selfsteamRdLand();
  };
  xhr.onerror = function () { u.error = "Upload failed, try again"; selfsteamRdShowUploads(); };
  xhr.send(data);
  // Its picker closes; the row shows the progress.
  var q = new URLSearchParams(location.search);
  if (q.get("rd_pick") === slot) { q.delete("rd_pick"); q.delete("rd_dir"); }
  selfsteamRdHold(q, slot, true);
  selfsteamTabFetch(location.pathname + "?" + q.toString(), SELFSTEAM_PAGE_SWAP_IDS);
}
function selfsteamRdUploadMany(input) {
  var form = input.form, files = Array.prototype.slice.call(input.files), last = null;
  var next = function () {
    if (!files.length) { if (last) location.href = last; return; }
    var data = new FormData();
    data.append("file", files.shift());
    fetch(form.action + "&many=1", {method: "POST", body: data}).then(function (r) { return r.json(); })
      .then(function (j) { last = j.url; next(); });
  };
  next();
}
// Search box at the top: live, like the Apps tab's own. Answers that
// come back after a newer search are dropped.
var selfsteamRdSearchTimer = null, selfsteamRdSearchRun = 0;
function selfsteamRdSearch(wait) {
  clearTimeout(selfsteamRdSearchTimer);
  var run = ++selfsteamRdSearchRun;
  selfsteamRdSearchTimer = setTimeout(function () {
    var query = document.getElementById("rd-search-input").value;
    if (!query.trim()) { selfsteamRdSearchClose(); document.getElementById("rd-search-panel").innerHTML = ""; return; }
    fetch("/recomps/search?q=" + encodeURIComponent(query))
      .then(function (r) { if (!r.ok) throw new Error("bad status"); return r.json(); })
      .then(function (result) {
        var panel = document.getElementById("rd-search-panel");
        if (run !== selfsteamRdSearchRun || !panel) return;
        panel.innerHTML = result.html;
        panel.scrollTop = 0;
        selfsteamRdSearchOpen();
      }).catch(function () {});
  }, wait);
}
function selfsteamRdSearchOpen() {
  var panel = document.getElementById("rd-search-panel");
  document.querySelectorAll(".console-picker-panel").forEach(function (p) { p.hidden = p !== panel || !panel.innerHTML; });
}
function selfsteamRdSearchClose() { document.getElementById("rd-search-panel").hidden = true; }
function selfsteamRdSearchClear() {
  var input = document.getElementById("rd-search-input");
  input.value = "";
  selfsteamRdSearch(0);
  input.focus();
}
function selfsteamRdToggle(event, id) {
  event.stopPropagation();
  document.querySelectorAll(".console-picker-panel").forEach(function (p) { if (p.id !== id + "-panel") p.hidden = true; });
  var panel = document.getElementById(id + "-panel");
  if (panel) panel.hidden = !panel.hidden;
}
document.addEventListener("click", function () {
  document.querySelectorAll(".console-picker-panel").forEach(function (p) { p.hidden = true; });
});
function selfsteamRdCreate(button) {
  var form = document.getElementById("%s");
  var data = new URLSearchParams(new FormData(form));
  document.querySelectorAll('[form="%s"]').forEach(function (el) {
    if ((el.type === "radio" || el.type === "checkbox") && !el.checked) return;
    if (el.name) data.set(el.name, el.value);
  });
  button.disabled = true;
  selfsteamLockPage(true);
  // A failure is said in red above the button, which goes back to its
  // own label so trying again is one press.
  var label = button.dataset.label || (button.dataset.label = button.textContent);
  var errorLine = document.getElementById("rd-create-error");
  if (!errorLine) {
    errorLine = document.createElement("div");
    errorLine.id = "rd-create-error";
    errorLine.className = "rd-create-error";
    button.parentNode.insertBefore(errorLine, button);
  }
  errorLine.textContent = ""; errorLine.hidden = true;
  var fail = function (text) {
    errorLine.textContent = text; errorLine.hidden = false;
    button.textContent = label; button.disabled = false; selfsteamLockPage(false);
  };
  var busy = function (text) {
    button.textContent = text;
    button.insertAdjacentHTML("beforeend", '<span class="spinner"></span>');
  };
  busy("Starting");
  fetch("/recomps/add", {method: "POST", body: data}).then(function (r) { return r.json(); }).then(function (j) {
    if (!j.ok) { fail(j.error || "Could not start"); return; }
    window.selfsteamCancelCreate = function () {
      navigator.sendBeacon("/recomps/cancel?id=" + encodeURIComponent(j.id));
    };
    var poll = function () {
      fetch("/recomps/status?id=" + encodeURIComponent(j.id)).then(function (r) { return r.json(); }).then(function (s) {
        if (s.error) {
          window.selfsteamCancelCreate = null;
          fail(s.error); return;
        }
        if (s.start_html) {
          // Installed, but which file starts it isn't clear: picked here,
          // then Create again.
          window.selfsteamCancelCreate = null;
          var slot = document.getElementById("rd-start-slot");
          slot.innerHTML = s.start_html;
          button.textContent = "Pick the file that starts the game"; button.disabled = true; selfsteamLockPage(false);
          slot.querySelector("select").addEventListener("change", function () {
            button.disabled = !this.value;
            button.textContent = this.value ? "Create Steam Shortcut" : "Pick the file that starts the game";
          });
          slot.scrollIntoView({block: "nearest"});
          return;
        }
        if (s.done) { window.selfsteamCancelCreate = null; location.href = "/"; return; }
        if (!s.running) {
          // No such job any more: SelfSteam restarted while it ran.
          window.selfsteamCancelCreate = null;
          button.textContent = "Interrupted, try again"; button.disabled = false; selfsteamLockPage(false); return;
        }
        busy(s.step || "Working");
        setTimeout(poll, 1000);
      }).catch(function () { setTimeout(poll, 2000); });
    };
    poll();
  }).catch(function () {
    button.textContent = "Could not start, try again"; button.disabled = false; selfsteamLockPage(false);
  });
}
</script>""" % (_ADD_FORM_ID, _ADD_FORM_ID)


def render_rnd(params):
    state = _rd_state(params)
    if not any(k.startswith(("rd_", "inp_")) for k in params):
        recomps.refresh()  # just opened, nothing picked yet
    try:
        app = recomps.find(state["rd_game"]) if state.get("rd_game") else None
        manual = bool(app) and recomp_manual.is_manual(app)
        games = _rd_games()
    except Exception as e:  # noqa: BLE001 -- shown, the page still loads
        return render(f'<div class="card"><p class="recomp-msg bad">Could not load the RnD list: {html.escape(str(e))}</p></div>',
                      page_title="Add recomp/decomp", title_html=_rd_rl_title(), extra_head=_RECOMP_CSS)
    reports = recomps.scores()
    if app and not manual and recomps.unsupported_reason(app):
        app = None
    if app and not state.get("rd_console"):
        state["rd_console"] = app.get("origin") or ""
    if not app and not any(g["origin"] == state.get("rd_console") and not g["reason"] for g in games):
        state["rd_console"] = ""
    picked = _rd_picked(app, params) if app and not manual else {}

    extra_head = _RECOMP_CSS + _RD_SETTINGS_CSS + """<style>
.rd-dot { display:inline-block; width:12px; height:12px; border-radius:50%; flex:0 0 12px; margin-right:6px; }
.rd-status { flex:0 0 auto; margin-left:auto; display:inline-flex; align-items:center; white-space:nowrap; font-size:0.78rem; opacity:0.85; }
/* A game's row: a long name takes up to two lines and a long project
   name is cut short; the badges and the reports have their own line. */
.rd-game-row { color: inherit; text-decoration: none; }
.rd-off { opacity: 0.45; cursor: not-allowed; }
.rd-game-row .apps-card-name, #rd-game-picker .console-picker-name {
  display: -webkit-box; -webkit-box-orient: vertical; -webkit-line-clamp: 2; overflow: hidden; overflow-wrap: anywhere; line-height: 1.25; }
.rd-line { display: flex; align-items: center; justify-content: space-between; gap: 0.6rem; margin-top: 0.3rem; }
.rd-picked { flex: 1; min-width: 0; display: flex; flex-direction: column; align-items: flex-start; gap: 0.3rem; }
.rd-picked .console-picker-name { flex: none; text-align: left; }
#rd-game-picker .console-picker-trigger { height: auto; }
.rd-badges { flex: 0 0 auto; display: inline-flex; align-items: center; gap: 0.4rem; }
.rd-easy { display: inline-flex; align-items: center; gap: 4px; height: 19px; padding: 0 7px; border-radius: 5px;
  font-weight: 700; font-size: 0.7rem; line-height: 1; white-space: nowrap; background: #34f2e8; color: #04201f; }
.rd-search-note { padding: 0.6rem 0.8rem; font-size: 0.85rem; color: var(--text-dim); text-align: center; }
#rd-search-panel { z-index: 30; max-height: 60vh; }
#rd-game-panel, #rd-search-panel { container-type: inline-size; }
@container (max-width: 460px) { .rd-wide { display: none; } }
#rd-console-picker .apps-card-icon { object-fit: contain; }
.rd-row { display: flex; align-items: center; gap: 0.6rem; padding: 0.5rem 0.6rem; border-radius: 6px; color: inherit; text-decoration: none; font-size: 0.9rem; }
.rd-row:hover, .rd-row:focus { background: rgba(126,87,194,0.12); }
.rd-row-selected { font-weight: 700; }
.rd-hint { display: flex; align-items: center; gap: 0.5rem; margin-top: 0.5rem; font-size: 0.95rem; color: var(--text-dim); }
.rd-hint b { color: var(--text); }
.rd-left-scroll input[type=file] { max-width: 100%; box-sizing: border-box; }
.rd-left-scroll .field-with-clear { box-sizing: border-box; max-width: 100%; }
.rd-hint { align-items: flex-start; background: #e8f1fd; border: 1px solid #b6d2f7; border-left: 4px solid #1e88e5;
  border-radius: 8px; padding: 0.6rem 0.8rem; color: #33475b; }
.rd-hint .rd-hint-i { color: #1e88e5; margin-top: 1px; }
.rd-hint-help { margin-top: 0.3rem; font-size: 0.85rem; }
@media (max-width: 700px) { .selfsteam-header-title strong:has(.rd-rl-head) { white-space: normal; font-size: 1.15rem; line-height: 1.5; } .selfsteam-header-title .rd-rl-logo { height: 1.2rem; } }
.rd-rl-head { color: inherit; text-decoration: none; white-space: nowrap; }
.rd-deck { display: inline-flex; flex: none; }
#rd-start-slot:empty { display: none; }
.rd-rl-logo { height: 1.3rem; width: auto; vertical-align: baseline; transform: translateY(0.3rem); } /* its baseline is 23% up from its bottom */
.rd-hint-list { margin: 0.25rem 0 0; padding-left: 1.1rem; }
.rd-hint-list li { margin: 0.1rem 0; }
.rd-hint-i { flex: 0 0 20px; width: 20px; height: 20px; border-radius: 50%; border: 2px solid currentColor;
  display: inline-flex; align-items: center; justify-content: center; font: italic 700 0.75rem/1 Georgia, serif; }
.rd-row-name { flex: 1; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
/* Wordmark logos need more width than a square; white ones are shown
   black on the light page (Dark Reader's own css below undoes it). */
#rd-console-picker .apps-card-icon.rd-mono { filter: invert(1); background: transparent; }
/* PC's and CD-i's icons are their own square tiles: fill the whole box. */
#rd-console-picker .apps-card-icon.rd-fill { object-fit: cover; }
.rd-expected { font-size:0.85rem; padding:6px 10px; border-radius:8px; background:rgba(126,87,194,0.12); border-left:3px solid #7e57c2; margin:4px 0; }
.rd-place { padding:2px 10px; border-radius:999px; background:rgba(126,87,194,0.15); text-decoration:none; color:inherit; font-size:0.8rem; font-weight:700; }
</style>"""
    matches, candidates = [], {}
    if app and not state.get("rd_resolved"):
        # Same quick page then SGDB search as /custom: show the panels
        # at once, then reload with the search done.
        extra_head += f'<meta http-equiv="refresh" content="0;url={html.escape(_rd_url(state, picked, rd_resolved="1"), quote=True)}">'
        right = _ra_loading_artwork_html()
    else:
        if app:
            name = _rd_shortcut_name(app)
            matches = _resolve_matches(name, service_resolver.Resolved(name=name), state.get("rd_sgdb_q"))
            clicked = _picked_match_index(state.get("rd_match"), matches)
            if matches and matches[clicked or 0].get("id") is not None:
                candidates = _fetch_candidates(matches[clicked or 0]["id"])
            # RecompLauncher's own artwork first, so it is the default
            # pick; second once a match was clicked, whose artwork leads.
            for basename, field in _RD_ART_FIELDS.items():
                url = app.get(field)
                if url:
                    found = list(candidates.get(basename) or [])
                    lead = 0 if clicked is None else 1
                    candidates[basename] = found[:lead] + [{"url": url, "thumb": url}] + found[lead:]
        right = _artwork_picker_html(candidates, prefix="rd_")

    add_form = ""
    if app:
        hidden = "".join(f'<input type="hidden" name="inp_{html.escape(k, quote=True)}" value="{html.escape(v, quote=True)}">'
                         for k, v in picked.items())
        add_form = (f'<form id="{_ADD_FORM_ID}" onsubmit="return false">'
                    f'<input type="hidden" name="id" value="{html.escape(app["id"], quote=True)}">{hidden}'
                    + "".join(f'<input type="hidden" name="{k}" value="{html.escape(state.get(k) or "", quote=True)}">'
                              for k in ("rd_edit_appid", "rd_edit_name"))
                    + '</form>')
    body = f"""
<div id="selfsteam-add-form-slot">{add_form}</div>
<div class="selfsteam-columns" id="selfsteam-page-columns">
  <div class="selfsteam-left">{_rd_left_html(state, games, reports, app, picked)}</div>
  <div class="selfsteam-middle">{_rd_middle_html(state, picked, matches, app)}</div>
  <div class="selfsteam-right"><div class="card artwork-card">{right}</div></div>
</div>{_RD_JS}"""
    return render(body, page_title="Add recomp/decomp", title_html=_rd_rl_title(), extra_head=extra_head)


# Create on the other tabs runs in its request: leaving the page sends
# /add/cancel with the Create's token, and the shortcut is then not
# queued (the downloads it already made stay, for the next try).
_add_thread = threading.local()
_add_cancelled = set()
_add_cancel_lock = threading.Lock()


def _add_cancelled_now():
    token = getattr(_add_thread, "token", "")
    with _add_cancel_lock:
        return bool(token) and token in _add_cancelled


def _guard_queue(fn):
    def wrapped(*args, **kwargs):
        if _add_cancelled_now():
            raise RuntimeError("Cancelled")
        return fn(*args, **kwargs)
    return wrapped


pending_queue.add = _guard_queue(pending_queue.add)
pending_queue.add_custom = _guard_queue(pending_queue.add_custom)


# One setup job per recomp id: download, setup step, queue the shortcut.
_recomp_jobs = {}
_recomp_jobs_lock = threading.Lock()


def _recomp_job(app_id):
    with _recomp_jobs_lock:
        job = dict(_recomp_jobs.get(app_id) or {})
    job.pop("proc", None)
    return job


class _Cancelled(Exception):
    pass


def _any_recomp_job_running():
    with _recomp_jobs_lock:
        return any(job.get("running") for job in _recomp_jobs.values())


def _recomp_job_update(app_id, **fields):
    with _recomp_jobs_lock:
        job = _recomp_jobs.setdefault(app_id, {"lines": []})
        # Each step reports here, so a cancelled job stops at its next one.
        if job.get("cancel") and job.get("running") and fields.get("running") is not False:
            raise _Cancelled()
        line = fields.pop("line", None)
        if line is not None:
            job["lines"] = (job["lines"] + [line])[-30:]
        job.update(fields)


def _recomp_job_proc(app_id, proc):
    """The running setup program, ended at once if Cancel came first."""
    with _recomp_jobs_lock:
        job = _recomp_jobs.setdefault(app_id, {"lines": []})
        job["proc"] = proc
        cancelled = job.get("cancel")
    if cancelled:
        proc.terminate()
        raise _Cancelled()


def _cancel_recomp_job(app_id):
    """Going back from the page while Create runs: the job stops at its
    next step, and a running setup program is ended now."""
    with _recomp_jobs_lock:
        job = _recomp_jobs.get(app_id)
        if not job or not job.get("running"):
            return
        job["cancel"] = True
        proc = job.get("proc")
    if proc and proc.poll() is None:
        proc.terminate()


def _rd_installed(app):
    """Set up already (made by an earlier Create): its settings on the
    Add page change the game's own files, which it reads, not ones kept
    for a Create that would not run setup again."""
    dest = recomps.install_dir(app)
    return any(recomp_settings.config_path(app, dest, c) and os.path.isfile(recomp_settings.config_path(app, dest, c))
               for c in recomp_settings.configs(app))


def _rd_pending_dir(app_id):
    """Where settings picked before Create are kept: the game's files
    do not exist yet, so they are written here as if this were the
    install, then carried over (see _rd_apply_pending_settings)."""
    return os.path.join(_HOME_DIR, ".local", "share", "selfsteam", "recomps", ".settings-pending", app_id)


def _rd_apply_pending_settings(app, dest):
    pending = _rd_pending_dir(app["id"])
    if not os.path.isdir(pending):
        return []
    record = recomp_settings.read_record(pending)
    changed = record.get("_changed") or []
    chosen = recomp_settings.current(app, pending)
    args = []
    kept = {}
    for s in recomp_settings.settings(app):
        if s["id"] not in changed:
            continue
        if s["in"] == recomp_settings.ARGS:
            kept[s["id"]] = chosen[s["id"]]
            continue
        try:
            recomp_settings.apply(app, dest, s["id"], chosen[s["id"]])
        except Exception:  # noqa: BLE001 -- the game's own default stays
            pass
    if kept:
        recomp_settings.write_record(dest, {**recomp_settings.read_record(dest), **kept})
    args = recomp_settings.launch_args(app, dest)
    shutil.rmtree(pending, ignore_errors=True)
    return args


def _rd_settings_target(app, state):
    """(folder, ctx) the Settings tab reads and writes: the installed
    game when editing its shortcut, else the settings kept for Create."""
    appid = state.get("rd_edit_appid")
    if appid and os.path.isdir(recomps.install_dir(app)):
        return recomps.install_dir(app), {"rd_set_id": app["id"], "rd_set_appid": appid,
                                          "rd_set_name": state.get("rd_edit_name") or ""}
    if _rd_installed(app):
        return recomps.install_dir(app), {"rd_set_id": app["id"]}
    return _rd_pending_dir(app["id"]), {"rd_set_id": app["id"]}


# A recomp's own "restart to apply" sentences, said one clear way.
_RD_RESTART_SENTENCES = re.compile(
    r"(?:Restart to apply|Applies after restarting(?: the game)?|Takes effect after restarting the game|"
    r"Applies after a restart|Restart required|Applies on restart|Restart the game to apply|"
    r"Restart the game after changing this setting)\.?", re.I)
# Sentences that ask for a restart of the game or Steam: shown in bold.
_RD_RESTART_BOLD = re.compile(
    r"(?:[^.;()]|\.(?=\d))*(?:next time the game starts|restart(?:ing|s)? (?:the game|steam)|after (?:a )?restart\b|"
    r"requires restarting)(?:[^.;()]|\.(?=\d))*[.]?", re.I)


def _rd_help_html(text):
    text = _RD_RESTART_SENTENCES.sub("Applies next time the game starts.", text)
    escaped = html.escape(text)
    return _RD_RESTART_BOLD.sub(lambda m: f"<b>{m.group(0)}</b>" if m.group(0).strip() else m.group(0), escaped)


def _rd_settings_html(app, dest, ctx, open_all=False):
    """The recomp's own settings, grouped as its developer lists them:
    a dropdown per choice and a slider per range, each saved as soon as
    it changes (POST /recomps/setting). ctx: the hidden fields that say
    which settings these are (rd_set_id, and rd_set_appid/name when
    editing a shortcut)."""
    all_settings = [s for s in recomp_settings.settings(app)
                    if s["in"] == recomp_settings.ARGS or recomp_settings.config_path(app, dest, s["in"])]
    if not all_settings:
        return ""
    chosen = recomp_settings.current(app, dest)
    values = recomp_settings.key_values(app, chosen)
    groups = {}
    for s in all_settings:
        if recomp_settings.visible(s, values):
            groups.setdefault(s["group"], []).append(s)

    def row(s):
        sid = html.escape(s["id"], quote=True)
        if s["kind"] == "slider":
            sl = s["slider"]
            v = chosen[s["id"]]
            control = (f'<div class="rd-set-slider"><input type="range" data-setting="{sid}" min="{sl["min"]:g}" max="{sl["max"]:g}" '
                       f'step="{sl["step"]:g}" value="{v:g}" oninput="this.nextElementSibling.textContent=this.value" '
                       f'onchange="selfsteamRdSetting(this)"><span>{v:g}</span></div>')
        else:
            opts = "".join(f'<option value="{i}"{" selected" if i == chosen[s["id"]] else ""}>{html.escape(c["label"])}</option>'
                           for i, c in enumerate(s["choices"]))
            control = f'<select class="rd-set-select" data-setting="{sid}" onchange="selfsteamRdSetting(this)">{opts}</select>'
        help_html = f'<div class="rd-set-help">{_rd_help_html(s["help"])}</div>' if s["help"] else ""
        return f'<div class="rd-set-row"><label class="rd-set-label">{html.escape(s["label"])}</label>{control}{help_html}</div>'

    blocks = []
    for group, items in groups.items():
        main = "".join(row(s) for s in items if not s["advanced"])
        adv = "".join(row(s) for s in items if s["advanced"])
        if adv and main:  # a group of only advanced ones is its own fold already
            adv = f'<details class="rd-set-adv"><summary>Advanced</summary>{adv}</details>'
        is_open = " open" if open_all else ""
        blocks.append(f'<details class="rd-set-group" data-group="{html.escape(group, quote=True)}"{is_open}>'
                      f'<summary>{html.escape(group)}</summary>{main}{adv}</details>')
    hidden = "".join(f'<input type="hidden" name="{html.escape(k)}" value="{html.escape(str(v), quote=True)}">'
                     for k, v in ctx.items())
    rl = html.escape(f"https://recomplauncher.com/game/{app['id']}", quote=True)
    top = ('<button type="button" class="secondary rd-set-defaults" data-setting="" value="" '
           'onclick="selfsteamRdSetting(this, true)">Set defaults</button>')
    bottom = (f'<div class="rd-hint"><span class="rd-hint-i">i</span><div>More settings could be available in game, '
              f'check the <a href="{rl}" target="_blank" rel="noopener">RecompLauncher readme</a> for this game.</div></div>')
    return (f'<div id="rd-settings" class="rd-settings">{hidden}'
            f'<div class="rd-set-top">{bottom}{top}</div>{"".join(blocks)}</div>')


_RD_SETTINGS_CSS = """<style>
.rd-settings { display:flex; flex-direction:column; gap:0.5rem; }
.rd-set-group { border:1px solid var(--border, #ddd); border-radius:10px; padding:0.2rem 0.8rem; }
.rd-set-group > summary { cursor:pointer; font-weight:700; padding:0.5rem 0; }
.rd-set-adv > summary { cursor:pointer; padding:0.4rem 0; color:var(--text-dim); font-size:0.9rem; }
.rd-set-row { display:flex; flex-direction:column; gap:0.25rem; margin:0.2rem 0 0.8rem; }
.rd-set-label { font-weight:600; font-size:0.9rem; }
.rd-set-select { width:100%; padding:0.55rem 0.7rem; border-radius:10px; border:1px solid var(--border, #ccc);
  background:var(--card-bg, #fff); color:inherit; font:inherit; }
.rd-set-slider { display:flex; align-items:center; gap:0.6rem; }
.rd-set-slider input { flex:1; }
.rd-set-slider span { min-width:2.5rem; text-align:right; font-variant-numeric:tabular-nums; }
.rd-set-help { font-size:0.8rem; color:var(--text-dim); }
.rd-set-help b, .rd-set-note b { color:var(--text, inherit); font-weight:700; }
.rd-toast { position:fixed; left:50%; bottom:2rem; transform:translate(-50%, 1rem); z-index:1000;
  display:flex; align-items:center; gap:0.5rem; padding:0.7rem 1.2rem; border-radius:999px;
  background:#22c55e; color:#fff; font-weight:700; box-shadow:0 6px 20px rgba(0,0,0,0.25);
  opacity:0; transition:opacity 0.2s, transform 0.2s; pointer-events:none; }
.rd-toast.show { opacity:1; transform:translate(-50%, 0); }
.rd-set-note { font-size:0.85rem; color:var(--text-dim); }
.rd-set-defaults { width:auto; padding:0.45rem 1rem; }
.rd-set-top { display:flex; align-items:stretch; gap:0.6rem; }
.rd-set-top .rd-hint { flex:1; margin-top:0; }
.rd-set-top .rd-set-defaults { flex:0 0 auto; height:auto; margin:0; }
.rd-tabs { display:flex; gap:0.2rem; border-bottom:2px solid var(--border, #ddd); }
.rd-tab { padding:0.55rem 1rem; color:var(--text-dim); text-decoration:none; font-weight:600;
  border-bottom:3px solid transparent; margin-bottom:-2px; border-radius:8px 8px 0 0; }
.rd-tab:hover { color:inherit; background:rgba(126,87,194,0.08); }
.rd-tab.active { color:var(--text, inherit); border-bottom-color:#1e88e5; }
</style>
<script>
function selfsteamRdToast(text) {
  var t = document.getElementById("rd-toast");
  if (!t) {
    t = document.createElement("div");
    t.id = "rd-toast"; t.className = "rd-toast"; t.setAttribute("role", "status");
    document.body.appendChild(t);
  }
  t.innerHTML = "&#10003; " + text;
  t.classList.add("show");
  clearTimeout(t._hide);
  t._hide = setTimeout(function () { t.classList.remove("show"); }, 2200);
}
function selfsteamRdSetting(el, defaults) {
  var box = document.getElementById("rd-settings");
  var data = new URLSearchParams();
  box.querySelectorAll('input[type=hidden]').forEach(function (h) { data.set(h.name, h.value); });
  data.set("rd_setting", el.dataset.setting || "");
  data.set("rd_value", el.value || "");
  if (defaults) data.set("rd_defaults", "1");
  var open = [];
  box.querySelectorAll("details[open]").forEach(function (d) { open.push((d.dataset.group || "") + "|" + d.className); });
  var y = box.closest(".rd-left-scroll") ? box.closest(".rd-left-scroll").scrollTop : null;
  fetch("/recomps/setting", {method: "POST", body: data}).then(function (r) { return r.text(); }).then(function (t) {
    var tmp = document.createElement("div");
    tmp.innerHTML = t;
    var fresh = tmp.firstElementChild;
    if (!fresh) return;
    box.replaceWith(fresh);
    if (!fresh.querySelector(".recomp-msg.bad")) selfsteamRdToast(defaults ? "Defaults applied" : "Setting applied");
    fresh.querySelectorAll("details").forEach(function (d) {
      var g = d.dataset.group || (d.closest(".rd-set-group") ? d.closest(".rd-set-group").dataset.group : "");
      if (open.indexOf((d.dataset.group || "") + "|" + d.className) >= 0 && d.classList.contains("rd-set-group")) d.open = true;
    });
    open.forEach(function (key) {
      if (key.indexOf("|rd-set-adv") >= 0) fresh.querySelectorAll(".rd-set-adv").forEach(function (d) { d.open = true; });
    });
    if (y !== null && fresh.closest(".rd-left-scroll")) fresh.closest(".rd-left-scroll").scrollTop = y;
  });
}
</script>"""


def _handle_rd_setting(params):
    """POST /recomps/setting: save one setting, answer with the section
    again (a setting can show or hide others)."""
    rid = (params.get("rd_set_id") or [""])[0]
    appid = (params.get("rd_set_appid") or [""])[0]
    name = (params.get("rd_set_name") or [""])[0]
    app = recomps.find(rid)
    if not app:
        return '<div id="rd-settings"><p class="recomp-msg bad">Unknown recomp</p></div>'
    editing = bool(appid)
    dest = recomps.install_dir(app) if (editing or _rd_installed(app)) else _rd_pending_dir(rid)
    ctx = {"rd_set_id": rid}
    if editing:
        ctx.update({"rd_set_appid": appid, "rd_set_name": name})
    setting = (params.get("rd_setting") or [""])[0]
    value = (params.get("rd_value") or [""])[0]
    defaults = bool(params.get("rd_defaults"))
    note = ""
    try:
        os.makedirs(dest, exist_ok=True)
        if defaults:
            arg_changes = []
            for one in recomp_settings.settings(app):
                if one["in"] != recomp_settings.ARGS and not recomp_settings.config_path(app, dest, one["in"]):
                    continue
                result = recomp_settings.apply(app, dest, one["id"], recomp_settings.default_value(one))
                if result is not None:
                    arg_changes.append(result)
            if not editing:
                # Nothing left to carry over at Create: the game's own defaults.
                shutil.rmtree(dest, ignore_errors=True)
            changed_args = None
            if editing and arg_changes:
                changed_args = ([a for old, _ in arg_changes for a in old], [a for _, new in arg_changes for a in new])
        else:
            changed_args = recomp_settings.apply(app, dest, setting, value)
            if not editing:
                record = recomp_settings.read_record(dest)
                record["_changed"] = sorted(set(record.get("_changed") or []) | {setting})
                recomp_settings.write_record(dest, record)
        if editing and changed_args is not None:
            old, new = (" ".join(recomps._quote(a) for a in x) for x in changed_args)
            shortcut = next((s for s in create_webapp.list_gridge_shortcuts() if str(s.get("appid")) == appid), None)
            options = pending_queue.queued_launch_options(appid)
            if options is None:
                options = (shortcut or {}).get("launch_options") or ""
            if old and old in options:
                options = options.replace(old, new)
            elif new:
                options = f"{options} {new}"
            options = re.sub(r"\s+", " ", options).strip()
            pending_queue.set_launch_options(int(appid), name, options)
            note = '<p class="rd-set-note"><b>Applies after Save changes and restart Steam.</b></p>'
    except Exception as e:  # noqa: BLE001 -- shown in the section
        note = f'<p class="recomp-msg bad">{html.escape(str(e))}</p>'
    fresh = _rd_settings_html(app, dest, ctx, open_all=True)
    return fresh.replace('<div id="rd-settings" class="rd-settings">', '<div id="rd-settings" class="rd-settings">' + note, 1)


def _start_recomp_job(app, picked, name, art_urls):
    app_id = app["id"]
    with _recomp_jobs_lock:
        if (_recomp_jobs.get(app_id) or {}).get("running"):
            return
        _recomp_jobs[app_id] = {"running": True, "done": False, "error": None, "step": "Starting", "lines": [], "cancel": False}

    def run():
        nonlocal app
        try:
            dest = recomps.install(app, step=lambda m: _recomp_job_update(app_id, step=m))
            # Now that the release is here: its own setup file.
            app = recomps.find(app_id)
            items = {i.get("id", "game"): i for i in recomps.shown_inputs(app)}
            kept = {}
            for iid, path in picked.items():
                item = items[iid]

                file_name = os.path.basename(path)

                def on_progress(done, total, file_name=file_name):
                    _recomp_job_update(app_id, step=f"Extracting {file_name} ({done * 100 // total}%)")

                _recomp_job_update(app_id, step=f"Checking {os.path.basename(path)}")
                ok, message = recomps.check_input(app, item, path, picked)
                if ok and archives.is_archive(path) and message.startswith("Archive"):
                    _recomp_job_update(app_id, step=f"Decompressing {os.path.basename(path)}")
                    unpacked = recomps.keep_input(app, item, path, on_progress)
                    ok, message = recomps.check_input(app, item, unpacked)
                if not ok:
                    raise RuntimeError(f"{item.get('label') or iid}: {message}")
                kept[iid] = recomps.keep_input(app, item, path, on_progress)
            # A Switch game picked as NSP/XCI: unpacked with its update
            # into the folder the recomp asks for.
            for item in items.values():
                if item.get("switch_unpack") and kept.get(item.get("id", "game")):
                    def on_unpack(done, total):
                        _recomp_job_update(app_id, step=f"Unpacking game ({done * 100 // max(total, 1)}%)")
                    _recomp_job_update(app_id, step="Unpacking game")
                    kept[item.get("id", "game")] = recomps.unpack_switch(app, item, kept, on_unpack)
            # A PC game picked as its discs: the files copied off them
            # into one folder, which the recomp's own check then reads.
            for item in items.values():
                iid = item.get("id", "game")
                if item.get("disc_images") and kept.get(iid) and os.path.isfile(kept[iid]):
                    def on_copy(done, total):
                        _recomp_job_update(app_id, step=f"Copying files off discs ({done * 100 // max(total, 1)}%)")
                    _recomp_job_update(app_id, step="Copying files off discs")
                    kept[iid] = recomps.unpack_discs(app, item, kept, on_copy)
                    for k in [k for k in kept if k.startswith(f"{iid}-disc")]:
                        del kept[k]
                    check = recomps.FOLDER_CHECKS.get(app_id)
                    if check:
                        _recomp_job_update(app_id, step="Checking game files")
                        problem = recomps.run_folder_check(app, dest, check, kept[iid])
                        if problem:
                            raise RuntimeError(problem)
            if (app.get("launcher") or {}).get("prepare"):
                label = "Recompiling, might take some time"
                _recomp_job_update(app_id, step=label)

                def on_line(line):
                    # "progress <0..1> <text>": the setup step's own progress.
                    bits = line.split(" ", 2)
                    if bits[0] == "progress" and len(bits) > 1:
                        try:
                            pct = round(float(bits[1]) * 100)
                        except ValueError:
                            pct = None
                        if pct is not None:
                            _recomp_job_update(app_id, step=f"Recompiling, might take some time ({pct}%)")
                            return
                    _recomp_job_update(app_id, line=line)

                recomps.prepare(app, dest, kept, on_line=on_line,
                                on_start=lambda p: _recomp_job_proc(app_id, p))
                _recomp_job_update(app_id, step="Setup done")
                # A setup step that keeps its own copy of the games (and a
                # start that names no input) no longer needs what SelfSteam
                # unpacked from archives or got as uploads: deleted, to
                # not hold every game twice. Files picked in place stay.
                step = app["launcher"]["prepare"]
                start = json.dumps(app["launcher"].get("start") or {})
                if step.get("keeps_copy") and "{input:" not in start:
                    for unpacked in (os.path.join(dest, "rom"), recomps.unpacked_dir(app)):
                        if os.path.isdir(unpacked):
                            shutil.rmtree(unpacked, ignore_errors=True)
                    uploaded = os.path.join(_RA_UPLOAD_DIR, "recomps", app_id)
                    if os.path.isdir(uploaded):
                        shutil.rmtree(uploaded, ignore_errors=True)
            # An uploaded file the recomp no longer reads (an archive now
            # unpacked, a disc whose files were taken out or copied in) is
            # deleted once setup worked (a failed one can be retried): its contents are kept in the recomp's own folder.
            uploads = os.path.join(_RA_UPLOAD_DIR, "recomps", app_id) + os.sep
            for iid, path in picked.items():
                if path.startswith(uploads) and kept.get(iid) != path and os.path.isfile(path):
                    os.remove(path)
            compat_tool = "proton_experimental" if recomps.platform(app) == "windows" else None
            selections = {k: {"url": v} for k, v in art_urls.items() if v}
            # One shortcut, even for a collection: it opens the launcher the
            # recomp ships, where the player picks among the games.
            _recomp_job_update(app_id, step="Downloading artwork")
            target, start_dir, launch_options = recomps.shortcut_parts(app, dest, kept)
            # Settings picked on the page go into the game's files now
            # that they exist, and the ones passed on its command line
            # onto the shortcut.
            extra_args = _rd_apply_pending_settings(app, dest)
            if extra_args:
                launch_options = (launch_options + " " + " ".join(recomps._quote(a) for a in extra_args)).strip()
            asset_paths = create_webapp.download_selected_assets(create_webapp.slugify(name), selections)
            _recomp_job_update(app_id, step="Adding shortcut")  # last point a cancel stops it
            pending_queue.add_custom(name, target, start_dir, launch_options, asset_paths, compat_tool=compat_tool)
            updater.installed_elsewhere(f"recomp:{app_id}", recomps.installed_tag(app))
            _recomp_job_update(app_id, running=False, done=True, step="Done")
        except _Cancelled:
            _recomp_job_update(app_id, running=False, done=True, error="Cancelled", proc=None)
        except Exception as e:  # noqa: BLE001 -- shown on the Create button
            with _recomp_jobs_lock:
                cancelled = (_recomp_jobs.get(app_id) or {}).get("cancel")
            _recomp_job_update(app_id, running=False, done=True, error="Cancelled" if cancelled else str(e), proc=None)

    threading.Thread(target=run, daemon=True).start()


def _start_manual_recomp_job(app, start, name, art_urls, edit_appid="", edit_name=""):
    """Create for a recomp without Easy Setup: its Linux release is
    installed and gets a shortcut, the rest is done in its launcher. When
    no file clearly starts it, the job ends with the choices instead."""
    app_id = app["id"]
    with _recomp_jobs_lock:
        if (_recomp_jobs.get(app_id) or {}).get("running"):
            return
        _recomp_jobs[app_id] = {"running": True, "done": False, "error": None, "step": "Starting", "lines": [], "cancel": False}

    def run():
        try:
            def step(message):
                _recomp_job_update(app_id, step=message)

            dest = recomp_manual.install(app, step)
            found = recomp_manual.candidates(app, dest)
            names = [rel for rel, _score in found]
            rel = start if start in names else recomp_manual.chosen(app) or recomp_manual.automatic(found)
            if not rel:
                if not names:
                    raise RuntimeError("No program found in its Linux download")
                _recomp_job_update(app_id, running=False, done=True, start_html=_rd_start_html(app, found[:_RD_MAX_STARTS]))
                return
            target = recomp_manual.prepare(app, dest, rel, step)
            step("Downloading artwork")
            selections = {k: {"url": v} for k, v in art_urls.items() if v}
            asset_paths = create_webapp.download_selected_assets(create_webapp.slugify(name), selections)
            step("Adding shortcut")  # last point a cancel stops it
            _queue_edit_rename_cleanup({"rd_edit_appid": [edit_appid], "rd_edit_name": [edit_name]}, "rd", name)
            pending_queue.add_custom(name, f'"{target}"', f'"{os.path.dirname(target)}"', "", asset_paths)
            updater.installed_elsewhere(f"recomp:{app_id}", recomps.installed_tag(app))
            _recomp_job_update(app_id, running=False, done=True, step="Done")
        except _Cancelled:
            _recomp_job_update(app_id, running=False, done=True, error="Cancelled")
        except Exception as e:  # noqa: BLE001 -- shown on the Create button
            _recomp_job_update(app_id, running=False, done=True, error=str(e))

    threading.Thread(target=run, daemon=True).start()


def render_gallery(design="a"):
    # No cap on how many render -- explicitly meant to hold however many
    # shortcuts exist (a user can have hundreds), not a paginated/lazy
    # subset. CSS grid + the browser's own image lazy-loading is what
    # keeps that reasonable, not limiting the query.
    everyones = create_webapp.list_gridge_shortcuts()
    me = create_webapp.current_user_id()
    shortcuts = [s for s in everyones if s["user_id"] == me]
    pending_removal_appids = {
        str(item["appid"]) for item in pending_queue.all_items() if item.get("type") == "remove"
    }
    # Shortcuts that are the last one on something they run on: their
    # remove button goes by the confirm page, which says what else goes.
    users = {}
    for sc in everyones:
        if sc["user_id"] != me or str(sc.get("appid")) not in pending_removal_appids:
            for k in _runner_keys(sc):
                users.setdefault(k, set()).add((sc["user_id"], str(sc.get("appid"))))
    sole_users = {next(iter(a))[1] for a in users.values() if len(a) == 1}
    # Grouped by how each shortcut was made -- the same fields
    # _poster_card_html's Edit link already branches on -- in this order.
    # Others: shortcuts SelfSteam did not make (added in Steam itself),
    # whose kind it cannot know.
    groups = {"Games": [], "Sites": [], "Apps": [], "Manually added": []}
    if design == "b":
        groups = {"RetroArch": [], "Emulators": [], "Recomp/decomp": [], "Sites": [], "Apps": [], "Manually added": []}
        for shortcut in shortcuts:
            groups[_KIND_TITLES.get(_shortcut_kind(shortcut), "Manually added")].append(shortcut)
        shortcuts = []
    for shortcut in shortcuts:
        if shortcut.get("recomp") or shortcut.get("ra_console") or shortcut.get("em_emulator"):
            groups["Games"].append(shortcut)
        elif shortcut.get("url"):
            groups["Sites"].append(shortcut)
        elif shortcut.get("managed") or shortcut.get("apps_app_id"):
            groups["Apps"].append(shortcut)
        else:
            groups["Manually added"].append(shortcut)
    # One grid for every group, headings spanning a whole row: a heading
    # then always starts at the grid's own first column, however many
    # columns the window fits.
    def cards(name, items):
        if name != "Games" or design == "b":
            return "".join(_poster_card_html(s, pending_removal_appids, design, sole_users) for s in items)
        # One Games grid, kinds one after another (RetroArch, emulators,
        # recomps), a thin line in its colour before each kind.
        kinds = [("RetroArch", "retroarch", lambda s: s.get("ra_console") and not s.get("recomp")),
                 ("Emulators", "emulators", lambda s: s.get("em_emulator") and not s.get("recomp")),
                 ("Recomp/decomp", "recomp", lambda s: s.get("recomp"))]
        out = ""
        for _label, kind, test in kinds:
            mine = [s for s in items if test(s)]
            for n, sc in enumerate(mine):
                card = _poster_card_html(sc, pending_removal_appids, design, sole_users)
                if n == 0:
                    card = card.replace('class="shortcut-poster', f'style="--c:{_KIND_COLOURS[kind]}" class="shortcut-poster kind-start', 1)
                out += card
        return out

    sections_html = "".join(
        _gallery_heading_html(name, design) + cards(name, items)
        for name, items in groups.items() if items
    )
    # Nothing at all to list: no title either, just the add card.
    gallery_html = f"""<div class="gallery-grid gallery-sections">
  <h2 class="gallery-title">Non Steam shortcuts</h2>
  {sections_html}
</div>""" if sections_html else ""
    return render(f"""
{_updates_flap_html()}
<div class="add-card-row add-card-row-4">
  <a class="add-card add-card-colour" href="/new#tab-url" style="--c:{_KIND_COLOURS['url']}">
    <span class="add-card-info" tabindex="0" onclick="event.preventDefault();event.stopPropagation();this.classList.toggle('open')" onblur="this.classList.remove('open')">i<span class="add-card-info-text">Add streaming sites or webapps to game mode, additional setup for controller use could be needed.</span></span>
    <span class="add-card-tile"><span class="add-poster-plus">+</span></span>
    <span class="add-card-label">Add URL</span>
  </a>
  <a class="add-card add-card-colour" href="/new#tab-apps" style="--c:{_KIND_COLOURS['apps']}">
    <span class="add-card-info" tabindex="0" onclick="event.preventDefault();event.stopPropagation();this.classList.toggle('open')" onblur="this.classList.remove('open')">i<span class="add-card-info-text">Add apps from Flathub, flatpark or curated AppImages. Most are not game mode and controller friendly.</span></span>
    <span class="add-card-tile"><span class="add-poster-plus">+</span></span>
    <span class="add-card-label">Add app</span>
  </a>
  <a class="add-card add-card-colour" href="/new#tab-retroarch" style="--c:{_KIND_COLOURS['retroarch']}">
    <span class="add-card-info" tabindex="0" onclick="event.preventDefault();event.stopPropagation();this.classList.toggle('open')" onblur="this.classList.remove('open')">i<span class="add-card-info-text">Add ROM to run with RetroArch cores.</span></span>
    <span class="add-card-tile"><span class="add-poster-plus">+</span></span>
    <span class="add-card-label">Add <span style="display:inline-block">Retro<wbr>Arch</span> game</span>
  </a>
  <a class="add-card add-card-colour" href="/new#tab-emulators" style="--c:{_KIND_COLOURS['emulators']}">
    <span class="add-card-info" tabindex="0" onclick="event.preventDefault();event.stopPropagation();this.classList.toggle('open')" onblur="this.classList.remove('open')">i<span class="add-card-info-text">Add ROM to run with Flathub emulators or AppImage, SelfSteam tries to make game mode and controller friendly as possible.</span></span>
    <span class="add-card-tile"><span class="add-poster-plus">+</span></span>
    <span class="add-card-label">Add emulator game</span>
  </a>
  <a class="add-card add-card-colour" href="/recomps" style="--c:#7e57c2">
    <span class="add-card-info" tabindex="0" onclick="event.preventDefault();event.stopPropagation();this.classList.toggle('open')" onblur="this.classList.remove('open')">i<span class="add-card-info-text">Add ROM to be decompiled/recompiled from RecompLauncher projects, with Easy Setup or Manual Setup (Linux only, set up in its own launcher). Experimental, not all games have been tested.</span></span>
    <span class="add-card-tile"><span class="add-poster-plus">+</span></span>
    <span class="add-card-label">Add recomp/<wbr>decomp</span>
  </a>
</div>
{gallery_html}
""", page_title=_hostname(), show_back=False)


def _fetch_candidates(game_id):
    if game_id is None:
        return {}
    return {basename: fetch(game_id) for basename, _title, fetch, _w, _h in ARTWORK_CATEGORIES}


class Handler(BaseHTTPRequestHandler):
    # No timeout at all by default -- a stalled/dropped connection mid-
    # upload (flaky wifi, a VPN silently dropping a long-lived transfer,
    # a backgrounded browser tab) left rfile.read() blocking forever with
    # nothing to show for it, which is exactly what "keeps on uploading
    # forever" looked like: no error, no timeout, just an infinite spin.
    # This is a per-read idle timeout (StreamRequestHandler.setup() calls
    # self.connection.settimeout(self.timeout)), not a total-transfer
    # cap -- a genuinely slow-but-still-progressing large upload keeps
    # succeeding as long as *some* bytes arrive within each window: only
    # a connection that's truly gone silent gets cut loose.
    timeout = 60

    def _send_html(self, body, status=200):
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, obj, status=200):
        body = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _redirect(self, location, set_cookie=None):
        # set_cookie may be a single Set-Cookie value or a list of them
        # (e.g. login setting both the session cookie and, if "remember
        # this device" was checked, the remember cookie in the same
        # response) -- HTTP allows repeating the header, it just can't
        # be combined into one.
        self.send_response(303)
        self.send_header("Location", location)
        if set_cookie is not None:
            cookies = set_cookie if isinstance(set_cookie, list) else [set_cookie]
            for c in cookies:
                self.send_header("Set-Cookie", c)
        self.send_header("Content-Length", "0")
        self.end_headers()

    _IMAGE_CONTENT_TYPES = {
        ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
        ".webp": "image/webp", ".gif": "image/gif",
    }

    def _serve_grid_image(self, appid):
        # appid comes straight from the URL path -- validated as a bare
        # positive int before it ever reaches a filesystem call, same
        # reasoning as any other path built from request input.
        if not appid.isdigit():
            self._send_html(render("<p>Not found</p>"), status=404)
            return
        # A small cached webp thumbnail, not Steam's own (often multi-MB)
        # original -- see create_webapp.thumbnail_for_appid. Falls back
        # to serving the real original path if thumbnailing isn't
        # possible, so this never regresses to a broken image.
        path = create_webapp.thumbnail_for_appid(int(appid))
        if not path or not os.path.exists(path):
            self._send_html(render("<p>Not found</p>"), status=404)
            return
        ext = os.path.splitext(path)[1].lower()
        content_type = self._IMAGE_CONTENT_TYPES.get(ext, "application/octet-stream")
        with open(path, "rb") as f:
            body = f.read()
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        # The browser's own cache, on top of the on-disk thumbnail cache --
        # skips even the local request entirely on a repeat gallery visit.
        # A week is safe: re-picking artwork changes the underlying file,
        # which changes what thumbnail_for_appid regenerates and serves
        # next time regardless of what a browser has cached under this
        # same URL.
        self.send_header("Cache-Control", "public, max-age=604800")
        self.end_headers()
        self.wfile.write(body)

    def _cookie(self, name):
        raw = self.headers.get("Cookie")
        if not raw:
            return None
        jar = http.cookies.SimpleCookie()
        jar.load(raw)
        morsel = jar.get(name)
        return morsel.value if morsel else None

    def _session_token(self):
        return self._cookie(SESSION_COOKIE)

    def _is_authenticated(self):
        # A valid remember-device cookie counts the same as a live
        # session -- that's the entire point of "remember this device":
        # skip re-entering the code, not just skip it once.
        if auth.is_authenticated(self._session_token()):
            return True
        return auth.is_remembered(self._cookie(REMEMBER_COOKIE))

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        params = urllib.parse.parse_qs(parsed.query)

        if parsed.path == "/vendor/darkreader.js":
            # Unauthenticated on purpose: the login page itself needs
            # the dark-mode toggle to work too.
            with open(_DARKREADER_PATH, "rb") as f:
                body = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "application/javascript; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        # Unauthenticated: the login page shows the tab icon too.
        if parsed.path == "/vendor/favicon.png":
            with open(os.path.join(os.path.dirname(__file__), "vendor", "favicon.png"), "rb") as f:
                body = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "max-age=86400")
            self.end_headers()
            self.wfile.write(body)
            return

        if parsed.path == "/vendor/fonts/InterVariable.woff2":
            with open(os.path.join(os.path.dirname(__file__), "vendor", "fonts", "InterVariable.woff2"), "rb") as f:
                body = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "font/woff2")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "max-age=604800")
            self.end_headers()
            self.wfile.write(body)
            return

        if parsed.path == "/vendor/selfsteam-logo.svg":
            with open(os.path.join(os.path.dirname(__file__), "vendor", os.path.basename(parsed.path)), "rb") as f:
                body = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "image/svg+xml")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "max-age=86400")
            self.end_headers()
            self.wfile.write(body)
            return

        if parsed.path == "/code":
            # For code_screen.py, running on this same machine: the code
            # lives only in this process. Answered to 127.0.0.1 alone --
            # from anywhere else it would just hand out the code.
            if self.client_address[0] != "127.0.0.1":
                self._send_html(render("<p>Not found</p>"), status=404)
                return
            body = json.dumps({
                "code": auth.current_code(), "hostname": socket.gethostname(),
                "ip": _local_ip(), "port": PORT, "logins": auth.logins,
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if parsed.path == "/login":
            # A remembered device (or a still-live session) landing on
            # /login directly -- e.g. an old bookmark/tab -- has nothing
            # to do here, so send it straight to the real homepage
            # instead of making it look at a code entry box it doesn't
            # need.
            if self._is_authenticated():
                self._redirect("/")
                return
            self._send_html(render_login())
            return

        if not self._is_authenticated():
            self._redirect("/login")
            return

        if parsed.path == "/vendor/poster-frame.webp":
            # Behind auth (unlike darkreader.js above, which the
            # unauthenticated login page itself needs) -- only used on
            # the gallery, which is never reachable unauthenticated.
            with open(_POSTER_FRAME_PATH, "rb") as f:
                body = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "image/webp")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if parsed.path == "/vendor/name-field-wand.webp":
            with open(_NAME_FIELD_WAND_PATH, "rb") as f:
                body = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "image/webp")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if parsed.path in ("/vendor/rpcs3-welcome.png", "/vendor/rpcs3-firmware-installer.png"):
            path = (
                _RPCS3_WELCOME_SCREENSHOT_PATH if parsed.path == "/vendor/rpcs3-welcome.png"
                else _RPCS3_FIRMWARE_INSTALLER_SCREENSHOT_PATH
            )
            with open(path, "rb") as f:
                body = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "image/png")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if parsed.path.startswith("/vendor/console-icons/"):
            # basename only -- os.path.basename strips any "../" a
            # crafted path might try to smuggle in, so the join below
            # can never resolve outside _CONSOLE_ICONS_DIR regardless of
            # what parsed.path actually contains.
            filename = os.path.basename(parsed.path)
            icon_path = os.path.join(_CONSOLE_ICONS_DIR, filename)
            if filename.endswith(".png") and os.path.isfile(icon_path):
                with open(icon_path, "rb") as f:
                    body = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self._send_html(render("<p>Not found</p>"), status=404)
            return

        if parsed.path.startswith(("/vendor/emulator-icons/", "/vendor/app-icons/")):
            filename = os.path.basename(parsed.path)
            icons_dir = (_EMULATOR_ICONS_DIR if parsed.path.startswith("/vendor/emulator-icons/")
                         else os.path.join(os.path.dirname(__file__), "vendor", "app-icons"))
            icon_path = os.path.join(icons_dir, filename)
            if filename.endswith(".png") and os.path.isfile(icon_path):
                with open(icon_path, "rb") as f:
                    body = f.read()
                self.send_response(200)
                self.send_header("Content-Type", "image/png")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            else:
                self._send_html(render("<p>Not found</p>"), status=404)
            return

        if parsed.path == "/upload-space":
            self._send_json({"free": _upload_free_bytes(), "margin": _UPLOAD_SPACE_MARGIN,
                             "trash": _trash_bytes()})
            return

        if parsed.path == "/":
            self._send_html(render_gallery((params.get("design") or ["a"])[0]))
            return

        if parsed.path == "/recomps":
            self._send_html(render_rnd(params))
            return

        if parsed.path == "/recomps/search":
            try:
                rows = _rd_search_html((params.get("q") or [""])[0])
            except Exception as e:  # noqa: BLE001 -- shown in the results
                rows = f'<div class="rd-search-note">Could not search: {html.escape(str(e))}</div>'
            self._send_json({"html": rows})
            return
        if parsed.path == "/recomps/game":
            # Old links: the game now opens inside the RnD page.
            self._redirect("/recomps?" + urllib.parse.urlencode(
                [("rd_game", (params.get("id") or [""])[0])]
                + [(k, v[0]) for k, v in params.items() if k.startswith("inp_")]))
            return

        if parsed.path == "/recomps/status":
            self._send_json(_recomp_job((params.get("id") or [""])[0]))
            return

        if parsed.path == "/custom":
            cu_state = _cu_state_from_params(params)
            cu_target = cu_state.get("cu_target")
            # Same fast-loading-response-then-real-search split as /new's
            # own ra_loading/em_loading branches -- see their own comment.
            # Every /custom visit arrives with cu_target already set (the
            # gallery's own Edit link, see _poster_card_html), so the
            # search runs immediately with no separate trigger needed.
            if cu_target and not cu_state.get("cu_resolved"):
                self._send_html(render_custom_page(cu_state, cu_loading=True))
                return
            cu_chosen = None
            cu_matches = []
            cu_candidates = {}
            if cu_target:
                # Prefer the shortcut's own already-known real name
                # (cu_edit_name, same source _custom_left_html's Name
                # field already restores from) over guessing one from
                # cu_target's own basename -- Target is the raw exe path
                # for a foreign shortcut (e.g. "/usr/bin/flatpak" for a
                # manually-added Flatpak-launched app), which is never
                # itself a meaningful game title to search SGDB with.
                # Confirmed live: editing a manually-added Ryujinx
                # shortcut (Target genuinely is /usr/bin/flatpak) guessed
                # "flatpak" -- and SGDB really does have an app called
                # "Flatpak" -- so that showed up as the "identified"
                # match/artwork instead of Ryujinx, even though the Name
                # field itself already correctly said "Ryujinx".
                guessed = cu_state.get("cu_edit_name") or _ra_guess_name_from_filename(cu_target)
                cu_matches = _resolve_matches(
                    guessed, service_resolver.Resolved(name=guessed), cu_state.get("cu_sgdb_q"),
                )
                cu_chosen = cu_matches[_picked_match_index(cu_state.get("cu_match"), cu_matches) or 0]
                cu_candidates = _fetch_candidates(cu_chosen["id"])
            self._send_html(render_custom_page(cu_state, cu_candidates, cu_chosen, cu_matches))
            return

        if parsed.path == "/new":
            ra_state = _ra_state_from_params(params)
            em_state = _em_state_from_params(params)
            apps_state = _apps_state_from_params(params)
            romfile = ra_state.get("ra_romfile")
            em_romfile = em_state.get("em_romfile")
            # A freshly-picked ROM (ra_resolved/em_resolved not yet set
            # for it -- see _ra_list_rows/_em_list_rows, which clear it
            # on every new pick) gets the fast loading response first:
            # the real SGDB search can take a few seconds, and skipping
            # straight to it left the previous page sitting there
            # unchanged the whole time, easy to mistake for the click
            # not registering. Only one of ra_*/em_*/apps_* is ever the
            # one actually driving a given request (each tab's own
            # links only ever set its own state), so checking each in
            # turn never actually races.
            if romfile and not ra_state.get("ra_resolved"):
                self._send_html(render_page(ra_state=ra_state, ra_loading=True, em_state=em_state, apps_state=apps_state))
                return
            if em_romfile and not em_state.get("em_resolved"):
                self._send_html(render_page(ra_state=ra_state, em_state=em_state, em_loading=True, apps_state=apps_state))
                return
            # apps_app_id set but apps_resolved not yet -- either an
            # Install click (still needs the real, slow
            # install_flathub_app_id call below) or a card-click preview
            # (its own SGDB-only resolve is fast, but shown through this
            # same loading step anyway for the same visible "something
            # is happening" feedback ra/em's own awaiting-artwork state
            # already gives -- see apps_searching's own comment).
            if apps_state.get("apps_app_id") and not apps_state.get("apps_resolved"):
                self._send_html(render_page(ra_state=ra_state, em_state=em_state, apps_state=apps_state, apps_loading=True))
                return
            ra_chosen = None
            ra_matches = []
            ra_candidates = {}
            if romfile:
                # Reuses _resolve_matches's own no-key/zero-results
                # fallback (a synthetic single "match" so a shortcut is
                # still addable either way) by handing it a bare
                # Resolved carrying just the guessed name -- same
                # contract the URL tab's own resolution already relies
                # on, not a separate RetroArch-specific fallback.
                guessed = _ra_guess_name_from_filename(romfile)
                ra_matches = _resolve_matches(
                    guessed, service_resolver.Resolved(name=guessed), ra_state.get("ra_sgdb_q"),
                )
                ra_chosen = ra_matches[_picked_match_index(ra_state.get("ra_match"), ra_matches) or 0]
                ra_candidates = _fetch_candidates(ra_chosen["id"])
            em_chosen = None
            em_matches = []
            em_candidates = {}
            if em_romfile:
                if em_state.get("em_emulator") == standalone_emulators.WHEEL_WIZARD_NAME:
                    # Wheel Wizard's shortcut title is intentionally
                    # independent of the selected ISO/WBFS filename.
                    em_guessed = standalone_emulators.WHEEL_WIZARD_SHORTCUT_NAME
                else:
                    em_guessed = _ra_guess_name_from_filename(
                        _em_romfile_display_name(em_state.get("em_emulator", ""), em_romfile)
                    )
                em_matches = _resolve_matches(
                    em_guessed, service_resolver.Resolved(name=em_guessed), em_state.get("em_sgdb_q"),
                )
                em_chosen = em_matches[_picked_match_index(em_state.get("em_match"), em_matches) or 0]
                em_candidates = _fetch_candidates(em_chosen["id"])
            # Apps grid is always rendered fully, same "every column
            # always populated" philosophy as ra_middle_html/
            # em_middle_html -- otherwise clicking the Apps tab for the
            # very first time (a pure CSS :target switch, no server
            # round trip) would show an empty grid until some other
            # action happened to trigger a fresh /new request.
            # apps_search_q, if set, takes over the whole grid (a fresh
            # query is a different result set entirely, not a filter on
            # top of the current category) -- apps_category defaults to
            # "game" either way (see flathub_browse.search_category) so
            # this is meaningful even on a bare, param-less /new.
            if self.headers.get("X-SelfSteam-Without-Apps"):
                apps_hits, apps_total_pages = [], 1  # not shown: see selfsteamSwapHeaders
            elif apps_state.get("apps_source") in ("appimage", "flatpak"):
                # A fixed, tiny, hand-picked list (appimage_apps.APPS) --
                # no category/search/pagination concept applies, unlike
                # Flathub's own real catalog below.
                apps_hits, apps_total_pages = _appimage_apps_hits(), 1
            else:
                requested_page = int(apps_state.get("apps_page") or 1)
                browser = _apps_browser(apps_state.get("apps_source"))
                if browser is flatpark_browse and not any(
                        apps_state.get(k) for k in ("apps_category", "apps_page", "apps_search_q", "apps_app_id")):
                    flatpark_browse.refresh()  # just opened
                try:
                    if apps_state.get("apps_search_q"):
                        fetch_page = lambda p: browser.search_apps(apps_state.get("apps_search_q"), p)
                    else:
                        fetch_page = lambda p: browser.search_category(apps_state.get("apps_category"), p)
                    if requested_page == 1:
                        apps_hits, apps_total_pages = _apps_hits_page1_with_installed(
                            fetch_page, standalone_emulators.installed_flathub_app_ids(),
                        )
                    else:
                        apps_hits, apps_total_pages = fetch_page(requested_page)
                except RuntimeError:
                    apps_hits, apps_total_pages = [], 1
            apps_chosen = None
            apps_candidates = {}
            apps_matches = []
            apps_app_id = apps_state.get("apps_app_id")
            if apps_app_id and apps_state.get("apps_resolved"):
                # This is the follow-up request the apps_loading branch
                # above's own meta-refresh chased -- a card click's own
                # SGDB-only resolve. No real install happens here
                # anymore: that only ever happens later, at Create-click
                # time, inside _add_apps_shortcut.
                # Resolves artwork by the app's real Flathub name, same
                # _resolve_matches/_fetch_candidates pattern as every
                # other tab -- except _resolve_matches' own top SGDB
                # search result isn't trusted blindly the way it is for
                # RA/Emulators/URL. Those all guess a name from a
                # filename/URL, so SGDB's own fuzzy ranking genuinely is
                # the best available signal for which real entry that
                # maps to. An app's own real Flathub name is already
                # exact, not a guess -- if SGDB's results include one
                # that matches it exactly (ignoring its own trailing
                # "(Program)"-style tag), that's a strictly better pick
                # than trusting fuzzy ranking to have put it first. Only
                # applied when nothing's been manually searched
                # (apps_sgdb_q) -- a real user override should still win
                # over this.
                apps_guessed = apps_state.get("apps_app_name") or apps_app_id
                apps_matches = _resolve_matches(
                    apps_guessed, service_resolver.Resolved(name=apps_guessed), apps_state.get("apps_sgdb_q"),
                )
                if not apps_state.get("apps_sgdb_q"):
                    exact = next(
                        (m for m in apps_matches if sgdb.clean_sgdb_name(m["name"]).lower() == apps_guessed.lower()),
                        None,
                    )
                    if exact is not None and exact is not apps_matches[0]:
                        apps_matches = [exact] + [m for m in apps_matches if m is not exact]
                # apps_match_index: which of apps_matches the user
                # actually wants (see _apps_middle_column_html's own
                # per-item selection) -- clamped, not trusted blindly,
                # since a stale index from a previous app's own longer
                # match list could otherwise point past the end of this
                # one's.
                apps_match_index = int(apps_state.get("apps_match_index") or 0)
                apps_match_index = max(0, min(apps_match_index, len(apps_matches) - 1))
                own_art = _curated_apps(apps_state.get("apps_source")).get(apps_app_id, {}).get("steam_artwork")
                if apps_matches:
                    apps_chosen = apps_matches[apps_match_index]
                    apps_candidates = _fetch_candidates(apps_chosen["id"])
                elif own_art:
                    apps_chosen = {"id": None, "name": apps_guessed}
                # An app that ships its own Steam artwork: offer it first,
                # so it is what gets picked by default.
                if own_art:
                    for basename, url in own_art.items():
                        apps_candidates[basename] = [{"url": url, "thumb": url}] + list(apps_candidates.get(basename) or [])
            self._send_html(render_page(
                ra_state=ra_state, ra_candidates_by_category=ra_candidates, ra_chosen=ra_chosen, ra_matches=ra_matches,
                em_state=em_state, em_candidates_by_category=em_candidates, em_chosen=em_chosen, em_matches=em_matches,
                apps_state=apps_state, apps_hits=apps_hits, apps_total_pages=apps_total_pages,
                apps_candidates_by_category=apps_candidates, apps_matches=apps_matches, apps_chosen=apps_chosen,
            ))
            return

        if parsed.path == "/apps/more":
            # The Apps tab's own infinite-scroll fetch (see
            # selfsteamAppsObserveScroll in PAGE_TAIL) -- returns just
            # the next page's card HTML plus whether there's a page
            # after that, appended straight into the existing grid
            # rather than a full /new render+swap the way every other
            # Apps action goes through. apps_state is only used for
            # _apps_card_html's own card_link_href, so a fresh parse
            # from apps_category/apps_page (not the full tab state) is
            # all this needs.
            apps_category = (params.get("apps_category") or ["game"])[0]
            apps_source = (params.get("apps_source") or ["flathub"])[0]
            browser = _apps_browser(apps_source)
            apps_page = int((params.get("apps_page") or ["1"])[0])
            apps_search_q = (params.get("apps_search_q") or [""])[0]
            try:
                if apps_search_q:
                    apps_hits, apps_total_pages = browser.search_apps(apps_search_q, apps_page)
                else:
                    apps_hits, apps_total_pages = browser.search_category(apps_category, apps_page)
            except RuntimeError:
                apps_hits, apps_total_pages = [], apps_page
            installed_ids = standalone_emulators.installed_flathub_app_ids()
            shortcut_app_ids = _apps_shortcut_app_ids()
            # Installed first, same as the initial page -- see
            # _apps_tab_panel_html's own comment on why sorted() (a
            # stable sort, per-page only) is enough here.
            apps_hits = sorted(apps_hits, key=lambda hit: hit.get("app_id") not in installed_ids)
            state = {"apps_category": apps_category, "apps_page": str(apps_page), "apps_search_q": apps_search_q}
            cards_html = "".join(
                _apps_card_html(hit, state, apps_category, apps_page, installed_ids,
                                source=apps_source, shortcut_app_ids=shortcut_app_ids,
                                removable_ids=standalone_emulators.user_installed_flathub_app_ids())
                for hit in apps_hits
            )
            self._send_json({"html": cards_html, "has_more": apps_page < apps_total_pages, "next_page": apps_page + 1})
            return

        if parsed.path == "/apps/search":
            # The Apps tab's own live-as-you-type search box (see
            # selfsteamAppsLiveSearch in PAGE_TAIL) -- unlike /apps/more,
            # this REPLACES the whole grid (a fresh query is a different
            # result set, not a continuation of the current one), always
            # page 1. Empty query short-circuits to an empty result
            # (flathub_browse.search_apps' own contract) rather than a
            # real request per keystroke on a box someone's still
            # clearing out.
            apps_search_q = (params.get("apps_search_q") or [""])[0]
            apps_source = (params.get("apps_source") or ["flathub"])[0]
            installed_ids = standalone_emulators.installed_flathub_app_ids()
            try:
                apps_hits, apps_total_pages = _apps_hits_page1_with_installed(
                    lambda p: _apps_browser(apps_source).search_apps(apps_search_q, p), installed_ids,
                )
            except RuntimeError:
                apps_hits, apps_total_pages = [], 1
            shortcut_app_ids = _apps_shortcut_app_ids()
            apps_hits = sorted(apps_hits, key=lambda hit: hit.get("app_id") not in installed_ids)
            state = {"apps_category": (params.get("apps_category") or ["game"])[0], "apps_page": "1", "apps_search_q": apps_search_q}
            cards_html = "".join(
                _apps_card_html(hit, state, state["apps_category"], 1, installed_ids,
                                source=apps_source, shortcut_app_ids=shortcut_app_ids,
                                removable_ids=standalone_emulators.user_installed_flathub_app_ids())
                for hit in apps_hits
            )
            self._send_json({
                "html": cards_html, "has_more": 1 < apps_total_pages, "next_page": 2,
                "empty": not apps_hits,
            })
            return

        if parsed.path.startswith("/grid-icon/"):
            appid = parsed.path[len("/grid-icon/"):]
            path = create_webapp.find_grid_icon_for_appid(int(appid)) if appid.isdigit() else None
            if not path:
                self._serve_grid_image(appid)  # no icon: the poster
                return
            with open(path, "rb") as f:
                body = f.read()
            self.send_response(200)
            self.send_header("Content-Type", self._IMAGE_CONTENT_TYPES.get(os.path.splitext(path)[1].lower(), "application/octet-stream"))
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "public, max-age=86400")
            self.end_headers()
            self.wfile.write(body)
            return

        if parsed.path.startswith("/grid-image/"):
            self._serve_grid_image(parsed.path[len("/grid-image/"):])
            return

        if parsed.path == "/pending":
            self._send_html(render_pending())
            return

        if parsed.path == "/updates":
            self.send_response(303)
            self.send_header("Location", "/#updates")
            self.end_headers()
            return

        if parsed.path == "/updates/status":
            self._send_json(_updates_status("open=1" in (parsed.query or "")))
            return

        if parsed.path == "/restarting":
            self._send_html(render_restarting())
            return

        if parsed.path == "/install/status":
            with _install_status_lock:
                step = _install_status["step"]
            self._send_json({"step": step})
            return

        if parsed.path == "/commit/status":
            with _commit_status_lock:
                status = dict(_commit_status)
            self._send_json({"done": status["done"], "ok": status["ok"], "error": status["error"]})
            return

        if parsed.path == "/key":
            self._send_html(render_settings())
            return

        if parsed.path == "/shortcuts/remove-confirm":
            appid = (params.get("appid") or [""])[0]
            name = (params.get("name") or [""])[0]
            romfile = (params.get("romfile") or [""])[0]
            self._send_html(render_remove_confirm(appid, name, romfile))
            return

        if parsed.path == "/search":
            query = (params.get("q") or [""])[0].strip()
            couch_mode = bool(params.get("couch_mode"))
            sgdb_q = (params.get("sgdb_q") or [""])[0].strip()
            match_index = int((params.get("match_index") or ["0"])[0])
            # Every normal URL tab interaction (Search, picking a match,
            # the SGDB override) goes through this route -- without
            # reading and re-threading ra_state/em_state, each one
            # silently wiped any in-progress RetroArch/Emulators pick,
            # which is what actually made the SGDB search field
            # "disappear" after visiting the RetroArch tab (not a
            # rendering bug -- the state was really gone by the time
            # /new#tab-retroarch was reached again).
            ra_state = _ra_state_from_params(params)
            em_state = _em_state_from_params(params)
            # Carried through the same way as ra_state/em_state above --
            # set only when this /search came from the gallery's own
            # Edit link (see edit_href's own comment), and read back by
            # render_page to swap the Add button to "Save Shortcut" and
            # let /add clean up the old entry if the Name field changes.
            url_edit_appid = (params.get("url_edit_appid") or [""])[0]
            url_edit_name = (params.get("url_edit_name") or [""])[0]
            if not query:
                self._send_html(render_page(
                    ra_state=ra_state, em_state=em_state,
                    url_edit_appid=url_edit_appid, url_edit_name=url_edit_name,
                ))
                return

            # Same fast-instant-response-then-real-work split as ra_loading/
            # em_loading (see render_page's own url_loading comment) -- the
            # URL tab previously had none of this, so a search (or picking
            # a different match, or an SGDB override -- anything that gets
            # here with a query and reaches this point) just left the
            # previous page sitting there unchanged for however long the
            # real SGDB round-trip took. url_loading_ack's absence is what
            # triggers this; its presence (added by that same loading
            # render's own meta-refresh) is what lets this fall through to
            # the real work below on the follow-up request.
            if not params.get("url_loading_ack"):
                self._send_html(render_page(
                    query, couch_mode, sgdb_q, match_index=match_index,
                    ra_state=ra_state, em_state=em_state, url_loading=True,
                    url_edit_appid=url_edit_appid, url_edit_name=url_edit_name,
                ))
                return

            # Recognized service (e.g. "netflix" -> netflix.com) or a
            # literal URL resolves to a real URL and a canonical SGDB
            # search term here, exactly like gui.py's own
            # resolve_url_input() -- matches gui.py's stricter
            # behaviour too: unresolvable input (not a known service,
            # doesn't look like a URL) doesn't fall through to a raw
            # text search, since that's exactly what previously built
            # an invalid "https://netflix" (missing .com) shortcut URL.
            resolved = service_resolver.resolve(query)
            if not resolved.url:
                self._send_html(render_page(
                    query, couch_mode, ra_state=ra_state, em_state=em_state,
                    url_edit_appid=url_edit_appid, url_edit_name=url_edit_name,
                ))
                return

            # sgdb_q (the magnifying-glass direct search) overrides
            # what SGDB is searched for, independent of what the URL
            # itself resolves to -- e.g. keep adding netflix.com while
            # picking artwork from an entirely different SGDB entry.
            matches = _resolve_matches(query, resolved, sgdb_q)
            match_index = min(match_index, len(matches) - 1)
            candidates = _fetch_candidates(matches[match_index]["id"])
            self._send_html(render_page(
                query, couch_mode, sgdb_q, matches, match_index,
                candidates, resolved.url, chosen=matches[match_index],
                ra_state=ra_state, em_state=em_state,
                url_edit_appid=url_edit_appid, url_edit_name=url_edit_name,
            ))
            return

        self._send_html(render(f"<p>Not found: {html.escape(parsed.path)}</p>"), status=404)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)

        if parsed.path == "/new/upload":
            # Handled before the generic body-read below: that line
            # buffers the whole POST body in memory at once, which is
            # exactly what a multi-GB ROM/BIOS upload can't afford --
            # multipart_upload streams the file straight to disk
            # instead, so this route reads self.rfile itself rather
            # than through the shared `body` variable every other
            # route uses.
            if not self._is_authenticated():
                self._redirect("/login")
                return
            self._handle_ra_upload()
            return

        if parsed.path == "/recomps/upload":
            if not self._is_authenticated():
                self._redirect("/login")
                return
            self._handle_rd_upload()
            return

        if parsed.path == "/new/upload-em":
            # Same streaming-upload reasoning as /new/upload above, for
            # the Emulators tab's own ROM/BIOS/keys pickers.
            if not self._is_authenticated():
                self._redirect("/login")
                return
            self._handle_em_upload()
            return

        if parsed.path == "/new/upload-em-extra":
            self._handle_em_extra_upload()
            return

        if parsed.path == "/new/upload-em-dlc":
            # Same streaming-upload reasoning as /new/upload-em, but for
            # the DLC+updates picker's own `multiple` file input -- see
            # _handle_em_dlc_upload's own comment for why this is a
            # distinct handler rather than a slot value on
            # _handle_em_upload (that one's single-file save_uploaded_
            # file model doesn't fit a batch of files in one POST).
            if not self._is_authenticated():
                self._redirect("/login")
                return
            self._handle_em_dlc_upload()
            return

        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length).decode()
        params = urllib.parse.parse_qs(body)

        if parsed.path == "/url/drm":
            if not self._is_authenticated():
                self._redirect("/login")
                return
            config.set_helium_drm((params.get("on") or [""])[0] == "1")
            self._send_json({"ok": True})
            return

        if parsed.path == "/drives/mount":
            if not self._is_authenticated():
                self._send_json({"ok": False, "error": "Signed out: reload the page"}, status=401)
                return
            try:
                self._send_json({"ok": True, "path": drives.mount((params.get("device") or [""])[0])})
            except RuntimeError as e:
                self._send_json({"ok": False, "error": str(e)})
            return

        if parsed.path == "/updates/do":
            if not self._is_authenticated():
                self._send_json({"ok": False, "error": "Signed out: reload the page"}, status=401)
                return
            self._send_json(_handle_updates(params))
            return

        if parsed.path == "/recomps/setting":
            if not self._is_authenticated():
                self._redirect("/login")
                return
            self._send_html(_handle_rd_setting(params).encode())
            return

        if parsed.path == "/recomps/add":
            if not self._is_authenticated():
                self._send_json({"ok": False, "error": "Signed out: reload the page"}, status=401)
                return
            app = recomps.find((params.get("id") or [""])[0])
            manual = bool(app) and recomp_manual.is_manual(app)
            if not app or (not manual and recomps.unsupported_reason(app)):
                self._send_json({"ok": False, "error": "SelfSteam cannot set this one up"})
                return
            if manual:
                name = (params.get("rd_match_name") or [""])[0].strip() or _rd_shortcut_name(app)
                art = {basename: (params.get(f"artwork_rd_{basename}") or [""])[0] for basename in _RD_ART_FIELDS}
                _start_manual_recomp_job(app, (params.get("rd_start") or [""])[0], name, art,
                                         (params.get("rd_edit_appid") or [""])[0], (params.get("rd_edit_name") or [""])[0])
                self._send_json({"ok": True, "id": app["id"]})
                return
            picked = _rd_picked(app, params)
            per_game = recomps.per_game_inputs(app)
            missing = [i.get("label") or i.get("id") for i in recomps.shown_inputs(app)
                       if not i.get("optional") and i.get("id", "game") not in per_game
                       and not os.path.exists(picked.get(i.get("id", "game"), ""))]
            if recomps.collection_games(app) and not recomps.ready_games(app, picked):
                missing.append("the files of at least one game")
            if missing:
                self._send_json({"ok": False, "error": f"Still to pick: {', '.join(missing)}"})
                return
            name = (params.get("rd_match_name") or [""])[0].strip() or _rd_shortcut_name(app)
            _queue_edit_rename_cleanup(params, "rd", name)
            art = {basename: (params.get(f"artwork_rd_{basename}") or [""])[0] for basename in _RD_ART_FIELDS}
            _start_recomp_job(app, picked, name, art)
            self._send_json({"ok": True, "id": app["id"]})
            return

        if parsed.path == "/recomps/cancel":
            if not self._is_authenticated():
                self._redirect("/login")
                return
            query = urllib.parse.parse_qs(parsed.query)
            _cancel_recomp_job((query.get("id") or params.get("id") or [""])[0])
            self._send_json({"ok": True})
            return

        if parsed.path == "/login":
            submitted = (params.get("code") or [""])[0]
            remember = bool(params.get("remember"))
            token = auth.try_login(submitted)
            if token is None:
                self._send_html(render_login(error="Wrong or expired code -- check the Steam Machine for the current one."))
                return
            cookie = http.cookies.SimpleCookie()
            cookie[SESSION_COOKIE] = token
            cookie[SESSION_COOKIE]["path"] = "/"
            cookie[SESSION_COOKIE]["max-age"] = auth.SESSION_TTL
            cookies = [cookie[SESSION_COOKIE].OutputString()]
            if remember:
                remember_cookie = http.cookies.SimpleCookie()
                remember_cookie[REMEMBER_COOKIE] = auth.remember_device()
                remember_cookie[REMEMBER_COOKIE]["path"] = "/"
                remember_cookie[REMEMBER_COOKIE]["max-age"] = auth.REMEMBER_TTL
                cookies.append(remember_cookie[REMEMBER_COOKIE].OutputString())
            self._redirect("/", set_cookie=cookies)
            return

        if not self._is_authenticated():
            self._redirect("/login")
            return

        if parsed.path == "/apps/uninstall":
            # Fetch-only endpoint (no real navigation/non-JS fallback,
            # unlike every other route here) -- the Apps tab's own
            # Remove button just wants a quick "did it work" to flip its
            # own button locally (see selfsteamAppsUninstall in
            # PAGE_TAIL), not a full page swap the way Install's own
            # slow, multi-step flow needs.
            apps_app_id = (params.get("apps_app_id") or [""])[0]
            apps_source = (params.get("apps_source") or [""])[0] or "flathub"
            try:
                _apps_source_uninstall(apps_source, apps_app_id)
                # If an Apps-tab shortcut for this exact app already
                # exists, queue its removal too, same pending_queue.
                # add_removal mechanism the gallery's own remove flow
                # uses, so it actually takes a Steam restart rather than
                # pretending this is instant. Deliberately only
                # apps_app_id-shaped shortcuts -- same reasoning as
                # _apps_shortcut_app_ids' own checkmark (see its
                # docstring): an em_emulator shortcut names one specific
                # game, not this app itself, so uninstalling e.g.
                # Dolphin here should never queue removal of an
                # unrelated Dolphin-launched game's own shortcut.
                shortcut_removed = False
                standalone_emulators.remove_unused_runtimes_in_background()
                for s in create_webapp.list_my_shortcuts():
                    if s.get("apps_app_id") == apps_app_id:
                        pending_queue.add_removal(str(s["appid"]), s.get("name", ""), romfile=None)
                        shortcut_removed = True
                self._send_json({"ok": True, "shortcut_removed": shortcut_removed})
            except RuntimeError as e:
                self._send_json({"ok": False, "error": str(e)}, status=500)
            return

        if parsed.path == "/pending/remove":
            index = int((params.get("index") or ["-1"])[0])
            pending_queue.remove(index)
            self._redirect("/pending")
            return

        if parsed.path == "/shortcuts/remove":
            appid = (params.get("appid") or [""])[0]
            name = (params.get("name") or [""])[0]
            delete_file = bool(params.get("delete_file"))
            if appid and not delete_file:
                # An uploaded ROM lives hidden in SelfSteam's own folder:
                # it goes with its shortcut, there is nothing to ask.
                found = next((s for s in create_webapp.list_gridge_shortcuts() if str(s["appid"]) == appid), None)
                delete_file = bool(found and _is_upload(found.get("ra_romfile") or found.get("em_romfile")))
            if appid:
                # romfile is only ever looked up (and only ever deleted
                # at commit time) when the user explicitly opted into it
                # on the /shortcuts/remove-confirm page -- a locally
                # picked ROM is referenced in place, not copied, so
                # deleting it by default could destroy a file the user
                # never asked SelfSteam to own. Looked up fresh (not
                # trusted from the form's own hidden fields) so this
                # can't be spoofed into deleting an arbitrary path --
                # only a romfile create_webapp itself already found by
                # scanning the real shortcuts.vdf for this exact appid
                # is ever considered.
                romfile = None
                shadps4_base_title_id = None
                match = None
                if delete_file:
                    match = next((s for s in create_webapp.list_gridge_shortcuts() if str(s["appid"]) == appid), None)
                    if match:
                        romfile = match.get("ra_romfile") or match.get("em_romfile")
                recomp_files = bool(delete_file and match and match.get("recomp"))
                extra_files = _uploaded_files_of(match) if (delete_file and match) else []
                # shadPS4's own extraction/DLC/update-merge state lives
                # entirely outside shortcuts.vdf, unlike a plain ra_
                # romfile/em_romfile -- resolved unconditionally (not
                # gated on the delete_file checkbox above, which is
                # about the original ROM file, a separate concern) so
                # commit time can always fully clean it up. Looked up
                # now, not at commit time, since the shortcut itself
                # (and so em_romfile) is gone by then.
                if match is None:
                    match = next((s for s in create_webapp.list_gridge_shortcuts() if str(s["appid"]) == appid), None)
                if match and match.get("em_emulator") in standalone_emulators.PS4_DLC_UPDATE_EMULATORS:
                    em_romfile = match.get("em_romfile")
                    if em_romfile:
                        try:
                            shadps4_base_title_id = standalone_emulators.shadps4_base_title_id(em_romfile)
                        except Exception:  # noqa: BLE001 -- can't resolve a title ID just means nothing to reset later
                            shadps4_base_title_id = None
                # Looked up from the shortcut itself, like romfile above.
                app = _app_of_shortcut(match) if params.get("uninstall_app") else None
                pending_queue.add_removal(
                    appid, name, uninstall=app[:2] if app and app[2] else None, romfile=romfile, shadps4_base_title_id=shadps4_base_title_id,
                    recomp_files=recomp_files, extra_files=extra_files,
                )
            self._redirect("/")
            return

        if parsed.path == "/commit":
            self._commit_pending()
            return

        if parsed.path == "/key":
            key = (params.get("sgdb_api_key") or [""])[0].strip()
            if key:
                try:
                    valid = sgdb.verify_api_key(key)
                except sgdb.SGDBError:
                    # Couldn't reach SGDB to check at all (network down,
                    # timeout) -- save anyway rather than blocking on a
                    # check that itself failed; a genuinely bad key still
                    # gets caught the next time something actually
                    # searches, just not immediately here.
                    valid = True
                if not valid:
                    self._send_html(render_settings(error="That key was rejected by SteamGridDB -- double check it and try again."))
                    return
                config.set_sgdb_api_key(key)
                self._redirect("/")
            else:
                # Submitting Save with the field emptied (manually
                # deleted, not just the dedicated clear button below)
                # removes the key too -- "empty" reads as "I want this
                # gone", not "do nothing".
                config.clear_sgdb_api_key()
                self._redirect("/key")
            return

        if parsed.path == "/key/remove":
            config.clear_sgdb_api_key()
            self._redirect("/key")
            return

        if parsed.path == "/key/forget-devices":
            auth.forget_all_devices()
            # Also expire the cookie on the browser making this request --
            # forget_all_devices() already invalidated it server-side, but
            # there's no reason to leave a now-useless cookie sitting
            # around on the one device that's guaranteed to be here.
            expired = http.cookies.SimpleCookie()
            expired[REMEMBER_COOKIE] = ""
            expired[REMEMBER_COOKIE]["path"] = "/"
            expired[REMEMBER_COOKIE]["max-age"] = 0
            self._redirect("/key", set_cookie=expired[REMEMBER_COOKIE].OutputString())
            return

        if parsed.path == "/add/cancel":
            if not self._is_authenticated():
                self._redirect("/login")
                return
            query = urllib.parse.parse_qs(parsed.query)
            token = (query.get("token") or params.get("token") or [""])[0]
            if token:
                with _add_cancel_lock:
                    _add_cancelled.add(token)
            self._send_json({"ok": True})
            return

        if parsed.path != "/add":
            self._send_html(render("<p>Not found</p>"), status=404)
            return
        _add_thread.token = (params.get("create_token") or [""])[0]

        # A new Create starts with no status of its own; anything still
        # there belongs to an earlier one that never cleared it.
        _set_install_step("")

        ra_console = (params.get("ra_console") or [""])[0]
        ra_romfile = (params.get("ra_romfile") or [""])[0]
        if ra_console and ra_romfile:
            _begin_archive_batch()
            try:
                self._add_retroarch_shortcut(params, ra_console, ra_romfile)
            finally:
                _end_archive_batch()
                _set_install_step("")
            return

        em_emulator = (params.get("em_emulator") or [""])[0]
        em_romfile = (params.get("em_romfile") or [""])[0]
        if em_emulator and em_romfile:
            _begin_archive_batch()
            try:
                self._add_standalone_emulator_shortcut(params, em_emulator, em_romfile)
            finally:
                _end_archive_batch()
                # Whatever happened, this Create is over: a status left
                # behind ("Decompressing ...") would otherwise be what
                # the next Create button shows, forever.
                _set_install_step("")
            return

        apps_app_id = (params.get("apps_app_id") or [""])[0]
        if apps_app_id:
            try:
                self._add_apps_shortcut(params, apps_app_id)
            finally:
                _set_install_step("")
            return

        cu_target = (params.get("cu_target") or [""])[0]
        if cu_target:
            self._add_custom_shortcut(params, cu_target)
            return

        query = (params.get("query") or [""])[0]
        couch_mode = bool(params.get("couch_mode"))
        # match_name comes straight from the Name field's own live value
        # (see _url_tab_panel_html) -- used as-is here rather than
        # re-resolving matches from SGDB all over again just to recover
        # a name, so editing it doesn't require a second live SGDB
        # round-trip on every Add.
        match_name = (params.get("match_name") or [""])[0] or create_webapp.clean_shortcut_name(query)
        url = (params.get("resolved_url") or [""])[0]

        if not url:
            self._send_html(render_done(match_name, ok=False, error="couldn't resolve a URL for this shortcut, please search again"))
            return

        try:
            # Here and not at the Steam restart, so a failed download
            # shows up on Create. The first one takes a while.
            _set_install_step("Checking Helium" if helium.installed() else "Downloading Helium")
            helium.update()
            _set_install_step("Setting up Helium")
            helium.prepare(config.get_helium_drm())
            _set_install_step("")
            launch_args = create_webapp.build_browser_launch_args(url, couch_mode)

            # Downloading/saving artwork doesn't touch Steam or
            # shortcuts.vdf at all, so it doesn't need a maintenance
            # window -- only actually queues the shortcut (name, url,
            # already-downloaded asset paths) for the next "Save Changes
            # and Restart Steam OS" commit, instead of stopping Steam
            # for every single shortcut added. Redirects to a blank,
            # cleaned /new#tab-url (not the home gallery) so the next
            # shortcut can be added immediately, on the same tab, without
            # detouring through the gallery in between.
            slug = create_webapp.slugify(match_name)
            selections = {}
            for basename, _title, _fetch, _w, _h in ARTWORK_CATEGORIES:
                selection_url = (params.get(f"artwork_{basename}") or [None])[0]
                selections[basename] = {"url": selection_url} if selection_url else None
            asset_paths = create_webapp.download_selected_assets(slug, selections)
            _queue_edit_rename_cleanup(params, "url", match_name)
            pending_queue.add(match_name, None, False, asset_paths, launch_args=launch_args)
            self._redirect("/")
        except Exception as e:  # noqa: BLE001 -- surfaced to the user, not swallowed
            self._send_html(render_done(match_name, ok=False, error=e))

    def _add_custom_shortcut(self, params, cu_target):
        # cu_match_name comes straight from /custom's own Name field
        # live value -- same reasoning as match_name/ra_match_name/
        # em_match_name, a separate field name of its own.
        cu_start_dir = (params.get("cu_start_dir") or [""])[0]
        cu_launch_options = (params.get("cu_launch_options") or [""])[0]
        match_name = (params.get("cu_match_name") or [""])[0] or _ra_guess_name_from_filename(cu_target) or cu_target

        try:
            # No file/BIOS/core install step -- unlike RetroArch/
            # Emulators, a /custom shortcut's Target is whatever the
            # user typed, used exactly as given (this page exists
            # specifically so a shortcut this tool didn't create can be
            # edited here with its real params intact, not re-synthesized).
            slug = create_webapp.slugify(match_name)
            selections = {}
            for basename, _title, _fetch, _w, _h in ARTWORK_CATEGORIES:
                # artwork_cu_{basename}, not artwork_{basename} -- see
                # _add_retroarch_shortcut's own comment on why every
                # picker needs its own prefixed field name.
                selection_url = (params.get(f"artwork_cu_{basename}") or [None])[0]
                selections[basename] = {"url": selection_url} if selection_url else None
            asset_paths = create_webapp.download_selected_assets(slug, selections)
            _queue_edit_rename_cleanup(params, "cu", match_name)
            pending_queue.add_custom(match_name, cu_target, cu_start_dir, cu_launch_options, asset_paths)
            self._redirect("/")
        except Exception as e:  # noqa: BLE001 -- surfaced to the user, not swallowed
            self._send_html(render_done(match_name, ok=False, error=e))

    def _add_retroarch_shortcut(self, params, ra_console, ra_romfile):
        # ra_match_name comes straight from the RetroArch tab's own
        # Name field live value -- same reasoning as the URL tab's own
        # match_name, a separate field/name so the two Name fields
        # (only one visible at a time, but both real DOM inputs) never
        # collide as two values for one field on the shared Add form.
        ra_biosfile = (params.get("ra_biosfile") or [""])[0]
        match_name = (params.get("ra_match_name") or [""])[0] or _ra_guess_name_from_filename(ra_romfile) or ra_console

        romfile_abs = _ra_safe_join(ra_romfile)
        if romfile_abs is None or not os.path.isfile(romfile_abs):
            self._send_html(render_done(match_name, ok=False, error="ROM file not found -- please pick it again"))
            return
        if not retroarch_cores.accepts_file(ra_console, romfile_abs):
            _, _, core_display = ra_console.partition(" - ")
            allowed = sorted(retroarch_cores.supported_extensions(ra_console) - retroarch_cores._ARCHIVE_EXTENSIONS)
            self._send_html(render_done(match_name, ok=False, error=(
                f"{core_display or ra_console} can't open {os.path.splitext(romfile_abs)[1] or 'this file'} files. "
                f"It opens {', '.join(allowed)}, or any of those in a .zip or .7z."
            )))
            return
        biosfile_abs = None
        if ra_biosfile:
            biosfile_abs = _ra_safe_join(ra_biosfile)
            if biosfile_abs is None or not os.path.isfile(biosfile_abs):
                self._send_html(render_done(match_name, ok=False, error="BIOS file not found -- please pick it again"))
                return
        try:
            romfile_abs = _ra_unpacked_rom(romfile_abs)
            if biosfile_abs and not ra_console.startswith("Neo Geo - "):
                biosfile_abs = _unpacked(biosfile_abs)
        except Exception as e:  # noqa: BLE001 -- surfaced to the user
            self._send_html(render_done(match_name, ok=False, error=e))
            return
        # Checked again on what came out of an archive: an archive the
        # core could accept can still hold something it cannot open.
        if not retroarch_cores.accepts_file(ra_console, romfile_abs):
            self._send_html(render_done(match_name, ok=False, error=(
                f"{os.path.basename(romfile_abs)}, from the picked archive, isn't a file "
                f"{ra_console.partition(' - ')[2] or ra_console} can open."
            )))
            return

        try:
            # Installing RetroArch itself is a one-time cost (confirmed
            # live: several minutes the first time, since it pulls a
            # full runtime dependency alongside it) -- blocking on it
            # here rather than a background/polling flow is a real,
            # deliberate v1 tradeoff: simple to build, but this one
            # click can be slow the very first time a machine ever adds
            # a RetroArch shortcut. Every install after that is instant
            # (already-installed check short-circuits). Core installs
            # are fast (a few MB each from libretro's buildbot) and
            # don't have this concern.
            if not retroarch_cores.retroarch_installed():
                _set_install_step("Downloading RetroArch")
                retroarch_cores.install_retroarch()
            if not retroarch_cores.core_installed(ra_console):
                _, _, core_display = ra_console.partition(" - ")
                _set_install_step(f"Downloading {core_display or ra_console}")
                retroarch_cores.install_core(ra_console)
            # Tried on every Create rather than only on a fresh
            # install -- the gaps this fills are just as real on a
            # RetroArch installed before this existed. It writes at
            # most once ever and then no-ops, see its own docstring.
            retroarch_cores.configure_for_shortcuts()
            # Separate from the settings above because it is a repair,
            # not a preference, so it has no write-once marker and runs
            # every time -- see its own docstring.
            retroarch_cores.repair_bundled_dirs()
            # Same every-time reasoning: switching a shortcut's core
            # must not look like a wiped save, on old installs too.
            retroarch_cores.share_saves_between_cores()
            # Same again: what the N64 overscan calibration needs in
            # order to run at all, not a preference.
            retroarch_cores.enable_overscan_calibration()
            if biosfile_abs:
                retroarch_cores.install_bios(biosfile_abs)

            args = retroarch_cores.launch_args(ra_console, romfile_abs)
            if args is None:
                raise RuntimeError("flatpak isn't available on this host")
            # Per game, from the RetroArch tab's toggle. A no-op for any
            # core ra_overscan cannot calibrate.
            ra_overscan.set_enabled(
                retroarch_cores.core_path(ra_console), romfile_abs,
                bool(params.get("ra_overscan")),
            )

            slug = create_webapp.slugify(match_name)
            selections = {}
            # artwork_ra_{basename}, not artwork_{basename} -- see
            # _artwork_picker_html's own comment on why each tab's own
            # radio group needs a distinct name, this being the RA tab's.
            for basename, _title, _fetch, _w, _h in ARTWORK_CATEGORIES:
                selection_url = (params.get(f"artwork_ra_{basename}") or [None])[0]
                selections[basename] = {"url": selection_url} if selection_url else None
            asset_paths = create_webapp.download_selected_assets(slug, selections)
            _queue_edit_rename_cleanup(params, "ra", match_name)
            pending_queue.add(match_name, None, False, asset_paths, launch_args=args)
            _archive_batch_succeeded()
            self._redirect("/")
        except Exception as e:  # noqa: BLE001 -- surfaced to the user, not swallowed
            self._send_html(render_done(match_name, ok=False, error=e))

    def _add_standalone_emulator_shortcut(self, params, em_emulator, em_romfile):
        # em_match_name comes straight from the Emulators tab's own Name
        # field live value -- same reasoning as ra_match_name/match_name.
        em_biosfile = (params.get("em_biosfile") or [""])[0]
        em_keysfile = (params.get("em_keysfile") or [""])[0]
        em_firmwarefile = (params.get("em_firmwarefile") or [""])[0]
        em_extra_paths = [p for p in ((params.get("em_extra_paths") or [""])[0]).split(_EM_DLC_SEP) if p]
        em_zrif = (params.get("em_zrif") or [""])[0].strip()
        em_preflight = bool(params.get("em_preflight")) and em_emulator in standalone_emulators.PREFLIGHT_EMULATORS
        match_name = (
            standalone_emulators.WHEEL_WIZARD_SHORTCUT_NAME
            if em_emulator == standalone_emulators.WHEEL_WIZARD_NAME
            else (
                (params.get("em_match_name") or [""])[0]
                or _ra_guess_name_from_filename(_em_romfile_display_name(em_emulator, em_romfile))
                or em_emulator
            )
        )

        romfile_abs = _ra_safe_join(em_romfile)
        if romfile_abs is None or not os.path.isfile(romfile_abs):
            self._send_html(render_done(match_name, ok=False, error="ROM file not found -- please pick it again"))
            return
        if standalone_emulators.is_never_a_rom(romfile_abs):
            self._send_html(render_done(match_name, ok=False, error=(
                f"{os.path.basename(romfile_abs)} isn't a game file -- "
                f"{_em_display_name(em_emulator)} can't open {os.path.splitext(romfile_abs)[1]} files. "
                "Please pick the game itself."
            )))
            return
        # Compressed picks, unpacked before anything reads them. Every
        # emulator here wants the file inside, not the archive -- the
        # one exception, Switch firmware, is read straight out of a zip,
        # so a zip stays a zip and any other archive is repacked as one.
        # Inside the try below would be tidier, but the Mario Kart Wii
        # check needs the real image, and a failed unpack deserves the
        # same "please pick it again" page as a missing file.
        try:
            romfile_abs = _unpacked(romfile_abs)
        except Exception as e:  # noqa: BLE001 -- surfaced to the user
            self._send_html(render_done(match_name, ok=False, error=e))
            return
        if standalone_emulators.is_never_a_rom(romfile_abs):
            self._send_html(render_done(match_name, ok=False, error=(
                f"The picked archive holds {os.path.basename(romfile_abs)}, which isn't a game file."
            )))
            return
        if em_emulator == standalone_emulators.WHEEL_WIZARD_NAME:
            if not standalone_emulators.is_mario_kart_wii(romfile_abs):
                self._send_html(render_done(
                    match_name, ok=False,
                    error="The selected file is not a recognized Mario Kart Wii ISO or WBFS image",
                ))
                return
        # Vita3K .pkg specifically needs a zRIF key alongside it to
        # install at all -- see standalone_emulators.install_vita3k_pkg's
        # own docstring. Checked here (not gating the Create button
        # itself, see _emulators_tab_panel_html's own zrif_block
        # comment) since it's a live-typed value never round-tripped
        # through server-rendered state the way a file pick is.
        if em_emulator == "Vita3K" and em_romfile.lower().endswith(".pkg") and not em_zrif:
            self._send_html(render_done(match_name, ok=False, error="A zRIF key is required to install a .pkg -- please enter it and try again"))
            return
        if em_biosfile and (_ra_safe_join(em_biosfile) is None or not os.path.isfile(_ra_safe_join(em_biosfile))):
            self._send_html(render_done(match_name, ok=False, error="BIOS file not found -- please pick it again"))
            return
        # bios_slots (xemu so far): the same file-not-found check as
        # em_biosfile above, just per-slot -- see
        # standalone_emulators.XEMU_BIOS_SLOTS.
        em_bios_slots = standalone_emulators.EMULATORS.get(em_emulator, {}).get("bios_slots") or []
        em_bios_slot_files = {}
        for prefix, label, *_rest in em_bios_slots:
            picked = (params.get(f"em_{prefix}file") or [""])[0]
            if not picked:
                continue
            picked_abs = _ra_safe_join(picked)
            if picked_abs is None or not os.path.isfile(picked_abs):
                self._send_html(render_done(match_name, ok=False, error=f"{label.replace('Select ', '')} file not found -- please pick it again"))
                return
            em_bios_slot_files[prefix] = picked_abs
        # Keys can be a file *or* a folder (see _em_picker_section's
        # "Select current folder" and standalone_emulators.install_keys,
        # which accepts either) -- os.path.isdir alongside os.path.isfile
        # here, unlike every other picked path in this file.
        em_keysfile_abs = _ra_safe_join(em_keysfile) if em_keysfile else None
        if em_keysfile and (em_keysfile_abs is None or not (os.path.isfile(em_keysfile_abs) or os.path.isdir(em_keysfile_abs))):
            self._send_html(render_done(match_name, ok=False, error="Keys file/folder not found -- please pick it again"))
            return
        em_firmwarefile_abs = _ra_safe_join(em_firmwarefile) if em_firmwarefile else None
        if em_firmwarefile and (em_firmwarefile_abs is None or not os.path.isfile(em_firmwarefile_abs)):
            self._send_html(render_done(match_name, ok=False, error="Firmware zip not found -- please pick it again"))
            return
        em_extra_abs = []
        for extra in em_extra_paths:
            extra_abs = _ra_safe_join(extra)
            if extra_abs is None or not os.path.isfile(extra_abs):
                self._send_html(render_done(
                    match_name, ok=False,
                    error=f"Additional file not found: {os.path.basename(extra)} -- please pick it again",
                ))
                return
            em_extra_abs.append(extra_abs)

        # The rest of the compressed picks. Keys go in as the unpacked
        # folder, since install_keys already takes a folder and a keys
        # archive usually holds prod.keys and title.keys together.
        try:
            em_bios_slot_files = {k: _unpacked(v) for k, v in em_bios_slot_files.items()}
            if em_emulator not in standalone_emulators.NEXT_EMULATORS:
                em_extra_abs = [_unpacked(p) for p in em_extra_abs]
            if em_keysfile_abs and archives.is_archive(em_keysfile_abs):
                em_keysfile_abs = _unpacked_archive(em_keysfile_abs)
            if em_firmwarefile_abs and archives.is_archive(em_firmwarefile_abs):
                _set_install_step(f"Decompressing {os.path.basename(em_firmwarefile_abs)}")
                original = em_firmwarefile_abs
                em_firmwarefile_abs = archives.as_zip(original, _EXTRACT_DIR)
                # Repacked beside the original: the original can go.
                batch = getattr(_archive_batch, "items", None)
                if batch is not None and os.path.dirname(em_firmwarefile_abs) == os.path.dirname(original):
                    batch.append(original)
        except Exception as e:  # noqa: BLE001 -- surfaced to the user
            self._send_html(render_done(match_name, ok=False, error=e))
            return

        try:
            if em_emulator == standalone_emulators.WHEEL_WIZARD_NAME:
                for prereq in standalone_emulators.install_prerequisites(em_emulator):
                    if not standalone_emulators.installed(prereq):
                        _set_install_step(f"Downloading {_em_display_name(prereq)}")
                        standalone_emulators.install(prereq)
                _set_install_step("Configuring Wheel Wizard")
                standalone_emulators.configure_wheelwizard(romfile_abs)

            # Installing the emulator itself is a one-time cost (same
            # deliberate v1 tradeoff as RetroArch's own install above:
            # blocking here keeps this simple, at the cost of the first
            # click for any given emulator being slow) -- already-
            # installed check short-circuits every time after that.
            was_already_installed = standalone_emulators.installed(em_emulator)
            if was_already_installed and standalone_emulators.binary_update_available(em_emulator):
                # Unpacked over the old one; its user data stays.
                _set_install_step(f"Updating {_em_display_name(em_emulator)}")
                standalone_emulators.install(em_emulator)
            if not was_already_installed:
                _set_install_step(f"Downloading {_em_display_name(em_emulator)}")
                standalone_emulators.install(em_emulator)
                # Only right after SelfSteam itself did a fresh install --
                # never for an emulator the user already had, whose own
                # game-directory settings (if any) stay untouched. See
                # configure_game_dir's own docstring for why this is
                # additive-only and safe to call unconditionally here.
                standalone_emulators.configure_game_dir(
                    em_emulator, os.path.join(_RA_UPLOAD_DIR, "em-rom"),
                )
            # Unlike install()/configure_game_dir above, this runs every
            # time regardless of was_already_installed -- it needs to
            # reach an emulator (gopher64) that was already installed,
            # by SelfSteam or otherwise, before this permission gap was
            # noticed, not just future fresh installs. No-op for every
            # other emulator (empty/absent grant_permissions list). See
            # grant_permissions' own docstring for the real bug this
            # fixes.
            standalone_emulators.grant_permissions(em_emulator)
            # No-op for every emulator that doesn't define one (xemu so
            # far is the only one) -- see configure_renderer's own
            # docstring. Runs unconditionally, same as grant_permissions
            # above, so it also reaches an emulator SelfSteam didn't
            # freshly install this time.
            standalone_emulators.configure_renderer(em_emulator)
            # 1080p internal resolution (one step lower on a Deck), unless
            # a player already chose one -- see configure_resolution.
            standalone_emulators.configure_resolution(em_emulator)
            # No-op for every emulator that doesn't define one -- see
            # bootstrap_config's own docstring. Same unconditional-
            # every-time reasoning as grant_permissions/
            # configure_renderer above.
            standalone_emulators.bootstrap_config(em_emulator)
            # Keys/firmware installs are real, verified (not guessed)
            # ports of Ryubing's own ContentManager.InstallKeys/
            # InstallFirmware -- see standalone_emulators.py's own
            # docstrings on each. Re-run every time a matching shortcut
            # is created, same as the emulator's own install() call
            # above -- cheap (a file copy / zip extract) once already
            # done, and picking up an updated keys/firmware file later
            # just needs creating the shortcut again.
            if em_keysfile_abs:
                standalone_emulators.install_keys(em_emulator, em_keysfile_abs)
            if em_firmwarefile_abs:
                standalone_emulators.install_firmware_zip(em_emulator, em_firmwarefile_abs)
            # Companion files go next to the disc image, which is where
            # the emulator looks for them -- see standalone_emulators.
            # install_extra_files.
            if em_extra_abs and em_emulator in standalone_emulators.NEXT_EMULATORS:
                # A shader cache, keyed by the game's title ID -- read
                # after install_keys above, which it needs.
                _set_install_step("Installing shader cache")
                header_key = nsp_metadata.read_header_key(standalone_emulators.switch_prod_keys_path())
                title_id_base = nsp_metadata.read_title_id(romfile_abs, header_key).title_id_base
                standalone_emulators.install_nextendo_shader_cache(title_id_base, em_extra_abs)
            elif em_extra_abs:
                written = standalone_emulators.install_extra_files(romfile_abs, em_extra_abs)
                _note_uploaded_extras(romfile_abs, written, em_extra_abs)
            for prefix, bios_abs in em_bios_slot_files.items():
                standalone_emulators.install_bios_slot(em_emulator, prefix, bios_abs)

            # DLC+updates picker -- two entirely different real
            # mechanisms depending on family (see standalone_emulators.
            # py's own docstrings on each): Ryubing keeps a per-title
            # dlc.json/updates.json (DLC needs the actual payload
            # content NCA's id *inside* its own PFS0, which needs a
            # real decrypt -- nsp_metadata.read_dlc_content_nca_id,
            # ported from LibHac's own real source -- so that's only
            # ever done here at Create time, not on every picker
            # render); Eden just needs the real files copied into its
            # own shared external-content directory, no per-file
            # metadata at all.
            if em_emulator in standalone_emulators.SWITCH_DLC_UPDATE_EMULATORS:
                em_dlc_state = _em_dlc_state_unpacked(params)
                rom_title_id_base, dlc_rows, _header_key_error = _em_dlc_classify(em_dlc_state)
                if rom_title_id_base is not None:
                    update_abs_paths = [
                        _ra_safe_join(row["path"]) for row in dlc_rows
                        if row["kind"] == "update"
                    ]
                    update_abs_paths = [_as_nsp(p) for p in update_abs_paths if p]
                    standalone_emulators.install_switch_title_updates(
                        standalone_emulators.EMULATORS[em_emulator],
                        f"{rom_title_id_base:016x}", update_abs_paths,
                    )

                    header_key_path = standalone_emulators.switch_prod_keys_path()
                    dlc_entries = []
                    for row in dlc_rows:
                        if row["kind"] != "dlc":
                            continue
                        dlc_abs = _as_nsp(_ra_safe_join(row["path"]))
                        if not dlc_abs or not header_key_path:
                            continue
                        try:
                            header_key = nsp_metadata.read_header_key(header_key_path)
                            content_nca_id = nsp_metadata.read_dlc_content_nca_id(dlc_abs, header_key, header_key_path)
                        except Exception:  # noqa: BLE001 -- one bad/unsupported DLC file shouldn't block Create or the rest of the batch
                            continue
                        dlc_entries.append({
                            "container_path": dlc_abs, "content_nca_id": content_nca_id,
                            "title_id": row["title_id"], "enabled": True,
                        })
                    standalone_emulators.install_switch_dlc(
                        standalone_emulators.EMULATORS[em_emulator],
                        f"{rom_title_id_base:016x}", dlc_entries,
                    )
            elif em_emulator in standalone_emulators.EDEN_DLC_UPDATE_EMULATORS:
                em_dlc_state = _em_dlc_state_unpacked(params)
                _rom_title_id_base, dlc_rows, _header_key_error = _em_dlc_classify(em_dlc_state)
                dlc_update_abs_paths = [
                    _ra_safe_join(row["path"]) for row in dlc_rows
                    if row["kind"] in ("update", "dlc")
                ]
                dlc_update_abs_paths = [_as_nsp(p) for p in dlc_update_abs_paths if p]
                standalone_emulators.install_eden_dlc_and_updates(dlc_update_abs_paths, em_emulator)
            elif em_emulator in standalone_emulators.PS4_DLC_UPDATE_EMULATORS:
                em_dlc_state = _em_dlc_state_unpacked(params)
                dlc_rows = _em_dlc_classify_ps4(em_dlc_state)
                dlc_abs_paths = [_ra_safe_join(row["path"]) for row in dlc_rows if row["kind"] == "dlc"]
                dlc_abs_paths = [p for p in dlc_abs_paths if p]
                # "update" rows (PARAM.SFO CATEGORY "gp") are the base
                # game's own patch, not real DLC -- shadPS4 has no
                # directory it scans for these the way it does addcont,
                # so install_shadps4_dlc's addon-dir extraction would
                # just leave them sitting there unused. install_shadps4_
                # update instead merges each one's own extracted files
                # straight onto the base game's already-extracted
                # directory, same approach confirmed live against a real
                # Bloodborne v1.09 patch (boots cleanly afterward, real
                # asset streaming, PARAM.SFO correctly reporting the
                # bumped APP_VER).
                update_abs_paths = [_ra_safe_join(row["path"]) for row in dlc_rows if row["kind"] == "update"]
                update_abs_paths = [p for p in update_abs_paths if p]
                try:
                    base_title_id = standalone_emulators.shadps4_base_title_id(romfile_abs)
                except Exception:  # noqa: BLE001 -- can't resolve the base game's own title ID just means nothing to install/remove against
                    base_title_id = None
                if base_title_id:
                    current_paths = dlc_abs_paths + update_abs_paths
                    # Anything previously recorded (see set_shadps4_dlc_
                    # paths) that's no longer in this submission was
                    # removed via the picker's own X button -- checked
                    # regardless of whether current_paths is empty, so
                    # removing everything still actually cleans up
                    # rather than silently no-oping. A removed DLC row
                    # gets its own addcont folder deleted outright (see
                    # uninstall_shadps4_dlc); a removed update row just
                    # stops being tracked -- its already-merged content
                    # stays as-is, see install_shadps4_update's own
                    # docstring on why that's not attempted automatically.
                    previously_recorded = standalone_emulators.shadps4_registered_dlc_and_updates(base_title_id)
                    removed_paths = [p for p in previously_recorded if p not in current_paths]
                    removed_dlc_paths = []
                    for removed_path in removed_paths:
                        try:
                            removed_meta = standalone_emulators.read_ps4_pkg_metadata(removed_path)
                        except Exception:  # noqa: BLE001 -- can't re-classify an unreadable/moved file, nothing more to do with it
                            continue
                        if standalone_emulators.ps4_category_label(removed_meta.get("CATEGORY")) == "DLC":
                            removed_dlc_paths.append(removed_path)
                    if removed_dlc_paths:
                        standalone_emulators.uninstall_shadps4_dlc(
                            standalone_emulators.EMULATORS[em_emulator], base_title_id, removed_dlc_paths,
                        )
                    standalone_emulators.set_shadps4_dlc_paths(base_title_id, current_paths)
                    if dlc_abs_paths:
                        standalone_emulators.install_shadps4_dlc(
                            standalone_emulators.EMULATORS[em_emulator], base_title_id, dlc_abs_paths,
                        )
                    for update_abs_path in update_abs_paths:
                        try:
                            base_eboot_path = standalone_emulators.shadps4_resolve_eboot_path(romfile_abs)
                            standalone_emulators.install_shadps4_update(base_eboot_path, update_abs_path)
                        except Exception:  # noqa: BLE001 -- one bad/unreadable update shouldn't block Create or the rest of the batch
                            continue

            args = standalone_emulators.launch_args(em_emulator, romfile_abs, zrif=em_zrif or None, preflight=em_preflight)
            if args is None:
                raise RuntimeError(
                    "flatpak isn't available on this host, this emulator isn't installable yet, "
                    "(for a Vita3K .pkg) the zRIF key didn't take, or (with preflight enabled) "
                    "Preflight couldn't be installed -- please check it and try again"
                )

            slug = create_webapp.slugify(match_name)
            selections = {}
            # artwork_em_{basename} -- see _add_retroarch_shortcut's own
            # comment on the same rename, this being the Emulators tab's.
            for basename, _title, _fetch, _w, _h in ARTWORK_CATEGORIES:
                selection_url = (params.get(f"artwork_em_{basename}") or [None])[0]
                selections[basename] = {"url": selection_url} if selection_url else None
            asset_paths = create_webapp.download_selected_assets(slug, selections)
            _queue_edit_rename_cleanup(params, "em", match_name)
            # Steam Input needs to be ON for preflight to tell same-
            # model controllers apart (see ryu-preflight's own README) --
            # None (not just False) for every non-preflight shortcut, so
            # this never touches a setting nothing asked for.
            steam_input_enabled = True if em_preflight else None
            pending_queue.add(
                match_name, None, False, asset_paths, launch_args=args,
                steam_input_enabled=steam_input_enabled,
            )
            _archive_batch_succeeded()
            self._redirect("/")
        except Exception as e:  # noqa: BLE001 -- surfaced to the user, not swallowed
            self._send_html(render_done(match_name, ok=False, error=e))

    def _add_apps_shortcut(self, params, apps_app_id):
        # apps_match_name comes straight from the Apps tab's own Name
        # field live value -- same reasoning as ra_match_name/
        # em_match_name (see _add_retroarch_shortcut's own comment).
        match_name = (params.get("apps_match_name") or [""])[0] or apps_app_id
        try:
            # The real (possibly slow, first-time-only) install happens
            # right here -- Create is now clickable purely off resolved
            # artwork (apps_ready in render_page no longer requires the
            # app to already be installed), so this is where that
            # actually gets done, same "install if needed, then proceed"
            # shape as _add_standalone_emulator_shortcut's own em_ready
            # branch.
            apps_source = (params.get("apps_source") or [""])[0] or "flathub"
            if not _apps_source_installed(apps_source, apps_app_id):
                _apps_source_install(apps_source, apps_app_id)
            launch_args = _apps_source_launch_args(apps_source, apps_app_id)
            if apps_source in ("flathub", "flatpark"):
                flatpark_browse.remember(apps_app_id, apps_source == "flatpark")
            apps_preflight = bool(params.get("apps_preflight")) and _apps_preflight_supported(apps_app_id)
            steam_input_enabled = None
            if apps_preflight:
                preflight_dir = standalone_emulators.ensure_preflight_installed()
                preflight_sh = os.path.join(preflight_dir, "preflight.sh")
                if not os.path.isfile(preflight_sh):
                    raise RuntimeError("Preflight is installed incompletely -- please try again")
                launch_args = [shlex.quote(preflight_sh), "--", *launch_args]
                steam_input_enabled = True

            slug = create_webapp.slugify(match_name)
            selections = {}
            # artwork_apps_{basename} -- see _add_retroarch_shortcut's
            # own comment on the same rename, this being the Apps tab's.
            for basename, _title, _fetch, _w, _h in ARTWORK_CATEGORIES:
                selection_url = (params.get(f"artwork_apps_{basename}") or [None])[0]
                selections[basename] = {"url": selection_url} if selection_url else None
            asset_paths = create_webapp.download_selected_assets(slug, selections)
            _queue_edit_rename_cleanup(params, "apps", match_name)
            pending_queue.add(
                match_name, None, False, asset_paths,
                launch_args=launch_args, steam_input_enabled=steam_input_enabled,
            )
            self._redirect("/")
        except Exception as e:  # noqa: BLE001 -- surfaced to the user, not swallowed
            self._send_html(render_done(match_name, ok=False, error=e))

    def _handle_ra_upload(self):
        parsed = urllib.parse.urlparse(self.path)
        params = urllib.parse.parse_qs(parsed.query)
        ra_state = _ra_state_from_params(params)
        slot = (params.get("slot") or [""])[0]
        if slot not in ("rom", "bios"):
            self._send_html(render("<p>Invalid upload slot</p>"), status=400)
            return

        content_type = self.headers.get("Content-Type", "")
        length = int(self.headers.get("Content-Length", 0))
        space_error = _upload_space_error(length)
        if space_error:
            # The body is never read, so the connection can't be reused.
            self.close_connection = True
            self._send_html(render_done("Upload", ok=False, error=space_error))
            return
        dest_dir = os.path.join(_RA_UPLOAD_DIR, "roms" if slot == "rom" else "bios")
        os.makedirs(dest_dir, exist_ok=True)

        # The real filename (and whether it collides with something
        # already there) isn't known until the multipart headers are
        # parsed, which happens as part of streaming the body itself --
        # so this writes to a private temp name first, then moves it
        # into place once save_uploaded_file returns.
        fd, tmp_path = tempfile.mkstemp(dir=dest_dir, prefix=".upload-")
        os.close(fd)
        try:
            filename = multipart_upload.save_uploaded_file(self.rfile, content_type, length, tmp_path)
        except (ValueError, OSError):
            # OSError alongside ValueError -- a stalled connection (see
            # Handler.timeout's own comment) raises socket.timeout here,
            # a subclass of OSError, not ValueError; same "please try
            # again" outcome either way, rather than an unhandled
            # exception with the upload just silently never finishing.
            os.remove(tmp_path)
            self._send_html(render_done("Upload", ok=False, error="Upload failed -- please try again"))
            return

        # basename() strips any directory components a browser might
        # send (mainly a legacy-IE thing, but cheap to guard regardless)
        # -- this is a filename choice, not a path, so that alone is
        # enough sanitization.
        safe_name = os.path.basename(filename) if filename else os.path.basename(tmp_path)
        dest_path = os.path.join(dest_dir, safe_name)
        # Re-uploading a file with a name that's already there just
        # overwrites it -- a retry or a newer dump replacing an old one
        # is the more expected outcome than silently failing or picking
        # a different name out from under the user.
        os.replace(tmp_path, dest_path)

        rel_path = os.path.relpath(dest_path, _RA_ROOT)
        file_key = "ra_romfile" if slot == "rom" else "ra_biosfile"
        source_key = f"ra_{slot}source"
        # Explicit, not just carried over from ra_state -- a toggle click
        # that happened after this page's own load (no reload in between)
        # means the upload form's action URL was still built with the
        # pre-toggle source baked in, even though the upload that just
        # succeeded is unambiguously an "upload" for this slot.
        overrides = {file_key: rel_path, source_key: "upload"}
        if slot == "rom":
            # Same reset _ra_list_rows already does for a fresh local
            # pick -- an uploaded ROM is just as fresh a pick as a
            # locally-browsed one, and skipping this here left an
            # uploaded replacement ROM silently inheriting the previous
            # ROM's cleared name/search fields instead of getting its
            # own guessed cross-population back.
            overrides["ra_resolved"] = ""
            overrides["ra_sgdb_q"] = ""
            overrides["ra_match"] = ""
            overrides["ra_sgdb_cleared"] = ""
            overrides["ra_name_cleared"] = ""
        if params.get("json"):  # a background upload: the page applies it itself
            self._send_json({"key": file_key, "set": overrides})
            return
        self._redirect(_ra_url("/new", ra_state, **overrides))

    def _handle_rd_upload(self):
        """Recomp/decomp game copies: streamed to disk like the other
        tabs' uploads, then picked for the input named by slot."""
        params = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        slot = (params.get("slot") or [""])[0]
        state = _rd_state(params)
        app = recomps.find(state.get("rd_game") or "")
        if not app or slot not in [i.get("id", "game") for i in recomps.shown_inputs(app)]:
            self._send_html(render("<p>Invalid upload slot</p>"), status=400)
            return
        length = int(self.headers.get("Content-Length", 0))
        space_error = _upload_space_error(length)
        if space_error:
            self.close_connection = True
            self._send_html(render_done("Upload", ok=False, error=space_error))
            return
        dest_dir = os.path.join(_RA_UPLOAD_DIR, "recomps", app["id"])
        item = next(i for i in recomps.shown_inputs(app) if i.get("id", "game") == slot)
        _exts, takes_file, takes_folder = recomps.input_kinds(item)
        into_folder = takes_folder and not takes_file and not item.get("disc_images")
        if into_folder:
            # A folder input: its files are uploaded into a folder of
            # their own, which is what the recomp is given.
            dest_dir = os.path.join(dest_dir, slot)
        os.makedirs(dest_dir, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(dir=dest_dir, prefix=".upload-")
        os.close(fd)
        try:
            filename = multipart_upload.save_uploaded_file(self.rfile, self.headers.get("Content-Type", ""), length, tmp_path)
        except (ValueError, OSError):
            os.remove(tmp_path)
            self._send_html(render_done("Upload", ok=False, error="Upload failed -- please try again"))
            return
        dest_path = os.path.join(dest_dir, os.path.basename(filename) if filename else os.path.basename(tmp_path))
        os.replace(tmp_path, dest_path)
        picked = {**_rd_picked(app, params), slot: dest_dir if into_folder else dest_path}
        url = _rd_url(state, picked, rd_pick="", rd_dir="", rd_source="upload")
        if params.get("many"):
            self._send_json({"url": url, "slot": slot, "path": dest_dir if into_folder else dest_path})
            return
        self._redirect(url)

    def _handle_em_upload(self):
        # Same streaming-upload approach as _handle_ra_upload -- see its
        # own comments for why (never buffering a multi-GB file in
        # memory), just with extra em_-only slots (keys, firmware) and
        # its own em_-prefixed state/dest dirs so an upload never
        # collides with the RetroArch tab's own roms/bios uploads. A
        # folder-of-keys pick (see _em_picker_section's "Select current
        # folder") only ever comes from the local browser, never this
        # upload form -- a single <input type=file> can't upload a
        # whole directory, so "keys" here always means one file.
        parsed = urllib.parse.urlparse(self.path)
        params = urllib.parse.parse_qs(parsed.query)
        em_state = _em_state_from_params(params)
        slot = (params.get("slot") or [""])[0]
        if slot not in ("rom", "bios", "bios2", "bios3", "bios4", "keys", "firmware"):
            self._send_html(render("<p>Invalid upload slot</p>"), status=400)
            return

        content_type = self.headers.get("Content-Type", "")
        length = int(self.headers.get("Content-Length", 0))
        space_error = _upload_space_error(length)
        if space_error:
            # The body is never read, so the connection can't be reused.
            self.close_connection = True
            self._send_html(render_done("Upload", ok=False, error=space_error))
            return
        dest_dir = os.path.join(_RA_UPLOAD_DIR, f"em-{slot}")
        os.makedirs(dest_dir, exist_ok=True)

        fd, tmp_path = tempfile.mkstemp(dir=dest_dir, prefix=".upload-")
        os.close(fd)
        try:
            filename = multipart_upload.save_uploaded_file(self.rfile, content_type, length, tmp_path)
        except (ValueError, OSError):
            # OSError alongside ValueError -- a stalled connection (see
            # Handler.timeout's own comment) raises socket.timeout here,
            # a subclass of OSError, not ValueError; same "please try
            # again" outcome either way, rather than an unhandled
            # exception with the upload just silently never finishing.
            os.remove(tmp_path)
            self._send_html(render_done("Upload", ok=False, error="Upload failed -- please try again"))
            return

        safe_name = os.path.basename(filename) if filename else os.path.basename(tmp_path)
        dest_path = os.path.join(dest_dir, safe_name)
        os.replace(tmp_path, dest_path)

        rel_path = os.path.relpath(dest_path, _RA_ROOT)
        file_key = f"em_{slot}file"
        source_key = f"em_{slot}source"
        overrides = {file_key: rel_path, source_key: "upload"}
        if slot == "rom":
            # Same reset _em_list_rows already does for a fresh local
            # pick -- see _handle_ra_upload's own comment for why this
            # was missing here too.
            overrides["em_resolved"] = ""
            overrides["em_sgdb_q"] = ""
            overrides["em_match"] = ""
            overrides["em_sgdb_cleared"] = ""
            overrides["em_name_cleared"] = ""
        if params.get("json"):  # a background upload: the page applies it itself
            self._send_json({"key": file_key, "set": overrides})
            return
        self._redirect(_em_url("/new", em_state, **overrides))

    def _handle_em_dlc_upload(self):
        # multipart_upload.save_uploaded_files (not the single-file
        # save_uploaded_file every other picker's own upload handler
        # uses) -- kept even though the picker's own <input> is single-
        # file now (see _em_dlc_picker_section), since it already
        # tolerates exactly one part just fine and there's no reason to
        # duplicate a second, narrower upload path just for this one
        # handler. Accumulates onto whatever was already in em_dlc_paths
        # rather than replacing it, then closes the picker back to its
        # own "+" add-row (em_dlc_picker_open="") the same way a
        # successful local-browse pick already does.
        parsed = urllib.parse.urlparse(self.path)
        params = urllib.parse.parse_qs(parsed.query)
        em_state = _em_state_from_params(params)

        content_type = self.headers.get("Content-Type", "")
        length = int(self.headers.get("Content-Length", 0))
        space_error = _upload_space_error(length)
        if space_error:
            # The body is never read, so the connection can't be reused.
            self.close_connection = True
            self._send_html(render_done("Upload", ok=False, error=space_error))
            return
        dest_dir = os.path.join(_RA_UPLOAD_DIR, "em-dlc")
        os.makedirs(dest_dir, exist_ok=True)

        made = []

        def make_dest_path(filename):
            # Same private-temp-name-then-rename reasoning as
            # _handle_ra_upload/_handle_em_upload -- the real filename
            # isn't trustworthy/known-collision-free until the part's
            # own headers are parsed, which happens mid-stream here.
            fd, tmp_path = tempfile.mkstemp(dir=dest_dir, prefix=".upload-")
            os.close(fd)
            made.append(tmp_path)
            return tmp_path

        try:
            saved = multipart_upload.save_uploaded_files(self.rfile, content_type, length, make_dest_path)
        except (ValueError, OSError):
            # A half-written part would otherwise sit there taking space.
            for tmp_path in made:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            self.close_connection = True
            self._send_html(render_done("DLC/updates", ok=False, error="Upload failed -- please try again"))
            return

        existing = _em_dlc_paths_list(em_state)
        added = []
        for filename, tmp_path in saved:
            safe_name = os.path.basename(filename) if filename else os.path.basename(tmp_path)
            dest_path = os.path.join(dest_dir, safe_name)
            # A same-name re-upload (retry, or picking the same file
            # twice) overwrites rather than piling up numbered dupes --
            # same "newer replaces older" reasoning as every other
            # picker's own upload handler.
            os.replace(tmp_path, dest_path)
            rel_path = os.path.relpath(dest_path, _RA_ROOT)
            added.append(rel_path)
            if rel_path not in existing:
                existing.append(rel_path)

        if params.get("json"):  # a background upload: the page adds it itself
            self._send_json({"key": "em_dlc_paths", "append": added})
            return
        overrides = {"em_dlc_paths": _em_dlc_join(existing), "em_dlc_picker_open": ""}
        self._redirect(_em_url("/new", em_state, **overrides))

    def _handle_em_extra_upload(self):
        """Companion-file upload -- same multi-part accumulate-and-close
        shape as _handle_em_dlc_upload, into its own em-extra folder so
        an upload here never collides with a DLC one."""
        parsed = urllib.parse.urlparse(self.path)
        params = urllib.parse.parse_qs(parsed.query)
        em_state = _em_state_from_params(params)

        content_type = self.headers.get("Content-Type", "")
        length = int(self.headers.get("Content-Length", 0))
        space_error = _upload_space_error(length)
        if space_error:
            # The body is never read, so the connection can't be reused.
            self.close_connection = True
            self._send_html(render_done("Upload", ok=False, error=space_error))
            return
        dest_dir = os.path.join(_RA_UPLOAD_DIR, "em-extra")
        os.makedirs(dest_dir, exist_ok=True)

        made = []

        def make_dest_path(filename):
            fd, tmp_path = tempfile.mkstemp(dir=dest_dir, prefix=".upload-")
            os.close(fd)
            made.append(tmp_path)
            return tmp_path

        try:
            saved = multipart_upload.save_uploaded_files(self.rfile, content_type, length, make_dest_path)
        except (ValueError, OSError):
            for tmp_path in made:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            self.close_connection = True
            self._send_html(render_done("Additional files", ok=False, error="Upload failed -- please try again"))
            return

        existing = _em_extra_paths_list(em_state)
        added = []
        for filename, tmp_path in saved:
            safe_name = os.path.basename(filename) if filename else os.path.basename(tmp_path)
            dest_path = os.path.join(dest_dir, safe_name)
            os.replace(tmp_path, dest_path)
            rel_path = os.path.relpath(dest_path, _RA_ROOT)
            added.append(rel_path)
            if rel_path not in existing:
                existing.append(rel_path)
        if params.get("json"):  # a background upload: the page adds it itself
            self._send_json({"key": "em_extra_paths", "append": added})
            return

        overrides = {"em_extra_paths": _EM_DLC_SEP.join(existing), "em_extra_picker_open": ""}
        self._redirect(_em_url("/new", em_state, **overrides))

    def _commit_pending(self):
        items = pending_queue.all_items()
        if not items:
            self._redirect("/")
            return
        added = sum(1 for i in items if i.get("type", "add") in ("add", "add_custom"))
        removed = sum(1 for i in items if i.get("type") == "remove")
        parts = []
        if added:
            parts.append(f"{added} added")
        if removed:
            parts.append(f"{removed} removed")
        label = " and ".join(parts) if parts else f"{len(items)} shortcut{'s' if len(items) != 1 else ''}"
        with _commit_status_lock:
            _commit_status.update(running=True, done=False, ok=None, label=label, error=None)
        threading.Thread(target=_run_commit_in_background, args=(items, label), daemon=True).start()
        self._redirect("/restarting")

    def log_message(self, fmt, *args):
        print(f"[selfsteam-server] {self.address_string()} - {fmt % args}")


# Not instant on purpose -- a `flatpak update` isn't time-critical to
# notice, and this is a real subprocess spawn (host_exec.wrap) every
# time it fires, not just an in-memory check.
_UPDATE_POLL_INTERVAL = 900
_SELFSTEAM_APP_ID = updater.SELFSTEAM_APP_ID


def _installed_selfsteam_version():
    """The version of this app actually sitting on disk right now, per
    a real `flatpak list` -- independent of whatever version THIS
    running process itself was started from, so it reflects a
    `flatpak update` that already finished even though this process
    may still be serving the old deployment (Flatpak doesn't restart
    an already-running instance on its own). None when unsandboxed
    (dev-test has no Flatpak install to check) or the lookup fails for
    any reason -- either way, nothing to compare against."""
    if not host_exec.IN_FLATPAK:
        return None
    result = subprocess.run(
        host_exec.wrap(["flatpak", "list", "--app", "--columns=application,version"]),
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        return None
    for line in result.stdout.splitlines():
        app_id, _, version = line.partition("\t")
        if app_id == _SELFSTEAM_APP_ID:
            return version.strip()
    return None


def _watch_for_update_and_restart():
    """Restarts this app the moment `flatpak update` finishes installing
    a newer version than the one this process is actually running --
    without this, a completed update just sits there unused until
    someone happens to manually restart it (or reboots the whole
    machine), which reads as "I updated but nothing changed." Confirmed
    live (2026-08-25) as a real, repeat point of confusion on an actual
    Steam Machine, twice in a row across two separate releases -- not a
    hypothetical.

    Compares against _selfsteam_version()'s own bundled metainfo.xml
    (the exact same version string every page already shows on /key)
    rather than inventing a second notion of "current version" -- both
    stay the one source of truth. No-ops entirely when unsandboxed
    (dev-test has no Flatpak install to restart into).

    `flatpak kill` on this exact app-id, not `systemctl --user restart
    selfsteam.service` -- confirmed live that restart alone left the
    real sandboxed python3 process still bound to the port (systemd's
    own SIGTERM to the outer `flatpak run` wrapper doesn't reliably
    tear down the bwrap sandbox underneath it), so the freshly
    restarted unit's own new `flatpak run` immediately failed to bind
    and fell into a crash-restart loop, taking the whole app down
    instead of updating it. A plain `flatpak kill` genuinely ends the
    sandboxed instance outright, and systemd's own Restart=on-failure
    (see the unit installed by selfsteam_launcher.py) picks it back up
    cleanly from there -- confirmed live this actually works. Fire-and-
    forget: this call is what's about to kill this very process, so
    there's nothing meaningful left to do with its own exit code once
    it's issued."""
    if not host_exec.IN_FLATPAK:
        return
    running_version = _selfsteam_version()
    while True:
        time.sleep(_UPDATE_POLL_INTERVAL)
        installed_version = _installed_selfsteam_version()
        if installed_version and installed_version != running_version:
            subprocess.run(host_exec.wrap(["flatpak", "kill", _SELFSTEAM_APP_ID]))
            return


def _check_preflight_update_on_selfsteam_version_change():
    """Runs Preflight's own update check (standalone_emulators.
    ensure_preflight_installed) once, the moment this process notices
    it's running as a different SelfSteam version than the last time it
    started -- not on every single startup (a systemd crash-restart on
    the *same* version shouldn't re-trigger this), and not gated behind
    a preflight-enabled shortcut actually being created/saved the way
    the normal check already is (see ensure_preflight_installed's own
    docstring) -- a SelfSteam update is exactly the moment a user is
    already thinking "what's new," so Preflight staying in sync with it
    reads as one coherent update instead of a second, invisible one
    that only ever happens to land on whoever next touches a
    preflight-enabled shortcut. One-shot at startup, not a poll loop -- there's nothing
    to keep watching for between here and the next process restart.

    Only updates an *already*-installed Preflight -- never installs it
    fresh for a user who's never enabled the preflight toggle on any
    shortcut; that first install still only ever happens lazily,
    at that shortcut's own Create/Save (see ensure_preflight_installed's
    own docstring)."""
    current_version = _selfsteam_version()
    if not current_version or current_version == config.get_last_seen_selfsteam_version():
        return
    if standalone_emulators.preflight_installed():
        try:
            standalone_emulators.ensure_preflight_installed()
        except Exception:  # noqa: BLE001 -- a failed background update-check shouldn't block startup or retry-loop
            pass
    config.set_last_seen_selfsteam_version(current_version)


def _local_ip():
    """Best-guess LAN-facing IP: a UDP "connection" to a public address
    (no packet is sent) just asks the routing table which local
    interface would be used."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect(("8.8.8.8", 80))
        return sock.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        sock.close()


CODE_SCREEN_PATH = os.path.expanduser("~/.local/share/selfsteam/code_screen.py")


def _install_code_screen():
    """Copy the SDL screens (code_screen.py, splash.py and what they
    import) out of the Flatpak to where the host can run them -- the
    Steam shortcut, the desktop app and maintenance.py all start them
    there -- every start, so an update reaches them."""
    try:
        os.makedirs(os.path.dirname(CODE_SCREEN_PATH), exist_ok=True)
        here = os.path.dirname(os.path.abspath(__file__))
        for name in ("code_screen.py", "splash.py", "sdl_screen.py", "window_titles.py"):
            shutil.copy(os.path.join(here, name), os.path.join(os.path.dirname(CODE_SCREEN_PATH), name))
        shutil.copytree(os.path.join(here, "vendor", "code-screen"),
                        os.path.join(os.path.dirname(CODE_SCREEN_PATH), "code-screen"), dirs_exist_ok=True)
    except OSError:
        pass


def main():
    _install_code_screen()
    threading.Thread(target=_watch_for_update_and_restart, daemon=True).start()
    threading.Thread(target=_check_preflight_update_on_selfsteam_version_change, daemon=True).start()
    if helium.installed():
        helium.install_addon()
    threading.Thread(target=standalone_emulators.skip_gamescope_layer, daemon=True).start()
    threading.Thread(target=standalone_emulators.fix_ryujinx_audio, daemon=True).start()
    updater.recomp_busy = lambda app_id: bool(_recomp_job(app_id).get("running"))
    updater.any_recomp_busy = _any_recomp_job_running
    threading.Thread(target=updater.run_forever, daemon=True).start()
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"SelfSteam listening on http://0.0.0.0:{PORT}/")
    server.serve_forever()


if __name__ == "__main__":
    main()
