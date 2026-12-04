// Offline checks for chrome-extension/page.js (the in-page tab volume), run in Node with a fake DOM.
// Usage: node tools\page_vol_test.js
"use strict";
const fs = require("fs"), path = require("path"), vm = require("vm");

function makePage() {
  // a minimal HTMLMediaElement with a native-looking volume accessor on its prototype
  const raw = new WeakMap();
  class HTMLMediaElement extends EventTarget {
    constructor() { super(); raw.set(this, 1); this.paused = true; this.ended = false; this.isConnected = true; }
    play() { this.paused = false; return Promise.resolve(); }
    pause() { this.paused = true; }
  }
  Object.defineProperty(HTMLMediaElement.prototype, "volume", {
    configurable: true, enumerable: true,
    get() { return raw.get(this); },
    set(v) { if (raw.get(this) !== +v) { raw.set(this, +v); this.dispatchEvent(new Event("volumechange")); } }
  });
  // what a page that keeps the original setter (or sets it from another realm) does: bypasses page.js
  const nativeSet = Object.getOwnPropertyDescriptor(HTMLMediaElement.prototype, "volume").set;
  const els = [];
  const document = new EventTarget();
  document.querySelectorAll = () => els;          // pretend every player is in the light DOM
  const window = {};
  const ctx = { window, document, HTMLMediaElement, WeakRef, WeakMap, Set, CustomEvent, Event, parseFloat, Number, String };
  vm.createContext(ctx);
  vm.runInContext(fs.readFileSync(path.join(__dirname, "..", "chrome-extension", "page.js"), "utf8"), ctx);
  const setFactor = v => document.dispatchEvent(new CustomEvent("smc-vol-set", { detail: String(v) }));
  const add = () => { const el = new HTMLMediaElement(); els.push(el); return el; };
  return { add, setFactor, real: el => raw.get(el), nativeSet };
}

let fails = 0;
const near = (a, b) => Math.abs(a - b) < 1e-6;
function check(name, ok, info) { console.log(`${ok ? "PASS" : "FAIL"}  ${name}${ok ? "" : "  " + info}`); if (!ok) fails++; }

{ // a page slider that goes through the patched setter: page sees its value, sound is scaled
  const p = makePage(), el = p.add();
  p.setFactor(0.5); el.volume = 0.8;
  check("page sees its own volume", near(el.volume, 0.8), el.volume);
  check("sound is page volume x factor", near(p.real(el), 0.4), p.real(el));
  p.setFactor(0.6);
  check("fader move keeps the page volume", near(el.volume, 0.8) && near(p.real(el), 0.48), `${el.volume} ${p.real(el)}`);
}
{ // Reddit (Dec 4 2026): the slider's write bypasses the patched setter; a fader move used to put the slider back
  const p = makePage(), el = p.add();
  el.volume = 0.3; p.setFactor(0.647);            // slider low, mixer at 64.7%
  p.nativeSet.call(el, 1);                        // the user drags the page's slider to the top
  check("native write is seen by the page", near(el.volume, 1), el.volume);
  check("native write gets scaled at once", near(p.real(el), 0.647), p.real(el));
  p.setFactor(0.7);                               // a fader moves
  check("fader move keeps the native slider value", near(el.volume, 1) && near(p.real(el), 0.7), `${el.volume} ${p.real(el)}`);
}
{ // our own writes must not be mistaken for the page's, or the volume would shrink on every fader move
  const p = makePage(), el = p.add();
  el.volume = 0.9;
  for (const f of [0.5, 0.25, 0.8, 0.333333, 0.1, 1]) p.setFactor(f);
  check("no compounding over many fader moves", near(el.volume, 0.9) && near(p.real(el), 0.9), `${el.volume} ${p.real(el)}`);
}
{ // factor 0: a native write still counts as the page's new volume
  const p = makePage(), el = p.add();
  el.volume = 0.5; p.setFactor(0);
  p.nativeSet.call(el, 0.9);
  p.setFactor(1);
  check("native write while silenced", near(el.volume, 0.9) && near(p.real(el), 0.9), `${el.volume} ${p.real(el)}`);
}

if (fails) { console.log(`${fails} page.js check(s) failed`); process.exit(1); }
