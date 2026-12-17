// Click A, B, A (again) in headless Chrome and report every /api request each click made.
//   node switch_probe.mjs <base url> <A> <B> [rounds]
import { spawn } from "node:child_process";
import { mkdtempSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
const [base, A, B, rounds = "2"] = process.argv.slice(2);
const CHROME = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome";
const port = 9300 + Math.floor(Math.random() * 500);
const prof = mkdtempSync(join(tmpdir(), "swprobe-"));
const ch = spawn(CHROME, ["--headless=new", `--remote-debugging-port=${port}`, `--user-data-dir=${prof}`, "--no-first-run", "--window-size=1500,1000", "about:blank"], { stdio: "ignore" });
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
let tabs; for (let i = 0; i < 60; i++) { try { tabs = await (await fetch(`http://127.0.0.1:${port}/json`)).json(); if (tabs.find((t) => t.type === "page")) break; } catch {} await sleep(200); }
const ws = new WebSocket(tabs.find((t) => t.type === "page").webSocketDebuggerUrl);
await new Promise((r) => (ws.onopen = r));
let id = 0; const pend = new Map();
ws.onmessage = (m) => { const d = JSON.parse(m.data); if (d.id && pend.has(d.id)) { pend.get(d.id)(d); pend.delete(d.id); } };
const send = (method, params = {}) => new Promise((r) => { const i = ++id; pend.set(i, r); ws.send(JSON.stringify({ id: i, method, params })); });
const ev = async (expression) => { const r = await send("Runtime.evaluate", { expression, awaitPromise: true, returnByValue: true }); if (r.result?.exceptionDetails) throw new Error(JSON.stringify(r.result.exceptionDetails).slice(0, 400)); return r.result.result.value; };
await send("Page.enable"); await send("Runtime.enable");
await send("Page.addScriptToEvaluateOnNewDocument", { source: `
  window.__log = []; window.__open = 0; window.__lastEnd = performance.now();
  const f0 = window.fetch.bind(window);
  window.fetch = async (u, o) => { const url = String(u && u.url || u); const e = { url, t0: performance.now(), t1: 0, status: 0 }; window.__log.push(e); window.__open++;
    try { const r = await f0(u, o); const c = r.clone(); c.arrayBuffer().then((b) => { e.bytes = b.byteLength; }).catch(() => {}).finally(() => { e.t1 = performance.now(); e.status = r.status; window.__open--; window.__lastEnd = performance.now(); }); return r; }
    catch (x) { e.t1 = performance.now(); window.__open--; window.__lastEnd = performance.now(); throw x; } };` });
await send("Page.navigate", { url: base });
const quiet = async (max = 300) => { const t = Date.now(); while (Date.now() - t < max * 1000) { await sleep(150); if (await ev(`window.__open === 0 && performance.now() - window.__lastEnd > 2000`)) return true; } return false; };
await sleep(1500); await quiet();
const click = async (name) => {
  await ev(`window.__log.length = 0; window.__c0 = performance.now(); window.__lastEnd = performance.now(); true`);
  const hit = await ev(`(() => { const r = [...document.querySelectorAll(".list-item, .list-item [role=button]")].find((e) => e.textContent.replace(/^[^A-Za-z0-9]+/, "").startsWith(${JSON.stringify(name)})); if (!r) return false; r.click(); return true; })()`);
  if (!hit) { console.log("no row for", name, await ev(`[...document.querySelectorAll('.list-item')].map((e)=>e.textContent.trim().slice(0,60)).join(' | ')`)); return; }
  const ok = await quiet();
  const log = JSON.parse(await ev(`JSON.stringify(window.__log.map((e) => ({ u: e.url.replace(/^.*\\/api\\//, ""), a: e.t0 - window.__c0, d: e.t1 - e.t0, b: e.bytes || 0 })))`));
  const end = Math.max(...log.map((e) => e.a + e.d));
  console.log(`click ${name}: settled ${(end / 1000).toFixed(2)} s, ${log.length} requests${ok ? "" : " (NOT QUIET)"}`);
  for (const e of log.sort((x, y) => y.d - x.d).slice(0, Number(process.env.TOP || 8))) console.log(`   ${(e.d / 1000).toFixed(2).padStart(7)} s  from ${(e.a / 1000).toFixed(2).padStart(6)}  ${e.u.slice(0, 90)}`);
  const seen = {}; for (const e of log) seen[e.u] = (seen[e.u] || 0) + 1;
  const dup = Object.entries(seen).filter(([, n]) => n > 1); if (dup.length) console.log("   repeated:", dup.map(([u, n]) => `${u.split("/").slice(2).join("/") || u} x${n}`).join(", "));
};
for (let i = 0; i < Number(rounds); i++) { await click(A); await click(B); }
await click(A);
await send("Browser.close").catch(() => {}); ch.kill(); await sleep(300); try { rmSync(prof, { recursive: true, force: true }); } catch {}
process.exit(0);
