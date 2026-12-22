// Runs in the page's own JS world. Notices when a play/pause came from outside the page (the headphones' buttons, media
// keys): the browser then calls the page's media session handler, or pauses the player itself without any script asking.
// A script that pauses and plays (a Twitch ad blocker, Dec 17 2026) looks the same to Windows, but not here.
(() => {
  if (window.__smcTaps) return;
  window.__smcTaps = true;
  const P = HTMLMediaElement.prototype, called = new WeakMap(), played = new WeakSet(), inDom = new WeakSet(), seen = new WeakSet();
  const hand = what => document.dispatchEvent(new CustomEvent("smc-hand", { detail: what }));
  for (const name of ["play", "pause", "load"]) {
    const f = P[name];
    if (f) P[name] = function () { called.set(this, Date.now()); watch(this); return f.apply(this, arguments); };
  }
  const onEvent = e => {
    const el = e.target, first = !played.has(el);
    if (e.type === "emptied") { played.delete(el); return; }       // a new stream: its autoplay is no tap
    if (e.type === "play") { played.add(el); if (el.isConnected) inDom.add(el); }
    if (first || el.ended || (inDom.has(el) && !el.isConnected)) return;      // started, over, or taken out of the page
    if (Date.now() - (called.get(el) || 0) < 1000) return;         // a script did it
    hand(e.type);
  };
  const watch = el => {
    if (seen.has(el)) return;
    seen.add(el);
    if (!el.paused) { played.add(el); if (el.isConnected) inDom.add(el); }
    for (const t of ["play", "pause", "emptied"]) el.addEventListener(t, onEvent);
  };
  document.addEventListener("play", e => { if (e.target instanceof HTMLMediaElement) watch(e.target); }, true);
  document.querySelectorAll("video,audio").forEach(watch);         // put into a page that was already open
  const wrap = o => {
    const set = o.setActionHandler;
    o.setActionHandler = function (action, f) {
      if (typeof f !== "function" || (action !== "play" && action !== "pause")) return set.apply(this, arguments);
      return set.call(this, action, function () { hand(action); return f.apply(this, arguments); });
    };
  };
  if (window.MediaSession) wrap(MediaSession.prototype);
  // TTV AB puts its own setActionHandler on the object; if it got here first, it calls the one from before ours
  const ms = navigator.mediaSession;
  if (ms && Object.prototype.hasOwnProperty.call(ms, "setActionHandler")) wrap(ms);
})();
