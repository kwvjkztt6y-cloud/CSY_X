import { spawn } from "node:child_process";
import fs from "node:fs";
const BASE = process.env.BASE || "http://127.0.0.1:8060";
const PORT = Number(process.env.CDP_PORT || 9360);
const chrome = spawn("/opt/google/chrome/chrome", ["--headless=new", "--no-sandbox", "--disable-dev-shm-usage",
  "--disable-gpu", `--remote-debugging-port=${PORT}`, `--user-data-dir=/tmp/r7-front-${process.pid}`,
  "--window-size=1500,1000", "--hide-scrollbars", "about:blank"], { stdio: ["ignore", "ignore", "pipe"] });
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
async function ev(cdp, expression) {
  const r = await cdp.send("Runtime.evaluate", { expression, returnByValue: true, awaitPromise: true });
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
await cdp.send("Emulation.setDeviceMetricsOverride", { width: 1500, height: 1000, deviceScaleFactor: 1, mobile: false });
const apiHits = [];
cdp.ws.addEventListener("message", evt => {
  const m = JSON.parse(evt.data);
  if (m.method === "Network.requestWillBeSent" && m.params.request.url.includes("/api/push/outcomes")) {
    apiHits.push(m.params.request.url);
  }
});
await cdp.send("Page.navigate", { url: BASE + "/#push" });
await sleep(1600);
await waitFor(cdp, "document.querySelectorAll('.push-item').length > 0");
await waitFor(cdp, "document.querySelectorAll('.push-outcome-card').length === 3");

// ---------- 1. 表现统计分层 ----------
const stats = await ev(cdp, `(() => {
  const box = document.querySelector('#pushOutcomeStats');
  const cards = [...box.querySelectorAll('.push-outcome-card')].map(c => ({
    bucket: c.dataset.bucket, rate: c.dataset.rate,
    value: c.querySelector('.po-value')?.textContent.trim() || '',
    sub: c.querySelector('.po-sub')?.textContent.trim() || '',
    text: c.textContent.replace(/\\s+/g, ' ').trim(),
  }));
  return { text: box.textContent.replace(/\\s+/g, ' ').trim(), cards, meta: document.querySelector('#pushOutcomeMeta')?.textContent.trim() || '' };
})()`);
const byBucket = Object.fromEntries(stats.cards.map(c => [c.bucket, c]));
check("summary：三档齐全（方向/A/B）", stats.cards.length === 3 && ["direction", "a", "b"].every(k => byBucket[k]), JSON.stringify(stats.cards.map(c => c.bucket)));
check("direction：60% + 5 笔 / 3 胜", byBucket.direction?.value === "60%" && byBucket.direction?.sub === "5 笔 / 3 胜", JSON.stringify(byBucket.direction));
check("A：仅显示「样本不足（2/5）」，无百分比、无样本数", byBucket.a?.value === "样本不足（2/5）" && byBucket.a?.sub === "" && !byBucket.a?.text.includes("%") && !byBucket.a?.text.includes("笔"), JSON.stringify(byBucket.a));
check("B：仅显示「暂无样本」，不出现数字/0%", byBucket.b?.value === "暂无样本" && byBucket.b?.sub === "" && !/\\d/.test(byBucket.b?.text || ""), JSON.stringify(byBucket.b));
check("统计区整体不出现 0%", !/(^|[^0-9])0%/.test(stats.text), stats.text);
check("meta：近 20 个交易日", stats.meta.includes("近 20 个交易日"), stats.meta);
await shot(cdp, "r7_front_outcomes.png");

// ---------- 2. 打开详情，检查 risk_flags ----------
await ev(cdp, "document.querySelector('.push-item[data-push-id=\"1\"]').click()");
await waitFor(cdp, "document.querySelectorAll('.push-tier-item').length > 0");
const tiers = await ev(cdp, `(() => {
  const map = {};
  [...document.querySelectorAll('#pushDetail .push-tier-item')].forEach(it => {
    const code = (it.textContent.match(/\\d{6}/) || [''])[0];
    map[code] = { text: it.textContent.replace(/\\s+/g, ' ').trim(), tags: [...it.querySelectorAll('.tag')].map(t => t.textContent.trim()) };
  });
  return map;
})()`);
check("risk_flags 命中：600110 显示「次新」", (tiers["600110"]?.tags || []).includes("次新"), JSON.stringify(tiers["600110"]?.tags));
check("risk_flags 命中：600110 显示「解禁临近」", (tiers["600110"]?.tags || []).includes("解禁临近"), JSON.stringify(tiers["600110"]?.tags));
check("无 risk_flags：600111 不出现次新/解禁临近", !["次新", "解禁临近"].some(t => (tiers["600111"]?.tags || []).includes(t)), JSON.stringify(tiers["600111"]?.tags));
check("空 risk_flags：600112 不出现次新/解禁临近", !["次新", "解禁临近"].some(t => (tiers["600112"]?.tags || []).includes(t)), JSON.stringify(tiers["600112"]?.tags));
check("未知 flag 忽略：不渲染 mystery_flag", !Object.values(tiers).some(t => t.text.includes("mystery")), "ok");

// ---------- 3. 表现明细折叠 ----------
await ev(cdp, "document.querySelector('#pushOutcomeFold').open = true");
await waitFor(cdp, "document.querySelectorAll('#pushOutcomeList .push-outcome-row').length > 0");
const fold = await ev(cdp, `(() => {
  const rows = [...document.querySelectorAll('#pushOutcomeList .push-outcome-row')].map(r => ({
    bucket: r.dataset.bucket, status: r.dataset.status,
    text: r.textContent.replace(/\\s+/g, ' ').trim() }));
  return { rows, count: document.querySelector('#pushOutcomeCount')?.textContent.trim() || '' };
})()`);
const statuses = fold.rows.map(r => r.status);
check("明细：9 笔且方向置前", fold.rows.length === 9 && fold.rows[0].bucket === "direction", `rows=${fold.rows.length} first=${fold.rows[0]?.bucket}`);
check("明细：closed 显示净收益百分比", fold.rows.some(r => r.status === "closed" && /-?\d+\.\d{2}%/.test(r.text)), fold.rows.find(r => r.status === "closed")?.text);
check("明细：pending 显示「待回填」且无百分比", fold.rows.filter(r => r.status === "pending").every(r => r.text.includes("待回填") && !/%/.test(r.text)), JSON.stringify(fold.rows.filter(r => r.status === "pending")));
check("明细：unfillable 显示「不可成交」且无百分比", fold.rows.filter(r => r.status === "unfillable").every(r => r.text.includes("不可成交") && !/%/.test(r.text)), JSON.stringify(fold.rows.filter(r => r.status === "unfillable")));
check("明细计数与列表一致", fold.count.includes("9"), fold.count);
await shot(cdp, "r7_front_detail.png");

const fullText = await ev(cdp, "document.querySelector('#pushDetail').textContent.replace(/\\s+/g,' ')");
const zeroPct = fullText.match(/0%/g) || [];
check("详情全文无伪 0% 胜率文案", !/胜率[^%]{0,6}0%/.test(fullText), `0% 出现 ${zeroPct.length} 次（均为个股涨跌幅，可接受）`);

// ---------- 4. 窗口切换 ----------
const before = apiHits.length;
await ev(cdp, "document.querySelector('#pushOutcomeWindow button[data-window=\"0\"]').click()");
await sleep(700);
const afterAll = await ev(cdp, "(document.querySelector('#pushOutcomeMeta')?.textContent || '').trim()");
const reqAll = apiHits.slice(before);
check("窗口切「全部」：请求 window=0", reqAll.some(u => /window=0/.test(u)), JSON.stringify(reqAll));
check("窗口切「全部」：meta 变为全部样本", afterAll.includes("全部样本"), afterAll);
await ev(cdp, "document.querySelector('#pushOutcomeWindow button[data-window=\"20\"]').click()");
await sleep(700);
const after20 = await ev(cdp, "(document.querySelector('#pushOutcomeMeta')?.textContent || '').trim()");
check("窗口切回「近 20 日」", after20.includes("近 20 个交易日"), after20);
check("切换后仍无 0% 胜率", !/(^|[^0-9])0%/.test(await ev(cdp, "document.querySelector('#pushOutcomeStats').textContent")));

// ---------- 5. 合法 0% 与强制 null 的渲染分支 ----------
const branches = await ev(cdp, `(() => {
  const bak = JSON.parse(JSON.stringify(pushState.outcomes));
  pushState.outcomes = { window: 20, loaded: true, cutoff: null, fee_bps: 10, buckets: [
    { bucket: "direction", samples: 8, wins: 0, win_rate: 0, display: "0%" },
    { bucket: "A", samples: 1, wins: 0, win_rate: null, display: "样本不足（1/5）" },
    { bucket: "B", samples: 0, wins: 0, win_rate: null, display: "暂无样本" },
  ]};
  renderPushOutcomeStats();
  const cards = [...document.querySelectorAll('#pushOutcomeStats .push-outcome-card')].map(c => ({
    bucket: c.dataset.bucket, value: c.querySelector('.po-value')?.textContent.trim() || '',
    sub: c.querySelector('.po-sub')?.textContent.trim() || '' }));
  pushState.outcomes = bak; renderPushOutcomeStats();
  return Object.fromEntries(cards.map(c => [c.bucket, c]));
})()`);
check("合法 0%（样本 8）照常显示 0%", branches.direction?.value === "0%" && branches.direction?.sub === "8 笔 / 0 胜", JSON.stringify(branches.direction));
check("null（样本 1）只显示 display 文案", branches.a?.value === "样本不足（1/5）" && branches.a?.sub === "", JSON.stringify(branches.a));

// ---------- 6. 窄屏 ----------
await cdp.send("Emulation.setDeviceMetricsOverride", { width: 420, height: 900, deviceScaleFactor: 1, mobile: true });
await sleep(500);
const narrow = await ev(cdp, `(() => {
  const cards = [...document.querySelectorAll('.push-outcome-card')].map(c => c.getBoundingClientRect());
  const box = document.querySelector('#pushOutcomeStats').getBoundingClientRect();
  return { cols: new Set(cards.map(c => Math.round(c.left))).size, overflow: document.documentElement.scrollWidth > window.innerWidth + 1 };
})()`);
check("窄屏：统计卡单列且无横向溢出", narrow.cols === 1 && !narrow.overflow, JSON.stringify(narrow));
await shot(cdp, "r7_front_narrow.png");

console.log(`TOTAL ${results.length} FAILED ${results.filter(r => !r.ok).length}`);
chrome.kill();
process.exit(results.some(r => !r.ok) ? 1 : 0);
