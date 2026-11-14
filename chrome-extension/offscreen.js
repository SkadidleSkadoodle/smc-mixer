// Plays captured tab audio back through a gain node so the mixer can set its level.
const caps = new Map();   // tabId -> { stream, ctx, gain }
chrome.runtime.onMessage.addListener((m, sender, reply) => {
  if (!m || m.target !== "offscreen") return;
  if (m.type === "start") { start(m).then(() => reply(true), e => reply(String(e))); return true; }
  if (m.type === "gain") { const c = caps.get(m.tabId); if (c) c.gain.gain.value = m.v; }
  if (m.type === "stop") { const c = caps.get(m.tabId); if (c) { c.stream.getTracks().forEach(t => t.stop()); c.ctx.close(); caps.delete(m.tabId); } }
});
async function start({ tabId, streamId, v }) {
  const stream = await navigator.mediaDevices.getUserMedia({
    audio: { mandatory: { chromeMediaSource: "tab", chromeMediaSourceId: streamId } }, video: false
  });
  const ctx = new AudioContext();
  const gain = ctx.createGain();
  gain.gain.value = v;
  ctx.createMediaStreamSource(stream).connect(gain);
  gain.connect(ctx.destination);
  caps.set(tabId, { stream, ctx, gain });
}
