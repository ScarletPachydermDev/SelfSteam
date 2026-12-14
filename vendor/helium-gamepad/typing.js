// SteamOS's input method module (GTK_IM_MODULE=Steam), the one that opens
// Steam's keyboard when a text field gets the focus, hands every letter
// to Chromium a second time: "abc" is typed as "aabbcc". It ignores Shift
// too, so "A" becomes "Aa". The first copy is always the right one, and
// the second has no key press of its own (a held or doubled letter does),
// so only one letter per key press is let through.
//
// Runs on every site and in every frame: login forms are often in one.
(() => {
  "use strict";
  let typed = false;             // this key press has given its letter

  addEventListener("keydown", (e) => { if (e.isTrusted) typed = false; }, true);
  addEventListener("keypress", (e) => {
    if (!e.isTrusted) return;
    if (typed) {
      e.preventDefault();
      e.stopImmediatePropagation();
    }
    typed = true;
  }, true);
})();
