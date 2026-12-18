import { spawn } from "node:child_process";
import fs from "node:fs";
const MODE = process.argv[2] || "off";
const BASE = MODE === "off" ? "http://127.0.0.1:8050" : "http://127.0.0.1:8051";
const TOKEN = "test-token-1234567890";
const BAD = "wrong-token-000000";
const PORT = MODE === "off" ? 9350 : 9351;
const chrome = spawn("/opt/google/chrome/chrome", ["--headless=new", "--no-sandbox", "--disable-dev-shm-usage",
  "--disable-gpu", `--remote-debugging-port=${PORT}`, `--user-data-dir=/tmp/r6r2-${MODE}-${process.pid}`,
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
  while (Date.now() - s < t) { try { if (await ev(cdp, expr)) return true; } catch (e) {} await sleep(120); }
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
await sleep(1400);
await ev(cdp, "localStorage.removeItem('ashare_token')");
await cdp.send("Page.reload", { ignoreCache: true });
await sleep(1500);
await waitFor(cdp, "document.querySelector('#pillDate') && document.querySelector('#pillDate').textContent.length > 0");
await sleep(400);

if (MODE === "off") {
  const auth = reqs.filter(r => Object.keys(r.headers).some(k => k.toLowerCase() === "authorization"));
  check("off：API 请求不带 Authorization", auth.length === 0, JSON.stringify(auth.map(r => r.url)));
  check("off：无 401", resps.filter(r => r.status === 401).length === 0);
  check("off：设置入口存在", await ev(cdp, "document.querySelector('#btnAuthSettings')?.textContent.trim() === '设置'"));
  await ev(cdp, "document.querySelector('#btnAuthSettings').click()");
  check("off：设置弹窗状态为未设置", await ev(cdp, "document.querySelector('#authSettingsState').textContent === '未设置'"));
  await ev(cdp, "document.querySelector('#authSettingsCancel').click()");
  const r = await ev(cdp, "api('/api/push/read-all',{method:'POST',body:'{}'})");
  check("off：写接口 200", r && r.ok === true, JSON.stringify(r));
} else {
  // D-B1-01 前置：确认服务端对错误 token 返回 AUTH_INVALID
  const bad = await ev(cdp, `fetch('/api/push/read-all',{method:'POST',headers:{'Authorization':'Bearer ${BAD}'}}).then(r=>r.json().then(j=>({status:r.status,code:j.code})))`);
  check("D-B1-01 前置：错误 token 返回 AUTH_INVALID", bad.status === 401 && bad.code === "AUTH_INVALID", JSON.stringify(bad));

  await ev(cdp, `localStorage.setItem('ashare_token','${BAD}')`);
  await ev(cdp, "window.__authResult=null;api('/api/push/read-all',{method:'POST',body:'{}'}).then(r=>window.__authResult={ok:true,r}).catch(e=>window.__authResult={ok:false,err:e.message})", false);
  check("D-B1-01：错误 token 触发弹窗", await waitFor(cdp, "document.querySelector('#authModal') && !document.querySelector('#authModal').classList.contains('hidden')"));
  check("D-B1-01：AUTH_INVALID 后 localStorage 已清空", await ev(cdp, "localStorage.getItem('ashare_token') === null"));
  await ev(cdp, "document.querySelector('#authTokenCancel').click()");
  await waitFor(cdp, "window.__authResult !== null");
  check("D-B1-01：取消后请求失败且不残留 token", await ev(cdp, "window.__authResult.ok === false && localStorage.getItem('ashare_token') === null"), JSON.stringify(await ev(cdp, "window.__authResult")));

  await ev(cdp, "window.__authResult2=null;api('/api/push/read-all',{method:'POST',body:'{}'}).then(r=>window.__authResult2={ok:true,r}).catch(e=>window.__authResult2={ok:false,err:e.message})", false);
  check("D-B1-01：下一次重新弹窗收集", await waitFor(cdp, "document.querySelector('#authModal') && !document.querySelector('#authModal').classList.contains('hidden')"));
  const secondReq = reqs.filter(r => r.url.includes("/api/push/read-all")).pop();
  check("D-B1-01：重新收集时请求不带旧 token", !Object.keys(secondReq?.headers || {}).some(k => k.toLowerCase() === "authorization"));

  await ev(cdp, "document.querySelector('#authTokenInput').value='" + TOKEN + "'");
  await ev(cdp, "document.querySelector('#authTokenOk').click()");
  await waitFor(cdp, "window.__authResult2 !== null");
  check("D-B1-01：输入正确 token 后重放成功", await ev(cdp, "window.__authResult2.ok === true && window.__authResult2.r.ok === true"));
  check("D-B1-01：正确 token 已保存", await ev(cdp, "localStorage.getItem('ashare_token') === '" + TOKEN + "'"));

  // D-B1-03 设置入口：掩码、设置、清除、与 401 共用存储
  await ev(cdp, "document.querySelector('#btnAuthSettings').click()");
  check("D-B1-03：设置弹窗打开", await ev(cdp, "!document.querySelector('#authSettingsModal').classList.contains('hidden')"));
  check("D-B1-03：状态掩码显示已设置", await ev(cdp, "document.querySelector('#authSettingsState').textContent.includes('已设置')"));
  check("D-B1-03：页面不回显明文 token", await ev(cdp, `!document.body.innerHTML.includes('${TOKEN}') && !document.body.textContent.includes('${TOKEN}')`));
  await shot(cdp, "r6r2_settings.png");

  await ev(cdp, "document.querySelector('#authSettingsClear').click()");
  check("D-B1-03：清除后 localStorage 为空", await ev(cdp, "localStorage.getItem('ashare_token') === null"));
  await ev(cdp, "document.querySelector('#btnAuthSettings').click()");
  check("D-B1-03：清除后状态为未设置", await ev(cdp, "document.querySelector('#authSettingsState').textContent === '未设置'"));

  await ev(cdp, "document.querySelector('#authSettingsInput').value='" + TOKEN + "'");
  await ev(cdp, "document.querySelector('#authSettingsSave').click()");
  check("D-B1-03：设置后写回同一存储", await ev(cdp, "localStorage.getItem('ashare_token') === '" + TOKEN + "'"));
  check("D-B1-03：设置后输入框已清空", await ev(cdp, "document.querySelector('#authSettingsInput').value === ''"));

  await ev(cdp, "window.__authResult3=null;api('/api/push/read-all',{method:'POST',body:'{}'}).then(r=>window.__authResult3=r).catch(e=>window.__authResult3={err:e.message})", false);
  await waitFor(cdp, "window.__authResult3 !== null");
  check("D-B1-03：设置后写请求直接 200", await ev(cdp, "window.__authResult3.ok === true"), JSON.stringify(await ev(cdp, "window.__authResult3")));
  check("D-B1-03：设置后未弹 401 框", await ev(cdp, "!document.querySelector('#authModal') || document.querySelector('#authModal').classList.contains('hidden')"));

  // D-B1-02 toast 旧 timer 不隐藏新提示
  await ev(cdp, "toast('旧提示', true)");
  await sleep(3100);
  await ev(cdp, "toast('新提示', true)");
  await sleep(300);
  const toastState = await ev(cdp, "({text:document.querySelector('#toast').textContent, hidden:document.querySelector('#toast').classList.contains('hidden')})");
  check("D-B1-02：旧 timer 不再提前隐藏新 toast", toastState.text === "新提示" && toastState.hidden === false, JSON.stringify(toastState));

  const after = resps.filter(r => r.status === 401);
  check("write：仅错误 token/无 token 阶段出现 401", after.length >= 2, JSON.stringify(after));
}
console.log(`MODE ${MODE} TOTAL ${results.length} FAILED ${results.filter(r => !r.ok).length}`);
chrome.kill();
process.exit(results.some(r => !r.ok) ? 1 : 0);
