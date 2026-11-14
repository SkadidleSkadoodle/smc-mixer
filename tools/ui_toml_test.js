// Checks that the Launcher's own TOML reader/writer (web/app.js) loses nothing from smc_config.toml.
// Run through tools\selftest.cmd, or by hand:  node tools\ui_toml_test.js <config.toml> <same config as JSON> <out.toml>
// (the JSON comes from Python's tomllib, the reference parser the bridge uses; out.toml is what the Launcher would save)
const fs = require("fs"), path = require("path"), assert = require("assert");
const [cfgPath, jsonPath, outPath] = process.argv.slice(2);
const src = fs.readFileSync(path.join(__dirname, "..", "web", "app.js"), "utf8");
const a = src.indexOf("/* ---------- control catalogue"), b = src.indexOf("/* ---------- state ----------");
assert(a > 0 && b > a, "couldn't find the TOML section in app.js");
const { parseToml, serialize } = new Function(src.slice(a, b) + "\nreturn { parseToml, serialize };")();

const text = fs.readFileSync(cfgPath, "utf8"), want = JSON.parse(fs.readFileSync(jsonPath, "utf8"));
const { data, problems } = parseToml(text);
assert.deepStrictEqual(problems, [], "lines the Launcher couldn't read");
assert.deepStrictEqual(data, want, "Launcher reads the config differently from the bridge");
// what loadFromPC builds, then what a save writes
const cfg = { ...data, device: data.device || {}, strips: data.strips || {}, faders: data.faders || {}, knobs: data.knobs || {}, buttons: data.buttons || {} };
const saved = serialize(cfg);
assert.deepStrictEqual(parseToml(saved).data, want, "a Launcher save changes the config");
const live = text.split(/\r?\n/).filter(l => !l.trimStart().startsWith("#")).join("\n");   // ignore commented-out examples
for (const must of ["[monitors]", "hold = {"]) if (live.includes(must)) assert(saved.includes(must), `a Launcher save drops ${must}`);
assert(!saved.includes("[object Object]"), "nested table written as text");
// lists and nested tables in general
const extra = parseToml('[buttons]\nup = { action = "brightness", step = 10, monitors = [1, 3] }\nselect8 = { action = "output_cycle", devices = ["head", "dell"] }\n[monitors]\norder = []\n').data;
assert.deepStrictEqual(extra.buttons.up.monitors, [1, 3]);
assert.deepStrictEqual(extra.buttons.select8.devices, ["head", "dell"]);
assert.deepStrictEqual(parseToml(serialize({ device: {}, strips: {}, faders: {}, knobs: {}, ...extra })).data.buttons, extra.buttons);
fs.writeFileSync(outPath, saved);
console.log("PASS  Launcher reads and re-saves smc_config.toml without losing anything");
