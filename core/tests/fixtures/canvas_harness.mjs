// Test harness for extensions/team-builder without the Copilot app: loads extension.mjs with a stub
// SDK, opens one panel, prints its URL, then serves until stdin closes. Actions are invoked by
// writing JSON lines {"action": "...", "input": {...}} to stdin; results come back as JSON lines.
// Usage: node canvas_harness.mjs <extension dir> <folder> [session id]
import { mkdtempSync, cpSync, writeFileSync, readFileSync, rmSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import readline from "node:readline";
import { pathToFileURL } from "node:url";

const [extDir, folder, sid = "00000000-0000-0000-0000-000000000000"] = process.argv.slice(2);
const tmp = mkdtempSync(path.join(os.tmpdir(), "tb-harness-"));
// copy the plugin (minus tests) so ../../scripts, templates and toolkit resolve as when installed
const plugin = path.resolve(extDir, "..", "..");
for (const d of ["scripts", "templates", "toolkit", "extensions", ".claude-plugin"])
    cpSync(path.join(plugin, d), path.join(tmp, d), { recursive: true });
const dst = path.join(tmp, "extensions", "team-builder");
writeFileSync(
    path.join(dst, "sdk-stub.mjs"),
    `export class CanvasError extends Error { constructor(code, msg) { super(msg); this.code = code; } }
export function createCanvas(o) { globalThis.__canvas = o; return o; }
export async function joinSession() { return { send: async (o) => { globalThis.__sent = o; console.log(JSON.stringify({ sent: o })); return "m1"; } }; }
`,
);
const src = readFileSync(path.join(dst, "extension.mjs"), "utf8").replace("@github/copilot-sdk/extension", "./sdk-stub.mjs");
writeFileSync(path.join(dst, "extension.mjs"), src);
await import(pathToFileURL(path.join(dst, "extension.mjs")).href);
const c = globalThis.__canvas;
const opened = await c.open({ instanceId: "t1", sessionId: sid, input: { folder, name: "" } });
console.log(JSON.stringify({ url: opened.url, title: opened.title }));
const rl = readline.createInterface({ input: process.stdin });
rl.on("line", async (line) => {
    try {
        const { action, input } = JSON.parse(line);
        const a = c.actions.find((x) => x.name === action);
        const r = await a.handler({ instanceId: "t1", sessionId: sid, input: input || {} });
        console.log(JSON.stringify({ action, result: r }));
    } catch (e) {
        console.log(JSON.stringify({ error: String(e.message || e), code: e.code }));
    }
});
rl.on("close", async () => {
    await c.onClose({ instanceId: "t1" });
    rmSync(tmp, { recursive: true, force: true });
    process.exit(0);
});
