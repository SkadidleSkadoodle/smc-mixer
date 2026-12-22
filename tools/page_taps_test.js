// Offline checks for chrome-extension/taps.js (was it the page or the headphones?), run in Node with a fake DOM.
// Usage: node tools\page_taps_test.js
"use strict";
const fs = require("fs"), path = require("path"), vm = require("vm");
function page(early = () => {}) {
  class HTMLMediaElement extends EventTarget {
    constructor() { super(); this.paused = true; this.ended = false; this.isConnected = true; }
    browser(what) { this.paused = what === "pause"; document.dispatchEvent(Object.defineProperty(new Event(what), "target", { value: this })); this.dispatchEvent(new Event(what)); }
    play() { this.browser("play"); return Promise.resolve(); }
    pause() { this.browser("pause"); }
    load() { this.dispatchEvent(new Event("emptied")); }
  }
  class MediaSession { constructor() { this.h = {}; } setActionHandler(a, f) { this.h[a] = f; } }
  const document = new EventTarget(), window = { MediaSession }, hands = [], clock = { t: 1e6 }, ms = new MediaSession();
  early(ms);
  document.querySelectorAll = () => [];
  document.addEventListener("smc-hand", e => hands.push(e.detail));
  vm.runInNewContext(fs.readFileSync(path.join(__dirname, "..", "chrome-extension", "taps.js"), "utf8"),
    { window, document, HTMLMediaElement, MediaSession, navigator: { mediaSession: ms }, WeakMap, WeakSet, CustomEvent, Date: { now: () => clock.t } });
  return { el: new HTMLMediaElement(), ms, hands, wait: () => { clock.t += 3000; } };
}
let fails = 0;
const check = (name, got, want) => { const ok = got.join() === want.join(); console.log(`${ok ? "PASS" : "FAIL"}  taps.js: ${name}${ok ? "" : "  " + got}`); if (!ok) fails++; };
{ const p = page(); p.el.play(); p.wait(); p.el.pause(); p.wait(); p.el.play(); check("a script that pauses and plays (ad blocker) is no tap", p.hands, []); }
{ const p = page(); p.el.play(); p.wait(); p.el.browser("pause"); p.wait(); p.el.browser("play"); check("the browser doing it for the headphones is", p.hands, ["pause", "play"]); }
{ const p = page(); p.ms.setActionHandler("pause", () => p.el.pause()); p.el.play(); p.wait(); p.ms.h.pause(); check("through the page's own media handler too, once", p.hands, ["pause"]); }
{ const p = page(ms => { const native = ms.setActionHandler; ms.setActionHandler = function (a, f) { return native.call(this, a, () => f()); }; });
  p.ms.setActionHandler("pause", () => p.el.pause()); p.el.play(); p.wait(); p.ms.h.pause(); check("also when an ad blocker hooked the media buttons first", p.hands, ["pause"]); }
{ const p = page(); p.el.play(); p.wait(); p.el.load(); p.wait(); p.el.browser("play"); check("a new stream that plays by itself is no tap", p.hands, []); }
{ const p = page(); p.el.play(); p.wait(); p.el.isConnected = false; p.el.browser("pause"); check("a player taken out of the page is no tap", p.hands, []); }
if (fails) process.exit(1);
