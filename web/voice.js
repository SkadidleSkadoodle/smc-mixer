// The Voice tab: "hey Claude", quick commands, scenes, timers and how the answers sound. Uses window.SMC from app.js.
// Settings go into the same config as everything else ([wake], [voice], [scenes]), so auto-save and Save cover them.
(() => {
"use strict";
const S = window.SMC, $ = id => document.getElementById(id), { api, esc, toast } = S;
const post = (path, body = {}) => api(path, { method: "POST", body: JSON.stringify(body) }).then(r => r.result ?? r);
const sec = name => (S.cfg[name] ||= {});
let info = null, shown = false, poll = null;
const title = s => s.replace(/(^|\s)\S/g, c => c.toUpperCase());
const phrase = () => title((S.live?.wake_words || ["hey claude"])[0]);
const name = key => key.replace(/_/g, " ");
const set = (section, key, value, def) => { const c = sec(section); if (value === "" || value == null || value === def) delete c[key]; else c[key] = value; S.changed(); };

/* ----- now: the switch, timers, the last command ----- */
const clock = s => { s = Math.max(0, Math.round(s)); const h = Math.floor(s / 3600), m = Math.floor(s / 60) % 60; return (h ? h + ":" + String(m).padStart(2, "0") : m) + ":" + String(s % 60).padStart(2, "0"); };
function renderNow() {
  const on = !!S.live?.wake_enabled, last = S.live?.quick_last, T = S.live?.timers || [];
  const what = !S.live ? "Waiting for the bridge." : !on ? `Off. The microphones are closed, except while you ask with a button${sec("voice").follow_up && (sec("wake").follow_secs ?? 5) > 0 ? " and for a few seconds after a spoken answer" : ""}.`
    : !info ? "On." : !info.recognizer ? "On, starting the recognizer." : `Listening for "${phrase()}" with ${info.recognizer}${info.commands_work ? "." : ", which can't do quick commands. Pick a Whisper model below."}`;
  $("vNow").innerHTML = `<div class="vhead"><h2>Right now</h2>
      <button type="button" class="btn switch" role="switch" aria-checked="${on}" id="vSwitch"><i aria-hidden="true"></i>${esc(phrase())}</button></div>
    <p>${esc(what)}</p>${last ? `<p class="hint">Last quick command: ${esc(last.what)}, ${new Date(last.time).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" })}</p>` : ""}
    ${T.length ? `<div>${T.map(t => `<div class="vtimer"><b data-at="${t.at}"></b><span>${esc(t.what ? title(t.what.slice(0, 1)) + t.what.slice(1) : "Timer")}${t.secs ? "" : ` at ${new Date(t.at * 1000).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" })}`}</span><button type="button" class="btn" data-cancel="${t.id}">Cancel</button></div>`).join("")}</div>` : ""}`;
  tick();
}
const tick = () => document.querySelectorAll("#vNow [data-at]").forEach(b => { b.textContent = clock(+b.dataset.at - Date.now() / 1000); });
$("vNow").addEventListener("click", e => {
  const c = e.target.closest("[data-cancel]"), s = e.target.closest("#vSwitch");
  if (c) post("/api/voice/timer", { cancel: +c.dataset.cancel }).catch(err => toast(err.message));
  if (s) post("/api/wake", { enabled: s.getAttribute("aria-checked") !== "true" }).then(load).catch(err => toast(err.message));
});

/* ----- try a command ----- */
const CMDS = [["Music", "pause · play · next song · previous song · play One More Time"], ["Sound", "volume 30 · louder · turn the music down · mute · switch to speakers · use my headphones"],
  ["Screens", "brightness 50 · dimmer · set screen 2 to 30"], ["Timers", "set a timer for 10 minutes · 5 minute timer for pasta · how much time is left · cancel the timer"],
  ["Reminders", "remind me in 20 minutes to check the oven · remind me at 6 pm to call home · wake me up at 7"], ["Wallpaper", "next wallpaper · put on the koi pond wallpaper · turn off the live wallpaper"],
  ["Scenes", "the name of any scene below"], ["Other", "what time is it · never mind · stop listening"], ["Spotify, once connected", "add this song to my gym playlist · queue Roman Holiday · shuffle my gym playlist · like this song · what song is this · play it on my phone"], ["Claude", "Anything else becomes a question for Claude"]];
$("vCmds").innerHTML = CMDS.map(([k, v]) => `<tr><td>${k}</td><td>${esc(v)}</td></tr>`).join("");
const KIND = { music: "Spotify", song: "Play in Spotify", spotify: "Spotify", volume: "Volume", mute: "Mute", brightness: "Brightness", output: "Output", timer: "Timer", timers: "Timers", tell: "Say", wallpaper: "Wallpaper", scene: "Scene", listen: "Stop listening", nothing: "Do nothing" };
function details(d) {
  if (d == null || typeof d !== "object") return d == null || d === false ? "" : String(d === true ? "on" : d).replace(/_/g, " ");
  const o = [];
  if (d.action) return [d.action, d.q || (d.songs || []).join(", "), d.playlist ? "in " + d.playlist : "", d.device || ""].filter(Boolean).join(" ");
  if (d.of) o.push(d.of); if (d.monitor) o.push("screen " + d.monitor); if (d.to != null) o.push(d.to + "%"); if (d.by != null) o.push((d.by > 0 ? "+" : "") + d.by + "%");
  if (d.secs) o.push(clock(d.secs)); if (d.at) o.push("at " + new Date(d.at * 1000).toLocaleString([], { weekday: "short", hour: "numeric", minute: "2-digit" })); if (d.what) o.push(`"${d.what}"`);
  return o.join(", ");
}
async function attempt(run) {
  const text = $("vTry").value.trim(), out = $("vResult"); if (!text) { $("vTry").focus(); return; }
  try {
    const r = await post("/api/voice/try", { text, run });
    out.dataset.k = r.command ? "ok" : "ask";
    out.textContent = !r.command ? "Not a quick command, so it would go to Claude." : run ? "Done: " + r.command : `${KIND[r.command] || r.command}${details(r.details) ? ": " + details(r.details) : ""}`;
  } catch (e) { out.dataset.k = "bad"; out.textContent = e.message; }
}
$("vCheck").onclick = () => attempt(false); $("vRun").onclick = () => attempt(true);
$("vTry").onkeydown = e => { if (e.key === "Enter") attempt(false); };

/* ----- scenes ----- */
const list = v => Array.isArray(v) ? v.join(", ") : v ?? "";
function renderScenes() {
  const all = sec("scenes"), keys = Object.keys(all), w = info?.wallpapers || { live: [], pictures: [] }, outs = [...new Set([...(info?.outputs || []), ...keys.map(k => all[k].output).filter(Boolean)])];
  const text = (k, f, label, ph, extra = "") => `<label class="field"><span>${label}</span><input type="text" data-scene="${esc(k)}" data-f="${f}" value="${esc(list(all[k][f]))}" placeholder="${ph}"${extra}></label>`;
  const pick = (k, f, label, opts) => `<label class="field"><span>${label}</span><select data-scene="${esc(k)}" data-f="${f}">${opts.map(([v, t]) => `<option value="${esc(v)}"${v === (all[k][f] || "") ? " selected" : ""}>${esc(t)}</option>`).join("")}</select></label>`;
  $("vScenes").innerHTML = `<datalist id="vWalls"><option value="next">Next in the slideshow</option><option value="still">Stop the animated one</option>${w.live.map(x => `<option value="${esc(x)}">Animated</option>`).join("")}${w.pictures.map(x => `<option value="${esc(x)}">Picture</option>`).join("")}</datalist>` + (keys.length ? keys.map(k => `<div class="vscene">
    <div class="fieldrow"><label class="field"><span>Say</span><input type="text" data-scene="${esc(k)}" data-f="__name" value="${esc(name(k))}"></label>
      <button type="button" class="btn" data-run="${esc(k)}">Try it</button><button type="button" class="btn" data-del="${esc(k)}">Remove</button></div>
    <div class="vgrid">${text(k, "brightness", "Screen brightness %", "50, or 100, 80, 90", ' inputmode="numeric" title="One number for every screen, or one per screen in your monitor order"')}${text(k, "volume", "Volume %", "leave as is", ' inputmode="numeric"')}${pick(k, "output", "Play through", [["", "Leave as is"], ...outs.map(o => [o, o])])}
    ${pick(k, "music", "Spotify", [["", "Leave as is"], ["play", "Play"], ["pause", "Pause"]])}${text(k, "song", "Start in Spotify", "artist, song or playlist")}${text(k, "music_volume", "Spotify volume %", "leave as is", ' inputmode="numeric"')}
    ${text(k, "wallpaper", "Wallpaper", "from Snapmural", ' list="vWalls"')}${text(k, "say", "Then say", "nothing")}</div></div>`).join("") : `<p class="hint">No scenes yet. Set up your screens and sound the way you like them, then add a scene from that.</p>`);
}
const num = s => { const n = Number(s); return s.trim() !== "" && Number.isFinite(n) ? Math.max(0, Math.min(100, Math.round(n))) : null; };
$("vScenes").addEventListener("change", e => {
  const el = e.target, k = el.dataset.scene, f = el.dataset.f; if (!f) return;
  const all = sec("scenes"); let v = el.value.trim();
  if (f === "__name") {
    const to = v.toLowerCase().replace(/[^a-z0-9]+/g, "_").replace(/^_+|_+$/g, "");
    if (!to || (to !== k && all[to])) { toast(to ? "There's already a scene with that name." : "A scene needs a name you can say."); el.value = name(k); return; }
    S.cfg.scenes = Object.fromEntries(Object.entries(all).map(([a, b]) => [a === k ? to : a, b]));
  } else if (["brightness", "volume", "music_volume"].includes(f)) {
    const parts = v.split(",").map(num);
    if (v && parts.includes(null) || parts.length > 1 && f !== "brightness") { toast("Use numbers from 0 to 100."); el.value = list(all[k][f]); return; }
    if (!v) delete all[k][f]; else all[k][f] = parts.length > 1 ? parts : parts[0];
  } else if (v) all[k][f] = v; else delete all[k][f];
  S.changed(); renderScenes();
});
$("vScenes").addEventListener("click", async e => {
  const r = e.target.closest("[data-run]"), d = e.target.closest("[data-del]");
  if (r) try { toast("Done: " + (await post("/api/voice/scene", { key: r.dataset.run })).done); } catch (err) { toast(err.message === "no such scene" ? "Save first, then try it." : err.message); }
  if (d) { const gone = sec("scenes")[d.dataset.del]; delete sec("scenes")[d.dataset.del]; S.changed(); renderScenes(); toast(`Removed ${name(d.dataset.del)}.`); void gone; }
});
$("vAddScene").onclick = async () => {
  try {
    const now = await post("/api/voice/snapshot"), all = sec("scenes"); let n = 1; while (all["scene_" + n]) n++;
    all["scene_" + n] = now; S.changed(); renderScenes();
    const el = document.querySelector(`[data-scene="scene_${n}"][data-f="__name"]`); el?.focus(); el?.select();
  } catch (e) { toast(e.message); }
};

/* ----- listening ----- */
const slider = (id, label, v, min, max, step, unit) => `<label class="field"><span>${label}: <b id="${id}Out">${v}${unit}</b></span><input type="range" id="${id}" min="${min}" max="${max}" step="${step}" value="${v}"></label>`;
const bindSlider = (id, unit, fn) => { const el = $(id); el.oninput = () => { $(id + "Out").textContent = el.value + unit; }; el.onchange = () => fn(+el.value); };
const ABOUT = { "tiny.en": "Lightest. Catches the wake words well, can mishear names.", "base.en": "Better with names and numbers, about twice the work.", "small.en": "Most accurate, several times the work, so answers start later." };
function renderListen() {
  const w = sec("wake"), words = Array.isArray(w.words) ? w.words : w.words ? [w.words] : ["hey claude", "hi claude"], model = w.model || "tiny.en";
  $("vListen").innerHTML = `<h2>Listening</h2>
    <label class="field"><span>Wake words, separated by commas</span><input type="text" id="vWords" style="width:100%;max-width:420px" value="${esc(words.join(", "))}"></label>
    <p class="hint" id="vWordsNote">Two or more words work best. A short or common word sets it off by accident.</p>
    <label class="check"><input type="checkbox" id="vCommands"${w.commands === false ? "" : " checked"}> Do quick commands on this computer, and send only the rest to Claude</label>
    <label class="check"><input type="checkbox" id="vHp"${w.headphones === false ? "" : " checked"}> Also listen through the headphones' microphone, while nothing plays on them</label>
    <label class="check"><input type="checkbox" id="vTaps"${w.taps === true ? " checked" : ""}> Double tap the headphones twice to ask, which opens their microphone only for the question</label>
    <div class="fieldrow">${slider("vSilence", "Silence that ends your question", w.silence ?? 4, 1, 10, 0.5, " s")}${slider("vFirst", "Wait for you to start", w.first_secs ?? 7, 3, 20, 1, " s")}${slider("vFollow", "Listen after an answer", w.follow_secs ?? 5, 0, 15, 1, " s")}${slider("vFollowHp", "The same, on headphones", w.follow_secs_headphones ?? w.follow_secs ?? 5, 0, 15, 1, " s")}</div>
    <p class="hint">Set the last two to 0 to stop listening after answers. On headphones their microphone opens for that time, so what they play sounds worse until it closes.</p>
    <label class="field"><span>Questions go to</span><select id="vApp">${[["same", "The one ongoing chat"], ["current", "Whatever is open in Claude"], ["chat", "A new chat every time"], ["code", "A new Claude Code session"]].map(([v, t]) => `<option value="${v}"${v === (w.app || "same") ? " selected" : ""}>${t}</option>`).join("")}</select></label>
    <div class="field"><span>Recognizer</span><div class="vmodels">${(info?.models || []).map(m => `<div class="vmodel"><label class="check"><input type="radio" name="vModel" value="${m.name}"${m.name === model ? " checked" : ""}${m.installed ? "" : " disabled"}> <span>Whisper ${m.name}<br><span class="hint">${ABOUT[m.name]}</span></span></label>${m.installed ? "" : info.getting === m.name ? `<span class="hint">Downloading</span>` : `<button type="button" class="btn" data-get="${m.name}"${info.getting ? " disabled" : ""}>Download, ${m.mb} MB</button>`}</div>`).join("") || `<p class="hint">Shows here once the page is connected.</p>`}</div></div>
    ${info?.error ? `<p class="vresult" data-k="bad">Download failed: ${esc(info.error)}</p>` : ""}`;
  $("vWords").onchange = e => {
    const got = e.target.value.split(",").map(x => x.toLowerCase().replace(/[^a-z' ]+/g, " ").replace(/\s+/g, " ").trim()).filter(Boolean);
    const isDef = !got.length || got.join() === "hey claude,hi claude";
    set("wake", "words", isDef ? null : got); renderListen();
    if (got.some(x => x.split(" ").length < 2)) $("vWordsNote").textContent = "Saved. One of these is a single word, so expect some false alarms.";
  };
  $("vTaps").onchange = e => set("wake", "taps", e.target.checked, false);
  $("vHp").onchange = e => set("wake", "headphones", e.target.checked, true);
  $("vCommands").onchange = e => set("wake", "commands", e.target.checked, true);
  bindSlider("vSilence", " s", v => set("wake", "silence", v, 4)); bindSlider("vFirst", " s", v => set("wake", "first_secs", v, 7)); bindSlider("vFollow", " s", v => set("wake", "follow_secs", v, 5));
  bindSlider("vFollowHp", " s", v => set("wake", "follow_secs_headphones", v));
  $("vApp").onchange = e => set("wake", "app", e.target.value, "same");
  document.querySelectorAll('[name="vModel"]').forEach(r => r.onchange = () => { set("wake", "model", r.value, "tiny.en"); setTimeout(load, 4000); });
  document.querySelectorAll("[data-get]").forEach(b => b.onclick = () => post("/api/voice/model", { name: b.dataset.get }).then(load).catch(e => toast(e.message)));
}

/* ----- the voice ----- */
function renderSpeak() {
  const v = sec("voice"), cur = v.voice || "Mark", keep = Math.round(S.live?.ask_keep ?? 30), vol = S.live?.strips?.["7"]?.volume;
  $("vSpeak").innerHTML = `<h2>The voice</h2>
    <div class="fieldrow"><label class="field"><span>Voice</span><select id="vVoice">${(info?.voices || [{ name: cur, language: "" }]).map(x => `<option value="${esc(x.name)}"${x.name === cur ? " selected" : ""}>${esc(x.name)}${x.language ? ", " + esc(x.language) : ""}</option>`).join("")}</select></label>
      ${slider("vRate", "Speed", v.rate ?? 1, -5, 8, 1, "")}<button type="button" class="btn" id="vTest">Hear it</button></div>
    <div class="fieldrow">${slider("vVol", "Voice volume", vol == null ? 100 : Math.round(vol * 100), 0, 100, 1, "%")}${slider("vKeep", "Other sound while you talk", keep, 0, 100, 5, "%")}</div>
    <p class="hint">These two are fader 7 and knob 7. The next move of the fader takes over again.</p>
    <label class="check"><input type="checkbox" id="vChirp"${v.chirp === false ? "" : " checked"}> Play a short sound when it starts and stops listening</label>
    <label class="check"><input type="checkbox" id="vThink"${v.think_light === false ? "" : " checked"}> Pulse the button while Claude is thinking</label>`;
  $("vVoice").onchange = e => set("voice", "voice", e.target.value, "Mark");
  bindSlider("vRate", "", x => set("voice", "rate", x, 1));
  bindSlider("vVol", "%", x => api("/api/volume", { method: "POST", body: JSON.stringify({ strip: 7, volume: x / 100 }) }).catch(e => toast(e.message)));
  bindSlider("vKeep", "%", x => post("/api/ask/level", { level: x }).catch(e => toast(e.message)));
  $("vChirp").onchange = e => set("voice", "chirp", e.target.checked, true); $("vThink").onchange = e => set("voice", "think_light", e.target.checked, true);
  $("vTest").onclick = () => setTimeout(() => post("/api/voice/test").catch(e => toast(e.message)), 900);       // after auto-save
}

/* ----- strip 7: the Mapping page's own editor, borrowed ----- */
const SEVEN = ["fader7", "knob7", "mute7", "solo7", "rec7", "select7"], JOBS = [["", "Voice volume, step by step"], ["ask_level", "Other sound while you talk"], ["seek", "Move through the song"]];
function renderStrip() {
  if (!shown) return;
  if (!SEVEN.includes(S.selected)) S.select("fader7");
  if (S.editor.parentNode !== $("vEditor")) $("vEditor").append(S.editor);
  $("vStrip").innerHTML = SEVEN.map(id => `<button type="button" class="chip" data-seven="${id}" aria-pressed="${id === S.selected}">${esc(S.controls[id].name)}<kbd>${esc(S.legend(id) || "empty")}</kbd></button>`).join("");
  const st = S.cfg.strips?.strip7, job = st?.knob?.action || "";
  $("vKnob").innerHTML = S.selected === "knob7" && st ? `<label class="field"><span>Knob 7 does</span><select id="vJob">${JOBS.map(([v, t]) => `<option value="${v}"${v === job ? " selected" : ""}>${t}</option>`).join("")}</select></label>` : "";
  if ($("vJob")) $("vJob").onchange = e => { if (e.target.value) st.knob = { action: e.target.value, step: 5 }; else delete st.knob; S.changed(); renderStrip(); };
}
$("vStrip").addEventListener("click", e => { const b = e.target.closest("[data-seven]"); if (b) { S.select(b.dataset.seven); renderStrip(); } });

/* ----- cost ----- */
function renderCost() {
  const c = info?.cost; if (!c) { $("vCost").innerHTML = `<h2>What it costs</h2><p class="hint">Shows here once the page is connected.</p>`; return; }
  const row = (n, x) => x ? `<span>${n}</span><i style="--v:${Math.min(100, x.cpu)}%"></i><b>${x.cpu.toFixed(1)}% · ${x.mb} MB</b>` : "";
  $("vCost").innerHTML = `<h2>What it costs</h2><div class="vmeter">${row("Mixer, with the microphones", c.bridge)}${row("Recognizer", c.recognizer) || `<span>Recognizer</span><i style="--v:0%"></i><b>off</b>`}</div>
    <p class="hint">Percent of one processor core; this computer has ${c.cores}. The recognizer only works when it hears something.</p>`;
}

/* ----- spotify ----- */
function renderSpotify() {
  const s = info?.spotify; if (!s) { $("vSpotify").innerHTML = `<h2>Spotify</h2><p class="hint">Shows here once the page is connected.</p>`; return; }
  const until = s.until ? new Date(s.until * 1000).toLocaleDateString([], { month: "long", day: "numeric", year: "numeric" }) : "";
  $("vSpotify").innerHTML = s.connected ? `<div class="vhead"><h2>Spotify</h2><button type="button" class="btn" id="sOff">Disconnect</button></div>
    <p>Connected. Say "play" and a name, "add this song to my gym playlist", "queue" and a song, or "what song is this".</p>
    <p class="hint">Spotify ends every login after six months. Connect again by ${until}.</p>`
    : `<h2>Spotify</h2><p>Connect your account to play exactly what you ask for, and to change playlists and the queue. Needs Spotify Premium.</p>
    <ol class="vsteps"><li>Open <a href="https://developer.spotify.com/dashboard" target="_blank" rel="noopener">Spotify's developer page</a>, log in and choose Create app. Any name works.</li>
      <li>Use this redirect address: <code>${esc(s.redirect)}</code> <button type="button" class="btn" id="sCopy">Copy</button></li><li>Tick Web API and save. Then copy the app's Client ID in here.</li></ol>
    <div class="fieldrow"><label class="field" style="flex:1"><span>Client ID</span><input type="text" id="sId" style="width:100%" autocomplete="off" spellcheck="false" value="${esc(s.client_id)}"></label><button type="button" class="btn primary" id="sOn">Connect</button></div>
    <p class="vresult" data-k="bad" id="sErr" aria-live="polite">${esc(s.error || "")}</p>`;
  if (s.connected) $("sOff").onclick = () => post("/api/spotify/disconnect").then(load).catch(e => toast(e.message));
  else {
    $("sCopy").onclick = () => navigator.clipboard.writeText(s.redirect).then(() => toast("Copied."), () => toast("Couldn't copy. Select the address instead."));
    $("sOn").onclick = async () => {
      const tab = window.open("", "_blank");
      try { const { url } = await post("/api/spotify/connect", { client_id: $("sId").value }); if (tab) { tab.opener = null; tab.location = url; } else location = url; }
      catch (e) { tab?.close(); $("sErr").textContent = e.message; }
    };
  }
}

/* ----- wiring ----- */
const editing = box => box.contains(document.activeElement) && /^(INPUT|SELECT)$/.test(document.activeElement.tagName);
function renderAll(force) {
  renderNow(); renderCost(); renderStrip();
  for (const [id, fn] of [["vSpotify", renderSpotify], ["vScenes", renderScenes], ["vListen", renderListen], ["vSpeak", renderSpeak]]) if (force || !editing($(id))) fn();
}
let models = "";
async function load() {
  try { info = await api("/api/voice"); } catch { return; }
  if (!shown) return;
  renderNow(); renderCost();
  const m = JSON.stringify([info.models, info.getting, info.error, info.voices?.length, info.outputs, info.spotify, info.wallpapers?.live.length]);
  if (m !== models) { models = m; renderAll(); }
}
document.addEventListener("smc-view", e => {
  shown = e.detail === "voice"; clearInterval(poll);
  if (shown) { renderAll(true); load(); poll = setInterval(load, 3000); }
  else if (S.editor.parentNode !== S.editorHome) S.editorHome.insertBefore(S.editor, S.editorNext);
});
let keep = "";
document.addEventListener("smc-live", () => {
  if (!shown) return;
  const l = S.live, k = JSON.stringify([l.wake_enabled, l.wake_words, l.timers?.map(t => t.id), l.quick_last]); if (k !== keep) { keep = k; renderNow(); }
  const v = JSON.stringify([l.ask_keep, l.strips?.["7"]?.volume]); if (v !== renderSpeak.k && !editing($("vSpeak"))) { renderSpeak.k = v; renderSpeak(); }
});
document.addEventListener("smc-config", () => { if (shown) renderAll(); });
setInterval(() => { if (shown) tick(); }, 500);
if (S.view === "voice") document.dispatchEvent(new CustomEvent("smc-view", { detail: "voice" }));
})();
