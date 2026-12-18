import { spawn, execFileSync } from "node:child_process";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const PORT = 9333;
const PKG = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const BASE = process.env.BASE || "http://127.0.0.1:8010";
const OUT = process.env.OUT || path.join(PKG, "docs/integration-screenshots");
fs.mkdirSync(OUT, { recursive: true });

const chrome = spawn("/opt/google/chrome/chrome", [
  "--headless=new", "--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu",
  `--remote-debugging-port=${PORT}`, `--user-data-dir=/tmp/cdp-int-${process.pid}`,
  "--window-size=1600,1000", "--hide-scrollbars", "about:blank",
], { stdio: ["ignore", "ignore", "pipe"] });
chrome.stderr.on("data", () => {});

const sleep = ms => new Promise(r => setTimeout(r, ms));

async function getTarget() {
  for (let i = 0; i < 80; i++) {
    try {
      const r = await fetch(`http://127.0.0.1:${PORT}/json/list`);
      const list = await r.json();
      const page = list.find(t => t.type === "page");
      if (page) return page;
    } catch (e) {}
    await sleep(250);
  }
  throw new Error("chromium devtools not ready");
}

class CDP {
  constructor(url) {
    this.ws = new WebSocket(url);
    this.seq = 0;
    this.pending = new Map();
    this.ws.onmessage = ev => {
      const msg = JSON.parse(ev.data);
      if (msg.id && this.pending.has(msg.id)) {
        const { resolve, reject } = this.pending.get(msg.id);
        this.pending.delete(msg.id);
        msg.error ? reject(new Error(JSON.stringify(msg.error))) : resolve(msg.result);
      }
    };
  }
  ready() {
    return new Promise((res, rej) => { this.ws.onopen = res; this.ws.onerror = rej; });
  }
  send(method, params = {}) {
    const id = ++this.seq;
    return new Promise((resolve, reject) => {
      this.pending.set(id, { resolve, reject });
      this.ws.send(JSON.stringify({ id, method, params }));
    });
  }
}

const results = [];
function check(name, pass, detail = "") {
  results.push({ name, pass: !!pass, detail: String(detail).slice(0, 500) });
  console.log(`${pass ? "PASS" : "FAIL"}  ${name}${detail ? "  :: " + detail : ""}`);
}
async function evalJs(cdp, expr, awaitPromise = false) {
  const r = await cdp.send("Runtime.evaluate", { expression: expr, returnByValue: true, awaitPromise });
  if (r.exceptionDetails) throw new Error(r.exceptionDetails.text + " " + (r.exceptionDetails.exception?.description || ""));
  return r.result.value;
}
async function waitFor(cdp, expr, timeout = 10000) {
  const start = Date.now();
  while (Date.now() - start < timeout) {
    try { if (await evalJs(cdp, expr)) return true; } catch (e) {}
    await sleep(120);
  }
  return false;
}
async function shot(cdp, name, full = true) {
  await evalJs(cdp, "window.scrollTo(0,0)");
  await sleep(250);
  let clip;
  if (full) {
    const m = await cdp.send("Page.getLayoutMetrics");
    const s = m.cssContentSize || m.contentSize;
    clip = { x: 0, y: 0, width: Math.ceil(s.width), height: Math.ceil(s.height), scale: 1 };
  }
  const r = await cdp.send("Page.captureScreenshot", { format: "png", captureBeyondViewport: full, ...(clip ? { clip } : {}) });
  fs.writeFileSync(path.join(OUT, name), Buffer.from(r.data, "base64"));
  console.log("shot", name);
}

async function api(pathname, opts = {}) {
  const res = await fetch(BASE + pathname, {
    method: opts.method || "GET",
    headers: { "Content-Type": "application/json" },
    body: opts.body === undefined ? undefined : JSON.stringify(opts.body),
  });
  let body = null;
  try { body = await res.json(); } catch (e) {}
  return { status: res.status, body };
}

const target = await getTarget();
const cdp = new CDP(target.webSocketDebuggerUrl);
await cdp.ready();
await cdp.send("Page.enable");
await cdp.send("Runtime.enable");
await cdp.send("Log.enable");
await cdp.send("Emulation.setDeviceMetricsOverride", { width: 1600, height: 1000, deviceScaleFactor: 1, mobile: false });
try {
  await cdp.send("Browser.grantPermissions", { permissions: ["clipboardReadWrite", "clipboardSanitizedWrite"] });
} catch (e) { console.log("grantPermissions failed", e.message); }

const errors = [];
cdp.ws.addEventListener("message", ev => {
  const msg = JSON.parse(ev.data);
  if (msg.method === "Runtime.exceptionThrown") errors.push(msg.params.exceptionDetails?.text || "exception");
  if (msg.method === "Log.entryAdded" && msg.params.entry.level === "error") errors.push(msg.params.entry.text);
});

const init = await api("/api/push/messages?page=1&page_size=50");
const initItems = init.body?.items || [];
const preId = initItems.find(x => x.kind === "premarket")?.id;
const postId = initItems.find(x => x.kind === "postmarket")?.id;
if (!preId || !postId) throw new Error("初始数据缺少盘前/盘后推送: " + JSON.stringify(init.body));
console.log("ids", { preId, postId });

await cdp.send("Page.navigate", { url: BASE + "/#push" });
await sleep(1500);
await waitFor(cdp, "document.querySelectorAll('.push-item').length >= 2");

// ---------- A. 初始列表 / 草稿详情 / tier ----------
check("真实服务：8 个 Tab 且含推送", await evalJs(cdp, "document.querySelectorAll('.tabs .tab').length === 8 && !!document.querySelector('.tab[data-tab=\"push\"]')"));
check("真实服务：铃铛未读 = 1", await evalJs(cdp, "document.querySelector('#bellBadge').textContent === '1' && !document.querySelector('#bellBadge').classList.contains('hidden')"),
  await evalJs(cdp, "document.querySelector('#bellBadge').textContent"));
check("真实列表：2 条（published + draft）", await evalJs(cdp, "document.querySelectorAll('.push-item').length === 2"),
  await evalJs(cdp, "document.querySelectorAll('.push-item').length"));
check("真实列表：草稿标签存在，无失败标签", await evalJs(cdp, "document.querySelector('#pushList').textContent.includes('草稿') && !document.querySelector('#pushList').textContent.includes('失败')"));
check("真实列表：仅 1 条 unread", await evalJs(cdp, "document.querySelectorAll('.push-item.unread').length === 1"));

await evalJs(cdp, "[...document.querySelectorAll('.push-item')].find(x=>x.textContent.includes('盘后')).click()");
await waitFor(cdp, "document.querySelector('#pushDetail .pd-title')");
await sleep(400);
check("详情：draft 黄条", await evalJs(cdp, "document.querySelector('#pushDetail .push-banner.warn')?.textContent.includes('草稿')"));
check("详情：次日方向 3 张卡", await evalJs(cdp, "document.querySelectorAll('#pushDetail .push-dir-card').length === 3"),
  await evalJs(cdp, "document.querySelectorAll('#pushDetail .push-dir-card').length"));
check("详情：A/B 档标题原样", await evalJs(cdp, "document.querySelector('#pushDetail').textContent.includes('A 档核心清单') && document.querySelector('#pushDetail').textContent.includes('B 档观察清单')"));
check("详情：tier 8 条（A3+B5）", await evalJs(cdp, "document.querySelectorAll('#pushDetail .push-tier-item').length === 8"),
  await evalJs(cdp, "document.querySelectorAll('#pushDetail .push-tier-item').length"));
check("tier：strategies 映射中文名", await evalJs(cdp, "document.querySelector('#pushDetail').textContent.includes('龙头中位介入') && document.querySelector('#pushDetail').textContent.includes('龙头回踏博弈')"));
check("tier：target_price / hold_days / 成交额", await evalJs(cdp, "document.querySelector('#pushDetail').textContent.includes('目标 18.23') && document.querySelector('#pushDetail').textContent.includes('3-8 个交易日') && document.querySelector('#pushDetail').textContent.includes('成交额')"));
check("tier：score_detail 不展示", await evalJs(cdp, "!document.querySelector('#pushDetail').textContent.includes('score_detail')"));
await shot(cdp, "01_real_draft_tier.png");

// 复制：与后端 message.text 逐字一致
await cdp.send("Page.bringToFront");
try { await cdp.send("Emulation.setFocusEmulationEnabled", { enabled: true }); } catch (e) {}
const backendText = await evalJs(cdp, `pushState.detailCache.get('${postId}').text`);
check("详情：拿到后端 message.text", typeof backendText === "string" && backendText.includes("【盘后选股】"), (backendText || "").slice(0, 60));
await evalJs(cdp, "document.querySelector('[data-push-act=\"copy\"]').click()");
await sleep(500);
check("复制：提示已复制", await evalJs(cdp, "document.querySelector('#toast').textContent.includes('已复制纯文本')"));
let clipText = "";
try { clipText = await evalJs(cdp, "navigator.clipboard.readText()", true); } catch (e) { clipText = "READ_ERROR " + e.message; }
check("复制：剪贴板 = 后端 message.text", clipText === backendText, clipText.slice(0, 80).replace(/\n/g, " / "));

// 代码跳转
await evalJs(cdp, "document.querySelector('#pushDetail .push-tier-item .code-link').click()");
await sleep(500);
check("个股代码：跳个股页并回填", await evalJs(cdp, "document.querySelector('.tab[data-tab=\"stock\"]').classList.contains('active') && document.querySelector('#stockInput').value === '600110'"),
  await evalJs(cdp, "document.querySelector('#stockInput').value"));

// ---------- B. 盘前详情 + 顶部卡片 ----------
await evalJs(cdp, "document.querySelector('.tab[data-tab=\"push\"]').click()");
await waitFor(cdp, "document.querySelectorAll('.push-item').length === 2");
await evalJs(cdp, "[...document.querySelectorAll('.push-item')].find(x=>x.textContent.includes('盘前')).click()");
await waitFor(cdp, "document.querySelector('#pushDetail .pd-title')");
await sleep(500);
check("盘前详情：今日关注方向 2 张卡", await evalJs(cdp, "document.querySelector('#pushDetail').textContent.includes('今日关注方向') && document.querySelectorAll('#pushDetail .push-dir-card').length === 2"));
check("盘前详情：无 tier 段", await evalJs(cdp, "document.querySelectorAll('#pushDetail .push-tier-item').length === 0"));
check("单条已读：徽标 1 → 0", await evalJs(cdp, "document.querySelector('#bellBadge').classList.contains('hidden')"));
await shot(cdp, "02_real_premarket_detail.png");

await evalJs(cdp, "document.querySelector('.tab[data-tab=\"premarket\"]').click()");
await waitFor(cdp, "document.querySelector('#pushCardPremarket .push-card')");
await sleep(800);
check("盘前热点顶部卡：已发布内容", await evalJs(cdp, "(document.querySelector('#pushCardPremarket').textContent.includes('盘前热点') || document.querySelector('#pushCardPremarket').textContent.includes('盘前')) && !document.querySelector('#pushCardPremarket').textContent.includes('暂不可用')"),
  (await evalJs(cdp, "document.querySelector('#pushCardPremarket').textContent")).slice(0, 120));
await shot(cdp, "03_real_premarket_card.png");

await evalJs(cdp, "document.querySelector('.tab[data-tab=\"signals\"]').click()");
await waitFor(cdp, "document.querySelector('#pushCardSignals .push-card')");
await sleep(800);
check("每日信号顶部卡：draft 状态展示", await evalJs(cdp, "document.querySelector('#pushCardSignals').textContent.includes('草稿') && !document.querySelector('#pushCardSignals').textContent.includes('暂不可用')"),
  (await evalJs(cdp, "document.querySelector('#pushCardSignals').textContent")).slice(0, 120));
await shot(cdp, "04_real_signals_card.png");

// ---------- C. publish 后已发布详情 ----------
const pub = await api(`/api/push/messages/${postId}/publish`, { method: "POST", body: {} });
check("publish：draft → published 200", pub.status === 200 && pub.body?.ok === true && pub.body?.message?.status === "published", JSON.stringify({ status: pub.status, code: pub.body?.code }));
if (pub.body?.message?.published_at) check("publish：published_at 有值", !!pub.body.message.published_at);

await evalJs(cdp, "document.querySelector('.tab[data-tab=\"push\"]').click()");
await waitFor(cdp, "document.querySelector('#btnPushReload')");
await evalJs(cdp, "document.querySelector('#btnPushReload').click()");
await waitFor(cdp, "document.querySelector('#pushList').textContent.includes('已发布')");
await sleep(600);
check("publish 后：未读徽标 = 1", await evalJs(cdp, "document.querySelector('#bellBadge').textContent === '1'"));
await shot(cdp, "05_real_list_after_publish.png");
await evalJs(cdp, "[...document.querySelectorAll('.push-item')].find(x=>x.textContent.includes('盘后')).click()");
await waitFor(cdp, "document.querySelector('#pushDetail .pd-title')");
await waitFor(cdp, "document.querySelector('#pushDetail .pd-title') && !document.querySelector('#pushDetail .push-banner.warn')", 8000);
await sleep(400);
check("已发布详情：无草稿黄条", await evalJs(cdp, "!document.querySelector('#pushDetail .push-banner.warn')"));
check("已发布详情：tier 仍完整", await evalJs(cdp, "document.querySelectorAll('#pushDetail .push-tier-item').length === 8"));
check("已发布详情：打开后徽标归零", await evalJs(cdp, "document.querySelector('#bellBadge').classList.contains('hidden')"));
await shot(cdp, "06_real_published_detail.png");

// 全部已读（幂等）
const ra1 = await api("/api/push/read-all", { method: "POST", body: {} });
const ra2 = await api("/api/push/read-all", { method: "POST", body: {} });
check("read-all：unread=0", ra1.status === 200 && ra1.body?.ok === true && ra1.body?.unread === 0);
check("read-all：第二次 updated=0", ra2.status === 200 && ra2.body?.updated === 0, String(ra2.body?.updated));
await evalJs(cdp, "document.querySelector('#btnPushReload').click()");
await sleep(600);
check("read-all 后：列表无 unread、徽标隐藏", await evalJs(cdp, "document.querySelectorAll('.push-item.unread').length === 0 && document.querySelector('#bellBadge').classList.contains('hidden')"));
await shot(cdp, "07_real_read_all.png");

// ---------- D. 11 路由矩阵 ----------
const r1 = await api("/api/push/messages?page=1&page_size=50");
check("① GET /messages：ok/items/total/unread", r1.status === 200 && r1.body?.ok && Array.isArray(r1.body.items) && r1.body.total === 2 && r1.body.unread === 0, JSON.stringify({ total: r1.body?.total, unread: r1.body?.unread }));

const r2 = await api("/api/push/latest?kind=premarket");
check("② GET /latest：ok/message", r2.status === 200 && r2.body?.ok && !!r2.body?.message?.payload);

const r3 = await api("/api/push/unread-count");
check("③ GET /unread-count：整数 0", r3.status === 200 && r3.body?.unread === 0 && Number.isInteger(r3.body.unread));

const r4 = await api(`/api/push/messages/${postId}`);
check("④ GET /messages/{id}：message/payload", r4.status === 200 && r4.body?.ok && r4.body?.message?.payload?.schema_version === "1.1");

const r5 = await api(`/api/push/messages/${postId}/read`, { method: "POST", body: {} });
check("⑤ POST /{id}/read：幂等 read_at", r5.status === 200 && r5.body?.ok && !!r5.body?.read_at && r5.body?.unread === 0);

const r6 = await api("/api/push/read-all", { method: "POST", body: {} });
check("⑥ POST /read-all：ok/unread=0", r6.status === 200 && r6.body?.ok && r6.body?.unread === 0);

const r7 = await api("/api/push/config");
check("⑩ GET /config：config + scheduler", r7.status === 200 && r7.body?.ok && !!r7.body?.config && !!r7.body?.scheduler);

const r8 = await api("/api/push/config", { method: "PUT", body: { rate_limit_sec: 10 } });
check("⑪ PUT /config：部分更新生效", r8.status === 200 && r8.body?.ok && r8.body?.config?.rate_limit_sec === 10);
await api("/api/push/config", { method: "PUT", body: { rate_limit_sec: 0 } });

const r9 = await api("/api/push/generate", { method: "POST", body: { kind: "postmarket", trade_date: "2026-12-14", publish: false } });
const id5 = r9.body?.message?.id;
check("⑦ POST /generate：新 draft 200", r9.status === 200 && r9.body?.ok && r9.body?.message?.status === "draft", JSON.stringify({ status: r9.status, id: id5, code: r9.body?.code }));

const r10 = await api(`/api/push/messages/${id5}/read`, { method: "POST", body: {} });
check("⑤' draft 不可已读：409 STATE_CONFLICT", r10.status === 409 && r10.body?.code === "STATE_CONFLICT");

const r11 = await api(`/api/push/messages/${id5}/publish`, { method: "POST", body: {} });
check("⑧ POST /publish：draft 发布 200", r11.status === 200 && r11.body?.ok && r11.body?.message?.status === "published");

const r12 = await api(`/api/push/messages/${id5}/publish`, { method: "POST", body: {} });
check("⑧' 重复发布（无 late）：409 ALREADY_PUBLISHED", r12.status === 409 && r12.body?.code === "ALREADY_PUBLISHED");

const r13 = await api(`/api/push/messages/${id5}/publish`, { method: "POST", body: { late: 1 } });
check("⑧'' 补发 late=1：200 late=true", r13.status === 200 && r13.body?.message?.late === true && !!r13.body?.message?.republished_at);

// 构造 failed 后走 retry（内部函数造一条 failed，再走正式路由）
let failedId = null;
try {
  const out = execFileSync(path.join(PKG, ".venv/bin/python"), ["-c",
    "from server import push; print(push.create_failure_notice('2026-12-11','postmarket','联调构造失败'))"],
    { cwd: PKG, encoding: "utf8" });
  failedId = Number(out.trim().split("\n").pop());
} catch (e) { console.log("create failed message error", e.message); }
const r14 = await api(`/api/push/messages/${failedId}/retry`, { method: "POST", body: {} });
check("⑨ POST /retry：failed → published 200", r14.status === 200 && r14.body?.ok && r14.body?.message?.status === "published",
  JSON.stringify({ id: failedId, status: r14.status, code: r14.body?.code }));

const r15 = await api("/api/push/messages/999999");
check("④' 不存在详情：404 NOT_FOUND", r15.status === 404 && r15.body?.code === "NOT_FOUND");
const r16 = await api("/api/push/messages/999999/read", { method: "POST", body: {} });
check("⑤' 不存在已读：404 NOT_FOUND", r16.status === 404 && r16.body?.code === "NOT_FOUND");

const r17 = await api("/api/push/generate", { method: "POST", body: { kind: "postmarket", trade_date: "2026-12-19" } });
check("⑦' 非交易日 generate：422 NON_TRADING_DAY", r17.status === 422 && r17.body?.code === "NON_TRADING_DAY", JSON.stringify({ status: r17.status, code: r17.body?.code }));

await api("/api/push/read-all", { method: "POST", body: {} });

check("无未捕获 JS 异常", errors.filter(x => !/Failed to load resource/.test(x)).length === 0, JSON.stringify(errors.slice(0, 5)));
fs.writeFileSync("/tmp/integration_results.json", JSON.stringify(results, null, 2));
const failed = results.filter(r => !r.pass);
console.log(`TOTAL ${results.length}  FAILED ${failed.length}`);
chrome.kill("SIGKILL");
process.exit(failed.length ? 1 : 0);
