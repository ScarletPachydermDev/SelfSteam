// Controller navigation for the sites SelfSteam opens in Helium.
//
// Adapted from Gamepad Spatial Navigation (MIT, see LICENSE.txt):
// https://github.com/gregvoigts/spatial-gamepad-navigator
// Changed here: one plain file without settings; a ring drawn around
// the chosen element; no keyboard of its own, Steam's is used; A only
// clicks; holding a direction repeats; X plays and pauses, and any
// button brings a player's hidden controls back; in full screen only
// what is on screen counts; distance across is measured between edges,
// not centres.
//
// SteamOS opens its keyboard whenever a text field gets the focus, so
// moving onto a field only draws the ring: A is what focuses it. The
// page still gets the buttons pressed on that keyboard, so while a field
// has the focus they are ignored; B, which closes it, leaves the field.
//
// D-pad / left stick: move   A: click, type   B: close, back
// X: play or pause           LT: hover        right stick: scroll
(() => {
  "use strict";

  const MARGIN_Y = 150;          // px above and below the window still reachable
  const ALONG = 0.3, ACROSS = 0.7;  // distance weights: straight ahead wins
  const DEADZONE = 0.5;
  const REPEAT_FIRST = 400, REPEAT_NEXT = 160;

  let nodes = [];
  let current = null;            // focused element
  let dialog = null, beforeDialog = null;
  let hovered = null;

  // ---- What can be reached ----

  function visible(el) {
    if (!el || !el.isConnected) return false;
    const r = el.getBoundingClientRect();
    if (!r.width || !r.height) return false;
    const s = getComputedStyle(el);
    return s.display !== "none" && s.visibility !== "hidden";
  }

  function openDialog() {
    const el = [...document.querySelectorAll(
      'dialog[open], [role="dialog"][aria-modal="true"], [role="alertdialog"][aria-modal="true"]')].filter(visible).pop();
    return el || null;
  }

  function rebuild() {
    const found = openDialog();
    if (found && !dialog) beforeDialog = current;
    const closed = dialog && !found;
    dialog = found;
    const root = dialog || document.fullscreenElement || document.body;
    if (!root) return;
    nodes = tabbable.tabbable(root, {getShadowRoot: (n) => n.shadowRoot || undefined}).filter((el) => {
      if (el.closest("[data-selfsteam-pad]") || !visible(el)) return false;
      const r = el.getBoundingClientRect();
      return r.bottom >= -MARGIN_Y && r.top <= innerHeight + MARGIN_Y && r.right >= 0 && r.left <= innerWidth;
    });
    if (closed) {
      if (visible(beforeDialog)) focus(beforeDialog);
      beforeDialog = null;
    }
    if (current && !nodes.includes(current) && (dialog ? !dialog.contains(current) : !visible(current))) {
      current = padUsed && nodes.includes(document.activeElement) ? document.activeElement : null;
    }
    drawRing();
  }

  let rebuildTimer = 0;
  function rebuildSoon() {
    clearTimeout(rebuildTimer);
    rebuildTimer = setTimeout(rebuild, 150);
  }

  // Where to add our own elements so that they show on top.
  function topLayer() {
    return (dialog && dialog.matches(":modal") && dialog) || document.fullscreenElement || document.body;
  }

  // ---- The ring ----

  const ring = document.createElement("div");
  ring.dataset.selfsteamPad = "";
  ring.style.cssText = "all:initial;position:fixed;pointer-events:none;box-sizing:border-box;z-index:2147483646;display:none;" +
    "border:3px solid #fff;border-radius:8px;box-shadow:0 0 0 3px #0090ff,0 0 14px 4px rgba(0,0,0,.55)";
  let padUsed = false;           // nothing is drawn until a controller is

  function drawRing() {
    const shown = padUsed && current && visible(current);
    ring.style.display = shown ? "block" : "none";
    if (!shown) return;
    const home = topLayer();
    if (ring.parentNode !== home) home.appendChild(ring);
    const r = current.getBoundingClientRect();
    ring.style.left = r.left - 5 + "px";
    ring.style.top = r.top - 5 + "px";
    ring.style.width = r.width + 10 + "px";
    ring.style.height = r.height + 10 + "px";
  }

  // ---- Moving ----

  function centre(el) {
    const r = el.getBoundingClientRect();
    return [r.left + r.width / 2, r.top + r.height / 2];
  }

  function focus(el) {
    current = el;
    if (takesText(el)) {
      if (document.activeElement) document.activeElement.blur();
    } else el.focus({preventScroll: true});
    const r = el.getBoundingClientRect();
    if (r.top < innerHeight * 0.12 || r.bottom > innerHeight * 0.88 || r.left < 0 || r.right > innerWidth) {
      el.scrollIntoView({behavior: "smooth", block: "center", inline: "nearest"});
    }
    drawRing();
  }

  function nearestTo(x, y) {
    let best = null, least = Infinity;
    for (const el of nodes) {
      const [cx, cy] = centre(el);
      const d = Math.hypot(cx - x, cy - y);
      if (d < least) { least = d; best = el; }
    }
    return best;
  }

  function move(dir) {
    rebuild();
    if (!current) {
      const active = document.activeElement;
      const first = nodes.includes(active) ? active : nearestTo(0, 0);
      if (first) focus(first);
      return;
    }
    const [x, y] = centre(current);
    const from = current.getBoundingClientRect();
    const sideways = dir === "left" || dir === "right";
    let best = null, least = Infinity;
    for (const el of nodes) {
      if (el === current) continue;
      const to = el.getBoundingClientRect();
      const [cx, cy] = centre(el);
      const dx = cx - x, dy = cy - y;
      const along = {right: dx, left: -dx, down: dy, up: -dy}[dir];
      if (along <= 1) continue;
      // Sideways distance is the gap between the two, so a wide field just
      // below counts as straight ahead. Centres only settle ties.
      const gap = Math.max(0, sideways ? Math.max(to.top - from.bottom, from.top - to.bottom)
        : Math.max(to.left - from.right, from.left - to.right));
      const score = along * ALONG + gap * ACROSS + Math.abs(sideways ? dy : dx) * 0.05;
      if (score < least) { least = score; best = el; }
    }
    if (best) focus(best);
    else if (dir === "down" || dir === "up") scrollBy({top: dir === "down" ? 200 : -200, behavior: "smooth"});
  }

  const TYPED = ["text", "email", "password", "search", "tel", "url", "number"];
  function takesText(el) {
    if (el.readOnly || el.disabled) return false;
    return el.isContentEditable || el.tagName === "TEXTAREA" || (el.tagName === "INPUT" && TYPED.includes(el.type));
  }

  // The text field being typed in, if any.
  function typingIn() {
    let el = document.activeElement;
    while (el && el.shadowRoot && el.shadowRoot.activeElement) el = el.shadowRoot.activeElement;
    return el && takesText(el) ? el : null;
  }

  function press() {
    if (!current || !visible(current)) return;
    const el = current;
    if (takesText(el)) {
      // Focused anew, so that a closed keyboard comes back; the pause is
      // for Chromium to pass the first half on.
      el.blur();
      setTimeout(() => {
        el.focus({preventScroll: true});
        el.click();
      }, 80);
      return;
    }
    el.click();
    rebuildSoon();
  }

  function back() {
    if (dialog) {
      const close = dialog.querySelector('button[aria-label*="close" i], button[aria-label*="dismiss" i], ' +
        'button.close, button.btn-close, [data-dismiss="modal"], .modal-close, .dialog-close, button[title*="close" i]');
      if (close) close.click();
      else if (dialog.tagName === "DIALOG") dialog.close();
      else dialog.dispatchEvent(new KeyboardEvent("keydown", {key: "Escape", code: "Escape", keyCode: 27, bubbles: true, cancelable: true}));
      rebuildSoon();
      return;
    }
    if (document.fullscreenElement) document.exitFullscreen();
    else history.back();
  }

  function hover(on) {
    if (on) hovered = current;
    if (!hovered) return;
    for (const type of on ? ["mouseenter", "mouseover"] : ["mouseout", "mouseleave"]) {
      hovered.dispatchEvent(new MouseEvent(type, {bubbles: true, cancelable: true}));
    }
    if (!on) hovered = null;
    rebuildSoon();
  }

  // ---- Video ----

  function player() {
    return [...document.querySelectorAll("video")].filter(visible).map((v) => {
      const r = v.getBoundingClientRect();
      return [r.width * r.height, v];
    }).sort((a, b) => b[0] - a[0]).map((p) => p[1])[0];
  }

  // Players hide their controls until the mouse moves.
  let jitter = 0;
  function wakePlayer() {
    const v = player();
    if (!v || v.paused) return;
    const [x, y] = centre(v);
    jitter = jitter ? 0 : 4;
    const at = document.elementFromPoint(x, y) || v;
    for (const type of ["pointermove", "mousemove"]) {
      const Kind = type === "mousemove" ? MouseEvent : PointerEvent;
      at.dispatchEvent(new Kind(type, {bubbles: true, cancelable: true, clientX: x + jitter, clientY: y}));
    }
  }

  function playPause() {
    const v = player();
    if (!v) return;
    if (v.paused) v.play().catch(() => {});
    else v.pause();
  }

  // ---- The controller ----

  // Every connected one counts: Steam adds virtual ones of its own.
  function readPads() {
    const now = {a: false, b: false, x: false, lt: false, dir: "", scroll: 0};
    for (const pad of navigator.getGamepads()) {
      if (!pad) continue;
      const down = (i) => !!pad.buttons[i] && pad.buttons[i].pressed;
      now.a ||= down(0);
      now.b ||= down(1);
      now.x ||= down(2);
      now.lt ||= down(6);
      const [x = 0, y = 0, , ry = 0] = pad.axes;
      const sideways = Math.abs(x) > Math.abs(y);
      now.dir ||= down(12) ? "up" : down(13) ? "down" : down(14) ? "left" : down(15) ? "right"
        : sideways && Math.abs(x) > DEADZONE ? (x > 0 ? "right" : "left")
        : Math.abs(y) > DEADZONE ? (y > 0 ? "down" : "up") : "";
      if (Math.abs(ry) > 0.25 && Math.abs(ry) > Math.abs(now.scroll)) now.scroll = ry;
    }
    return now;
  }

  let before = null;             // null: what is held when a page opens is not a press
  let repeatAt = 0;

  function poll(time) {
    requestAnimationFrame(poll);
    if (document.hidden) { before = null; return; }
    const now = readPads();
    const field = typingIn();
    if (field) {
      if (before && now.b && !before.b) field.blur();
    } else if (before) {
      const was = before;
      const fresh = (k) => now[k] && !was[k];
      const moved = now.dir && (now.dir !== was.dir || time >= repeatAt);
      if (moved || fresh("a") || fresh("b") || fresh("x") || fresh("lt")) {
        padUsed = true;
        wakePlayer();
      }
      if (moved) {
        repeatAt = time + (now.dir !== was.dir ? REPEAT_FIRST : REPEAT_NEXT);
        move(now.dir);
      }
      if (fresh("a")) press();
      if (fresh("b")) back();
      if (fresh("x")) playPause();
      if (now.lt !== was.lt) hover(now.lt);
      if (now.scroll) scrollBy(0, now.scroll * 18);
    }
    before = now;
    if (padUsed && current) drawRing();  // follows scrolling and animations
  }

  rebuild();
  new MutationObserver((changes) => {
    if (changes.every((c) => c.target === ring || c.target.closest?.("[data-selfsteam-pad]"))) return;
    rebuildSoon();
  }).observe(document.documentElement, {childList: true, subtree: true, attributes: true, attributeFilter: ["style", "class", "hidden", "open"]});
  addEventListener("scroll", rebuildSoon, {passive: true, capture: true});
  addEventListener("resize", rebuildSoon);
  document.addEventListener("fullscreenchange", rebuildSoon);
  requestAnimationFrame(poll);
})();
