import { spawn } from "node:child_process";
import fs from "node:fs";
import path from "node:path";

const PORT = 9334;
const BASE = process.env.BASE || "http://127.0.0.1:8766";
const OUT = process.env.OUT || "/tmp/ashare-selftest-shots";
fs.mkdirSync(OUT, { recursive: true });
const chrome = spawn("/opt/google/chrome/chrome", [
  "--headless=new", "--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu",
  `--remote-debugging-port=${PORT}`, `--user-data-dir=/tmp/cdp-edge-${process.pid}`,
  "--window-size=1600,1000", "--hide-scrollbars", "about:blank",
], { stdio: ["ignore", "ignore", "pipe"] });
chrome.stderr.on("data", () => {});
const sleep = ms => new Promise(r => setTimeout(r, ms));

async function getTarget() {
  for (let i = 0; i < 60; i++) {
    try {
      const list = await (await fetch(`http://127.0.0.1:${PORT}/json/list`)).json();
      const page = list.find(t => t.type === "page");
      if (page) return page;
    } catch (e) {}
    await sleep(250);
  }
  throw new Error("devtools not ready");
}
class CDP {
  constructor(url) {
    this.ws = new WebSocket(url); this.seq = 0; this.pending = new Map();
    this.events = [];
    this.ws.onmessage = ev => {
      const msg = JSON.parse(ev.data);
      if (msg.id && this.pending.has(msg.id)) {
        const p = this.pending.get(msg.id); this.pending.delete(msg.id);
        msg.error ? p.reject(new Error(JSON.stringify(msg.error))) : p.resolve(msg.result);
      } else if (msg.method) this.events.push(msg);
    };
  }
  ready() { return new Promise((res, rej) => { this.ws.onopen = res; this.ws.onerror = rej; }); }
  send(method, params = {}) {
    const id = ++this.seq;
    return new Promise((resolve, reject) => {
      this.pending.set(id, { resolve, reject });
      this.ws.send(JSON.stringify({ id, method, params }));
    });
  }
}
const results = [];
const check = (name, pass, detail = "") => {
  results.push({ name, pass: !!pass, detail });
  console.log(`${pass ? "PASS" : "FAIL"}  ${name}${detail ? "  :: " + detail : ""}`);
};
async function evalJs(cdp, expr, awaitPromise = false) {
  const r = await cdp.send("Runtime.evaluate", { expression: expr, returnByValue: true, awaitPromise });
  if (r.exceptionDetails) throw new Error(r.exceptionDetails.text + " " + (r.exceptionDetails.exception?.description || ""));
  return r.result.value;
}
async function waitFor(cdp, expr, timeout = 8000) {
  const t = Date.now();
  while (Date.now() - t < timeout) {
    try { if (await evalJs(cdp, expr)) return true; } catch (e) {}
    await sleep(120);
  }
  return false;
}
async function shot(cdp, name) {
  await evalJs(cdp, "window.scrollTo(0,0)");
  await sleep(200);
  const m = await cdp.send("Page.getLayoutMetrics");
  const s = m.cssContentSize;
  const r = await cdp.send("Page.captureScreenshot", {
    format: "png", captureBeyondViewport: true,
    clip: { x: 0, y: 0, width: Math.ceil(s.width), height: Math.ceil(s.height), scale: 1 },
  });
  fs.writeFileSync(path.join(OUT, name), Buffer.from(r.data, "base64"));
  console.log("shot", name);
}

const cdp = new CDP((await getTarget()).webSocketDebuggerUrl);
await cdp.ready();
await cdp.send("Page.enable");
await cdp.send("Runtime.enable");
await cdp.send("Log.enable");
await cdp.send("Emulation.setDeviceMetricsOverride", { width: 1600, height: 1000, deviceScaleFactor: 1, mobile: false });
await cdp.send("Page.navigate", { url: BASE + "/#push" });
await sleep(1200);
await waitFor(cdp, "document.querySelectorAll('.push-item').length > 0");

await evalJs(cdp, "document.querySelector('.push-item[data-push-id=\"2001\"]').click()");
await waitFor(cdp, "document.querySelectorAll('.push-dir-card').length > 0");
const t1 = await evalJs(cdp, "document.querySelector('#pushDetail').textContent");
check("字段缺失：不出现错误态", await evalJs(cdp, "!document.querySelector('#pushDetail .push-error')"));
check("字段缺失：副标题只展示已有字段", t1.includes("涨停 2 家") && !t1.includes("最高"), t1.match(/涨停 2 家/)?.[0] || "");
check("字段缺失：逻辑占位", t1.includes("暂无驱动逻辑"));
check("字段缺失：members 空降级", t1.includes("暂无代表标的"));
check("字段缺失：成立/失效占位", t1.includes("未提供"));
check("字段缺失：未知区块静默跳过", !t1.includes("unknown_block") && !t1.includes("未知区块应静默跳过"));
await shot(cdp, "10_push_detail_missing_fields.png");

await evalJs(cdp, "document.querySelector('.push-item[data-push-id=\"2002\"]').click()");
await waitFor(cdp, "document.querySelector('#pushDetail').textContent.includes('超出当前前端支持')");
const t2 = await evalJs(cdp, "document.querySelector('#pushDetail').textContent");
check("MAJOR 2.0：升级提示", t2.includes("超出当前前端支持"));
check("MAJOR 2.0：仅渲染 headline + notice", await evalJs(cdp, "document.querySelectorAll('.push-dir-card').length === 0") && t2.includes("需升级后才能查看"));
await shot(cdp, "11_push_detail_major.png");

await sleep(400);
const exceptions = cdp.events.filter(e => e.method === "Runtime.exceptionThrown");
const logErrors = cdp.events.filter(e => e.method === "Log.entryAdded"
  && e.params.entry.level === "error" && e.params.entry.source !== "network");
check("无未捕获 JS 异常", exceptions.length === 0, JSON.stringify(exceptions.map(e => e.params.exceptionDetails.text)));
check("无 console error（排除预期的接口/资源 404）", logErrors.length === 0,
  JSON.stringify(logErrors.map(e => e.params.entry.text)));

fs.writeFileSync("/workspace/work/selftest-edge-result.json", JSON.stringify({ results }, null, 2));
const failed = results.filter(r => !r.pass).length;
console.log(`\nTOTAL ${results.length}  FAILED ${failed}`);
chrome.kill();
process.exit(failed ? 1 : 0);
