// Runs in the page's own JS world. Scales every <video>/<audio> element and all Web Audio output
// by one factor, while the page keeps seeing its own volume setting (so site sliders still work).
(() => {
  if (window.__smcVolPage) return;
  window.__smcVolPage = true;
  const clamp = v => (v < 0 ? 0 : v > 1 ? 1 : v);
  let factor = 1;

  // --- media elements ---
  const P = HTMLMediaElement.prototype;
  const vd = Object.getOwnPropertyDescriptor(P, "volume");
  const wanted = new WeakMap();          // volume the page asked for
  const known = new Set();               // WeakRefs to every media element we've seen
  const track = el => { if (!el.__smcT) { el.__smcT = 1; known.add(new WeakRef(el)); } };
  const applyEl = el => {
    if (!wanted.has(el)) wanted.set(el, vd.get.call(el));
    try { vd.set.call(el, clamp(wanted.get(el) * factor)); } catch (e) {}
  };
  Object.defineProperty(P, "volume", {
    configurable: true, enumerable: true,
    get() { return wanted.has(this) ? wanted.get(this) : vd.get.call(this); },
    set(v) { track(this); wanted.set(this, +v); vd.set.call(this, clamp(v * factor)); }
  });
  const play = P.play;
  P.play = function () { track(this); applyEl(this); return play.apply(this, arguments); };
  document.addEventListener("play", e => { if (e.target instanceof HTMLMediaElement) { track(e.target); applyEl(e.target); } }, true);

  // --- Web Audio: give each context a gain stage in front of its real output ---
  const gains = new WeakMap(), ctxs = new Set();
  const BAC = window.BaseAudioContext;
  const dd = BAC && Object.getOwnPropertyDescriptor(BAC.prototype, "destination");
  if (dd && dd.get) {
    Object.defineProperty(BAC.prototype, "destination", {
      configurable: true, enumerable: true,
      get() {
        const real = dd.get.call(this);
        if (window.OfflineAudioContext && this instanceof OfflineAudioContext) return real;
        let g = gains.get(this);
        if (!g) {
          try {
            g = this.createGain();
            g.gain.value = factor;
            g.connect(real);
            Object.defineProperty(g, "maxChannelCount", { get: () => real.maxChannelCount });
          } catch (e) { return real; }      // e.g. a closed context: nothing to scale, and the page must not see our error
          gains.set(this, g);
          ctxs.add(new WeakRef(this));
        }
        return g;
      }
    });
  }

  function applyAll() {
    document.querySelectorAll("video,audio").forEach(track);
    let n = 0;
    for (const r of known) { const el = r.deref(); if (!el) { known.delete(r); continue; } applyEl(el); n++; }
    for (const r of ctxs) {
      const c = r.deref(); if (!c) { ctxs.delete(r); continue; }
      const g = gains.get(c); if (g) { try { g.gain.setValueAtTime(factor, c.currentTime); } catch (e) { g.gain.value = factor; } n++; }
    }
    return n;
  }
  // pause / play from the mixer's R buttons: pause what is playing, then resume exactly that
  const pausedByUs = new Set(), suspendedByUs = new Set();
  document.addEventListener("smc-media", e => {
    let n = 0;
    document.querySelectorAll("video,audio").forEach(track);
    if (e.detail === "pause") {
      pausedByUs.clear(); suspendedByUs.clear();
      for (const r of known) {
        const el = r.deref();
        if (el && !el.paused && !el.ended) { try { el.pause(); pausedByUs.add(r); n++; } catch (x) {} }
      }
      for (const r of ctxs) {
        const c = r.deref();
        if (c && c.state === "running") { try { c.suspend(); suspendedByUs.add(r); n++; } catch (x) {} }
      }
    } else if (e.detail === "play") {
      for (const r of pausedByUs) { const el = r.deref(); if (el && el.isConnected) { try { el.play().catch(() => {}); n++; } catch (x) {} } }
      for (const r of suspendedByUs) { const c = r.deref(); if (c) { try { c.resume(); n++; } catch (x) {} } }
      pausedByUs.clear(); suspendedByUs.clear();
    }
    document.dispatchEvent(new CustomEvent("smc-media-ack", { detail: String(n) }));
  });

  // the relay script (extension world) talks to us with string-only events
  document.addEventListener("smc-vol-set", e => {
    const v = parseFloat(e.detail);
    if (!Number.isNaN(v)) factor = clamp(v);
    document.dispatchEvent(new CustomEvent("smc-vol-ack", { detail: String(applyAll()) }));
  });
})();
