import { spawn } from "node:child_process";
import fs from "node:fs";
const MODE = process.argv[2] || "off";
const BASE = MODE === "off" ? "http://127.0.0.1:8040" : "http://127.0.0.1:8041";
const TOKEN = "test-token-1234567890";
const PORT = MODE === "off" ? 9340 : 9341;
const chrome = spawn("/opt/google/chrome/chrome", ["--headless=new", "--no-sandbox", "--disable-dev-shm-usage",
  "--disable-gpu", `--remote-debugging-port=${PORT}`, `--user-data-dir=/tmp/r6-auth-${MODE}-${process.pid}`,
  "--window-size=1500,950", "--hide-scrollbars", "about:blank"], { stdio: ["ignore", "ignore", "pipe"] });
chrome.stderr.on("data", () => {});
const sleep = ms => new Promise(r => setTimeout(r, ms));
async function target() {
  for (let i = 0; i < 60; i++) {
    try {
      const list = await (await fetch(`http://127.0.0.1:${PORT}/json/list`)).json();
      const p = list.find(t => t.type === "page");
      if (p) return p;
    } catch (e) {}
    await sleep(250);
  }
  throw new Error("devtools not ready");
}
class CDP {
  constructor(url) {
    this.ws = new WebSocket(url); this.seq = 0; this.pending = new Map();
    this.ws.onmessage = ev => {
      const m = JSON.parse(ev.data);
      if (m.id && this.pending.has(m.id)) {
        const p = this.pending.get(m.id); this.pending.delete(m.id);
        m.error ? p.reject(new Error(JSON.stringify(m.error))) : p.resolve(m.result);
      }
    };
  }
  ready() { return new Promise((res, rej) => { this.ws.onopen = res; this.ws.onerror = rej; }); }
  send(method, params = {}) {
    const id = ++this.seq;
    return new Promise((resolve, reject) => { this.pending.set(id, { resolve, reject }); this.ws.send(JSON.stringify({ id, method, params })); });
  }
}
const results = [];
const check = (n, ok, d = "") => { results.push({ n, ok: !!ok, d }); console.log(`${ok ? "PASS" : "FAIL"}  ${n}${d ? " :: " + d : ""}`); };
async function ev(cdp, expression, awaitPromise = true) {
  const r = await cdp.send("Runtime.evaluate", { expression, returnByValue: true, awaitPromise });
  if (r.exceptionDetails) throw new Error(JSON.stringify(r.exceptionDetails));
  return r.result.value;
}
async function waitFor(cdp, expr, t = 8000) {
  const s = Date.now();
  while (Date.now() - s < t) { try { if (await ev(cdp, expr)) return true; } catch (e) {} await sleep(150); }
  return false;
}
async function shot(cdp, name) {
  const m = await cdp.send("Page.getLayoutMetrics");
  const s = m.cssContentSize;
  const r = await cdp.send("Page.captureScreenshot", { format: "png", captureBeyondViewport: true,
    clip: { x: 0, y: 0, width: Math.ceil(s.width), height: Math.ceil(s.height), scale: 1 } });
  fs.writeFileSync(`/workspace/work/${name}`, Buffer.from(r.data, "base64"));
}
const cdp = new CDP((await target()).webSocketDebuggerUrl);
await cdp.ready();
await cdp.send("Page.enable"); await cdp.send("Runtime.enable"); await cdp.send("Network.enable");
await cdp.send("Emulation.setDeviceMetricsOverride", { width: 1500, height: 950, deviceScaleFactor: 1, mobile: false });

const reqs = [], resps = [];
cdp.ws.addEventListener("message", evt => {
  const m = JSON.parse(evt.data);
  if (m.method === "Network.requestWillBeSent" && m.params.request.url.includes("/api/")) {
    reqs.push({ url: m.params.request.url, method: m.params.request.method, headers: m.params.request.headers });
  }
  if (m.method === "Network.responseReceived" && m.params.response.url.includes("/api/")) {
    resps.push({ url: m.params.response.url, status: m.params.response.status });
  }
});

await cdp.send("Page.navigate", { url: BASE + "/#push" });
await sleep(1600);
await ev(cdp, "localStorage.removeItem('ashare_token')");
await cdp.send("Page.reload", { ignoreCache: true });
await sleep(1600);
await waitFor(cdp, "document.querySelector('#pillDate') && document.querySelector('#pillDate').textContent.length > 0");
await sleep(500);

const authOnApi = reqs.filter(r => r.url.includes("/api/") && Object.keys(r.headers).some(k => k.toLowerCase() === "authorization"));
if (MODE === "off") {
  check("off：页面 API 请求不带 Authorization", authOnApi.length === 0, JSON.stringify(authOnApi.map(r => r.url)));
  check("off：无 401", resps.filter(r => r.status === 401).length === 0, JSON.stringify(resps.filter(r => r.status === 401)));
  check("off：无令牌弹窗", await ev(cdp, "document.querySelector('#authModal') === null || document.querySelector('#authModal').classList.contains('hidden')"));
  const r = await ev(cdp, `api('/api/push/read-all',{method:'POST',body:'{}'})`);
  check("off：写接口照常 200", r && r.ok === true, JSON.stringify(r));
} else {
  await ev(cdp, "window.__authResult=null;api('/api/push/read-all',{method:'POST',body:'{}'}).then(r=>window.__authResult={ok:true,r}).catch(e=>window.__authResult={ok:false,err:e.message})", false);
  check("write：弹窗出现", await waitFor(cdp, "document.querySelector('#authModal') && !document.querySelector('#authModal').classList.contains('hidden')"));
  const opening = resps.filter(r => r.url.includes("/api/push/read-all") && r.status === 401);
  check("write：首次写请求 401", opening.length === 1, JSON.stringify(opening));
  const firstReq = reqs.find(r => r.url.includes("/api/push/read-all"));
  check("write：首次写请求无 Authorization", !Object.keys(firstReq?.headers || {}).some(k => k.toLowerCase() === "authorization"));
  await shot(cdp, "r6_auth_modal.png");

  await ev(cdp, "document.querySelector('#authTokenInput').value='" + TOKEN + "'");
  await ev(cdp, "document.querySelector('#authTokenOk').click()");
  const retried = await waitFor(cdp, "window.__authResult !== undefined && window.__authResult !== null", 10000);
  check("write：自动重放完成", retried);
  const out = await ev(cdp, "window.__authResult");
  check("write：重放后 200/ok", out && out.ok === true && out.r && out.r.ok === true, JSON.stringify(out));
  check("write：token 已存 localStorage", await ev(cdp, "localStorage.getItem('ashare_token') === '" + TOKEN + "'"));
  const readAllReqs = reqs.filter(r => r.url.includes("/api/push/read-all"));
  const authed = readAllReqs.filter(r => String(r.headers.Authorization || r.headers.authorization || "") === "Bearer " + TOKEN);
  check("write：重放请求带 Bearer", authed.length >= 1, JSON.stringify(readAllReqs.map(r => ({ method: r.method, auth: r.headers.Authorization || r.headers.authorization || "" }))));
  const okResp = resps.filter(r => r.url.includes("/api/push/read-all") && r.status === 200);
  check("write：重放响应 200", okResp.length >= 1, JSON.stringify(okResp));
  check("write：未二次弹窗", await ev(cdp, "document.querySelector('#authModal').classList.contains('hidden')"));

  // 已存 token 后再次写请求：不再弹窗，直接带 Bearer
  await ev(cdp, "window.__authResult2=null;api('/api/push/read-all',{method:'POST',body:'{}'}).then(r=>window.__authResult2=r).catch(e=>window.__authResult2={err:e.message})", false);
  await waitFor(cdp, "window.__authResult2 !== null");
  check("write：后续写请求直接成功", await ev(cdp, "window.__authResult2 && window.__authResult2.ok === true"), JSON.stringify(await ev(cdp, "window.__authResult2")));

  // download() 同样带 Authorization（write 模式 GET 不受保护，但头应注入）
  await ev(cdp, "download('/api/market/boards/export')", false);
  await sleep(1200);
  const dl = reqs.find(r => r.url.includes("/api/market/boards/export"));
  check("download：请求带 Bearer", !!dl && (dl.headers.Authorization || dl.headers.authorization) === "Bearer " + TOKEN, JSON.stringify(dl && { url: dl.url, auth: dl.headers.Authorization || dl.headers.authorization }));
  await shot(cdp, "r6_auth_replay.png");
}
console.log(`MODE ${MODE} TOTAL ${results.length} FAILED ${results.filter(r => !r.ok).length}`);
chrome.kill();
process.exit(results.some(r => !r.ok) ? 1 : 0);
