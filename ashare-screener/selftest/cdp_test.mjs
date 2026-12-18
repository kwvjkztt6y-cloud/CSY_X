import { spawn } from "node:child_process";
import fs from "node:fs";
import path from "node:path";

const PORT = 9333;
const BASE = "http://127.0.0.1:8765";
const OUT = process.env.OUT || "/tmp/ashare-selftest-shots";
fs.mkdirSync(OUT, { recursive: true });

const chrome = spawn("/opt/google/chrome/chrome", [
  "--headless=new", "--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu",
  `--remote-debugging-port=${PORT}`, `--user-data-dir=/tmp/cdp-profile-${process.pid}`,
  "--window-size=1600,1000", "--hide-scrollbars", "about:blank",
], { stdio: ["ignore", "ignore", "pipe"] });
chrome.stderr.on("data", () => {});

const sleep = ms => new Promise(r => setTimeout(r, ms));

async function getTarget() {
  for (let i = 0; i < 60; i++) {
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
    return new Promise((res, rej) => {
      this.ws.onopen = res;
      this.ws.onerror = rej;
    });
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
  results.push({ name, pass: !!pass, detail: String(detail).slice(0, 300) });
  console.log(`${pass ? "PASS" : "FAIL"}  ${name}${detail ? "  :: " + detail : ""}`);
}
async function evalJs(cdp, expr, awaitPromise = false) {
  const r = await cdp.send("Runtime.evaluate", {
    expression: expr, returnByValue: true, awaitPromise,
  });
  if (r.exceptionDetails) throw new Error(r.exceptionDetails.text + " " + JSON.stringify(r.exceptionDetails.exception?.description || ""));
  return r.result.value;
}
async function waitFor(cdp, expr, timeout = 8000) {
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
  const r = await cdp.send("Page.captureScreenshot", {
    format: "png", captureBeyondViewport: full, ...(clip ? { clip } : {}),
  });
  fs.writeFileSync(path.join(OUT, name), Buffer.from(r.data, "base64"));
  console.log("shot", name);
}

const target = await getTarget();
const cdp = new CDP(target.webSocketDebuggerUrl);
await cdp.ready();
await cdp.send("Page.enable");
await cdp.send("Runtime.enable");
await cdp.send("Emulation.setDeviceMetricsOverride", {
  width: 1600, height: 1000, deviceScaleFactor: 1, mobile: false,
});
try {
  await cdp.send("Browser.grantPermissions", {
    permissions: ["clipboardReadWrite", "clipboardSanitizedWrite"],
  });
} catch (e) { console.log("grantPermissions failed", e.message); }

await cdp.send("Page.navigate", { url: BASE + "/#push" });
await sleep(1200);
await waitFor(cdp, "document.querySelectorAll('.push-item').length > 0");

check("8 个 Tab 且含「推送」", await evalJs(cdp, "document.querySelectorAll('.tabs .tab').length === 8 && !!document.querySelector('.tab[data-tab=\"push\"]')"));
check("铃铛未读徽标 = 2", await evalJs(cdp, "document.querySelector('#bellBadge').textContent === '2' && !document.querySelector('#bellBadge').classList.contains('hidden')"));
check("推送列表 7 条", await evalJs(cdp, "document.querySelectorAll('.push-item').length === 7"), await evalJs(cdp, "document.querySelectorAll('.push-item').length"));
check("未读条目 2 条", await evalJs(cdp, "document.querySelectorAll('.push-item.unread').length === 2"));
check("列表含草稿/失败状态标签", await evalJs(cdp, "document.querySelector('#pushList').textContent.includes('草稿') && document.querySelector('#pushList').textContent.includes('失败')"));
await evalJs(cdp, "document.querySelector('#pushFilterSeg [data-filter=\"unread\"]').click()");
await waitFor(cdp, "document.querySelectorAll('.push-item').length === 2");
check("未读筛选：只剩 2 条", await evalJs(cdp, "document.querySelectorAll('.push-item').length === 2"));
await evalJs(cdp, "document.querySelector('#pushFilterSeg [data-filter=\"all\"]').click()");
await waitFor(cdp, "document.querySelectorAll('.push-item').length === 7");
check("全部筛选：恢复 7 条", await evalJs(cdp, "document.querySelectorAll('.push-item').length === 7"));
await shot(cdp, "01_push_list.png");

await evalJs(cdp, "document.querySelector('.push-item[data-push-id=\"1024\"]').click()");
await waitFor(cdp, "document.querySelectorAll('.push-dir-card').length > 0");
check("详情：2 张方向卡片", await evalJs(cdp, "document.querySelectorAll('.push-dir-card').length === 2"));
check("详情：次日方向标题", await evalJs(cdp, "document.querySelector('#pushDetail').textContent.includes('次日方向')"));
check("详情：个股代码可跳转（603501 链接）", await evalJs(cdp, "!!document.querySelector('.push-dir-card .code-link[data-code=\"603501\"]')"));
check("详情：net_inflow_yi=null 不显示 0 亿", await evalJs(cdp, "!document.querySelector('#pushDetail').textContent.includes('0.0 亿') && !document.querySelector('#pushDetail').textContent.includes('0 亿')"));
check("详情：FEW_DIRECTIONS 文案在区块底部", await evalJs(cdp, "document.querySelector('#pushDetail').textContent.includes('未形成第三方向')"));
check("详情：降级提示未出现", await evalJs(cdp, "!document.querySelector('#pushDetail').textContent.includes('行业数据覆盖不足')"));
check("tier：标题原样（A/B 档）", await evalJs(cdp, "document.querySelector('#pushDetail').textContent.includes('A 档核心清单') && document.querySelector('#pushDetail').textContent.includes('B 档观察清单')"));
check("tier：strategies 映射中文名", await evalJs(cdp,
  "document.querySelector('#pushDetail').textContent.includes('龙头中位介入') && document.querySelector('#pushDetail').textContent.includes('双响炮')"));
check("tier：target_price / hold_days 渲染", await evalJs(cdp,
  "document.querySelector('#pushDetail').textContent.includes('目标 141.46') && document.querySelector('#pushDetail').textContent.includes('持有 3-8 个交易日')"));
check("tier：A 档买点区间", await evalJs(cdp,
  "document.querySelector('#pushDetail').textContent.includes('参考买点 127.96') && document.querySelector('#pushDetail').textContent.includes('127.31–129.89')"));
check("tier：不展示 score_detail", await evalJs(cdp, "!document.querySelector('#pushDetail').textContent.includes('S1')"));
await shot(cdp, "02_push_detail_normal.png");

// 点击个股代码 -> 个股页
await evalJs(cdp, "document.querySelector('.push-dir-card .code-link[data-code=\"603501\"]').click()");
await sleep(500);
check("个股代码跳转：个股页激活且代码回填", await evalJs(cdp,
  "document.querySelector('#tab-stock').classList.contains('active') && document.querySelector('#stockInput').value === '603501'"));
check("个股代码跳转：详情页未报错", await evalJs(cdp, "document.querySelectorAll('.push-dir-card').length === 2"));

// 复制纯文本
await evalJs(cdp, "document.querySelector('.tab[data-tab=\"push\"]').click()");
await waitFor(cdp, "document.querySelector('.push-item[data-push-id=\"1024\"]')");
await evalJs(cdp, "document.querySelector('.push-item[data-push-id=\"1024\"]').click()");
await waitFor(cdp, "document.querySelector('#btnPushMarkRead')");
await cdp.send("Page.bringToFront");
try { await cdp.send("Emulation.setFocusEmulationEnabled", { enabled: true }); } catch (e) {}
const plain = await evalJs(cdp, "pushPlainText(pushState.detailCache.get('1024'))");
const backendText = await evalJs(cdp, "pushState.detailCache.get('1024').text");
check("纯文本生成：含标题/方向/代码", plain.includes("【盘后选股】") && plain.includes("半导体") && plain.includes("603501"),
  plain.slice(0, 120).replace(/\n/g, " / "));
check("纯文本生成：含免责声明", plain.includes("不构成投资建议"));
check("纯文本生成：tier 用 strategies/target_price", plain.includes("目标 141.46") && plain.includes("龙头中位介入"));
await evalJs(cdp, "document.querySelector('[data-push-act=\"copy\"]').click()");
await sleep(500);
const toastText = await evalJs(cdp, "document.querySelector('#toast').textContent");
check("复制按钮：提示已复制", toastText.includes("已复制纯文本"), toastText);
let clipText = "";
try {
  clipText = await evalJs(cdp, "navigator.clipboard.readText()", true);
} catch (e) { clipText = "READ_ERROR " + e.message; }
check("复制优先使用后端 message.text", clipText === backendText, clipText.slice(0, 100).replace(/\n/g, " / "));

// 单条已读：点开 1024 后徽标应降为 1
await sleep(500);
check("单条已读：徽标降为 1", await evalJs(cdp, "document.querySelector('#bellBadge').textContent === '1'"),
  await evalJs(cdp, "document.querySelector('#bellBadge').textContent"));

// 空态
await evalJs(cdp, "document.querySelector('.push-item[data-push-id=\"1022\"]').click()");
await waitFor(cdp, "!!document.querySelector('.push-empty-card')");
check("零涨停：空态卡可见", await evalJs(cdp, "document.querySelector('.push-empty-card').textContent.includes('今日未形成方向')"));
check("零涨停：空态取 notice.text", await evalJs(cdp, "document.querySelector('.push-empty-card').textContent.includes('今日全市场无涨停个股')"));
await shot(cdp, "03_push_detail_empty.png");

// 降级
await evalJs(cdp, "document.querySelector('.push-item[data-push-id=\"1021\"]').click()");
await waitFor(cdp, "document.querySelector('#pushDetail').textContent.includes('行业数据覆盖不足')");
check("降级：顶部黄色条", await evalJs(cdp, "document.querySelector('#pushDetail').textContent.includes('行业数据覆盖不足，方向可能不完整')"));
check("降级：INDUSTRY_DEGRADED notice", await evalJs(cdp, "document.querySelector('#pushDetail').textContent.includes('低于 95%')"));
await shot(cdp, "04_push_detail_degraded.png");

// 盘前
await evalJs(cdp, "document.querySelector('.push-item[data-push-id=\"1023\"]').click()");
await waitFor(cdp, "document.querySelector('#pushDetail').textContent.includes('今日关注方向')");
check("盘前：标题为「今日关注方向」", await evalJs(cdp, "document.querySelector('#pushDetail').textContent.includes('今日关注方向')"));
check("盘前：as_of_date 小字", await evalJs(cdp, "document.querySelector('#pushDetail').textContent.includes('结构基于 2026-12-17 涨停')"));
await shot(cdp, "05_push_detail_premarket.png");

// 未知 MINOR
await evalJs(cdp, "document.querySelector('.push-item[data-push-id=\"1020\"]').click()");
await waitFor(cdp, "document.querySelector('#pushDetail').textContent.includes('内容版本较新')");
check("schema 1.2：MINOR 新版本提示", await evalJs(cdp, "document.querySelector('#pushDetail').textContent.includes('内容版本较新（1.2）')"));
check("schema 1.2：仍渲染已知区块", await evalJs(cdp, "document.querySelectorAll('.push-dir-card').length === 1"));
check("schema 1.2：未知 events 区块忽略", await evalJs(cdp, "!document.querySelector('#pushDetail').textContent.includes('事件日历')"));
await shot(cdp, "06_push_detail_minor.png");

// draft 状态
await evalJs(cdp, "document.querySelector('.push-item[data-push-id=\"1025\"]').click()");
await waitFor(cdp, "document.querySelector('#pushDetail').textContent.includes('该推送为草稿')");
check("draft：草稿提示 + 内容可见", await evalJs(cdp,
  "document.querySelector('#pushDetail').textContent.includes('该推送为草稿，尚未发布') && document.querySelectorAll('.push-dir-card').length === 1"));
check("draft：不可标记已读", await evalJs(cdp, "!document.querySelector('#btnPushMarkRead')"));
check("draft：不计入未读", await evalJs(cdp,
  "pushState.detailCache.get('1025').unread === false && pushState.list.find(x => String(x.id) === '1025').unread === false"));
await shot(cdp, "12_push_detail_draft.png");

// failed 状态
await evalJs(cdp, "document.querySelector('.push-item[data-push-id=\"1019\"]').click()");
await waitFor(cdp, "document.querySelector('#pushDetail').textContent.includes('生成失败')");
check("failed：失败原因 + 空内容", await evalJs(cdp,
  "document.querySelector('#pushDetail').textContent.includes('上游数据未就绪') && document.querySelector('#pushDetail').textContent.includes('该推送生成失败，暂无内容')"));
check("failed：不可标记已读", await evalJs(cdp, "!document.querySelector('#btnPushMarkRead')"));
await shot(cdp, "13_push_detail_failed.png");

// 全部已读
await evalJs(cdp, "document.querySelector('#btnPushReadAll').click()");
await sleep(700);
check("全部已读：徽标隐藏", await evalJs(cdp, "document.querySelector('#bellBadge').classList.contains('hidden')"));
check("全部已读：列表无未读", await evalJs(cdp, "document.querySelectorAll('.push-item.unread').length === 0"));
await evalJs(cdp, "document.querySelector('#pushFilterSeg [data-filter=\"unread\"]').click()");
await waitFor(cdp, "document.querySelector('#pushList').textContent.includes('没有未读推送')");
check("全部已读：未读筛选为空", await evalJs(cdp, "document.querySelector('#pushList').textContent.includes('没有未读推送')"));
await evalJs(cdp, "document.querySelector('#pushFilterSeg [data-filter=\"all\"]').click()");
await waitFor(cdp, "document.querySelectorAll('.push-item').length === 7");

// 顶部卡片：盘前热点
await evalJs(cdp, "document.querySelector('.tab[data-tab=\"premarket\"]').click()");
await waitFor(cdp, "!!document.querySelector('#pushCardPremarket .push-card:not(.off)')");
check("盘前热点顶部卡片存在", await evalJs(cdp, "!!document.querySelector('#pushCardPremarket .push-card')"));
check("盘前热点卡片含方向与查看详情", await evalJs(cdp,
  "document.querySelector('#pushCardPremarket').textContent.includes('半导体') && !!document.querySelector('#pushCardPremarket [data-push-open]')"));
await shot(cdp, "07_premarket_top_card.png", false);

// 顶部卡片：每日信号（盘后）
await evalJs(cdp, "document.querySelector('.tab[data-tab=\"signals\"]').click()");
await waitFor(cdp, "!!document.querySelector('#pushCardSignals .push-card:not(.off)')");
check("每日信号顶部卡片为盘后推送", await evalJs(cdp, "document.querySelector('#pushCardSignals').textContent.includes('盘后')"));
check("每日信号卡片按状态展示草稿", await evalJs(cdp, "document.querySelector('#pushCardSignals').textContent.includes('草稿')"));
check("每日信号卡片含方向", await evalJs(cdp, "document.querySelector('#pushCardSignals').textContent.includes('半导体')"));
await shot(cdp, "08_signals_top_card.png", false);

// 卡片打开详情，且走同一 payload（缓存命中，无二次请求差异）
await evalJs(cdp, "document.querySelector('#pushCardSignals [data-push-open]').click()");
await waitFor(cdp, "document.querySelectorAll('.push-dir-card').length > 0 && document.querySelector('#tab-push').classList.contains('active')");
check("卡片「查看详情」联动推送 Tab", await evalJs(cdp,
  "document.querySelector('#tab-push').classList.contains('active') && document.querySelectorAll('.push-dir-card').length === 1 && document.querySelector('#pushDetail').textContent.includes('该推送为草稿')"));

// 响应式：1024 宽不溢出
await cdp.send("Emulation.setDeviceMetricsOverride", { width: 1024, height: 900, deviceScaleFactor: 1, mobile: false });
await sleep(400);
check("1024 宽：无横向溢出", await evalJs(cdp, "document.documentElement.scrollWidth <= 1024 + 2"),
  await evalJs(cdp, "document.documentElement.scrollWidth"));
await shot(cdp, "09_push_responsive_1024.png", false);
await cdp.send("Emulation.setDeviceMetricsOverride", { width: 1600, height: 1000, deviceScaleFactor: 1, mobile: false });

const failed = results.filter(r => !r.pass);
fs.writeFileSync("/workspace/work/selftest-result.json", JSON.stringify({ total: results.length, failed: failed.length, results }, null, 2));
console.log(`\nTOTAL ${results.length}  FAILED ${failed.length}`);
chrome.kill();
process.exit(failed.length ? 1 : 0);
