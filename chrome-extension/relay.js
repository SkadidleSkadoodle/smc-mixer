// Extension-world side of each frame: passes volume commands to page.js and reports clicks
// (a click in a tab is how the Select button picks that tab).
(() => {
  if (window.__smcVolRelay) return;
  window.__smcVolRelay = true;
  let ack = 0;
  document.addEventListener("smc-vol-ack", e => { ack = parseInt(e.detail, 10) || 0; });
  const setVol = v => { ack = 0; document.dispatchEvent(new CustomEvent("smc-vol-set", { detail: String(v) })); return ack; };
  const send = m => { try { chrome.runtime.sendMessage(m).catch(() => {}); } catch (e) {} };

  chrome.runtime.onMessage.addListener((m, sender, reply) => {
    if (m && m.type === "vol") reply({ n: setVol(m.v) });
    if (m && m.type === "media") {
      let n = 0;
      const ack = e => { n = parseInt(e.detail, 10) || 0; };
      document.addEventListener("smc-media-ack", ack, { once: true });
      document.dispatchEvent(new CustomEvent("smc-media", { detail: String(m.cmd) }));
      document.removeEventListener("smc-media-ack", ack);      // no page script answered: don't leave the listener behind
      reply({ n });
    }
  });
  // a freshly loaded page or frame asks for its tab's current volume
  try {
    chrome.runtime.sendMessage({ type: "hello" }).then(r => { if (r && typeof r.v === "number") setVol(r.v); }).catch(() => {});
  } catch (e) {}

  // taps.js: a play/pause that came from outside the page (headphones, media keys)
  document.addEventListener("smc-hand", () => send({ type: "hand" }));

  let last = 0;
  addEventListener("pointerdown", () => {
    const t = Date.now(); if (t - last < 400) return; last = t;
    send({ type: "click" });
  }, { capture: true, passive: true });
})();
