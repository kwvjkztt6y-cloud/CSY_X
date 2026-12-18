/* A股选股与个股分析 —— 原生前端 */
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => Array.from(el.querySelectorAll(s));
const RECENT_KEY = "ashare_recent_stocks";
const state = {
  conditions: {}, defaults: {}, condMeta: [], industries: [], industrySel: new Set(),
  strategies: [], page: 1, pageSize: 20, sortBy: "hits", sortDir: "desc",
  lastScreener: null, stock: null, period: "daily", valMetric: "pe",
  charts: {}, signalDate: "", signalStrategy: "",
  tactics: [], tacticsSel: new Set(), tacticParams: {}, selectedTactic: null,
  tacticsSaved: new Set(), onlyPicked: false, tacticsLoaded: false,
  mk: null, boards: [], boardSort: "pct_chg", boardSel: null,
  ffKind: "industry", ffPeriod: "即时", ff: null,
  holdings: null,
  recentStocks: loadRecentStocks(),
  drawer: { open: false, origin: null, snapshot: null, historyPushed: false },
  quote: null, dailyAsOf: "",
};

function fmt(v, digits = 2, suffix = "") {
  if (v === null || v === undefined || v === "" || Number.isNaN(Number(v))) return "--";
  const n = Number(v);
  return n.toLocaleString("zh-CN", { minimumFractionDigits: digits, maximumFractionDigits: digits }) + suffix;
}
function fmtMoney(v) {
  if (v === null || v === undefined) return "--";
  const n = Number(v);
  if (Math.abs(n) >= 1e8) return (n / 1e8).toFixed(2) + "亿";
  if (Math.abs(n) >= 1e4) return (n / 1e4).toFixed(0) + "万";
  return n.toFixed(0);
}
function pctClass(v) { return v > 0 ? "up" : (v < 0 ? "down" : ""); }
const WEEK_CN = ["日", "一", "二", "三", "四", "五", "六"];
function dayLabel(d) {
  if (!d) return "--";
  const dt = new Date(d + "T00:00:00");
  return `${d}（周${WEEK_CN[dt.getDay()]}）`;
}
function dayShort(d) { return d ? d.slice(5) : "--"; }
function localDayStr(dt = new Date()) {
  const m = String(dt.getMonth() + 1).padStart(2, "0");
  const d = String(dt.getDate()).padStart(2, "0");
  return `${dt.getFullYear()}-${m}-${d}`;
}
function pushMsgDay(msg) {
  const p = (msg && msg.payload) || {};
  return String(p.trade_date || (msg && msg.trade_date)
    || (msg && msg.generated_at) || p.generated_at || "").slice(0, 10);
}

/* ================= 行情 / 日线 双时间口径（契约 v1.6.0 §2） ================= */
const QUOTE_SESSIONS = ["midday", "close", "prev_close"];
const QUOTE_SESSION_LABEL = { midday: "盘中", close: "收盘", prev_close: "上一交易日收盘" };
const QUOTE_REASON_TEXT = {
  MIDDAY_INCOMPLETE: "当日盘中快照覆盖率不足 95%，页面不切换盘中数据",
  MIDDAY_MISSING: "当日无盘中快照（任务未运行或失败），页面不切换盘中数据",
  POOL_MISSING: "当前盘中涨停池缺失，实时行情区涨跌停家数按「暂缺」展示（已发布推送仍按生成时快照，不受影响）",
  INDEX_MISSING: "指数数据缺失，指数区按「暂缺」展示",
  NO_TRADING_DAY: "今日非交易日，行情沿用上一交易日收盘",
};
function normalizeQuote(raw) {
  if (!raw || typeof raw !== "object") return null;
  const rawSession = String(raw.session || "");
  // 契约 Q6：未知 session 前向兼容，一律按 prev_close 渲染，不报错
  const session = QUOTE_SESSIONS.includes(rawSession) ? rawSession : "prev_close";
  let coverage = null;
  if (raw.coverage !== null && raw.coverage !== undefined && raw.coverage !== "") {
    const c = Number(raw.coverage);
    coverage = Number.isFinite(c) ? c : null; // 契约：coverage 缺失不得写 0
  }
  return {
    session, coverage,
    as_of: String(raw.as_of || "").trim(),
    date: String(raw.date || "").trim(),
    source: String(raw.source || "none"),
    degraded: raw.degraded === true,
    reason: raw.reason ? String(raw.reason) : null,
  };
}
function quoteClock(q) {
  const t = (q && q.as_of) || "";
  return t.length >= 16 ? t.slice(11, 16) : "";
}
function quoteTimeText(q) {
  if (!q) return "";
  if (q.session === "midday" || q.session === "close") return quoteClock(q) || "--:--";
  return `${q.date ? q.date.slice(5) : "--"} 收盘`;
}
function quoteTimeFull(q) {
  if (!q) return "--";
  if (q.session === "prev_close") return `${q.date ? q.date.slice(5) : "--"} 收盘`;
  return `${q.date ? q.date.slice(5) : "--"} ${quoteClock(q) || "--:--"}`;
}
function quoteSessionShort(q) {
  if (!q) return "快照";
  return q.session === "midday" ? "盘中" : (q.session === "close" ? "收盘" : "上一交易日收盘");
}
function applyQuote(res) {
  let changed = false;
  if (res && res.quote) { state.quote = normalizeQuote(res.quote); changed = true; }
  const dailyAsOf = res && res.daily && res.daily.as_of;
  if (dailyAsOf && String(dailyAsOf) !== state.dailyAsOf) { state.dailyAsOf = String(dailyAsOf); changed = true; }
  // quote 缺失时保持原样，沿用既有「日线截至」文案，不报错
  if (changed) { renderTimeBar(); renderQuoteBanner(); }
  return state.quote;
}
function renderTimeBar() {
  const el = $("#pillDate");
  if (!el) return;
  const q = state.quote;
  const daily = state.dailyAsOf || "";
  if (!q) {
    el.classList.remove("dual");
    el.innerHTML = "日线截至 <b>" + escHtml(daily || "--") + "</b>";
    el.removeAttribute("title");
    return;
  }
  const badge = q.session === "midday" ? '<span class="qt-badge warn">盘中</span>'
    : (q.session === "close" ? '<span class="qt-badge">收盘</span>' : '<span class="qt-badge">上一交易日</span>');
  const dailyText = daily ? dayShort(daily) : "--";
  el.classList.add("dual");
  el.innerHTML = `<span class="qt-block">行情 <b>${escHtml(quoteTimeText(q))}</b> ${badge}</span>`
    + `<span class="qt-sep">｜</span>`
    + `<span class="qt-block">日线 <b>${escHtml(dailyText)}</b></span>`;
  el.title = `行情口径 ${QUOTE_SESSION_LABEL[q.session]}（as_of ${q.as_of || "-"}，source ${q.source}，`
    + `coverage ${q.coverage === null ? "缺失" : q.coverage + "%"}）｜ 日线最后交易日 ${daily || "-"}`;
}
function quoteBannerRelevant() {
  // 降级横幅只对受行情快照影响的页面有意义；持仓/选股/个股等页面不显示，避免误以为自己的数据也降级
  const tab = document.querySelector(".tab.active");
  const name = tab ? tab.dataset.tab : "";
  return name === "today" || name === "premarket" || name === "push";
}
function renderQuoteBanner() {
  const el = $("#quoteBanner");
  if (!el) return;
  if (!quoteBannerRelevant()) {
    el.classList.add("hidden");
    return;
  }
  const q = state.quote;
  if (!q || (!q.degraded && !q.reason)) {
    el.classList.add("hidden");
    el.innerHTML = "";
    return;
  }
  const parts = [QUOTE_REASON_TEXT[q.reason] || (q.reason ? `行情降级（${q.reason}）` : "行情降级")];
  if (q.coverage !== null && q.session !== "midday") {
    parts.push(`当前覆盖率 ${q.coverage.toFixed(1)}%（切换门槛 95%）`);
  }
  if (q.session === "prev_close" && state.dailyAsOf) parts.push(`页面仍为 ${state.dailyAsOf} 日线口径`);
  parts.push("K 线 / 均线 / 战法信号 / A·B 档始终为日线口径");
  el.innerHTML = `<b>降级提示</b><span>${escHtml(parts.join("；"))}</span>`;
  el.classList.remove("hidden");
}
function countText(v) { return (v === null || v === undefined) ? "暂缺" : v; }
let toastTimer = null;
function toast(msg, err = false) {
  const el = $("#toast");
  if (toastTimer) clearTimeout(toastTimer);
  el.textContent = msg;
  el.className = "toast" + (err ? " err" : "");
  toastTimer = setTimeout(() => el.classList.add("hidden"), 3200);
}
const AUTH_TOKEN_KEY = "ashare_token";
let authPromptPromise = null;

function authToken() {
  try { return (localStorage.getItem(AUTH_TOKEN_KEY) || "").trim(); } catch (e) { return ""; }
}
function clearAuthToken() {
  try { localStorage.removeItem(AUTH_TOKEN_KEY); } catch (e) {}
}
function authHeaders(headers) {
  const h = Object.assign({}, headers || {});
  const token = authToken();
  if (!token) return h;
  const hasAuth = Object.keys(h).some(k => k.toLowerCase() === "authorization");
  if (!hasAuth) h.Authorization = "Bearer " + token;
  return h;
}
async function authErrorCode(res) {
  if (res.status !== 401) return "";
  try { const j = await res.clone().json(); return (j && j.code) || ""; } catch (e) { return ""; }
}
function promptAuthToken() {
  if (authPromptPromise) return authPromptPromise;
  authPromptPromise = new Promise(resolve => {
    let modal = $("#authModal");
    if (!modal) {
      modal = document.createElement("div");
      modal.id = "authModal";
      modal.className = "auth-modal hidden";
      modal.innerHTML = `<div class="auth-dialog">
        <h3>需要访问令牌</h3>
        <p>服务端已启用鉴权，请输入访问令牌。令牌仅保存在本机 localStorage。</p>
        <input id="authTokenInput" type="password" autocomplete="off" placeholder="访问令牌">
        <div class="auth-actions">
          <button class="btn tiny ghost" id="authTokenCancel">取消</button>
          <button class="btn tiny" id="authTokenOk">确定</button>
        </div>
      </div>`;
      document.body.appendChild(modal);
    }
    const input = $("#authTokenInput");
    const finish = value => {
      modal.classList.add("hidden");
      input.value = "";
      authPromptPromise = null;
      resolve((value || "").trim());
    };
    $("#authTokenOk").onclick = () => finish(input.value);
    $("#authTokenCancel").onclick = () => finish("");
    input.onkeydown = e => {
      if (e.key === "Enter") finish(input.value);
      else if (e.key === "Escape") finish("");
    };
    input.value = "";
    modal.classList.remove("hidden");
    setTimeout(() => input.focus(), 30);
  });
  return authPromptPromise;
}
function authSettingsStateText() {
  return authToken() ? "已设置 · ••••••••" : "未设置";
}
function openAuthSettings() {
  let modal = $("#authSettingsModal");
  if (!modal) {
    modal = document.createElement("div");
    modal.id = "authSettingsModal";
    modal.className = "auth-modal hidden";
    modal.innerHTML = `<div class="auth-dialog">
      <h3>访问令牌</h3>
      <p>用于服务端 ASHARE_AUTH=write/all。令牌仅保存在本机 localStorage，不回显明文。</p>
      <div class="auth-status">当前状态：<b id="authSettingsState"></b></div>
      <input id="authSettingsInput" type="password" autocomplete="off" placeholder="输入新的访问令牌">
      <div class="auth-actions">
        <button class="btn tiny ghost" id="authSettingsClear">清除</button>
        <button class="btn tiny ghost" id="authSettingsCancel">取消</button>
        <button class="btn tiny" id="authSettingsSave">保存</button>
      </div>
    </div>`;
    document.body.appendChild(modal);
    const input = $("#authSettingsInput");
    const close = () => { modal.classList.add("hidden"); input.value = ""; };
    const save = () => {
      const token = input.value.trim();
      if (!token) { toast("请输入访问令牌", true); return; }
      try { localStorage.setItem(AUTH_TOKEN_KEY, token); } catch (e) {}
      input.value = "";
      $("#authSettingsState").textContent = authSettingsStateText();
      toast("访问令牌已保存");
      close();
    };
    $("#authSettingsSave").onclick = save;
    $("#authSettingsClear").onclick = () => {
      clearAuthToken();
      input.value = "";
      $("#authSettingsState").textContent = authSettingsStateText();
      toast("访问令牌已清除");
      close();
    };
    $("#authSettingsCancel").onclick = close;
    input.onkeydown = e => {
      if (e.key === "Enter") save();
      else if (e.key === "Escape") close();
    };
  }
  $("#authSettingsState").textContent = authSettingsStateText();
  $("#authSettingsInput").value = "";
  modal.classList.remove("hidden");
  setTimeout(() => $("#authSettingsInput").focus(), 30);
}
$("#btnAuthSettings").addEventListener("click", openAuthSettings);
async function fetchWithAuth(url, opts = {}) {
  const init = Object.assign({}, opts, { headers: authHeaders(opts.headers) });
  const res = await fetch(url, init);
  if (res.status !== 401) return res;
  if ((await authErrorCode(res)) === "AUTH_INVALID") clearAuthToken();
  const token = await promptAuthToken();
  if (!token) return res;
  try { localStorage.setItem(AUTH_TOKEN_KEY, token); } catch (e) {}
  const retry = await fetch(url, Object.assign({}, opts, { headers: authHeaders(opts.headers) }));
  if ((await authErrorCode(retry)) === "AUTH_INVALID") clearAuthToken();
  return retry;
}
async function apiResult(url, opts = {}) {
  const res = await fetchWithAuth(url, Object.assign({ headers: { "Content-Type": "application/json" } }, opts));
  let data = null;
  try { data = await res.json(); } catch (e) { data = null; }
  return { res, status: res.status, ok: res.ok, data };
}
async function api(url, opts = {}) {
  const r = await apiResult(url, opts);
  if (!r.ok) {
    const d = (r.data && typeof r.data === "object") ? r.data : {};
    const err = new Error(d.detail || (r.status + " " + r.res.statusText));
    err.status = r.status;
    err.code = d.code || "";
    err.field = d.field || "";
    err.detail = d.detail || "";
    throw err;
  }
  return r.data;
}
function post(url, body) {
  return api(url, { method: "POST", body: JSON.stringify(body || {}) });
}
function download(url, opts) {
  fetchWithAuth(url, opts).then(async r => {
    if (!r.ok) throw new Error("导出失败 " + r.status);
    const blob = await r.blob();
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = (r.headers.get("Content-Disposition") || "").match(/filename\*=UTF-8''(.+)/)?.[1]
      ? decodeURIComponent((r.headers.get("Content-Disposition")).match(/filename\*=UTF-8''(.+)/)[1])
      : "export.xlsx";
    a.click();
    URL.revokeObjectURL(a.href);
  }).catch(e => toast(e.message, true));
}

/* ================= 顶部状态 ================= */
async function loadStatus() {
  try {
    const s = await api("/api/status");
    window.__status = s;
    if (!state.dailyAsOf) state.dailyAsOf = (s.daily && s.daily.as_of) || s.data_date || "";
    applyQuote(s);
    renderTimeBar();
    $("#pillCount").innerHTML = "股票 <b>" + (s.counts.snapshot || s.counts.stocks || 0) + "</b> 只";
    $("#footerSources").textContent = "数据来源：" + s.sources.join("；") + "。";
    if (s.last_scan_at) {
      $("#signalMeta").textContent = "上次扫描：" + s.last_scan_at + "（数据日期 " + (s.last_scan_date || "-") + "）";
    }
    return s;
  } catch (e) { console.warn(e); renderTimeBar(); }
}

$("#btnRefresh").addEventListener("click", async () => {
  const btn = $("#btnRefresh");
  btn.disabled = true;
  try {
    const r = await post("/api/refresh", { full: false });
    toast(r.message);
    pollRefresh();
  } catch (e) { toast(e.message, true); btn.disabled = false; }
});

function pollRefresh() {
  const el = $("#refreshProgress");
  const timer = setInterval(async () => {
    try {
      const p = await api("/api/refresh/progress");
      if (p.running) {
        el.textContent = p.message + (p.total ? " " + p.done + "/" + p.total : "")
          + (p.eta_sec ? " 预计剩余 " + Math.ceil(p.eta_sec / 60) + " 分钟" : "");
      } else {
        el.textContent = p.message || "";
        clearInterval(timer);
        $("#btnRefresh").disabled = false;
        loadStatus();
        setTimeout(() => el.textContent = "", 6000);
      }
    } catch (e) { clearInterval(timer); $("#btnRefresh").disabled = false; }
  }, 1500);
}

/* ================= 页签 ================= */
const tabScrollTops = new Map();
let activeTabName = "";
function syncStickyOffsets() {
  // 顶栏在窄屏会换行变高，页签 sticky 偏移必须跟随真实高度，否则页签会被顶栏盖住
  const tb = document.querySelector(".topbar");
  if (!tb) return;
  const h = Math.round(tb.getBoundingClientRect().height);
  if (h > 0) document.documentElement.style.setProperty("--topbar-h", h + "px");
}
window.addEventListener("resize", syncStickyOffsets);
window.addEventListener("load", syncStickyOffsets);
if (window.ResizeObserver) {
  const tb = document.querySelector(".topbar");
  if (tb) new ResizeObserver(syncStickyOffsets).observe(tb);
}
function restoreTabScroll(name, y) {
  let tries = 0;
  const apply = () => {
    if (activeTabName !== name) return;
    window.scrollTo(0, y);
    if (tries++ < 2) setTimeout(apply, 120);
  };
  requestAnimationFrame(apply);
}
function activateTab(name) {
  const tab = document.querySelector(`.tab[data-tab="${name}"]`);
  if (!tab) return false;
  const prev = activeTabName || (document.querySelector(".tab.active")?.dataset.tab || "");
  const changed = !!prev && prev !== name;
  if (changed) tabScrollTops.set(prev, window.scrollY);
  $$(".tab").forEach(x => x.classList.remove("active"));
  $$(".page").forEach(x => x.classList.remove("active"));
  tab.classList.add("active");
  const page = $("#tab-" + name);
  if (page) page.classList.add("active");
  activeTabName = name;
  syncStickyOffsets();
  renderQuoteBanner();
  if (changed) {
    const y = tabScrollTops.get(name) || 0;
    restoreTabScroll(name, y);
  }
  if (name === "signals") { loadSignals(); loadPushCard("postmarket"); }
  if (name === "premarket") { loadPremarket(); loadPushCard("premarket"); }
  if (name === "push") loadPush();
  if (name === "holdings") loadHoldings();
  if (name === "today") loadToday();
  if (name === "stock" || name === "screener") {
    Object.values(state.charts).forEach(c => c && c.resize());
  }
  return true;
}
$$(".tab").forEach(t => t.addEventListener("click", () => activateTab(t.dataset.tab)));
document.addEventListener("click", e => {
  const go = e.target.closest("[data-goto-tab]");
  if (!go) return;
  e.preventDefault();
  activateTab(go.dataset.gotoTab);
});

/* ================= 盘前热点 ================= */
const RATING_CLASS = { "冰点": "r-ice", "退潮": "r-fade", "分歧": "r-diverge", "修复": "r-repair", "亢奋": "r-hot" };

async function loadPremarket(force = false) {
  try {
    const q = force ? "?force=1" : "";
    const [s, b, f] = await Promise.all([
      api("/api/market/sentiment" + q), api("/api/market/boards" + q),
      api(`/api/market/fundflow?kind=${state.ffKind}&period=${encodeURIComponent(state.ffPeriod)}${force ? "&force=1" : ""}`),
    ]);
    state.mk = s; state.boards = b.boards || []; state.ff = f;
    applyQuote(s.quote ? s : b);
    const cal = [];
    if (b.today_caliber) cal.push(`当日涨跌 = ${b.today_caliber === "midday" ? "11:32 盘中快照" : "收盘快照"}`);
    if (b.history_caliber) cal.push(`5/10 日涨幅 = ${b.history_caliber}`);
    state.boardCaliber = (cal.length ? cal.join("；") + "。" : "")
      + `板块数据基准 ${b.as_of || "-"} 收盘（涨跌与资金净额用当日快照，5/10 日涨幅用日线）。` +
      (b.caliber || "");
    renderSentiment(s); renderBoards(); renderFundflow();
    if (!state.boardSel && state.boards.length) showBoard(state.boards[0].name);
  } catch (e) { toast("盘前数据加载失败：" + e.message, true); }
}

function statBox(label, value, extra = "") {
  return `<span class="stat">${label}<b>${value}</b>${extra ? `<span class="muted small">${extra}</span>` : ""}</span>`;
}

function renderSentiment(s) {
  const L = s.limits || {}, B = s.breadth || {}, R = s.review || {}, Bk = L.breakdown || {};
  const d = s.date || "", p = s.prev_date || "", ds = dayShort(d), ps = dayShort(p);
  const q = normalizeQuote(s.quote) || state.quote;
  const qNote = q ? ` ｜ 行情口径 ${QUOTE_SESSION_LABEL[q.session]}${q.session === "midday" ? "（11:32 盘中统计）" : ""}` : "";
  $("#mkDate").textContent =
    `数据基准日 ${dayLabel(d)} ｜ 跨日对比基准 ${dayLabel(p)} ｜ 统计时点 ${L.stat_time || s.snapshot_at || "-"}${qNote}`;
  const pill = $("#mkRating");
  pill.textContent = s.rating || "--";
  pill.className = "rating-pill " + (RATING_CLASS[s.rating] || "");
  $("#mkIndices").innerHTML = (s.indices || []).map(x =>
    `<span class="stat">${x.name}<b class="${pctClass(x.pct_chg)}">${fmt(x.price)}</b>
      <span class="${pctClass(x.pct_chg)}">${fmt(x.pct_chg, 2, "%")}</span></span>`).join("");
  $("#mkStats").innerHTML = [
    statBox(`${ds} 上涨 / 下跌`, `${B.up ?? "-"} / ${B.down ?? "-"}`, `上涨占比 ${B.up_ratio ?? "-"}%`),
    statBox(`${ds} 涨停 / 跌停`, `${countText(L.zt)} / ${countText(L.dt)}`,
      `含 ST；东财池原值 ${countText(Bk.zt?.pool)} / ${countText(Bk.dt?.pool)}`),
    statBox(`${ds} 炸板 / 炸板率`, `${countText(L.zb)} / ${L.break_rate === null || L.break_rate === undefined ? "暂缺" : L.break_rate + "%"}`, "炸板率=炸板/(涨停+炸板)"),
    statBox(`${ds} 连板高度`, L.max_board === null || L.max_board === undefined ? "暂缺" : `${L.max_board} 板`, "最高连板"),
    statBox(`${ds} 封板资金`, fmt(L.seal_yi, 1, " 亿"), "涨停池口径"),
    statBox(`${ps} 涨停股在 ${ds} 均涨`, fmt(R.yesterday_zt_avg_pct, 2, "%"),
      `${ps} 涨停股 ${ds} 红盘率 ${R.yesterday_zt_red_rate ?? "-"}%`),
    statBox(`${ps}→${ds} 晋级率`, fmt(R.promote_rate, 1, "%"), `${ps} 涨停股 ${ds} 再涨停占比`),
    statBox(`${ds} 全市场成交额`, fmt(B.amount_yi, 0, " 亿"), "快照合计"),
    statBox(`${ds} 个股资金净额`, fmt(s.net_inflow_yi, 1, " 亿"), "同花顺全口径"),
  ].join("");
  $("#mkAdvice").innerHTML = `<b>${s.rating}</b>：${s.advice || ""}`;
  const dist = L.board_dist || {};
  $("#mkBoardDist").innerHTML = Object.entries(dist).map(([k, v]) =>
    `<div>${k}<b>${v}</b></div>`).join("");
  const ztMissing = L.zt === null || L.zt === undefined;
  const bd = ztMissing
    ? "涨停池缺失（null）：涨停家数与涨停构成不写 0，统一按「暂缺」展示；"
    : `涨停构成：快照 ${Bk.zt?.snapshot ?? "-"} 家 + 池内补充 ${Bk.zt?.pool_only ?? 0} 家 = ${Bk.zt?.total ?? "-"} 家`
      + `（其中 ST ${Bk.zt?.st ?? 0} 家、东财池未收录 ${Bk.zt?.not_in_pool ?? 0} 家）；`
    + `跌停构成：快照 ${Bk.dt?.snapshot ?? "-"} 家（其中 ST ${Bk.dt?.st ?? 0} 家，东财跌停池只收录 ${countText(Bk.dt?.pool)} 家非 ST）；`
    + `炸板构成：快照 ${Bk.zb?.snapshot ?? "-"} 家 / 东财池 ${countText(Bk.zb?.pool)} 家，合并 ${Bk.zb?.total ?? "-"} 家`
    + `（炸板 = 盘中最高价触及涨停价但收盘未封，含只触及未封板的个股，故多于东财炸板池）。`;
  $("#mkRatingNote").innerHTML =
    `${s.rating_rules || ""}<br>${L.method || s.caliber || ""}<br>${bd}<br>`
    + `日期对应：行情快照 ${s.snapshot_at || "-"}（对应 ${d} 收盘）；涨停池 ${d}；`
    + `个股资金净额抓取 ${s.fundflow_at || "-"}；跨日对比 = ${p} 涨停池 × ${d} 快照。`;
  $("#limitCountHint").textContent =
    `涨停 ${countText(L.zt)} / 跌停 ${countText(L.dt)} / 炸板 ${countText(L.zb)}，点开可逐只核对`;
  renderReview(s);
}

function renderReview(s) {
  const R = s.review || {};
  const d = s.date || "", p = s.prev_date || "", ds = dayShort(d), ps = dayShort(p);
  $("#yzTitle").textContent = `${p} 涨停股在 ${d} 的表现`;
  $("#ysTitle").textContent = `${p} 信号在 ${d} 的表现（战法复盘）`;
  $("#yzThBoards").textContent = `${ps} 板数`;
  $("#yzThPct").textContent = `${ds} 涨跌幅`;
  $("#yzThPromote").textContent = `${ds} 是否晋级`;
  $("#ysThPct").textContent = `${ds} 平均涨跌`;
  $("#ysThWin").textContent = `${ds} 红盘率`;
  $("#yzMeta").textContent =
    `${ps} 涨停 ${R.yesterday_zt_count ?? 0} 只 → ${ds} 均涨 ${fmt(R.yesterday_zt_avg_pct, 2, "%")} ｜ 晋级率 ${fmt(R.promote_rate, 1, "%")}`;
  $("#yzNote").textContent =
    `「${ps} 板数」= ${ps} 涨停池里的连续涨停数；「${ds} 涨跌幅」= 同批个股在 ${ds} 收盘涨跌幅；`
    + `「晋级」= ${ds} 再次涨停。用于判断 ${ps}→${ds} 的接力情绪，不代表买卖建议。`;
  $("#ysNote").textContent =
    `统计对象为 ${ps} 落库的信号，表现取 ${ds} 收盘快照涨跌幅；仅衡量信号次日是否有效，不含交易成本。`;
  const rows = R.yesterday_zt || [];
  $("#yzTable tbody").innerHTML = rows.length ? rows.map(x => `<tr>
      <td><a class="code-link" data-code="${x.code}">${x.code}</a></td>
      <td>${x.name || ""}</td>
      <td class="mono">${x.boards || 1}</td>
      <td class="mono ${pctClass(x.today_pct)}">${fmt(x.today_pct, 2, "%")}</td>
      <td>${x.promoted ? '<span class="tag ok">晋级</span>' : '<span class="tag">未晋级</span>'}</td>
    </tr>`).join("") : `<tr><td colspan="5" class="empty">无 ${ps} 涨停记录</td></tr>`;
  const ys = R.yesterday_signals || [];
  $("#ysMeta").textContent = ys.length
    ? `${ps} 共 ${ys.length} 个战法/策略有信号，表现按 ${ds} 快照统计` : `${ps} 无信号记录`;
  $("#ysTable tbody").innerHTML = ys.length ? ys.map(x => `<tr>
      <td>${(state.tactics.find(t => t.id === x.strategy) || {}).name || x.strategy}</td>
      <td class="mono">${x.count}</td>
      <td class="mono ${pctClass(x.avg_pct)}">${fmt(x.avg_pct, 2, "%")}</td>
      <td class="mono">${fmt(x.win_rate, 1, "%")}</td>
    </tr>`).join("") : `<tr><td colspan="4" class="empty">${ps} 无信号</td></tr>`;
}

function renderBoards() {
  const sortKey = state.boardSort;
  const rows = [...state.boards].sort((a, b) => {
    const av = a[sortKey] === null || a[sortKey] === undefined ? -9999 : a[sortKey];
    const bv = b[sortKey] === null || b[sortKey] === undefined ? -9999 : b[sortKey];
    return bv - av;
  });
  const body = $("#boardTable tbody");
  if (!rows.length) { body.innerHTML = `<tr><td colspan="10" class="empty">无板块数据</td></tr>`; return; }
  body.innerHTML = rows.map(b => `<tr class="board-row ${state.boardSel === b.name ? "active" : ""}" data-board="${b.name}">
      <td>${b.name}</td>
      <td class="mono ${pctClass(b.pct_chg)}">${fmt(b.pct_chg, 2, "%")}</td>
      <td class="mono ${pctClass(b.pct_5d)}">${fmt(b.pct_5d, 2, "%")}</td>
      <td class="mono ${pctClass(b.pct_10d)}">${fmt(b.pct_10d, 2, "%")}</td>
      <td class="mono">${b.streak ? b.streak + " 天" : "--"}</td>
      <td class="mono"><span class="up">${b.up}</span> / <span class="down">${b.down}</span></td>
      <td class="mono">${countText(b.limit_up)}</td>
      <td class="mono">${fmt(b.amount_yi, 0)}</td>
      <td class="mono ${pctClass(b.net_yi)}">${fmt(b.net_yi, 1)}</td>
      <td>${b.leader ? `<a class="code-link" data-code="${b.leader.code}">${b.leader.name}</a>
        <span class="${pctClass(b.leader.pct_chg)}">${fmt(b.leader.pct_chg, 1, "%")}</span>` : "--"}</td>
    </tr>`).join("");
  $$("#boardTable tbody tr.board-row").forEach(tr =>
    tr.addEventListener("click", () => showBoard(tr.dataset.board)));
  $("#boardCaliber").textContent = state.boardCaliber || "";
}

async function showBoard(name) {
  state.boardSel = name;
  $$("#boardTable tbody tr.board-row").forEach(tr =>
    tr.classList.toggle("active", tr.dataset.board === name));
  const box = $("#boardDetail");
  box.innerHTML = `<div class="empty">加载 ${name} 成分股…</div>`;
  try {
    const d = await api(`/api/market/boards/${encodeURIComponent(name)}`);
    const b = d.board || {};
    const dist = { "涨停": 0, "涨>5%": 0, "涨0~5%": 0, "跌0~5%": 0, "跌>5%": 0, "跌停": 0 };
    (d.members || []).forEach(m => {
      if (m.is_limit_up) dist["涨停"] += 1;
      else if (m.is_limit_down) dist["跌停"] += 1;
      else if (m.pct_chg > 5) dist["涨>5%"] += 1;
      else if (m.pct_chg > 0) dist["涨0~5%"] += 1;
      else if (m.pct_chg > -5) dist["跌0~5%"] += 1;
      else dist["跌>5%"] += 1;
    });
    box.innerHTML = `
      <div class="bd-head">
        <h3>${name}</h3>
        <span class="tag">成分 ${b.count || 0} 只</span>
        <span class="tag ${b.pct_chg > 0 ? "" : "s2"}">今日 ${fmt(b.pct_chg, 2, "%")}</span>
        <span class="muted small">数据日期 ${dayLabel(d.as_of)}（收盘 + 快照）</span>
      </div>
      <div class="cap-dist">${Object.entries(dist).map(([k, v]) => `<div>${k}<b>${v}</b></div>`).join("")}</div>
      <div class="bd-stats" style="margin-top:8px">
        ${statBox("5 日", fmt(b.pct_5d, 2, "%"))}${statBox("10 日", fmt(b.pct_10d, 2, "%"))}
        ${statBox("连续走强", (b.streak || 0) + " 天")}${statBox("资金净额", fmt(b.net_yi, 1, " 亿"))}
      </div>
      <div class="table-wrap" style="max-height:460px">
        <table class="data-table compact">
          <thead><tr><th>代码</th><th>名称</th><th>现价</th><th>今日涨跌</th><th>成交额(亿)</th>
            <th>资金净额(亿)</th><th>换手%</th><th>标记</th></tr></thead>
          <tbody>${(d.members || []).map(m => `<tr>
            <td><a class="code-link" data-code="${m.code}">${m.code}</a></td>
            <td>${m.name || ""}</td>
            <td class="mono">${fmt(m.price)}</td>
            <td class="mono ${pctClass(m.pct_chg)}">${fmt(m.pct_chg, 2, "%")}</td>
            <td class="mono">${fmt(m.amount_yi, 2)}</td>
            <td class="mono ${pctClass(m.net_yi)}">${fmt(m.net_yi, 2)}</td>
            <td class="mono">${fmt(m.turnover, 2)}</td>
            <td>${m.is_limit_up ? '<span class="tag ok">涨停</span>' : (m.is_limit_down ? '<span class="tag bad">跌停</span>' : "")}</td>
          </tr>`).join("")}</tbody>
        </table>
      </div>
      <div class="note">${d.caliber || ""}；点击代码可跳转个股分析。</div>`;
  } catch (e) {
    box.innerHTML = `<div class="empty">${e.message}</div>`;
  }
}

function renderFundflow() {
  const f = state.ff || {};
  const rows = f.rows || [];
  $("#ffCaliber").textContent = f.caliber || (f.error ? "接口失败：" + f.error : "");
  const onlyDiverge = $("#ffOnlyDiverge").checked;
  const list = onlyDiverge ? rows.filter(x => x.consistency === "背离") : rows;
  $("#ffMeta").textContent = `${rows.length} 个板块 ｜ ${state.ffPeriod === "即时"
    ? `今日（${state.mk?.date || "-"} 收盘/最新）`
    : `近 ${state.ffPeriod.replace("日排行", "")} 日（截至 ${state.mk?.date || "-"}）`} ｜ 抓取 ${f.updated || "-"}`;
  const fmtRow = x => `<div class="ff-item">
      <span class="nm">${x.name}</span>
      <span class="val ${pctClass(x.net)}">${fmt(x.net, 2, " 亿")}</span>
    </div>`;
  $("#ffIn").innerHTML = (f.inflow_top || []).map(fmtRow).join("") || `<div class="empty">无数据</div>`;
  $("#ffOut").innerHTML = (f.outflow_top || []).map(fmtRow).join("") || `<div class="empty">无数据</div>`;
  const body = $("#ffTable tbody");
  body.innerHTML = list.length ? list.map(x => `<tr>
      <td>${x.name}</td>
      <td class="mono ${pctClass(x.pct_chg)}">${fmt(x.pct_chg, 2, "%")}</td>
      <td class="mono ${pctClass(x.net)}">${fmt(x.net, 2)}</td>
      <td class="mono">${fmt(x.inflow, 2)}</td>
      <td class="mono">${fmt(x.outflow, 2)}</td>
      <td class="mono">${x.companies ?? "--"}</td>
      <td>${x.leader || "--"}${x.leader_pct !== null && x.leader_pct !== undefined ? ` <span class="${pctClass(x.leader_pct)}">${fmt(x.leader_pct, 1, "%")}</span>` : ""}</td>
      <td><span class="tag ${x.consistency === "背离" ? "bad" : (x.consistency === "同向" ? "ok" : "")}">${x.consistency || "--"}</span></td>
    </tr>`).join("") : `<tr><td colspan="8" class="empty">无数据</td></tr>`;
}

$("#mkBoardSort").addEventListener("change", e => { state.boardSort = e.target.value; renderBoards(); });
$("#btnMkReload").addEventListener("click", () => { loadPremarket(true); toast("已强制刷新盘前数据"); });
$("#btnLimitList").addEventListener("click", async () => {
  const box = $("#limitList");
  if (!box.classList.contains("hidden")) { box.classList.add("hidden"); return; }
  try {
    const d = await api("/api/market/limits");
    applyQuote(d);
    const rows = [...(d.up || []), ...(d.dn || []), ...(d.zb || [])];
    $("#limitTable tbody").innerHTML = rows.map(x => {
      const cls = x.type === "涨停" ? "ok" : (x.type === "跌停" ? "bad" : "warn");
      return `<tr>
        <td><span class="tag ${cls}">${x.type}</span></td>
        <td><a class="code-link" data-code="${x.code}">${x.code}</a></td>
        <td>${x.name || ""}</td>
        <td class="mono ${pctClass(x.pct_chg)}">${fmt(x.pct_chg, 2, "%")}</td>
        <td class="mono">${x.type === "涨停" ? (x.boards || 1) : "--"}</td>
        <td class="mono">${x.seal_yi === null || x.seal_yi === undefined ? "--" : fmt(x.seal_yi, 2)}</td>
        <td class="mono">${x.last_seal ? String(x.last_seal).replace(/(\d{2})(\d{2})(\d{2})/, "$1:$2:$3") : "--"}</td>
        <td class="muted small">${x.source || ""}</td>
      </tr>`;
    }).join("") || `<tr><td colspan="8" class="empty">无数据</td></tr>`;
    box.classList.remove("hidden");
    box.scrollIntoView({ block: "nearest" });
  } catch (e) { toast(e.message, true); }
});
$("#btnBoardExport").addEventListener("click", () => download("/api/market/boards/export"));
$("#ffKindSeg").addEventListener("click", e => {
  const b = e.target.closest("button"); if (!b) return;
  $$("#ffKindSeg button").forEach(x => x.classList.remove("active"));
  b.classList.add("active");
  state.ffKind = b.dataset.kind;
  api(`/api/market/fundflow?kind=${state.ffKind}&period=${encodeURIComponent(state.ffPeriod)}`)
    .then(f => { state.ff = f; renderFundflow(); }).catch(err => toast(err.message, true));
});
$("#ffPeriod").innerHTML = [["即时", "今日"], ["3日排行", "近 3 日"], ["5日排行", "近 5 日"],
  ["10日排行", "近 10 日"], ["20日排行", "近 20 日"]]
  .map(([v, t]) => `<option value="${v}">${t}</option>`).join("");
$("#ffPeriod").addEventListener("change", e => {
  state.ffPeriod = e.target.value;
  api(`/api/market/fundflow?kind=${state.ffKind}&period=${encodeURIComponent(state.ffPeriod)}`)
    .then(f => { state.ff = f; renderFundflow(); }).catch(err => toast(err.message, true));
});
$("#ffOnlyDiverge").addEventListener("change", renderFundflow);

/* ================= 选股器 ================= */
async function initScreener() {
  const data = await api("/api/conditions");
  state.condMeta = data.conditions;
  state.defaults = data.defaults;
  state.strategyDefs = data.strategies;
  state.conditions = Object.assign({}, data.defaults);
  const groups = {};
  data.conditions.forEach(c => (groups[c.group] = groups[c.group] || []).push(c));
  const wrap = $("#condGroups");
  wrap.innerHTML = "";
  Object.entries(groups).forEach(([g, conds], idx) => {
    const det = document.createElement("details");
    det.open = idx < 3;
    det.innerHTML = `<summary>${g}</summary>`;
    conds.forEach(c => {
      const value = state.conditions[c.id];
      const enabled = value !== undefined && value !== null && !(Array.isArray(value) && value.length === 0);
      const div = document.createElement("div");
      div.className = "cond";
      let control = "";
      if (c.type === "bool") {
        control = `<label class="chk"><input type="checkbox" data-id="${c.id}" ${value ? "checked" : ""}> 启用</label>`;
      } else if (c.type === "num") {
        const choices = c.choices
          ? `<select data-id="${c.id}" ${enabled ? "" : "disabled"}>` +
            `<option value="">--</option>` +
            c.choices.map(x => `<option value="${x}" ${value == x ? "selected" : ""}>${x}</option>`).join("") +
            `</select>`
          : `<input type="number" step="any" data-id="${c.id}" value="${value ?? ""}" ${enabled ? "" : "disabled"}>`;
        control = `<label class="chk"><input type="checkbox" data-enable="${c.id}" ${enabled ? "checked" : ""}> 启用</label>` + choices + (c.unit ? `<span class="unit">${c.unit}</span>` : "");
      } else if (c.type === "list") {
        control = `<div class="ind-box" id="indBox" style="max-height:150px;overflow:auto;border:1px solid #242c37;border-radius:6px;padding:6px;width:100%"></div>`;
      }
      div.innerHTML = `<div class="row"><span class="name">${c.label}</span><span class="ctl">${control}</span></div>
        <div class="caliber">口径：${c.caliber}</div>`;
      det.appendChild(div);
    });
    wrap.appendChild(det);
  });

  // 行业多选
  try {
    const inds = await api("/api/industries");
    state.industries = inds;
    const box = $("#indBox");
    if (box) {
      box.innerHTML = inds.map(i => `<label style="display:block;font-size:11.5px;color:#9fb0c2;padding:2px 0">
        <input type="checkbox" class="ind-chk" value="${i.industry}"> ${i.industry} <span class="muted">(${i.count})</span></label>`).join("");
      box.addEventListener("change", () => {
        state.industrySel = new Set($$(".ind-chk:checked").map(x => x.value));
        state.conditions.industries = Array.from(state.industrySel);
      });
    }
  } catch (e) { console.warn(e); }

  wrap.addEventListener("change", (ev) => {
    const t = ev.target;    if (t.dataset.enable) {
      const id = t.dataset.enable;
      const c = state.condMeta.find(x => x.id === id);
      const input = wrap.querySelector(`[data-id="${id}"]`);
      input.disabled = !t.checked;
      if (!t.checked) {
        state.conditions[id] = null;
      } else {
        state.conditions[id] = c.choices ? c.choices[0] : (input.value !== "" ? Number(input.value) : (c.type === "num" ? c.default : null));
        if (c.choices) input.value = state.conditions[id];
        else if (input.value === "") input.value = c.default ?? "";
      }
    } else if (t.dataset.id) {
      const id = t.dataset.id;
      const c = state.condMeta.find(x => x.id === id);
      if (c.type === "bool") state.conditions[id] = t.checked;
      else if (c.type === "num") state.conditions[id] = t.value === "" ? null : Number(t.value);
    }
  });
  renderScreenerHead();
}

const SCREENER_COLS = [
  ["code", "代码"], ["name", "名称"], ["industry", "行业"], ["price", "现价"],
  ["pct_chg", "涨跌幅"], ["total_mv", "市值(亿)"], ["pe", "PE"], ["pb", "PB"],
  ["hits", "命中条件数"], ["roe", "ROE"], ["revenue_yoy", "营收同比"], ["profit_yoy", "净利同比"],
  ["turnover", "换手率"], ["net_inflow", "资金净额"], ["hit_detail", "关键指标 / 命中条件"],
];
function renderScreenerHead() {
  $("#screenHead").innerHTML = SCREENER_COLS.map(([k, label]) =>
    `<th data-sort="${k}" class="${state.sortBy === k ? "sorted" : ""}">${label}${state.sortBy === k ? (state.sortDir === "asc" ? " ↑" : " ↓") : ""}</th>`).join("");
  $$("#screenHead th").forEach(th => th.addEventListener("click", () => {
    const k = th.dataset.sort;
    if (state.sortBy === k) state.sortDir = state.sortDir === "desc" ? "asc" : "desc";
    else { state.sortBy = k; state.sortDir = "desc"; }
    state.page = 1;
    runScreener();
  }));
}

function screenerBody() {
  return {
    conditions: state.conditions,
    strategies: $$(".stg-chip:checked").map(x => x.value),
    tactics: Array.from(state.tacticsSel),
    tactic_params: state.tacticParams,
    recent_days: Number($("#recentDays").value) || 3,
    sort_by: state.sortBy, sort_dir: state.sortDir,
    page: state.page, page_size: state.pageSize,
  };
}

async function runScreener() {
  const btn = $("#btnRunScreener");
  btn.disabled = true;
  btn.textContent = "筛选中…";
  try {
    const res = await post("/api/screener/run", screenerBody());
    state.lastScreener = res;
    renderScreener(res);
  } catch (e) { toast(e.message, true); }
  btn.disabled = false;
  btn.textContent = "运行选股";
}

function renderDiagnostics(res) {
  const box = $("#screenDiag");
  const d = res.diagnostics;
  if (!d) { box.style.display = "none"; box.innerHTML = ""; return; }
  if (d.error) {
    box.style.display = ""; box.innerHTML = "策略诊断失败：" + d.error; return;
  }
  const per = (d.per_strategy || []).map(x => `${x.name} ${x.stocks.length} 只`).join("、") || "无";
  const win = d.window && d.window.length ? `${d.window[0]} ~ ${d.window[1]}` : "-";
  const cand = (d.candidates || []).slice(0, 12)
    .map(c => `${c.code} ${c.name}`).join("、");
  const filt = (d.filtered || []).map(f =>
    `<li><b>${f.code} ${f.name}</b>（${f.strategies.join("/")}）：${f.fails.join("；")}</li>`).join("");
  box.style.display = "";
  box.innerHTML =
    `<div class="diag-title">结果为 0 的原因（策略层诊断，窗口 ${win}，多选策略为 OR 合并）</div>
     <div>各策略窗口内原始命中：<b>${per}</b>；OR 合并 <b>${d.merged} 只</b>${cand ? `：${cand}` : ""}。</div>
     <div>叠加已启用条件（${res.enabled_conditions} 条）后剩余 0 只，逐只失败原因：</div>
     <ul class="diag-list">${filt || "<li>无</li>"}</ul>
     <div class="note">说明：这不是策略本身没实现，而是「近 ${d.recent_days} 个交易日」内全市场只有 ${d.merged} 只命中，且它们不满足其余条件。</div>`;
}

function renderScreener(res) {
  $("#screenSummary").textContent = "共 " + res.total + " 只";
  $("#screenMeta").textContent = "行情/日线日期 " + (res.data_date || "-") + " ｜ 财报期 " + (res.financial_period || "-")
    + " ｜ 已启用条件 " + (res.enabled_conditions ?? "-") + " 条"
    + (res.strategy_semantics ? " ｜ 策略命中：" + res.strategy_semantics : "")
    + " ｜ " + (res.message || "");
  renderDiagnostics(res);
  const body = $("#screenBody");
  if (!res.rows.length) {
    body.innerHTML = `<tr><td colspan="15" class="empty">没有符合条件的股票，试试放宽条件</td></tr>`;
    $("#screenPager").innerHTML = "";
    return;
  }
  body.innerHTML = res.rows.map(r => {
    const stgTags = (r.strategies || []).map(s =>
      `<span class="tag ${s.id}">${s.source ? s.source + "·" : ""}${s.name}</span>`).join(" ");
    return `<tr>
      <td><a class="code-link" data-code="${r.code}">${r.code}</a></td>
      <td>${r.name || ""} ${stgTags}</td>
      <td><span class="tag">${r.industry || "--"}</span></td>
      <td class="mono">${fmt(r.price)}</td>
      <td class="mono ${pctClass(r.pct_chg)}">${fmt(r.pct_chg, 2, "%")}</td>
      <td class="mono">${fmt(r.total_mv, 1)}</td>
      <td class="mono">${fmt(r.pe)}</td>
      <td class="mono">${fmt(r.pb)}</td>
      <td class="mono"><b>${r.hits}</b></td>
      <td class="mono">${fmt(r.roe, 1, "%")}</td>
      <td class="mono ${pctClass(r.revenue_yoy)}">${fmt(r.revenue_yoy, 1, "%")}</td>
      <td class="mono ${pctClass(r.profit_yoy)}">${fmt(r.profit_yoy, 1, "%")}</td>
      <td class="mono">${fmt(r.turnover, 2, "%")}</td>
      <td class="mono ${pctClass(r.net_inflow)}">${r.net_inflow === null ? "--" : fmtMoney(r.net_inflow)}</td>
      <td><div class="hitlist">${(r.hit_detail || []).map(h => `<span>${h}</span>`).join("")}</div></td>
    </tr>`;
  }).join("");
  const pages = Math.max(1, Math.ceil(res.total / state.pageSize));
  $("#screenPager").innerHTML = `
    <button ${state.page <= 1 ? "disabled" : ""} data-p="1">首页</button>
    <button ${state.page <= 1 ? "disabled" : ""} data-p="${state.page - 1}">上一页</button>
    <span class="cur">第 ${state.page} / ${pages} 页</span>
    <button ${state.page >= pages ? "disabled" : ""} data-p="${state.page + 1}">下一页</button>
    <button ${state.page >= pages ? "disabled" : ""} data-p="${pages}">末页</button>
    <select id="pageSize"><option value="20" ${state.pageSize == 20 ? "selected" : ""}>20 条/页</option>
    <option value="50" ${state.pageSize == 50 ? "selected" : ""}>50 条/页</option>
    <option value="100" ${state.pageSize == 100 ? "selected" : ""}>100 条/页</option></select>`;
  $$("#screenPager button").forEach(b => b.addEventListener("click", () => {
    state.page = Number(b.dataset.p); runScreener();
  }));
  $("#pageSize").addEventListener("change", e => { state.pageSize = Number(e.target.value); state.page = 1; runScreener(); });
  const hints = res.manual_hints || [];
  $("#screenHints").innerHTML = hints.length
    ? `<div class="hint-title">人工复核提示（${hints.length} 条定性规则，不由工具自动判定）</div>` +
      hints.map(h => `<div class="hint"><b>${h.book}·${h.name}</b><span>${h.desc}</span></div>`).join("")
    : "";
}

$("#btnRunScreener").addEventListener("click", () => { state.page = 1; runScreener(); });
$("#btnResetCond").addEventListener("click", async () => {
  state.conditions = Object.assign({}, state.defaults);
  state.sortBy = "hits"; state.sortDir = "desc"; state.page = 1;
  $$("input,select", $("#condGroups")).forEach(i => { i.checked = false; });
  $$(".stg-chip").forEach(x => x.checked = false);
  await initScreener();
  toast("已恢复默认条件");
});
$("#btnExport").addEventListener("click", () => {
  download("/api/screener/export", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(screenerBody()) });
});

/* ================= 最近查看 / 个股抽屉 ================= */
function loadRecentStocks() {
  try {
    const arr = JSON.parse(localStorage.getItem(RECENT_KEY) || "[]");
    return Array.isArray(arr) ? arr.filter(x => x && /^\d{6}$/.test(String(x.code))).slice(0, 3) : [];
  } catch (e) { return []; }
}
function saveRecentStocks() {
  try { localStorage.setItem(RECENT_KEY, JSON.stringify(state.recentStocks)); } catch (e) {}
}
function addRecentStock(code, name) {
  code = String(code || "");
  if (!/^\d{6}$/.test(code)) return;
  state.recentStocks = [{ code, name: name || "" }]
    .concat((state.recentStocks || []).filter(x => x.code !== code)).slice(0, 3);
  saveRecentStocks();
  renderRecentStocks();
}
function renderRecentStocks() {
  const list = state.recentStocks || [];
  const html = list.map(x => `<button class="recent-chip" data-recent="${escHtml(x.code)}" title="查看 ${escHtml(x.code + " " + (x.name || ""))}"><b>${escHtml(x.code)}</b>${escHtml(x.name || "")}</button>`).join("");
  const top = $("#recentStocks");
  if (top) {
    top.innerHTML = list.length ? `<span class="recent-label">最近</span>${html}` : "";
    top.classList.toggle("hidden", !list.length);
  }
  const drawer = $("#stockDrawerRecent");
  if (drawer) drawer.innerHTML = html || `<span class="muted small">暂无</span>`;
  const tab = $("#stockRecentList");
  if (tab) tab.innerHTML = html || `<span class="muted small">暂无，点击任意股票代码开始</span>`;
}
function captureScroll() {
  return {
    win: window.scrollY,
    boxes: $$(".push-list-panel, .table-wrap, .tabs").map(el => ({ el, top: el.scrollTop, left: el.scrollLeft })),
  };
}
function restoreScroll(snap) {
  if (!snap) return;
  snap.boxes.forEach(x => {
    if (!x.el || !x.el.isConnected) return;
    if (x.el.scrollTop !== x.top) x.el.scrollTop = x.top;
    if (x.el.scrollLeft !== x.left) x.el.scrollLeft = x.left;
  });
  if (window.scrollY !== snap.win) window.scrollTo(0, snap.win);
}
function scrollableAncestor(el) {
  let p = el.parentElement;
  while (p && p !== document.body) {
    const st = getComputedStyle(p);
    if (/(auto|scroll)/.test(st.overflowY) && p.scrollHeight > p.clientHeight + 1) return p;
    p = p.parentElement;
  }
  return null;
}
function ensureVisible(el) {
  const box = scrollableAncestor(el);
  const r = el.getBoundingClientRect();
  if (box) {
    const br = box.getBoundingClientRect();
    if (r.top < br.top || r.bottom > br.bottom) {
      box.scrollTop += (r.top - br.top) - Math.max(0, (br.height - r.height) / 2);
    }
    return;
  }
  if (r.top < 70 || r.bottom > window.innerHeight - 12) el.scrollIntoView({ block: "center" });
}
function describeCodeSource(link) {
  const detail = pushState.lastDetail;
  if (link.closest("#pushDetail") && detail && detail.payload) {
    const p = detail.payload;
    const kindLabel = PUSH_KIND_LABEL[p.kind] || "推送";
    const date = p.trade_date || detail.trade_date || "";
    const tierItem = link.closest(".push-tier-item");
    if (tierItem) {
      const sec = tierItem.closest(".push-sec");
      const h = sec ? sec.querySelector(".push-sec-head h3") : null;
      const title = h ? h.textContent.trim() : "";
      const m = title.match(/^([AB])\s*档/);
      const tier = m ? m[1] + " 档" : (title || "个股清单");
      const siblings = Array.from(tierItem.parentElement.querySelectorAll(".push-tier-item"));
      return `${date} ${kindLabel} · ${tier} · 第 ${siblings.indexOf(tierItem) + 1} 只`;
    }
    const card = link.closest(".push-dir-card");
    if (card) {
      const h4 = card.querySelector("h4");
      const txt = h4 ? h4.textContent.trim() : "";
      const m = txt.match(/^(\d+)\.\s*(.*)$/);
      return `${date} ${kindLabel} · 方向${m ? " " + m[1] + " · " + m[2] : ""}`;
    }
    return `${date} ${kindLabel} · 推送详情`;
  }
  if (link.closest("#screenBody")) {
    const tr = link.closest("tr");
    const idx = tr ? Array.from(tr.parentElement.children).indexOf(tr) + 1 : 0;
    return `选股结果${idx ? " · 第 " + idx + " 行" : ""}`;
  }
  if (link.closest("#signalTableAll")) {
    const d = $("#signalDate") ? $("#signalDate").value : "";
    return `每日信号${d ? " · " + d : ""}`;
  }
  if (link.closest("#holdTable")) return "持仓与自选";
  if (link.closest("#btTradeTable")) return "策略回测";
  if (link.closest("#boardTable")) return "板块热点";
  return "列表";
}
const DRAWER_HISTORY_KEY = "__ashareStockDrawer";
function pushDrawerHistory() {
  try {
    history.pushState({ ...(history.state || {}), [DRAWER_HISTORY_KEY]: true }, "", location.href);
    state.drawer.historyPushed = true;
  } catch (e) { /* 隐私模式等禁用 History API 时保持可用 */ }
}
function openStockDrawer(code, opts = {}) {
  code = String(code || "").trim();
  if (!/^\d{6}$/.test(code)) { toast("请输入 6 位股票代码", true); return; }
  const drawer = $("#stockDrawer");
  if (!drawer) { activateTab("stock"); $("#stockInput").value = code; loadStock(code); return; }
  if (!state.drawer.open) {
    state.drawer.snapshot = captureScroll();
    state.drawer.origin = opts.origin || null;
    pushDrawerHistory();
  } else if (opts.origin) {
    state.drawer.origin = opts.origin;
  }
  state.drawer.open = true;
  const src = opts.source || "列表";
  $("#stockDrawerSource").innerHTML = `来自：<b>${escHtml(src)}</b>`;
  drawer.classList.remove("hidden");
  drawer.setAttribute("aria-hidden", "false");
  document.body.classList.add("drawer-open");
  $("#stockInput").value = code;
  $("#stockContent").classList.add("hidden");
  $("#stockDrawerHint").textContent = "加载中…";
  loadStock(code).then(() => {
    requestAnimationFrame(() => Object.values(state.charts).forEach(c => c && c.resize()));
  });
  setTimeout(() => {
    const btn = drawer.querySelector("[data-drawer-close]");
    if (btn) btn.focus({ preventScroll: true });
  }, 30);
}
function closeStockDrawer(opts = {}) {
  const drawer = $("#stockDrawer");
  if (!drawer || !state.drawer.open) return;
  const origin = state.drawer.origin;
  const snap = state.drawer.snapshot;
  const popHistory = !opts.fromHistory && state.drawer.historyPushed;
  state.drawer.open = false;
  state.drawer.origin = null;
  state.drawer.snapshot = null;
  state.drawer.historyPushed = false;
  drawer.classList.add("hidden");
  drawer.setAttribute("aria-hidden", "true");
  document.body.classList.remove("drawer-open");
  restoreScroll(snap);
  setTimeout(() => { if (!state.drawer.open) restoreScroll(snap); }, 80);
  if (origin) flashOrigin(origin);
  if (popHistory) {
    try { history.back(); } catch (e) { /* History API 不可用时忽略 */ }
  }
}
window.addEventListener("popstate", () => {
  if (state.drawer.open) closeStockDrawer({ fromHistory: true });
});
function flashOrigin(origin) {
  let el = origin && origin.el;
  if (!el || !el.isConnected) {
    el = origin && origin.code ? $(`.code-link[data-code="${origin.code}"]`) : null;
  }
  if (!el) return;
  const target = el.closest("tr, .push-tier-item, .push-dir-card, .pm-item, li") || el;
  ensureVisible(el);
  target.classList.add("seen-highlight");
  setTimeout(() => target.classList.remove("seen-highlight"), 2000);
  try { el.focus({ preventScroll: true }); } catch (e) {}
}
$("#stockDrawer")?.addEventListener("click", e => {
  if (e.target.closest("[data-drawer-close]")) { e.preventDefault(); closeStockDrawer(); }
});
document.addEventListener("keydown", e => {
  if (e.key === "Escape" && state.drawer.open) { e.preventDefault(); closeStockDrawer(); }
});

/* ================= 个股分析 ================= */
async function loadStock(code, period) {
  code = String(code || "").trim();
  if (!/^\d{6}$/.test(code)) { toast("请输入 6 位股票代码", true); return; }
  state.period = period || state.period;
  const hint = $("#stockLoadHint");
  const dhint = $("#stockDrawerHint");
  if (hint) hint.textContent = "加载中（首次分析需拉取估值序列，约 2-5 秒）…";
  if (dhint) dhint.textContent = "加载中…";
  try {
    const d = await api(`/api/stock/${code}?period=${state.period}`);
    state.stock = d;
    applyQuote(d);
    renderStock(d);
    addRecentStock(d.code, d.name);
    const q = normalizeQuote(d.quote);
    if (hint) hint.textContent = "";
    if (dhint) dhint.textContent = `行情 ${q ? quoteTimeFull(q) : "-"} ｜ 日线 ${d.meta.daily_as_of || d.meta.data_date || "-"}`;
    requestAnimationFrame(() => Object.values(state.charts).forEach(c => c && c.resize()));
  } catch (e) {
    if (hint) hint.textContent = "";
    if (dhint) dhint.textContent = "加载失败";
    toast(e.message, true);
  }
}

function renderStock(d) {
  $("#stockContent").classList.remove("hidden");
  $("#stName").textContent = d.name || d.code;
  $("#stCode").textContent = d.code;
  $("#stIndustry").textContent = d.industry || "行业未知";
  const hits = (d.strategies || []).filter(s => s.hit).map(s => s.name);
  const badge = $("#stSignalBadge");
  if (hits.length) { badge.textContent = "命中：" + hits.join(" / "); badge.className = "badge"; }
  else { badge.textContent = "今日未命中内置策略"; badge.className = "badge none"; }
  const s = d.snapshot || {};
  const q = normalizeQuote(d.quote);
  const dailyAsOf = d.meta.daily_as_of || d.meta.data_date || "--";
  const qTag = q && q.session === "midday" ? '<span class="tag warn">盘中</span>' : (q ? '<span class="tag">收盘</span>' : "");
  $("#stQuote").innerHTML = [
    ["现价", `<b>${fmt(s.price)}</b> <span class="${pctClass(s.pct_chg)}">${fmt(s.pct_chg, 2, "%")}</span>`],
    ["换手率", fmt(s.turnover, 2, "%")], ["量比", fmt(s.volume_ratio)], ["振幅", fmt(s.amplitude, 2, "%")],
    ["总市值", fmt(s.total_mv, 1, " 亿")], ["PE(TTM)", fmt(s.pe)], ["PB", fmt(s.pb)],
    ["行情时间", q ? `${quoteTimeFull(q)} ${qTag}` : ((d.meta.snapshot_at || d.snapshot.updated || "--").slice(5, 16))],
    ["日线截至", dailyAsOf],
  ].map(([k, v]) => `<span>${k} ${v}</span>`).join("");

  drawKline(d);
  drawMacd(d); drawKdj(d); drawRsi(d);
  renderValuation(d);
  renderFinancial(d);
  renderPeers(d);
  renderRisks(d);
  renderStrategyCards(d);
  $("#finPeriodNote").textContent = "最新报告期 " + (d.financial_period || "-");
  $("#stockLoadHint").textContent = `日线 ${dailyAsOf} ｜ 行情 ${q ? quoteTimeFull(q) : "-"} ｜ ` + (d.meta.note || "");
}

function chartEl(id) {
  if (!state.charts[id]) state.charts[id] = echarts.init(document.getElementById(id), null, { renderer: "canvas" });
  return state.charts[id];
}

const AXIS = {
  gridColor: "#1e2630", textColor: "#7d8898", split: "#1a222c",
};
const axisCommon = {
  axisLine: { lineStyle: { color: "#2a3440" } },
  axisLabel: { color: AXIS.textColor, fontSize: 10 },
  splitLine: { lineStyle: { color: AXIS.split } },
};

function drawKline(d) {
  const k = d.kline;
  const chart = chartEl("chartKline");
  const ohlc = k.dates.map((_, i) => [k.open[i], k.close[i], k.low[i], k.high[i]]);
  const vols = k.dates.map((dt, i) => ({
    value: k.volume[i],
    itemStyle: { color: k.close[i] >= k.open[i] ? "#ef5350" : "#26a69a" },
  }));

  // 涨跌口径：按本周期收盘价 vs 上一周期收盘价（周线/月线各自独立计算，不串用日线）
  const UP = "#ef5350", DOWN = "#26a69a", FLAT = "#c9d1d9";
  const isNil = v => v === null || v === undefined || Number.isNaN(v);
  const px = v => isNil(v) ? "—" : Number(v).toFixed(2);
  const prevOf = i => (k.prev_close || [])[i];
  const pctOf = i => (k.pct || [])[i];
  const colorAt = i => {
    const p = pctOf(i), c = k.close[i], pc = prevOf(i);
    if (!isNil(p)) return p > 0 ? UP : (p < 0 ? DOWN : FLAT);
    if (!isNil(c) && !isNil(pc)) return c > pc ? UP : (c < pc ? DOWN : FLAT);
    return FLAT;
  };
  const pctText = i => isNil(pctOf(i)) ? "—" : (pctOf(i) > 0 ? "+" : "") + Number(pctOf(i)).toFixed(2) + "%";
  const chgText = i => {
    const c = k.close[i], pc = prevOf(i);
    if (isNil(c) || isNil(pc)) return "—";
    const v = c - pc;
    return (v > 0 ? "+" : "") + v.toFixed(2);
  };

  let hoverIdx = null;
  chart.off("updateAxisPointer");
  chart.on("updateAxisPointer", ev => {
    const ax = (ev.axesInfo || []).find(a => a.axisDim === "x");
    hoverIdx = ax ? ax.value : null;
  });

  const tooltipHtml = params => {
    const arr = Array.isArray(params) ? params : [params];
    const p = arr.find(x => x.seriesName === "K线") || arr[0];
    if (!p) return "";
    const i = p.dataIndex;
    const col = colorAt(i);
    const amt = (k.amount || [])[i];
    const to = (k.turnover || [])[i];
    const row = (label, val, color) =>
      `<div class="tt-row"><span>${label}</span><b style="color:${color || "#dfe6ee"}">${val}</b></div>`;
    const maRows = [["MA5", (k.ma5 || [])[i]], ["MA10", (k.ma10 || [])[i]],
                    ["MA20", (k.ma20 || [])[i]], ["MA60", (k.ma60 || [])[i]]]
      .filter(x => !isNil(x[1]))
      .map(x => row(x[0], Number(x[1]).toFixed(2)))
      .join("");
    return `<div class="tt-head">${k.dates[i]}</div>` +
      row("开盘", px(k.open[i])) + row("最高", px(k.high[i])) +
      row("最低", px(k.low[i])) + row("收盘", px(k.close[i]), col) +
      row("涨跌额", chgText(i), col) + row("涨跌幅", pctText(i), col) +
      row("成交量", isNil(k.volume[i]) ? "—" : (k.volume[i] / 1e4).toFixed(2) + " 万手") +
      row("成交额", isNil(amt) ? "数据源不提供" : (amt / 1e8).toFixed(2) + " 亿元") +
      row("换手率", isNil(to) ? "数据源不提供"
        : Number(to).toFixed(2) + "%" + (k.turnover_estimated ? "（估算）" : "")) +
      (maRows ? `<div class="tt-sep"></div>` + maRows : "");
  };

  chart.setOption({
    animation: false,
    backgroundColor: "transparent",
    axisPointer: { link: [{ xAxisIndex: "all" }], label: { backgroundColor: "#2a3440" } },
    tooltip: { trigger: "axis", axisPointer: { type: "cross" }, confine: true,
      backgroundColor: "#1b222c",
      borderColor: "#2c3746", padding: [8, 10], textStyle: { color: "#dfe6ee", fontSize: 11 },
      extraCssText: "box-shadow:0 6px 18px rgba(0,0,0,.45);border-radius:8px;",
      formatter: tooltipHtml },
    legend: { data: ["MA5", "MA10", "MA20", "MA60"], textStyle: { color: "#8b96a5", fontSize: 10 },
      top: 0, right: 10, itemWidth: 12, itemHeight: 2 },
    grid: [{ left: 52, right: 16, top: 26, height: "58%" }, { left: 52, right: 16, top: "74%", height: "16%" }],
    xAxis: [
      { type: "category", data: k.dates, boundaryGap: true, axisLine: axisCommon.axisLine,
        axisLabel: { color: AXIS.textColor, fontSize: 10 }, splitLine: { show: false } },
      { type: "category", gridIndex: 1, data: k.dates, axisLabel: { show: false },
        axisLine: axisCommon.axisLine, axisTick: { show: false } },
    ],
    yAxis: [
      { scale: true, axisLine: { show: false }, axisLabel: { color: AXIS.textColor, fontSize: 10 },
        splitLine: { lineStyle: { color: AXIS.split } },
        axisPointer: { label: { backgroundColor: "#2a3440", formatter: p => {
          const v = (p && typeof p === "object") ? p.value : p;
          const idx = hoverIdx === null ? null : pctOf(hoverIdx);
          return px(v) + "  " + (isNil(idx) ? "—" : (idx > 0 ? "+" : "") + Number(idx).toFixed(2) + "%");
        } } } },
      { gridIndex: 1, scale: true, axisLabel: { show: false }, splitLine: { show: false } },
    ],
    dataZoom: [{ type: "inside", xAxisIndex: [0, 1], start: 40, end: 100 }],
    series: [
      { name: "K线", type: "candlestick", data: ohlc,
        itemStyle: { color: "#ef5350", color0: "#26a69a", borderColor: "#ef5350", borderColor0: "#26a69a" } },
      { name: "MA5", type: "line", data: k.ma5, smooth: true, symbol: "none",
        lineStyle: { width: 1, color: "#f0c674" } },
      { name: "MA10", type: "line", data: k.ma10, smooth: true, symbol: "none",
        lineStyle: { width: 1, color: "#7fb3f0" } },
      { name: "MA20", type: "line", data: k.ma20, smooth: true, symbol: "none",
        lineStyle: { width: 1, color: "#c58ef0" } },
      { name: "MA60", type: "line", data: k.ma60, smooth: true, symbol: "none",
        lineStyle: { width: 1, color: "#7ee0c0" } },
      { name: "成交量", type: "bar", xAxisIndex: 1, yAxisIndex: 1, data: vols, barWidth: "60%" },
    ],
  }, true);
}

function lineOption(dates, seriesList, extra = {}) {
  return Object.assign({
    animation: false, backgroundColor: "transparent",
    tooltip: { trigger: "axis", backgroundColor: "#1b222c", borderColor: "#2c3746",
      textStyle: { color: "#dfe6ee", fontSize: 11 } },
    legend: { textStyle: { color: "#8b96a5", fontSize: 10 }, top: 0, right: 4, itemWidth: 12, itemHeight: 2 },
    grid: { left: 46, right: 14, top: 24, bottom: 22 },
    xAxis: { type: "category", data: dates, axisLine: axisCommon.axisLine,
      axisLabel: { color: AXIS.textColor, fontSize: 10 }, splitLine: { show: false } },
    yAxis: { scale: true, axisLine: { show: false },
      axisLabel: { color: AXIS.textColor, fontSize: 10 }, splitLine: { lineStyle: { color: AXIS.split } } },
    series: seriesList,
  }, extra);
}

function drawMacd(d) {
  const k = d.kline;
  chartEl("chartMacd").setOption(lineOption(k.dates, [
    { name: "MACD", type: "bar", data: k.macd.map(v => ({ value: v, itemStyle: { color: v >= 0 ? "#ef5350" : "#26a69a" } })), barWidth: "55%" },
    { name: "DIF", type: "line", data: k.dif, symbol: "none", lineStyle: { width: 1, color: "#f0c674" } },
    { name: "DEA", type: "line", data: k.dea, symbol: "none", lineStyle: { width: 1, color: "#7fb3f0" } },
  ]), true);
}
function drawKdj(d) {
  const k = d.kline;
  chartEl("chartKdj").setOption(lineOption(k.dates, [
    { name: "K", type: "line", data: k.k, symbol: "none", lineStyle: { width: 1, color: "#f0c674" } },
    { name: "D", type: "line", data: k.d, symbol: "none", lineStyle: { width: 1, color: "#7fb3f0" } },
    { name: "J", type: "line", data: k.j, symbol: "none", lineStyle: { width: 1, color: "#c58ef0" } },
  ]), true);
}
function drawRsi(d) {
  const k = d.kline;
  chartEl("chartRsi").setOption(lineOption(k.dates, [
    { name: "RSI6", type: "line", data: k.rsi6, symbol: "none", lineStyle: { width: 1, color: "#f0c674" } },
    { name: "RSI12", type: "line", data: k.rsi12, symbol: "none", lineStyle: { width: 1, color: "#7fb3f0" } },
    { name: "RSI24", type: "line", data: k.rsi24, symbol: "none", lineStyle: { width: 1, color: "#c58ef0" } },
  ]), true);
}

function renderValuation(d) {
  const v = d.valuation || {};
  const box = $("#valStats");
  if (!v.available) {
    box.innerHTML = `<span class="stat">估值序列不可用<b>数据源未返回</b></span>`;
    $("#chartValuation").innerHTML = `<div class="empty" style="padding:60px;text-align:center;color:#7d8898">该股估值序列获取失败（百度股市通接口无数据）</div>`;
    return;
  }
  const isPe = state.valMetric === "pe";
  const now = isPe ? v.pe_now : v.pb_now;
  const pct = isPe ? v.pe_pct : v.pb_pct;
  const p20 = isPe ? v.pe_p20 : v.pb_p20, p50 = isPe ? v.pe_p50 : v.pb_p50, p80 = isPe ? v.pe_p80 : v.pb_p80;
  box.innerHTML = `
    <span class="stat">当前 ${isPe ? "PE(TTM)" : "PB"}<b>${fmt(now)}</b></span>
    <span class="stat">5年分位<b>${pct === null ? "--" : pct + "%"}</b></span>
    <span class="stat">P20 / P50 / P80<b>${fmt(p20)} / ${fmt(p50)} / ${fmt(p80)}</b></span>`;
  const vals = isPe ? v.pe : v.pb;
  const lastDate = (v.dates && v.dates.length) ? v.dates[v.dates.length - 1] : null;
  $("#valNote").textContent = `分位为当前值在近 5 年序列中的百分位；序列来源百度股市通，`
    + `序列区间 ${v.dates && v.dates.length ? v.dates[0] : "-"} ~ ${lastDate || "-"}（缺失日不补）；`
    + `当前 PE/PB 取自行情快照 ${d.meta.data_date || "-"}。`;
  chartEl("chartValuation").setOption({
    animation: false, backgroundColor: "transparent",
    tooltip: { trigger: "axis", backgroundColor: "#1b222c", borderColor: "#2c3746",
      textStyle: { color: "#dfe6ee", fontSize: 11 } },
    grid: { left: 46, right: 14, top: 12, bottom: 22 },
    xAxis: { type: "category", data: v.dates, axisLine: axisCommon.axisLine,
      axisLabel: { color: AXIS.textColor, fontSize: 10 }, splitLine: { show: false } },
    yAxis: { scale: true, axisLine: { show: false },
      axisLabel: { color: AXIS.textColor, fontSize: 10 }, splitLine: { lineStyle: { color: AXIS.split } } },
    series: [{
      name: isPe ? "PE(TTM)" : "PB", type: "line", data: vals, symbol: "none",
      lineStyle: { width: 1.2, color: "#7fb3f0" },
      areaStyle: { color: new echarts.graphic.LinearGradient(0, 0, 0, 1, [
        { offset: 0, color: "rgba(80,140,230,.28)" }, { offset: 1, color: "rgba(80,140,230,0)" }]) },
      markLine: {
        symbol: "none", label: { color: "#8b96a5", fontSize: 10, formatter: p => p.name },
        data: [
          { yAxis: p20, name: "P20", lineStyle: { color: "#3fb950", type: "dashed" } },
          { yAxis: p50, name: "P50", lineStyle: { color: "#8b96a5", type: "dashed" } },
          { yAxis: p80, name: "P80", lineStyle: { color: "#e04a4a", type: "dashed" } },
        ].filter(x => x.yAxis !== null && x.yAxis !== undefined && Number.isFinite(Number(x.yAxis))),
      },
    }],
  }, true);
}

function renderFinancial(d) {
  const list = d.financial || [];
  if (!list.length) { $("#finTable tbody").innerHTML = `<tr><td colspan="7" class="empty">暂无财务数据</td></tr>`; return; }
  const periods = list.map(x => x.period.replace(/(\d{4})(\d{2})(\d{2})/, "$1-$2"));
  const rev = list.map(x => x.revenue ? +(x.revenue / 1e8).toFixed(2) : null);
  const np = list.map(x => x.net_profit ? +(x.net_profit / 1e8).toFixed(2) : null);
  const gm = list.map(x => x.gross_margin);
  const roe = list.map(x => x.roe);
  chartEl("chartFin").setOption({
    animation: false, backgroundColor: "transparent",
    tooltip: { trigger: "axis", backgroundColor: "#1b222c", borderColor: "#2c3746",
      textStyle: { color: "#dfe6ee", fontSize: 11 } },
    legend: { data: ["营收(亿)", "净利(亿)", "毛利率%", "ROE%"], textStyle: { color: "#8b96a5", fontSize: 10 },
      top: 0, itemWidth: 12, itemHeight: 2 },
    grid: { left: 50, right: 46, top: 26, bottom: 22 },
    xAxis: { type: "category", data: periods, axisLine: axisCommon.axisLine,
      axisLabel: { color: AXIS.textColor, fontSize: 10 } },
    yAxis: [
      { type: "value", name: "亿元", nameTextStyle: { color: "#7d8898", fontSize: 10 },
        axisLabel: { color: AXIS.textColor, fontSize: 10 }, splitLine: { lineStyle: { color: AXIS.split } } },
      { type: "value", name: "%", nameTextStyle: { color: "#7d8898", fontSize: 10 },
        axisLabel: { color: AXIS.textColor, fontSize: 10 }, splitLine: { show: false } },
    ],
    series: [
      { name: "营收(亿)", type: "bar", data: rev, barWidth: "28%", itemStyle: { color: "#3d6c9e" } },
      { name: "净利(亿)", type: "bar", data: np, barWidth: "28%", itemStyle: { color: "#e04a4a" } },
      { name: "毛利率%", type: "line", yAxisIndex: 1, data: gm, symbol: "circle", symbolSize: 4,
        lineStyle: { width: 1.4, color: "#f0c674" } },
      { name: "ROE%", type: "line", yAxisIndex: 1, data: roe, symbol: "circle", symbolSize: 4,
        lineStyle: { width: 1.4, color: "#3fb950" } },
    ],
  }, true);
  $("#finTable tbody").innerHTML = list.map(x => `<tr>
    <td class="mono">${x.period}</td>
    <td class="mono">${x.revenue ? (x.revenue / 1e8).toFixed(2) : "--"}</td>
    <td class="mono ${pctClass(x.revenue_yoy)}">${fmt(x.revenue_yoy, 1, "%")}</td>
    <td class="mono">${x.net_profit ? (x.net_profit / 1e8).toFixed(2) : "--"}</td>
    <td class="mono ${pctClass(x.profit_yoy)}">${fmt(x.profit_yoy, 1, "%")}</td>
    <td class="mono">${fmt(x.gross_margin, 2, "%")}</td>
    <td class="mono">${fmt(x.roe, 2, "%")}</td>
  </tr>`).join("");
}

function renderPeers(d) {
  const p = d.peers || {};
  if (!p.available) { $("#peerNote").textContent = "无行业归属"; $("#peerTable tbody").innerHTML = ""; return; }
  $("#peerNote").textContent = `${p.industry} ｜ 共 ${p.count} 只 ｜ 本股 ROE 排名 ${p.rank || "-"} ｜ 行业均值 ${p.avg_roe ?? "-"}%`
    + ` ｜ 财务报告期 ${d.financial_period || "-"}`;
  $("#peerTable tbody").innerHTML = (p.list || []).map((x, i) => `<tr style="${x.code === d.code ? "background:#1f2a36" : ""}">
    <td>${i + 1}</td><td class="mono">${x.code}</td><td>${x.name}</td>
    <td class="mono">${fmt(x.roe, 2, "%")}</td>
    <td class="mono ${pctClass(x.revenue_yoy)}">${fmt(x.revenue_yoy, 1, "%")}</td>
    <td class="mono ${pctClass(x.profit_yoy)}">${fmt(x.profit_yoy, 1, "%")}</td>
  </tr>`).join("");
}

function renderRisks(d) {
  $("#riskList").innerHTML = (d.risks || []).map(r => {
    const lv = r.level === "高" ? "high" : (r.level === "中" ? "mid" : (r.level === "低" || r.level === "无" ? "low" : ""));
    return `<div class="risk ${lv}">
      <span class="rtype">${r.type}</span>
      <span class="rdetail">${r.detail}</span>
      <span class="lv">${r.level}</span>
    </div>`;
  }).join("");
}

function renderStrategyCards(d) {
  const wrap = $("#strategyCards");
  wrap.innerHTML = (d.strategies || []).map(s => {
    const rules = (s.rules || []).map(r =>
      `<li class="${r.pass ? "pass" : "fail"}"><span class="mark">${r.pass ? "✓" : "✗"}</span>
        <span>${r.name}${r.detail ? `<br><span class="muted">${r.detail}</span>` : ""}</span></li>`).join("");
    const info = s.info || {};
    const key = [
      info.buy_ref ? `<span>买入参考 <b>${fmt(info.buy_ref)}</b></span>` : "",
      info.take_profit ? `<span>止盈线(3日线) <b>${fmt(info.take_profit)}</b></span>` : "",
      info.stop_loss ? `<span>止损 <b>${fmt(info.stop_loss)}</b></span>` : "",
      info.score ? `<span>形态分 <b>${fmt(info.score, 1)}</b></span>` : "",
    ].join("");
    return `<div class="stg-card ${s.hit ? "hit" : ""}">
      <h3>${s.name}<span class="tag ${s.id}">${s.hit ? "今日命中" : "未命中"}</span></h3>
      <ul class="stg-rules">${rules || "<li>数据不足</li>"}</ul>
      <div class="stg-key">${key}</div>
    </div>`;
  }).join("");
  const sigs = d.recent_signals || [];
  $("#signalTable tbody").innerHTML = sigs.length ? sigs.map(s => `<tr>
    <td class="mono">${s.trigger_date}</td>
    <td><span class="tag ${s.strategy}">${s.strategy_name}</span></td>
    <td>${s.status}</td>
    <td class="mono">${fmt(s.buy_ref)}</td>
    <td class="mono">${fmt(s.take_profit)}</td>
    <td class="mono">${fmt(s.stop_loss)}</td>
    <td class="mono">${s.score === null ? "--" : fmt(s.score, 1)}</td>
    <td><div class="hitlist">${(s.reasons || []).slice(0, 4).map(r => `<span>${r}</span>`).join("")}</div></td>
  </tr>`).join("") : `<tr><td colspan="8" class="empty">近 20 个交易日无命中记录</td></tr>`;
}

$("#btnLoadStock").addEventListener("click", () => openStockDrawer($("#stockInput").value, { source: "个股分析 · 手工查询" }));
$("#stockInput").addEventListener("keydown", e => { if (e.key === "Enter") openStockDrawer(e.target.value, { source: "个股分析 · 手工查询" }); });
$$(".quick-codes a").forEach(a => a.addEventListener("click", e => {
  e.preventDefault(); $("#stockInput").value = a.dataset.code;
  openStockDrawer(a.dataset.code, { source: "个股分析 · 示例" });
}));
$("#periodSeg").addEventListener("click", e => {
  const b = e.target.closest("button"); if (!b || !state.stock) return;
  $$("#periodSeg button").forEach(x => x.classList.remove("active"));
  b.classList.add("active");
  loadStock(state.stock.code, b.dataset.period);
});
$("#valSeg").addEventListener("click", e => {
  const b = e.target.closest("button"); if (!b || !state.stock) return;
  $$("#valSeg button").forEach(x => x.classList.remove("active"));
  b.classList.add("active");
  state.valMetric = b.dataset.val;
  renderValuation(state.stock);
});

/* ================= 战法库 ================= */
const IMP_LABEL = { yes: "可直接实现", partial: "部分可实现", no: "定性/人工" };
async function loadTactics() {
  try {
    const data = await api("/api/tactics");
    state.tactics = data.tactics;
    state.tacticsMeta = data;
    // 选择持久化：首次加载以服务端保存的为准，之后保留用户未保存的改动
    const savedIds = (data.selection && data.selection.ids) || [];
    if (!state.tacticsLoaded) {
      state.tacticsSaved = new Set(savedIds);
      state.tacticsSel = new Set(savedIds);
      state.tacticsLoaded = true;
    }
    $("#tacticStats").textContent = `共 ${data.tactics.length} 个战法 ｜ 规则 ${data.stats.rules_total} 条：可直接实现 ${data.stats.yes}、部分可实现 ${data.stats.partial}、定性 ${data.stats.no} ｜ 自动检测 ${data.stats.auto_tactics} 个`;
    const wrap = $("#tacticList");
    wrap.innerHTML = data.books.map(b => {
      const items = data.tactics.filter(t => t.book === b.id);
      return `<div class="tactic-book">
        <div class="tactic-book-title">${b.name} <span class="muted small">${b.author}｜${b.desc}</span></div>
        ${items.map(t => `<div class="tactic-item" data-id="${t.id}">
          <label class="chk"><input type="checkbox" class="tactic-chk" data-id="${t.id}" ${state.tacticsSel.has(t.id) ? "checked" : ""}></label>
          <span class="tname" data-id="${t.id}">${t.name}</span>
          <span class="tag ${t.implementable === "yes" ? "" : (t.implementable === "partial" ? "s3" : "s2")}">${IMP_LABEL[t.implementable] || ""}</span>
          <span class="tag">${t.output_label}</span>
        </div>`).join("")}
      </div>`;
    }).join("");

    $("#manualHints").innerHTML = (data.manual_hints || []).map(h =>
      `<div class="hint"><b>${h.book}·${h.name}</b><span>${h.desc}</span></div>`).join("");

    wrap.addEventListener("change", e => {
      if (!e.target.classList.contains("tactic-chk")) return;
      const id = e.target.dataset.id;
      if (e.target.checked) state.tacticsSel.add(id); else state.tacticsSel.delete(id);
      updatePickedTactics();
    });
    wrap.addEventListener("click", e => {
      const nm = e.target.closest(".tname");
      if (nm) showTactic(nm.dataset.id);
    });
    updatePickedTactics();
    if (data.tactics.length) showTactic(data.tactics[0].id);
  } catch (e) { toast(e.message, true); }
}

function updatePickedTactics() {
  const sel = state.tactics.filter(t => state.tacticsSel.has(t.id));
  const names = sel.map(t => t.name);
  const picked = $("#pickedTactics");
  if (picked) picked.textContent = names.length ? `已选 ${names.length} 个：${names.join("、")}` : "未选择（可在「战法库」页勾选）";
  const info = $("#tacticSelInfo");
  if (info) info.textContent = names.length ? `已选 ${names.length} 个战法，将参与选股与每日扫描` : "未选择：默认运行全部买入型战法";

  const btn = $("#btnApplyTactics");
  if (btn) {
    btn.textContent = `应用选择到选股器（${names.length}）`;
    btn.classList.toggle("dirty", isSelectionDirty());
  }
  const st = $("#tacticSaveState");
  if (st) {
    const dirty = isSelectionDirty();
    st.textContent = dirty ? "有未保存更改" : "已保存";
    st.className = "save-state " + (dirty ? "dirty" : "ok");
  }
  const autoIds = state.tactics.filter(t => t.auto && t.output === "buy").map(t => t.id);
  const sa = $("#tacticSelectAll");
  if (sa && autoIds.length) sa.checked = autoIds.every(id => state.tacticsSel.has(id));
  const wrap = $("#tacticList");
  if (wrap) wrap.classList.toggle("only-picked", !!state.onlyPicked);
}

function isSelectionDirty() {
  const a = state.tacticsSel, b = state.tacticsSaved;
  if (a.size !== b.size) return true;
  for (const id of a) if (!b.has(id)) return true;
  return false;
}

function showTactic(id) {
  const t = state.tactics.find(x => x.id === id);
  if (!t) return;
  state.selectedTactic = id;
  const p = Object.assign({}, t.params, state.tacticParams[id] || {});
  const inputHtml = Object.keys(p).length ? Object.entries(p).map(([k, v]) => {
    const label = (t.param_labels || {})[k] || k;
    if (Array.isArray(v)) {
      return `<label class="param"><span>${label}</span><input data-pk="${k}" value="${JSON.stringify(v)}"></label>`;
    }
    if (typeof v === "boolean") {
      return `<label class="param"><span>${label}</span><input type="checkbox" data-pk="${k}" ${v ? "checked" : ""}></label>`;
    }
    return `<label class="param"><span>${label}</span><input type="number" step="any" data-pk="${k}" value="${v}"></label>`;
  }).join("") : `<div class="muted small">该战法无可调参数</div>`;
  const rules = t.rules.map(r => `<tr>
      <td>${r.type}</td>
      <td style="text-align:left;white-space:normal">${r.desc}</td>
      <td style="text-align:left;white-space:normal" class="mono">${r.params_text || "--"}</td>
      <td><span class="tag ${r.implementable === "yes" ? "" : (r.implementable === "partial" ? "s3" : "s2")}">${IMP_LABEL[r.implementable] || ""}</span></td>
    </tr>`).join("");
  $("#tacticDetail").innerHTML = `
    <div class="panel-head">
      <h2>${t.name} <span class="tag">${t.book_name}</span>
        <span class="tag ${t.implementable === "yes" ? "" : "s3"}">${IMP_LABEL[t.implementable]}</span>
        <span class="tag">${t.output_label}</span></h2>
      ${t.auto ? `<button class="btn tiny" id="btnPickTactic">${state.tacticsSel.has(t.id) ? "取消选用" : "加入选股器"}</button>` : ""}
    </div>
    <div class="tactic-source">来源：${t.source}</div>
    <p class="tactic-desc">${t.desc}</p>
    ${t.implementable === "partial" ? `<div class="bt-note">阈值为估算，可回测校准。${t.note || ""}</div>` : (t.note ? `<div class="note">${t.note}</div>` : "")}
    <div class="table-wrap" style="margin-top:10px">
      <table class="data-table compact">
        <thead><tr><th style="width:64px">类型</th><th style="text-align:left">条件说明</th><th style="text-align:left">量化参数（原文）</th><th style="width:100px">实现程度</th></tr></thead>
        <tbody>${rules}</tbody>
      </table>
    </div>
    <div class="panel-head" style="margin-top:14px"><h2>量化参数（可调）</h2></div>
    <div class="params" id="tacticParams">${inputHtml}</div>
    <div class="note">参数修改后立即生效，用于选股器与每日扫描；默认值来自结构化配置 config/tactics.json。</div>`;
  const pbox = $("#tacticParams");
  pbox && pbox.addEventListener("change", e => {
    const k = e.target.dataset.pk;
    if (!k) return;
    let v = e.target.type === "checkbox" ? e.target.checked : e.target.value;
    if (e.target.type === "number") v = Number(v);
    if (typeof v === "string" && v.trim().startsWith("[")) {
      try { v = JSON.parse(v); } catch (err) { toast("数组格式应为 [5,8,13]", true); return; }
    }
    state.tacticParams[id] = state.tacticParams[id] || {};
    state.tacticParams[id][k] = v;
    toast("参数已更新");
  });
  const pick = $("#btnPickTactic");
  pick && pick.addEventListener("click", () => {
    if (state.tacticsSel.has(t.id)) state.tacticsSel.delete(t.id); else state.tacticsSel.add(t.id);
    pick.textContent = state.tacticsSel.has(t.id) ? "取消选用" : "加入选股器";
    $$(".tactic-chk").forEach(c => { if (c.dataset.id === t.id) c.checked = state.tacticsSel.has(t.id); });
    updatePickedTactics();
  });
}

document.addEventListener("DOMContentLoaded", () => {});
$("#tacticSelectAll").addEventListener("change", e => {
  state.tacticsSel.clear();
  if (e.target.checked) {
    state.tactics.filter(t => t.auto && t.output === "buy").forEach(t => state.tacticsSel.add(t.id));
  }
  $$(".tactic-chk").forEach(c => c.checked = state.tacticsSel.has(c.dataset.id));
  updatePickedTactics();
});
$("#btnClearTactics").addEventListener("click", () => {
  state.tacticsSel.clear();
  $("#tacticSelectAll").checked = false;
  $$(".tactic-chk").forEach(c => c.checked = false);
  updatePickedTactics();
});
$("#btnOnlyPicked").addEventListener("click", e => {
  state.onlyPicked = !state.onlyPicked;
  e.target.classList.toggle("active", state.onlyPicked);
  updatePickedTactics();
});
$("#btnApplyTactics").addEventListener("click", async () => {
  const ids = Array.from(state.tacticsSel);
  const btn = $("#btnApplyTactics");
  btn.disabled = true;
  try {
    const res = await post("/api/tactics/selection", { ids });
    state.tacticsSaved = new Set(res.ids || []);
    updatePickedTactics();
    $('.tab[data-tab="screener"]').click();
    toast(`已应用 ${res.count} 个战法到选股器，并同步到每日扫描（${(res.saved_at || "").slice(11, 19)}）`);
    state.page = 1;
    runScreener();
  } catch (e) { toast(e.message, true); }
  btn.disabled = false;
});

/* ================= 每日信号 ================= */
async function loadSignals() {
  try {
    const date = $("#signalDate").value || null;
    const stg = $("#signalStrategy").value || null;
    const src = $("#signalSource") ? $("#signalSource").value : "";
    const qs = new URLSearchParams();
    if (date) qs.set("date", date);
    if (stg) qs.set("strategy", stg);
    if (src) qs.set("source", src);
    const data = await api("/api/signals?" + qs.toString());
    const sel = $("#signalDate");
    if (!sel.options.length && data.dates.length) {
      sel.innerHTML = data.dates.map(d => `<option value="${d}">${d}</option>`).join("");
    }
    if (data.date && sel.value !== data.date) sel.value = data.date;
    $("#signalMeta").textContent = "信号日期 " + dayLabel(data.date) + " ｜ 共 " + data.items.length
      + " 只（同一标的命中多策略已合并）" + (data.scanned_at ? ` ｜ 扫描完成 ${data.scanned_at}` : "");
    $("#signalBuyHead").textContent = `买点校验（${dayShort(data.date)} 收盘 ｜ 价差 ｜ 成交额）`;
    $("#signalCaliber").textContent = `收盘价/成交额取信号日 ${data.date} 的日线；`
      + `「次日」行展示下一交易日的实际开盘/收盘（复盘用）；扫描时市场涨跌停为扫描时刻（${data.scanned_at || "-"}）的快照值，可能与收盘值不同。`;
    const body = $("#signalTableAll tbody");
    if (!data.items.length) {
      body.innerHTML = `<tr><td colspan="10" class="empty">该日无信号（非交易日不生成记录）</td></tr>`;
      return;
    }
    body.innerHTML = data.items.map(it => {
      const e = it.exec || {};
      const lvl = e.level === "ok" ? "ok" : (e.level === "bad" ? "bad" : (e.level === "warn" ? "warn" : "wait"));
      const next = e.next_date
        ? `<div class="muted small">${e.next_date} 开盘 ${fmt(e.next_open)}（${fmt(e.next_open_gap_pct, 2, "%")}）｜ 次日收盘 ${fmt(e.next_close_pct, 2, "%")}</div>`
        : "";
      return `<tr>
      <td><a class="code-link" data-code="${it.code}">${it.code}</a>
        <button class="btn tiny ghost hold-add" data-code="${it.code}" title="加入持仓/自选">＋</button></td>
      <td>${it.name || ""}</td>
      <td>${(it.sources || []).map(s => `<span class="tag">${s}</span>`).join(" ")}</td>
      <td>${it.strategies.map(s => `<span class="tag ${s.id}">${s.id === "default" ? "默认选股" : (state.tactics.find(t => t.id === s.id)?.name || s.id.toUpperCase())}</span>`).join(" ")}</td>
      <td class="mono">${fmt(it.buy_ref)}</td>
      <td class="mono">${fmt(it.take_profit)}</td>
      <td class="mono">${fmt(it.stop_loss)}</td>
      <td style="text-align:left;white-space:normal">
        <div class="mono">收盘 ${fmt(e.close)} ｜ 价差 <span class="${pctClass(e.buy_gap_pct)}">${e.buy_gap_pct === null || e.buy_gap_pct === undefined ? "--" : (e.buy_gap_pct > 0 ? "+" : "") + fmt(e.buy_gap_pct, 2, "%")}</span> ｜ ${fmt(e.amount_yi, 2)} 亿</div>
        <span class="tag ${lvl}">${e.detail || "--"}</span>${next}</td>
      <td class="mono">${it.score === null ? "--" : fmt(it.score, 1)}</td>
      <td><div class="hitlist">${it.reasons.slice(0, 5).map(r => `<span>${r}</span>`).join("")}</div></td>
    </tr>`;
    }).join("");
  } catch (e) { toast(e.message, true); }
}

$("#signalDate").addEventListener("change", loadSignals);
$("#signalStrategy").addEventListener("change", loadSignals);
$("#signalSource").addEventListener("change", loadSignals);
$("#btnSignalExport").addEventListener("click", () => {
  const qs = new URLSearchParams();
  if ($("#signalDate").value) qs.set("date", $("#signalDate").value);
  if ($("#signalStrategy").value) qs.set("strategy", $("#signalStrategy").value);
  if ($("#signalSource").value) qs.set("source", $("#signalSource").value);
  download("/api/signals/export?" + qs.toString());
});
$("#btnScanRun").addEventListener("click", async () => {
  try {
    const body = { force: true, refresh: $("#scanRefresh")?.checked || false };
    if (state.tacticsSel.size) {
      body.groups = ["s1", "s2", "s3", ...Array.from(state.tacticsSel)];
    }
    const r = await post("/api/scan/run", body);
    toast(r.message);
    pollScan();
  } catch (e) { toast(e.message, true); }
});
function pollScan() {
  const box = $("#scanProgress");
  box.classList.remove("hidden");
  const timer = setInterval(async () => {
    try {
      const p = await api("/api/scan/progress");
      box.innerHTML = `<b>${p.phase}</b> ｜ ${p.message || ""}` +
        (p.total ? `<br><progress value="${p.done}" max="${p.total}"></progress> ${p.done}/${p.total}` : "");
      if (!p.running) {
        clearInterval(timer);
        setTimeout(() => box.classList.add("hidden"), 4000);
        loadSignals();
        loadStatus();
      }
    } catch (e) { clearInterval(timer); }
  }, 1500);
}

/* ================= 站内推送（契约 v1.2） ================= */
/*
 * 契约 v1.2 §2 的 11 个正式路由，全部集中在本适配层；页面只调用读接口，
 * generate/publish/retry/config 由联调脚本直接调用。
 * 成功包络统一 {ok:true, ...}；单条消息在 message，列表在 items，unread 为整数。
 */
const PUSH_API = {
  list: { method: "GET", path: q => `/api/push/messages${q ? "?" + q : ""}` },
  latest: { method: "GET", path: q => `/api/push/latest${q && q.kind ? "?kind=" + encodeURIComponent(q.kind) : ""}` },
  unreadCount: { method: "GET", path: () => "/api/push/unread-count" },
  detail: { method: "GET", path: id => `/api/push/messages/${encodeURIComponent(id)}` },
  markRead: { method: "POST", path: id => `/api/push/messages/${encodeURIComponent(id)}/read` },
  readAll: { method: "POST", path: () => "/api/push/read-all" },
  generate: { method: "POST", path: () => "/api/push/generate" },
  publish: { method: "POST", path: id => `/api/push/messages/${encodeURIComponent(id)}/publish` },
  retry: { method: "POST", path: id => `/api/push/messages/${encodeURIComponent(id)}/retry` },
  getConfig: { method: "GET", path: () => "/api/push/config" },
  updateConfig: { method: "PUT", path: () => "/api/push/config" },
  outcomesSummary: { method: "GET", path: w => `/api/push/outcomes/summary?window=${encodeURIComponent(w || 0)}` },
  outcomesList: { method: "GET", path: q => `/api/push/outcomes${q ? "?" + q : ""}` },
};
const PUSH_KIND_LABEL = { premarket: "盘前", postmarket: "盘后", midday: "盘中资讯" };
const PUSH_SLOT_TIME = { premarket: "07:50", midday: "11:32", postmarket: "16:10" };
function pushKindClass(kind) {
  return kind === "premarket" ? "kind-pre" : (kind === "midday" ? "kind-mid" : "kind-post");
}
function pushKindTag(kind) {
  return `<span class="tag ${pushKindClass(kind)}">${escHtml(PUSH_KIND_LABEL[kind] || "推送")}</span>`;
}
const PUSH_STATUS_LABEL = { draft: "草稿", published: "已发布", failed: "失败" };
const pushState = {
  list: [], total: 0, detailCache: new Map(), latest: {}, selId: null,
  filter: "all", unread: 0, listLoaded: false,
  strategyMap: {}, strategyLoaded: false, lastDetail: null,
  outcomes: { window: 20, buckets: [], cutoff: null, fee_bps: null, loaded: false },
  outcomeDetailCache: new Map(),
};

function escHtml(v) {
  return String(v === null || v === undefined ? "" : v).replace(/[&<>"']/g,
    c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}
function pushNum(v) {
  if (v === null || v === undefined || v === "") return null;
  const n = Number(v);
  return Number.isFinite(n) ? n : null;
}
function pushNumText(v, digits = 2, signed = false) {
  const n = pushNum(v);
  if (n === null) return "--";
  return (signed && n > 0 ? "+" : "") + n.toFixed(digits);
}
async function pushCall(route, opts = {}) {
  const url = route.path(opts.param);
  const init = { method: route.method, headers: { "Content-Type": "application/json" } };
  if (route.method !== "GET") init.body = JSON.stringify(opts.body || {});
  const res = await fetchWithAuth(url, init);
  let data = null;
  try { data = await res.json(); } catch (e) { /* 错误体可能为空 */ }
  if (!res.ok) {
    const err = new Error((data && data.detail) || `${res.status} ${res.statusText}`);
    err.code = data && data.code;
    err.status = res.status;
    throw err;
  }
  if (!data || data.ok !== true) {
    const err = new Error((data && data.detail) || "响应缺少 ok=true 包络");
    err.code = data && data.code;
    throw err;
  }
  return data;
}
function pushPayload(raw) {
  if (!raw || typeof raw !== "object") return null;
  if (raw.payload && typeof raw.payload === "object") return raw.payload;
  return null;
}
function pushSection(p, type) {
  return ((p && Array.isArray(p.sections)) ? p.sections : []).find(s => s && s.type === type) || null;
}
function pushNotice(p, codes) {
  const list = ((p && Array.isArray(p.sections)) ? p.sections : []).filter(s => s && s.type === "notice");
  if (codes && codes.length) {
    const hit = list.find(s => codes.includes(s.code));
    if (hit) return hit;
  }
  return list[0] || null;
}
function pushMsgMeta(raw) {
  raw = raw && typeof raw === "object" ? raw : {};
  const p = pushPayload(raw);
  const h = pushSection(p, "headline") || {};
  const kind = raw.kind || (p && p.kind) || "";
  const status = raw.status || "";
  const readAt = raw.read_at === undefined ? null : raw.read_at;
  const unread = raw.unread !== undefined ? !!raw.unread : (status === "published" && !readAt);
  const id = raw.id === undefined ? "" : raw.id;
  return {
    id, kind, status, unread, read: !unread, read_at: readAt,
    trade_date: raw.trade_date || (p && p.trade_date) || "",
    published_at: raw.published_at === undefined ? null : raw.published_at,
    generated_at: raw.generated_at || (p && p.generated_at) || "",
    title: raw.title || h.title || (PUSH_KIND_LABEL[kind] ? PUSH_KIND_LABEL[kind] + "选股" : "站内推送"),
    summary: raw.summary === undefined ? (h.text || "") : (raw.summary || ""),
    error: raw.error || "",
    version: raw.version,
    late: !!raw.late,
    schema_version: raw.schema_version !== undefined ? String(raw.schema_version)
      : ((p && p.schema_version !== undefined) ? String(p.schema_version) : ""),
    degraded: Array.isArray(raw.degraded) ? raw.degraded : ((p && p.data && p.data.degraded) || []),
    notice_code: raw.notice_code || "",
    direction_count: raw.direction_count,
    text: raw.text || "",
    payload: p,
  };
}
function parseSchemaVersion(v) {
  const m = String(v === null || v === undefined ? "" : v).trim().match(/^(\d+)\.(\d+)$/);
  if (!m) return { known: false, major: null, minor: null };
  return { known: true, major: Number(m[1]), minor: Number(m[2]) };
}
function pushStatusTag(status) {
  if (!status || status === "published") return "";
  const cls = status === "failed" ? "bad" : "warn";
  return `<span class="tag ${cls}">${escHtml(PUSH_STATUS_LABEL[status] || status)}</span>`;
}

function setPushUnread(n) {
  const v = Number(n);
  pushState.unread = Number.isFinite(v) && v >= 0 ? Math.trunc(v) : 0;
  const badge = $("#bellBadge");
  if (!badge) return;
  badge.textContent = pushState.unread > 99 ? "99+" : String(pushState.unread);
  badge.classList.toggle("hidden", pushState.unread <= 0);
  $("#btnBell").title = pushState.unread > 0 ? `站内推送（${pushState.unread} 条未读）` : "站内推送";
}
async function loadPushStrategies() {
  try {
    const d = await api("/api/strategies");
    const rows = Array.isArray(d) ? d : (d.strategies || []);
    const map = {};
    rows.forEach(s => { if (s && s.id) map[s.id] = s.name || s.id; });
    pushState.strategyMap = map;
    pushState.strategyLoaded = true;
    if (pushState.lastDetail) renderPushDetail(pushState.lastDetail);
  } catch (e) { /* 映射失败时 tier 直接展示策略 ID */ }
}
async function ensurePushStrategies() {
  if (!pushState.strategyLoaded) await loadPushStrategies();
}
async function loadPushUnread() {
  try {
    const d = await pushCall(PUSH_API.unreadCount);
    setPushUnread(d.unread);
  } catch (e) { /* 接口未就绪时保持无徽标，不打断页面 */ }
}

const PUSH_OUTCOME_BUCKET_LABEL = { direction: "方向", A: "A 档", B: "B 档" };
const PUSH_OUTCOME_STATUS_LABEL = {
  closed: "已平仓", pending: "待回填", filled: "待平仓", unfillable: "不可成交",
};
function renderPushOutcomeStats() {
  const box = $("#pushOutcomeStats");
  if (!box) return;
  const o = pushState.outcomes;
  const buckets = Array.isArray(o.buckets) ? o.buckets : [];
  if (!o.loaded) { box.innerHTML = `<div class="empty">加载中…</div>`; return; }
  const settled = buckets.reduce((n, b) => n + (Number(b.samples) || 0), 0);
  if (!buckets.length || settled === 0) {
    const scope = o.window ? `近 ${o.window} 个交易日` : "全部样本";
    const pending = o.pending;
    let pendingText = "";
    if (pending && typeof pending === "object") {
      const pa = Number(pending.A) || 0;
      const pb = Number(pending.B) || 0;
      if (pa + pb > 0) pendingText = `；待结算 A ${pa} 笔 / B ${pb} 笔`;
    }
    box.innerHTML = `<div class="empty push-outcome-empty">${escHtml(scope)}暂无已结算样本（T+1 开盘进场、持有期满结算）${escHtml(pendingText)}</div>`;
    return;
  }
  box.innerHTML = buckets.map(b => {
    const key = String(b.bucket || "").toLowerCase();
    const label = PUSH_OUTCOME_BUCKET_LABEL[key] || b.bucket || "—";
    const rate = b.win_rate;
    const nullRate = rate === null || rate === undefined;
    const samples = Number(b.samples) || 0;
    const display = samples === 0 ? "未到结算日"
      : (b.display || (nullRate ? "样本不足" : `${rate}%`));
    const sub = nullRate ? "" : `<div class="po-sub">${pushNumText(b.samples, 0)} 笔 / ${pushNumText(b.wins, 0)} 胜</div>`;
    return `<div class="push-outcome-card" data-bucket="${escHtml(key)}" data-rate="${nullRate ? "null" : escHtml(rate)}">
      <div class="po-label">${escHtml(label)}</div>
      <div class="po-value">${escHtml(display)}</div>
      ${sub}
    </div>`;
  }).join("");
}
async function outcomeTotal(status, bucket) {
  const qs = new URLSearchParams({ status, bucket, page: "1", page_size: "1" });
  try {
    const d = await pushCall(PUSH_API.outcomesList, { param: qs.toString() });
    return Number(d.total) || 0;
  } catch (e) { return null; }
}
async function loadPendingOutcomeCount() {
  // 待结算只统计 A/B 档；方向样本不混入。filled（已进场待平仓）与 pending（待回填）都算未结算
  const [af, ap, bf, bp] = await Promise.all([
    outcomeTotal("filled", "a"), outcomeTotal("pending", "a"),
    outcomeTotal("filled", "b"), outcomeTotal("pending", "b"),
  ]);
  if ([af, ap, bf, bp].some(v => v === null)) return null;
  return { A: af + ap, B: bf + bp };
}
async function loadPushOutcomeSummary() {
  const box = $("#pushOutcomeStats");
  if (box) box.innerHTML = `<div class="empty">加载中…</div>`;
  try {
    const [d, pending] = await Promise.all([
      pushCall(PUSH_API.outcomesSummary, { param: pushState.outcomes.window }),
      loadPendingOutcomeCount(),
    ]);
    pushState.outcomes = {
      window: pushState.outcomes.window,
      buckets: Array.isArray(d.buckets) ? d.buckets : [],
      cutoff: d.cutoff || null,
      fee_bps: d.fee_bps,
      pending,
      loaded: true,
    };
    renderPushOutcomeStats();
    const bits = [];
    if (pushState.outcomes.window) bits.push(`近 ${pushState.outcomes.window} 个交易日`);
    else bits.push("全部样本");
    if (d.cutoff) bits.push(`截至 ${d.cutoff}`);
    const meta = $("#pushOutcomeMeta");
    if (meta) meta.textContent = bits.join(" ｜ ");
  } catch (e) {
    pushState.outcomes.loaded = false;
    if (box) box.innerHTML = `<div class="empty push-error">统计暂不可用：${escHtml(e.message)}</div>`;
  }
}
function renderPushOutcomeRows(items) {
  if (!items.length) return `<div class="empty">暂无表现记录</div>`;
  const order = { direction: 0, A: 1, B: 2 };
  const sorted = items.slice().sort((a, b) => {
    const oa = order[String(a.bucket || "").toUpperCase()] ?? order[String(a.bucket || "").toLowerCase()] ?? 9;
    const ob = order[String(b.bucket || "").toUpperCase()] ?? order[String(b.bucket || "").toLowerCase()] ?? 9;
    return (oa - ob) || ((pushNum(a.rank) ?? 999) - (pushNum(b.rank) ?? 999));
  });
  return sorted.map(it => {
    const bucket = String(it.bucket || "");
    const bLabel = PUSH_OUTCOME_BUCKET_LABEL[bucket.toLowerCase()] || bucket || "—";
    const status = String(it.outcome_status || "pending");
    const sLabel = PUSH_OUTCOME_STATUS_LABEL[status] || status;
    const net = pushNum(it.net_pct);
    const closed = status === "closed" && it.entry_filled && net !== null;
    const pctText = closed ? `${pushNumText(net, 2, true)}%` : "—";
    const cls = closed ? (net > 0 ? "up" : (net < 0 ? "down" : "")) : "muted";
    const result = closed ? (net > 0 ? "胜" : (net < 0 ? "负" : "平")) : "";
    const dates = [it.entry_date, it.exit_date].filter(Boolean).join(" → ");
    return `<div class="push-outcome-row" data-bucket="${escHtml(bucket.toLowerCase())}" data-status="${escHtml(status)}">
      <span class="tag">${escHtml(bLabel)}</span>
      <span class="mono">${escHtml(it.code || "")}</span>
      <b>${escHtml(it.name || "")}</b>
      <span class="muted small">${escHtml(sLabel)}</span>
      ${dates ? `<span class="muted small">${escHtml(dates)}</span>` : ""}
      <span class="${cls}">${escHtml(pctText)}</span>
      ${result ? `<span class="${cls}">${result}</span>` : ""}
    </div>`;
  }).join("");
}
async function loadPushMessageOutcomes(mid) {
  const key = String(mid);
  const box = $("#pushOutcomeList");
  if (!box) return;
  const count = $("#pushOutcomeCount");
  const cached = pushState.outcomeDetailCache.get(key);
  if (cached) {
    box.innerHTML = renderPushOutcomeRows(cached);
    if (count) count.textContent = `（${cached.length} 笔）`;
    return;
  }
  box.innerHTML = `<div class="empty">加载中…</div>`;
  try {
    const d = await pushCall(PUSH_API.outcomesList, { param: `message_id=${encodeURIComponent(mid)}&page=1&page_size=200` });
    const rows = Array.isArray(d.items) ? d.items : [];
    pushState.outcomeDetailCache.set(key, rows);
    if (String(pushState.selId) !== key) return;
    box.innerHTML = renderPushOutcomeRows(rows);
    if (count) count.textContent = `（${rows.length} 笔）`;
  } catch (e) {
    if (String(pushState.selId) === key) {
      box.innerHTML = `<div class="empty push-error">表现明细加载失败：${escHtml(e.message)}</div>`;
    }
  }
}

function updatePushMeta() {
  if (!$("#pushMeta")) return;
  const total = pushState.total || pushState.list.length;
  $("#pushMeta").textContent = total
    ? `共 ${total} 条 ｜ 未读 ${pushState.unread} 条` : "";
}
function renderPushList() {
  const box = $("#pushList");
  if (!box) return;
  updatePushMeta();
  if (!pushState.list.length) {
    box.innerHTML = `<div class="empty">${pushState.listLoaded
      ? (pushState.filter === "unread" ? "没有未读推送" : "暂无推送")
      : "加载中…"}</div>`;
    return;
  }
  box.innerHTML = pushState.list.map(m => `
    <button class="push-item ${m.unread ? "unread" : ""} ${String(m.id) === String(pushState.selId) ? "active" : ""}" data-push-id="${escHtml(m.id)}">
      <div class="pi-top">
        ${pushKindTag(m.kind)}
        ${pushStatusTag(m.status)}
        ${m.late ? '<span class="tag late-tag" title="原定时间未生成，事后补发">补发</span>' : ""}
        ${m.unread ? '<span class="tag unread-tag">未读</span>' : ""}
        <span class="pi-title">${escHtml(m.title)}</span>
      </div>
      <div class="pi-summary">${escHtml(m.summary || "无摘要")}</div>
      <div class="pi-meta">${escHtml(m.trade_date || "—")} ｜ ${escHtml(PUSH_KIND_LABEL[m.kind] || "推送")}${PUSH_SLOT_TIME[m.kind] ? " " + PUSH_SLOT_TIME[m.kind] : ""}</div>
    </button>`).join("");
}
async function loadPushMessages(opts = {}) {
  const box = $("#pushList");
  if (!box) return;
  if (!opts.silent) box.innerHTML = `<div class="empty">加载中…</div>`;
  try {
    const qs = new URLSearchParams({ page: "1", page_size: "50" });
    if (pushState.filter === "unread") qs.set("unread_only", "1");
    const d = await pushCall(PUSH_API.list, { param: qs.toString() });
    const rows = Array.isArray(d.items) ? d.items : [];
    pushState.list = rows.map(pushMsgMeta);
    pushState.total = Number.isFinite(Number(d.total)) ? Number(d.total) : pushState.list.length;
    pushState.detailCache.clear();
    pushState.listLoaded = true;
    setPushUnread(d.unread);
    renderPushList();
  } catch (e) {
    pushState.listLoaded = true;
    box.innerHTML = `<div class="empty push-error">推送列表加载失败：${escHtml(e.message)}
      <div><button class="btn tiny" data-push-act="retry">重试</button></div></div>`;
  }
}
async function loadPush() {
  await loadPushMessages();
  await loadPushUnread();
  await loadPushOutcomeSummary();
  if (!pushState.selId && pushState.list.length) {
    await selectPushMessage(pushState.list[0].id, { markRead: false, autoScroll: false });
    scheduleAutoRead(pushState.list[0].id);
  }
}
async function markPushRead(id) {
  if (!id) return;
  const item = pushState.list.find(x => String(x.id) === String(id));
  const cached = pushState.detailCache.get(String(id));
  const target = item || cached;
  if (!target || target.status !== "published" || !target.unread) return;
  try {
    const r = await pushCall(PUSH_API.markRead, { param: id });
    [item, cached, ...Object.values(pushState.latest)].forEach(m => {
      if (m && String(m.id) === String(id)) { m.read = true; m.unread = false; m.read_at = r.read_at; }
    });
    setPushUnread(r.unread);
    if (pushState.filter === "unread" && item) pushState.list = pushState.list.filter(x => x !== item);
    renderPushList();
    rerenderPushCards();
    const btn = $("#btnPushMarkRead");
    if (btn) { btn.disabled = true; btn.textContent = "已读"; }
  } catch (e) { console.warn("标记已读失败", e); }
}
async function markAllPushRead() {
  try {
    const r = await pushCall(PUSH_API.readAll);
    pushState.list.forEach(x => { if (x.status === "published") { x.read = true; x.unread = false; } });
    pushState.detailCache.forEach(m => { if (m.status === "published") { m.read = true; m.unread = false; } });
    Object.values(pushState.latest).forEach(m => { if (m.status === "published") { m.read = true; m.unread = false; } });
    setPushUnread(r.unread);
    if (pushState.filter === "unread") pushState.list = [];
    renderPushList();
    rerenderPushCards();
    if (pushState.lastDetail) renderPushDetail(pushState.lastDetail);
    toast(`已全部标记为已读${r.updated ? `（${r.updated} 条）` : ""}`);
  } catch (e) { toast("操作失败：" + e.message, true); }
}
let autoReadTimer = null;
let pushListScrollTop = 0;
function scheduleAutoRead(id) {
  // 自动展示的最新一条，停留约 2 秒后自动标为已读；用户已切走则放弃
  if (autoReadTimer) clearTimeout(autoReadTimer);
  const target = String(id);
  autoReadTimer = setTimeout(() => {
    const tab = document.querySelector(".tab.active");
    if (!tab || tab.dataset.tab !== "push") return;
    if (String(pushState.selId) !== target) return;
    markPushRead(id);
  }, 1800);
}
function pushStickyOffset() {
  const tb = document.querySelector(".topbar");
  const tabs = document.querySelector(".tabs");
  return (tb ? tb.getBoundingClientRect().height : 0)
    + (tabs ? tabs.getBoundingClientRect().height : 0) + 8;
}
function focusPushDetail() {
  // 窄屏列表在上、详情在下：点消息后把详情滚到顶栏下方，避免再手动滚约 835px
  if (!window.matchMedia("(max-width:760px)").matches) return;
  const detail = $("#pushDetail");
  if (!detail) return;
  const listPanel = $(".push-list-panel");
  if (listPanel) pushListScrollTop = listPanel.scrollTop;
  const y = window.scrollY + detail.getBoundingClientRect().top - pushStickyOffset();
  window.scrollTo({ top: Math.max(0, y), behavior: "smooth" });
}
function backToPushList() {
  const listPanel = $(".push-list-panel");
  if (!listPanel) return;
  const y = window.scrollY + listPanel.getBoundingClientRect().top - pushStickyOffset() + 8;
  window.scrollTo({ top: Math.max(0, y), behavior: "smooth" });
  listPanel.scrollTop = pushListScrollTop;
}
async function selectPushMessage(id, opts = {}) {
  if (id === null || id === undefined || id === "") return;
  const auto = opts.markRead === false;
  pushState.selId = String(id);
  $$("#pushList .push-item").forEach(x => x.classList.toggle("active", x.dataset.pushId === String(id)));
  const box = $("#pushDetail");
  const cached = pushState.detailCache.get(String(id));
  if (cached) {
    await ensurePushStrategies();
    renderPushDetail(cached);
    if (!auto) markPushRead(id);
    if (opts.autoScroll !== false) focusPushDetail();
    return;
  }
  box.innerHTML = `<div class="empty">加载中…</div>`;
  try {
    const r = await pushCall(PUSH_API.detail, { param: id });
    const msg = pushMsgMeta(r.message);
    if (!msg.id) msg.id = id;
    pushState.detailCache.set(String(msg.id), msg);
    await ensurePushStrategies();
    renderPushDetail(msg);
    if (!auto) markPushRead(msg.id);
    if (opts.autoScroll !== false) focusPushDetail();
  } catch (e) {
    box.innerHTML = `<div class="empty push-error">推送详情加载失败：${escHtml(e.message)}</div>`;
  }
}
const PUSH_CARD_MOUNTS = {
  premarket: ["#pushCardPremarket", "#todayCardPre"],
  postmarket: ["#pushCardSignals", "#todayCardPost"],
  midday: ["#todayCardMidday"],
};
function renderPushCardMounts(kind) {
  const msg = pushState.latest[kind];
  const mounts = PUSH_CARD_MOUNTS[kind] || [];
  mounts.forEach(sel => {
    const mount = $(sel);
    if (mount && msg) mount.innerHTML = renderPushCard(msg);
  });
}
async function loadPushCard(kind) {
  const mounts = (PUSH_CARD_MOUNTS[kind] || []).map(sel => $(sel)).filter(Boolean);
  if (!mounts.length) return;
  try {
    const r = await pushCall(PUSH_API.latest, { param: { kind } });
    const msg = pushMsgMeta(r.message);
    pushState.latest[kind] = msg;
    if (msg.id) pushState.detailCache.set(String(msg.id), msg);
    renderPushCardMounts(kind);
  } catch (e) {
    mounts.forEach(mount => {
      mount.innerHTML = kind === "midday" && e.status === 404
        ? `<div class="push-card off muted small">今日暂无盘中资讯（11:32 未生成或不适用）</div>`
        : `<div class="push-card off muted small">${PUSH_KIND_LABEL[kind] || ""}推送暂不可用：${escHtml(e.message)}</div>`;
    });
  }
}
function openPushMessage(id) {
  if (id) pushState.selId = String(id);
  $('.tab[data-tab="push"]').click();
  if (id) { selectPushMessage(id); return; }
}

function pushDetailMeta(p, msg) {
  // 可见只保留 4 个阅读相关字段；其余技术字段收进折叠区，不再挤占首屏
  const d = p.data || {};
  const visible = [];
  if (p.trade_date || msg.trade_date) visible.push("交易日 " + (p.trade_date || msg.trade_date));
  if (msg.published_at) visible.push("发布 " + msg.published_at);
  const mq = normalizeQuote(d.quote);
  if (mq) visible.push(`行情 ${quoteTimeFull(mq)}（${QUOTE_SESSION_LABEL[mq.session]}）`);
  if (d.daily_date) visible.push("日线 " + d.daily_date);
  const tech = [];
  if (msg.generated_at || p.generated_at) tech.push("生成 " + (msg.generated_at || p.generated_at));
  if (d.data_date) tech.push("数据截止 " + d.data_date);
  if (String(d.scan_at ?? "").trim()) tech.push("扫描时间 " + String(d.scan_at).trim());
  if (d.scanned) tech.push(`扫描 ${d.scanned}${d.universe ? "/" + d.universe : ""} 只`);
  if (d.industry_coverage && d.industry_coverage.total) {
    tech.push(`行业覆盖 ${d.industry_coverage.covered ?? "—"}/${d.industry_coverage.total}`);
  }
  if (msg.version !== undefined && msg.version !== null) tech.push("版本 " + msg.version);
  if (p.schema_version !== undefined) tech.push("内容格式 " + p.schema_version);
  return { visible: visible.map(escHtml).join(" ｜ "), tech: tech.map(escHtml).join(" ｜ ") };
}
function pushToneClass(tone) {
  const t = String(tone || "");
  if (/进攻|积极|亢奋|强/.test(t)) return "bad";
  if (/防守|谨慎|退潮|弱/.test(t)) return "s2";
  return "";
}
function renderPushSection(sec, ctx) {
  if (!sec || typeof sec !== "object") return "";
  // 盘中档不出现 A/B 档、评分、买卖点（契约 §3.3 禁止字段）
  if (ctx && ctx.kind === "midday" && sec.type === "tier") return "";
  if (sec.type === "headline") {
    return `<div class="push-sec push-headline">
      <div class="ph-title">${escHtml(sec.title || "")}
        ${sec.tone ? `<span class="tag ${pushToneClass(sec.tone)}">${escHtml(sec.tone)}</span>` : ""}</div>
      ${sec.text ? `<div class="ph-text">${escHtml(sec.text)}</div>` : ""}
    </div>`;
  }
  if (sec.type === "directions") return renderPushDirections(sec, ctx);
  if (sec.type === "tier") return renderPushTier(sec);
  if (sec.type === "market") return renderPushMarket(sec, ctx);
  if (sec.type === "intraday_signals") return renderIntradaySignals(sec);
  if (sec.type === "intraday_review") return renderIntradayReview(sec);
  if (sec.type === "notice") {
    const level = String(sec.level || "info");
    const cls = level === "error" ? "bad" : (level === "warn" ? "warn" : "info");
    return `<div class="push-notice ${cls}">${escHtml(sec.text || "")}</div>`;
  }
  if (sec.type === "disclaimer") {
    return `<div class="push-disclaimer">${escHtml(sec.text || "")}</div>`;
  }
  return "";
}

/* ---------- 盘中档区块（契约 v1.6.0 §3） ---------- */
function middayMarket(sec) {
  const s = sec || {};
  const first = (...vals) => vals.find(v => v !== undefined);
  const br = s.breadth || {};
  const lim = s.limits || {};
  return {
    indices: Array.isArray(s.indices) ? s.indices : [],
    up: first(br.up, br.up_count, s.up, s.up_count),
    down: first(br.down, br.down_count, s.down, s.down_count),
    zt: first(lim.zt, lim.limit_up, s.zt, s.limit_up, s.limit_up_count),
    zb: first(lim.zb, lim.break, s.zb, s.break, s.break_count),
    dt: first(lim.dt, lim.limit_down, s.dt, s.limit_down, s.limit_down_count),
    amount: first(s.amount_yi, s.amount, s.turnover_yi, s.turnover),
    halfDay: s.volume_basis === "half_day_x2" || s.half_day_x2 === true,
  };
}
function renderPushMarket(sec, ctx) {
  const m = middayMarket(sec);
  const idx = m.indices.length
    ? m.indices.map(x => `<span class="stat">${escHtml(x.name || x.code || "指数")}
        <b class="${pctClass(pushNum(x.pct_chg))}">${fmt(x.price)}</b>
        <span class="${pctClass(pushNum(x.pct_chg))}">${fmt(x.pct_chg, 2, "%")}</span></span>`).join("")
    : `<span class="stat">指数<b>暂缺</b></span>`;
  const amount = (m.amount === null || m.amount === undefined)
    ? `<span class="stat">量能<b>暂缺</b></span>`
    : `<span class="stat">量能<b>${fmt(m.amount, 0, " 亿")}</b>${m.halfDay ? '<span class="tag s3">半日折算 ×2</span>' : ""}</span>`;
  const snap = (ctx && ctx.data && ctx.data.snapshot_at) || "11:32";
  return `<div class="push-sec push-market">
    <div class="push-sec-head"><h3>指数与量能 <span class="tag">盘中 ${escHtml(String(snap).slice(11, 16) || "11:32")}</span></h3>
      <span class="muted small">快照 ${escHtml(snap)}</span></div>
    <div class="stat-row">${idx}</div>
    <div class="stat-row">
      <span class="stat">涨 / 跌<b>${countText(m.up)} / ${countText(m.down)}</b></span>
      <span class="stat">涨停 / 炸板 / 跌停<b>${countText(m.zt)} / ${countText(m.zb)} / ${countText(m.dt)}</b></span>
      ${amount}
    </div>
    <div class="note">盘中口径：涨跌家数与涨跌停为 ${escHtml(snap)} 的快照统计，收盘会变化；量能按半日 ×2 折算（half_day_x2），缺失一律显示「暂缺」，不写 0。</div>
  </div>`;
}
function renderIntradaySignals(sec) {
  const items = (Array.isArray(sec.items) ? sec.items : []).slice(0, 5); // 契约上限 5 只
  const cards = items.map(it => {
    const code = String(it.code || "");
    const codeHtml = /^\d{6}$/.test(code)
      ? `<a class="code-link" data-code="${code}">${code}</a>`
      : `<span class="mono">${escHtml(code || "--")}</span>`;
    const pct = pushNum(it.pct_chg);
    const klLabel = it.key_level_type === "trigger" ? "触发位" : "支撑位";
    const tags = [];
    if (it.provisional === true) tags.push('<span class="tag warn">临时</span>');
    if (it.volume_basis === "half_day_x2") tags.push('<span class="tag s3">半日折算</span>');
    return `<div class="mis-item">
      <div class="mis-head">${codeHtml} <b>${escHtml(it.name || "")}</b>
        ${it.industry ? `<span class="tag">${escHtml(it.industry)}</span>` : ""}
        ${it.strategy_name || it.strategy ? `<span class="tag s1">${escHtml(it.strategy_name || it.strategy)}</span>` : ""}
        ${tags.join(" ")}
        <span class="muted small">${escHtml(String(it.matched_at || "").slice(11, 16))}</span>
      </div>
      <div class="mis-metrics">
        <span>11:32 价 <b>${pushNumText(it.price)}</b></span>
        <span class="${pctClass(pct)}">${pushNumText(pct, 2, true)}%</span>
        <span>${klLabel} <b>${pushNumText(it.key_level)}</b></span>
      </div>
    </div>`;
  }).join("");
  const body = items.length
    ? `<div class="mis-list">${cards}</div>`
    : `<div class="push-empty-card"><h4>盘中信号 0 只</h4><div>今日盘中暂无满足条件的战法信号</div></div>`;
  return `<div class="push-sec push-intraday">
    <div class="push-sec-head"><h3>盘中信号 <span class="tag">上限 5 只 · 同行业 ≤2</span></h3>
      <span class="muted small">盘中信号，收盘复核</span></div>
    ${body}
    <div class="mis-fixed">盘中信号，收盘复核，可能失效 ｜ S1（需次日确认）已跳过 ｜ 量能按半日 ×2 折算</div>
  </div>`;
}

/* ---------- 盘后复核（契约 v1.6.0 §4） ---------- */
const REVIEW_REASON_TEXT = {
  broke_key_level: "跌破关键位",
  not_matched_at_close: "收盘未再命中",
  data_missing: "数据缺失",
};
function renderIntradayReview(sec) {
  const cNum = v => (v === null || v === undefined ? "暂缺" : v);
  const counts = sec.counts || {};
  const inv = (Array.isArray(sec.invalidated) ? sec.invalidated : []).slice(0, 5); // 契约 ≤5
  const nw = (Array.isArray(sec.new) ? sec.new : []).slice(0, 3);                  // 契约 ≤3
  const codeHtml = it => {
    const code = String(it.code || "");
    return /^\d{6}$/.test(code) ? `<a class="code-link" data-code="${code}">${code}</a>` : escHtml(code || "--");
  };
  const tagLine = it => `${it.industry ? `<span class="tag">${escHtml(it.industry)}</span>` : ""}`
    + `${it.strategy ? `<span class="tag s1">${escHtml(it.strategy_name || it.strategy)}</span>` : ""}`;
  const invRows = inv.map(it => {
    const intr = pushNum(it.intraday_price), close = pushNum(it.close_price);
    const delta = (intr && close !== null) ? (close / intr - 1) * 100 : null;
    return `<div class="ir-row invalidated">
      <span class="tag bad">失效</span>
      ${codeHtml(it)} <b>${escHtml(it.name || "")}</b>
      ${tagLine(it)}
      <span class="muted small">盘中 ${pushNumText(intr)} → 收盘 ${pushNumText(close)}</span>
      ${delta === null ? "" : `<span class="${pctClass(delta)}">${delta > 0 ? "+" : ""}${delta.toFixed(2)}%</span>`}
      ${it.reason ? `<span class="muted small">${escHtml(REVIEW_REASON_TEXT[it.reason] || it.reason)}</span>` : ""}
    </div>`;
  }).join("");
  const newRows = nw.map(it => `<div class="ir-row new">
      <span class="tag ok">新增</span>
      ${codeHtml(it)} <b>${escHtml(it.name || "")}</b>
      ${tagLine(it)}
      <span class="muted small">现价 ${pushNumText(it.price)}</span>
      <span class="${pctClass(pushNum(it.pct_chg))}">${pushNumText(it.pct_chg, 2, true)}%</span>
    </div>`).join("");
  return `<div class="push-sec push-review">
    <div class="push-sec-head"><h3>盘中复核 <span class="tag">${escHtml(sec.date || "")}</span></h3>
      <span class="muted small">延续 ${cNum(counts.continued)} ｜ 失效 ${cNum(counts.invalidated)} ｜ 新增 ${cNum(counts.new)}</span></div>
    <div class="ir-grid">
      <div class="ir-block">
        <div class="ir-title">延续 <b>${cNum(counts.continued)}</b> 只</div>
        <div class="muted small">收盘仍命中同一战法且未破关键位；按契约延续只给计数，不列明细。</div>
      </div>
      <div class="ir-block">
        <div class="ir-title">失效 <b>${cNum(counts.invalidated)}</b> 只
          <span class="muted small">展示 ${inv.length} 条</span></div>
        ${invRows || '<div class="muted small">无失效明细</div>'}
      </div>
      <div class="ir-block">
        <div class="ir-title">新增 <b>${cNum(counts.new)}</b> 只
          <span class="muted small">展示 ${nw.length} 条</span></div>
        ${newRows || '<div class="muted small">无新增明细</div>'}
      </div>
    </div>
    <div class="note">计数为三类全量，明细按契约截断（失效 ≤5、新增 ≤3）；复核段不参与评分与胜率。</div>
  </div>`;
}
function renderPushDirections(sec, ctx) {
  const isPre = ctx.kind === "premarket";
  const isMid = ctx.kind === "midday";
  const items = Array.isArray(sec.items) ? sec.items : [];
  const count = pushNum(sec.count) !== null ? pushNum(sec.count) : items.length;
  const limit = pushNum(sec.limit) !== null ? pushNum(sec.limit) : 3;
  const asOf = sec.as_of_date || (ctx.data && ctx.data.data_date) || "—";
  const degraded = (Array.isArray(ctx.data && ctx.data.degraded) && ctx.data.degraded.includes("industry"))
    || /INDUSTRY_DEGRADED/.test(String((pushNotice(ctx.p) || {}).code || ""));
  const nonIndustry = sec.aggregation && sec.aggregation !== "industry";
  const emptyNotice = pushNotice(ctx.p, ["NO_LIMIT_UP", "NO_QUALIFIED_INDUSTRY"]);
  const head = `<div class="push-sec-head">
      <h3>${isMid ? "行业方向" : (isPre ? "今日关注方向" : "次日方向")}<span class="tag">行业聚合</span></h3>
      <span class="muted small">结构基于 ${escHtml(asOf)}${isMid ? " 11:32 盘中" : ""} 涨停${sec.candidates_count !== undefined ? ` ｜ 候选 ${pushNumText(sec.candidates_count, 0)} 个行业` : ""}</span>
    </div>
    <div class="muted small push-dirs-sub">按涨停家数 × 连板高度排序，上限 ${limit} 个；实际 ${count} 个${sec.unclassified_count ? `，未分类涨停 ${sec.unclassified_count} 只` : ""}${isMid ? "；盘中方向不列个股" : ""}</div>`;
  const warn = degraded ? `<div class="push-banner warn">行业数据覆盖不足，方向可能不完整</div>` : "";
  const wrongAgg = nonIndustry ? `<div class="push-banner warn">聚合维度为 ${escHtml(sec.aggregation)}，非契约约定的 industry，已按行业口径降级展示</div>` : "";
  let body;
  if (!items.length) {
    body = `<div class="push-empty-card">
      <h4>今日未形成方向</h4>
      <div>${escHtml((emptyNotice && emptyNotice.text) || "暂无满足门槛的行业")}</div>
    </div>`;
  } else {
    body = `<div class="push-dir-grid">${items.map((it, i) => renderPushDirection(it, i, ctx)).join("")}</div>`;
  }
  return `<div class="push-sec push-dirs">${head}${warn}${wrongAgg}${body}</div>`;
}
function renderPushDirection(it, idx, ctx) {
  const isMid = !!ctx && ctx.kind === "midday";
  const rank = pushNum(it.rank) !== null ? pushNum(it.rank) : idx + 1;
  const limitUp = pushNum(it.limit_up_count);
  const maxBoards = pushNum(it.max_boards);
  const sub = [];
  if (limitUp !== null) sub.push(`涨停 ${limitUp} 家`);
  if (maxBoards !== null) sub.push(`最高 ${maxBoards} 板`);
  if (pushNum(it.direction_score) !== null) sub.push(`强度 ${pushNumText(it.direction_score, 2)}`);
  const metrics = [];
  if (pushNum(it.pct_chg_avg) !== null) {
    metrics.push(`板块等权 <b class="${pctClass(pushNum(it.pct_chg_avg))}">${pushNumText(it.pct_chg_avg, 2, true)}%</b>`);
  }
  if (pushNum(it.rank_pct) !== null) metrics.push(`涨幅排名 <b>${pushNumText(it.rank_pct, 0)}</b>`);
  if (it.net_inflow_yi !== null && it.net_inflow_yi !== undefined && pushNum(it.net_inflow_yi) !== null) {
    metrics.push(`资金净额 <b class="${pctClass(pushNum(it.net_inflow_yi))}">${pushNumText(it.net_inflow_yi, 1, true)} 亿</b>`);
  }
  const dist = (it.board_dist && typeof it.board_dist === "object")
    ? ["1", "2", "3", "4+"].filter(k => (pushNum(it.board_dist[k]) || 0) > 0)
      .map(k => `<span class="bd-chip">${k} 板 ${pushNumText(it.board_dist[k], 0)}</span>`).join("")
    : "";
  const members = isMid ? [] : (Array.isArray(it.members) ? it.members : []);
  const membersHtml = members.length ? members.map(m => {
    const code = String(m.code || "");
    const codeHtml = /^\d{6}$/.test(code)
      ? `<a class="code-link" data-code="${code}">${code}</a>`
      : `<span class="mono">${escHtml(code || "代码缺失")}</span>`;
    const meta = [];
    if (pushNum(m.boards) !== null && pushNum(m.boards) >= 1) meta.push(`${pushNumText(m.boards, 0)} 板`);
    if (pushNum(m.pct_chg) !== null) meta.push(`<span class="${pctClass(pushNum(m.pct_chg))}">${pushNumText(m.pct_chg, 2, true)}%</span>`);
    if (pushNum(m.close) !== null) meta.push(`收 ${pushNumText(m.close)}`);
    return `<span class="pm-item">${codeHtml} ${escHtml(m.name || "")}${meta.length ? ` <span class="muted small">${meta.join(" · ")}</span>` : ""}</span>`;
  }).join("") : `<span class="muted small">暂无代表标的</span>`;
  return `<div class="push-dir-card">
    <div class="pdc-head">
      <h4>${escHtml(rank)}. ${escHtml(it.industry || "行业缺失")}</h4>
      <span class="muted small">${sub.length ? escHtml(sub.join(" · ")) : "涨停结构数据缺失"}</span>
    </div>
    ${metrics.length ? `<div class="pdc-metrics">${metrics.map(x => `<span>${x}</span>`).join("")}</div>` : ""}
    ${dist ? `<div class="pdc-dist">${dist}</div>` : ""}
    <div class="pdc-line"><span class="pdc-label">逻辑</span>${escHtml(it.logic || "暂无驱动逻辑")}</div>
    ${isMid ? "" : `<div class="pdc-line"><span class="pdc-label">代表</span><span class="pdc-members">${membersHtml}</span></div>`}
    <div class="pdc-rules">
      <span><b class="ok">成立</b>${escHtml(it.trigger || "未提供")}</span>
      <span><b class="bad">失效</b>${escHtml(it.invalidate || "未提供")}</span>
    </div>
  </div>`;
}
function renderPushTier(sec) {
  const tier = String(sec.tier || "").trim().toUpperCase();
  const items = Array.isArray(sec.items) ? sec.items : [];
  if (!items.length) return ""; // 契约：空档不出现，占位卡也不补
  const title = sec.title || (tier === "A" ? "A 档核心清单" : (tier === "B" ? "B 档观察清单" : "个股清单"));
  const cards = items.map(it => {
    const code = String(it.code || "");
    const codeHtml = /^\d{6}$/.test(code)
      ? `<a class="code-link" data-code="${code}">${code}</a>`
      : `<span class="mono">${escHtml(code || "--")}</span>`;
    const strategyIds = Array.isArray(it.strategies) ? it.strategies : [];
    const names = strategyIds.map(id => pushState.strategyMap[id] || id).filter(Boolean);
    const close = pushNum(it.close);
    const pct = pushNum(it.pct_chg);
    const score = pushNum(it.score);
    const boards = pushNum(it.boards);
    const levels = [];
    if (tier === "A" && pushNum(it.buy_ref) !== null) {
      const range = Array.isArray(it.buy_range) && it.buy_range.length === 2
        ? `（${pushNumText(it.buy_range[0])}–${pushNumText(it.buy_range[1])}）` : "";
      levels.push(`参考买点 ${pushNumText(it.buy_ref)}${range}`);
    }
    if (pushNum(it.stop_loss) !== null) levels.push(`止损 ${pushNumText(it.stop_loss)}`);
    if (pushNum(it.target_price) !== null) levels.push(`目标 ${pushNumText(it.target_price)}`);
    if (it.hold_days) levels.push(`持有 ${escHtml(it.hold_days)}`);
    if (it.amount !== null && it.amount !== undefined && pushNum(it.amount) !== null) {
      levels.push(`成交额 ${fmtMoney(it.amount)}`);
    }
    return `<div class="push-tier-item">
      <div class="pti-head">${codeHtml} <b>${escHtml(it.name || "")}</b>
        ${it.industry ? `<span class="tag">${escHtml(it.industry)}</span>` : ""}
        <span class="muted small">${close !== null ? "收盘 " + pushNumText(close) : ""}${pct !== null ? ` ｜ <span class="${pctClass(pct)}">${pushNumText(pct, 2, true)}%</span>` : ""}</span>
        ${boards !== null && boards >= 1 ? `<span class="tag">${pushNumText(boards, 0)} 板</span>` : ""}
        ${Array.isArray(it.risk_flags) && it.risk_flags.includes("new_stock") ? '<span class="tag warn">次新</span>' : ""}
        ${Array.isArray(it.risk_flags) && it.risk_flags.includes("unlock_soon") ? '<span class="tag bad">解禁临近</span>' : ""}
        ${score !== null ? `<span class="tag">评分 ${pushNumText(score, 0)}</span>` : ""}
      </div>
      ${names.length ? `<div class="pti-tactics">${names.map(t => `<span class="tag s1">${escHtml(t)}</span>`).join("")}</div>` : ""}
      ${it.reason ? `<div class="pti-reason">${escHtml(it.reason)}</div>` : ""}
      ${levels.length ? `<div class="pti-levels">${levels.join(" ｜ ")}</div>` : ""}
    </div>`;
  }).join("");
  return `<div class="push-sec"><div class="push-sec-head"><h3>${escHtml(title)}</h3><span class="muted small">日线评分口径 ｜ A 档 ≥75 ｜ B 档 65–74</span></div>
    <div class="push-tier-list">${cards}</div></div>`;
}
function renderPushDetail(msg) {
  const p = msg.payload || {};
  const kind = p.kind || msg.kind || "";
  const status = msg.status || "";
  const data = p.data || {};
  const sections = Array.isArray(p.sections) ? p.sections : [];
  const v = parseSchemaVersion(p.schema_version);
  const majorBlocked = v.known && v.major !== 1;
  const newerMinor = v.known && v.major === 1 && v.minor > 1;
  const headHtml = pushSection(p, "headline");
  const canRead = status === "published";
  const hasCopy = !!msg.text || sections.length > 0;
  const readBtn = !canRead ? ""
    : `<button class="btn tiny ghost" id="btnPushMarkRead" data-push-act="mark-read" ${msg.unread ? "" : "disabled"}>${msg.unread ? "标为已读" : "已读"}</button>`;
  const meta = pushDetailMeta(p, msg);
  const head = `<div class="push-detail-head">
      <div>
        <div class="pd-title">${pushKindTag(kind)}
          ${pushStatusTag(status)}
          ${msg.late ? '<span class="tag late-tag" title="原定时间未生成，事后补发">补发</span>' : ""}
          ${escHtml(p.trade_date || msg.trade_date || "")} ${escHtml((headHtml && headHtml.title) || msg.title)}</div>
        <div class="pd-meta muted small">${meta.visible}</div>
        ${meta.tech ? `<details class="push-tech"><summary>技术信息</summary><div>${meta.tech}</div></details>` : ""}
      </div>
      <div class="row-actions">
        <button class="btn tiny ghost push-back-list" data-push-act="back-list">← 返回列表</button>
        <button class="btn tiny" data-push-act="copy" ${hasCopy ? "" : "disabled"}>复制纯文本</button>
        ${readBtn}
      </div>
    </div>`;
  let banners = "";
  if (status === "failed") {
    banners += `<div class="push-banner bad">生成失败：${escHtml(msg.error || "未提供失败原因")}</div>`;
  } else if (status === "draft") {
    banners += `<div class="push-banner warn">该推送为草稿，尚未发布，内容可能还会更新。</div>`;
  }
  if (!String(data.scan_at ?? "").trim()) {
    banners += `<div class="push-banner warn">扫描时间未知：本条推送未提供扫描时间，不以生成时间或数据日期代替。</div>`;
  }
  if (kind === "midday") {
    const mq = normalizeQuote(data.quote);
    const noticeCodes = sections.filter(s => s && s.type === "notice").map(s => s.code);
    if ((mq && mq.degraded) || noticeCodes.includes("MIDDAY_DATA_MISSING")) {
      const rs = (mq && mq.reason) || "MIDDAY_DATA_MISSING";
      banners += `<div class="push-banner warn">盘中降级：${escHtml(QUOTE_REASON_TEXT[rs] || "盘中数据缺失")}。本条不展示盘中信号，页面数字仍按日线口径。</div>`;
    }
  }
  if (majorBlocked) {
    banners += `<div class="push-banner bad">内容版本为 ${escHtml(p.schema_version)}，超出当前前端支持的 1.x，仅展示标题与提示；请升级前端后查看完整内容。</div>`;
  } else if (newerMinor) {
    banners += `<div class="push-banner warn">内容版本较新（${escHtml(p.schema_version)}），部分区块可能未展示。</div>`;
  } else if (!v.known && p.schema_version !== undefined) {
    banners += `<div class="push-banner warn">无法识别内容版本 ${escHtml(p.schema_version)}，已按已知字段降级展示。</div>`;
  }
  const ctx = { p, kind, data, sections };
  let body = sections
    .filter(s => !majorBlocked || ["headline", "notice"].includes(s && s.type))
    .map(s => renderPushSection(s, ctx)).join("");
  if (!body) {
    body = `<div class="empty">${escHtml(msg.text || (status === "failed" ? "该推送生成失败，暂无内容" : "该推送暂无可展示区块"))}</div>`;
  }
  const outcomeFold = (status !== "failed" && msg.id) ? `<details class="push-outcome-fold" id="pushOutcomeFold">
      <summary>表现明细 <span class="muted small" id="pushOutcomeCount"></span></summary>
      <div id="pushOutcomeList" class="push-outcome-list"><div class="empty">展开后加载…</div></div>
    </details>` : "";
  pushState.lastDetail = msg;
  pushState.selId = String(msg.id);
  $("#pushDetail").innerHTML = head + banners + `<div class="push-body">${body}</div>` + outcomeFold;
  $$("#pushList .push-item").forEach(x => x.classList.toggle("active", x.dataset.pushId === String(msg.id)));
  const fold = $("#pushOutcomeFold");
  if (fold) fold.addEventListener("toggle", () => { if (fold.open) loadPushMessageOutcomes(msg.id); });
}
function rerenderPushCards() {
  Object.keys(PUSH_CARD_MOUNTS).forEach(kind => renderPushCardMounts(kind));
}
function pushTierCounts(p) {
  const out = { A: null, B: null };
  ((p && p.sections) || []).forEach(s => {
    if (!s || s.type !== "tier") return;
    const t = String(s.tier || "").toUpperCase();
    if (t === "A" || t === "B") out[t] = Array.isArray(s.items) ? s.items.length : 0;
  });
  return out;
}
function renderMiddayCard(msg) {
  const p = msg.payload || {};
  const h = pushSection(p, "headline") || {};
  const mk = middayMarket(pushSection(p, "market"));
  const dirs = pushSection(p, "directions");
  const dirItems = (dirs && Array.isArray(dirs.items)) ? dirs.items : [];
  const dirCount = dirs ? (pushNum(dirs.count) !== null ? pushNum(dirs.count) : dirItems.length) : null;
  const sigSec = pushSection(p, "intraday_signals");
  const sigItems = (sigSec && Array.isArray(sigSec.items)) ? sigSec.items.slice(0, 5) : [];
  const idxText = mk.indices.length
    ? mk.indices.slice(0, 3).map(x =>
      `${escHtml(x.name || "")} <b class="${pctClass(pushNum(x.pct_chg))}">${fmt(x.price)}</b>
       <span class="${pctClass(pushNum(x.pct_chg))}">${fmt(x.pct_chg, 2, "%")}</span>`).join("  ")
    : `<b class="warn">指数暂缺</b>`;
  const stats = [
    `指数 ${idxText}`,
    `量能 <b>${mk.amount === null || mk.amount === undefined ? "暂缺" : fmt(mk.amount, 0, " 亿")}</b>${mk.halfDay ? '<span class="tag s3">半日折算</span>' : ""}`,
    `涨停/炸板/跌停 <b>${countText(mk.zt)} / ${countText(mk.zb)} / ${countText(mk.dt)}</b>`,
    `方向 <b>${dirCount === null ? "暂缺" : dirCount}</b> 个`,
    `盘中信号 <b>${sigItems.length}</b> 只`,
  ];
  const text = msg.status === "failed"
    ? `生成失败：${msg.error || "未提供失败原因"}`
    : (h.text || msg.summary || "暂无内容");
  return `<div class="push-card summary midday">
    <div class="pc-head">
      ${pushKindTag("midday")}
      <span class="muted small">11:32</span>
      ${pushStatusTag(msg.status)}
      ${msg.late ? '<span class="tag late-tag" title="原定时间未生成，事后补发">补发</span>' : ""}
      <b>${escHtml(p.trade_date || msg.trade_date || "")} ${escHtml(h.title || msg.title || "")}</b>
      ${msg.unread ? '<span class="tag warn">未读</span>' : ""}
      <span class="pc-actions">${msg.id ? `<button class="btn tiny ghost" data-push-open="${escHtml(msg.id)}">查看全文</button>` : ""}</span>
    </div>
    <div class="pc-text one-line">${escHtml(text)}</div>
    <div class="pc-stats">${stats.join(" ｜ ")}</div>
    <div class="pc-tip"><span class="tag warn">盘中信号，收盘复核</span><span class="tag s3">半日折算 ×2</span></div>
  </div>`;
}
function renderPushCard(msg) {
  const p = msg.payload || {};
  const kind = p.kind || msg.kind;
  if (kind === "midday") return renderMiddayCard(msg);
  const h = pushSection(p, "headline") || {};
  const dirs = pushSection(p, "directions");
  const items = (dirs && Array.isArray(dirs.items)) ? dirs.items : [];
  const count = dirs ? (pushNum(dirs.count) !== null ? pushNum(dirs.count) : items.length) : null;
  const scanAt = p.data && String(p.data.scan_at ?? "").trim();
  const tc = pushTierCounts(p);
  const text = msg.status === "failed"
    ? `生成失败：${msg.error || "未提供失败原因"}`
    : (h.text || msg.summary || "暂无内容");
  const stats = [];
  if (tc.A !== null) stats.push(`A <b>${tc.A}</b> 只`);
  if (tc.B !== null) stats.push(`B <b>${tc.B}</b> 只`);
  if (count !== null) stats.push(`方向 <b>${count}</b> 个`);
  if (p.data) stats.push(scanAt ? `扫描 ${escHtml(scanAt)}` : `<b class="warn">扫描时间未知</b>`);
  if (msg.unread) stats.push(`<b class="warn">未读</b>`);
  return `<div class="push-card summary">
    <div class="pc-head">
      ${pushKindTag(kind)}
      <span class="muted small">${escHtml(PUSH_SLOT_TIME[kind] || "")}</span>
      ${pushStatusTag(msg.status)}
      ${msg.late ? '<span class="tag late-tag" title="原定时间未生成，事后补发">补发</span>' : ""}
      <b>${escHtml(p.trade_date || msg.trade_date || "")} ${escHtml(h.title || msg.title || "")}</b>
      ${h.tone ? `<span class="tag ${pushToneClass(h.tone)}">${escHtml(h.tone)}</span>` : ""}
      <span class="pc-actions">${msg.id
        ? `<button class="btn tiny ghost" data-push-open="${escHtml(msg.id)}">查看全文</button>`
        : ""}</span>
    </div>
    <div class="pc-text one-line">${escHtml(text)}</div>
    <div class="pc-stats">${stats.join(" ｜ ")}</div>
  </div>`;
}

/* ================= 今日（首屏结论 + 摘要卡） ================= */
function renderTodayConclusion() {
  const box = $("#todayConclusion");
  if (!box) return;
  const today = localDayStr();
  const isPublished = m => !!(m && m.id && m.status === "published");
  const pm = pushState.latest.postmarket;
  const md = pushState.latest.midday;
  const pre = pushState.latest.premarket;
  let msg = null;
  let relation = "";
  // 先取当天的（盘后 > 盘中 > 盘前），当天都没有才回退到最近一次；07:50 不再被昨日盘后抢占
  if (isPublished(pm) && pushMsgDay(pm) === today) {
    msg = pm; relation = "today";
  } else if (isPublished(md) && pushMsgDay(md) === today) {
    msg = md; relation = "today";
  } else if (isPublished(pre) && pushMsgDay(pre) === today) {
    msg = pre; relation = "today";
  } else if (isPublished(pm)) {
    msg = pm; relation = "recent";
  } else if (isPublished(md)) {
    msg = md; relation = "recent";
  } else if (isPublished(pre)) {
    msg = pre; relation = "recent";
  }
  if (!msg) {
    box.innerHTML = `<div class="tc-head"><b>今日结论</b></div>
      <div class="empty">今日暂无已发布推送，可到「推送」查看历史消息。</div>`;
    return;
  }
  const p = msg.payload || {};
  const h = pushSection(p, "headline") || {};
  const dirs = pushSection(p, "directions");
  const items = (dirs && Array.isArray(dirs.items)) ? dirs.items : [];
  const inds = items.slice(0, 3).map(x => x.industry).filter(Boolean);
  const tc = pushTierCounts(p);
  const kind = p.kind || msg.kind;
  const kindLabel = PUSH_KIND_LABEL[kind] || "推送";
  const day = pushMsgDay(msg);
  const title = relation === "today" ? "今日结论" : `最近一次 ${dayShort(day)} ${kindLabel}`;
  const slot = PUSH_SLOT_TIME[kind] || "";
  const bits = [`${day} ${kindLabel}${slot ? " " + slot : ""}`];
  if (tc.A !== null || tc.B !== null) {
    bits.push(`A ${tc.A === null ? "—" : tc.A} 只 / B ${tc.B === null ? "—" : tc.B} 只（日线）`);
  }
  if (inds.length) bits.push(`方向：${inds.join("、")}`);
  if (h.tone) bits.push(`基调：${h.tone}`);
  const line = bits.filter(Boolean).join(" ｜ ");
  const summary = h.text || msg.summary || "";
  const chips = items.slice(0, 3).map((it, i) => `<span class="pcc-dir"><b>${escHtml(it.rank || i + 1)}</b>${escHtml(it.industry || "行业缺失")}${pushNum(it.limit_up_count) !== null ? `<i>${pushNumText(it.limit_up_count, 0)} 家涨停</i>` : ""}</span>`).join("");
  box.innerHTML = `<div class="tc-head">
      <span class="tag ${pushKindClass(kind)}">${kindLabel}</span>
      <b>${escHtml(title)}</b>
      <span class="pc-actions">
        <button class="btn tiny" data-push-open="${escHtml(msg.id)}">查看全文</button>
      </span>
    </div>
    <div class="tc-line">${escHtml(line)}</div>
    ${summary ? `<div class="tc-sub">${escHtml(summary)}</div>` : ""}
    ${chips ? `<div class="tc-chips">${chips}</div>` : ""}`;
}
async function loadToday() {
  await Promise.all([loadPushCard("premarket"), loadPushCard("postmarket"), loadPushCard("midday")]);
  renderTodayConclusion();
}

function pushPlainText(msg) {
  const p = msg.payload || {};
  const kind = p.kind || msg.kind || "";
  const lines = [];
  const kindTitle = kind === "premarket" ? "盘前热点"
    : (kind === "postmarket" ? "盘后选股" : (kind === "midday" ? "盘中资讯" : "站内推送"));
  lines.push(`【${kindTitle}】${p.trade_date || msg.trade_date || ""}`);
  const meta = [];
  if (p.data && p.data.data_date) meta.push(`数据截止 ${p.data.data_date}`);
  if (p.generated_at) meta.push(`生成 ${p.generated_at}`);
  if (p.data && p.data.scanned) meta.push(`扫描 ${p.data.scanned}${p.data.universe ? "/" + p.data.universe : ""} 只`);
  if (p.data) meta.push(p.data.scan_at && String(p.data.scan_at).trim() ? `扫描时间 ${p.data.scan_at}` : "扫描时间未知");
  if (meta.length) lines.push(meta.join(" ｜ "));
  const sections = Array.isArray(p.sections) ? p.sections : [];
  sections.forEach(sec => {
    if (!sec || typeof sec !== "object") return;
    if (sec.type === "headline") {
      lines.push("");
      lines.push([sec.title, sec.text].filter(Boolean).join("："));
    } else if (sec.type === "directions") {
      lines.push("");
      lines.push(kind === "premarket" ? "今日关注方向（行业聚合）" : "次日方向（行业聚合）");
      if (sec.as_of_date) lines.push(`结构基于 ${sec.as_of_date} 涨停`);
      const items = Array.isArray(sec.items) ? sec.items : [];
      if (!items.length) {
        const n = pushNotice(p, ["NO_LIMIT_UP", "NO_QUALIFIED_INDUSTRY"]);
        lines.push(`今日未形成方向${n && n.text ? "：" + n.text : ""}`);
      }
      items.forEach((it, i) => {
        const bits = [];
        if (pushNum(it.limit_up_count) !== null) bits.push(`涨停 ${pushNumText(it.limit_up_count, 0)} 家`);
        if (pushNum(it.max_boards) !== null) bits.push(`最高 ${pushNumText(it.max_boards, 0)} 板`);
        if (pushNum(it.pct_chg_avg) !== null) bits.push(`板块等权 ${pushNumText(it.pct_chg_avg, 2, true)}%`);
        if (pushNum(it.net_inflow_yi) !== null) bits.push(`资金净额 ${pushNumText(it.net_inflow_yi, 1, true)} 亿`);
        lines.push(`${it.rank || i + 1}. ${it.industry || "行业缺失"}${bits.length ? `（${bits.join(" · ")}）` : ""}`);
        if (it.logic) lines.push(`   逻辑：${it.logic}`);
        const members = Array.isArray(it.members) ? it.members : [];
        if (members.length) {
          lines.push("   代表：" + members.map(m => `${m.code || ""} ${m.name || ""}${pushNum(m.boards) !== null && pushNum(m.boards) >= 1 ? `（${pushNumText(m.boards, 0)} 板）` : ""}`).join("、"));
        }
        const rules = [];
        if (it.trigger) rules.push(`成立：${it.trigger}`);
        if (it.invalidate) rules.push(`失效：${it.invalidate}`);
        if (rules.length) lines.push("   " + rules.join(" ｜ "));
      });
    } else if (sec.type === "tier") {
      const tier = String(sec.tier || "").trim().toUpperCase();
      lines.push("");
      lines.push(sec.title || (tier === "A" ? "A 档核心清单" : (tier === "B" ? "B 档观察清单" : "个股清单")));
      lines.push("评分口径：A 档 ≥75 ｜ B 档 65–74");
      (Array.isArray(sec.items) ? sec.items : []).forEach(it => {
        const head = [`· ${it.code || ""} ${it.name || ""}`];
        if (pushNum(it.close) !== null) head.push(`收盘 ${pushNumText(it.close)}`);
        if (pushNum(it.pct_chg) !== null) head.push(`${pushNumText(it.pct_chg, 2, true)}%`);
        if (pushNum(it.boards) !== null && pushNum(it.boards) >= 1) head.push(`${pushNumText(it.boards, 0)} 板`);
        if (pushNum(it.score) !== null) head.push(`评分 ${pushNumText(it.score, 0)}`);
        lines.push(head.join("  "));
        const names = (Array.isArray(it.strategies) ? it.strategies : [])
          .map(id => pushState.strategyMap[id] || id).filter(Boolean);
        if (names.length) lines.push(`  策略：${names.join(" + ")}`);
        if (it.reason) lines.push(`  理由：${it.reason}`);
        const levels = [];
        if (tier === "A" && pushNum(it.buy_ref) !== null) {
          const range = Array.isArray(it.buy_range) && it.buy_range.length === 2
            ? `（${pushNumText(it.buy_range[0])}–${pushNumText(it.buy_range[1])}）` : "";
          levels.push(`参考买点 ${pushNumText(it.buy_ref)}${range}`);
        }
        if (pushNum(it.stop_loss) !== null) levels.push(`止损 ${pushNumText(it.stop_loss)}`);
        if (pushNum(it.target_price) !== null) levels.push(`目标 ${pushNumText(it.target_price)}`);
        if (it.hold_days) levels.push(`持有 ${it.hold_days}`);
        if (levels.length) lines.push(`  ${levels.join(" ｜ ")}`);
      });
    } else if (sec.type === "market") {
      const m = middayMarket(sec);
      lines.push("");
      lines.push("指数与量能");
      if (m.indices.length) {
        lines.push(m.indices.map(x => `${x.name || ""} ${pushNumText(x.price)} ${pushNumText(x.pct_chg, 2, true)}%`).join("、"));
      }
      lines.push(`涨/跌 ${countText(m.up)}/${countText(m.down)} ｜ 涨停/炸板/跌停 ${countText(m.zt)}/${countText(m.zb)}/${countText(m.dt)}`
        + ` ｜ 量能 ${m.amount === null || m.amount === undefined ? "暂缺" : pushNumText(m.amount, 0) + " 亿"}${m.halfDay ? "（半日×2）" : ""}`);
    } else if (sec.type === "intraday_signals") {
      lines.push("");
      lines.push("盘中信号（收盘复核）");
      const mis = (Array.isArray(sec.items) ? sec.items : []).slice(0, 5);
      if (!mis.length) lines.push("盘中信号 0 只");
      mis.forEach(it => {
        lines.push(`· ${it.code || ""} ${it.name || ""}（${it.industry || "行业未知"}）${it.strategy_name || it.strategy || ""}`
          + ` 11:32 价 ${pushNumText(it.price)} ${pushNumText(it.pct_chg, 2, true)}% ${it.key_level_type === "trigger" ? "触发位" : "支撑位"} ${pushNumText(it.key_level)}`);
      });
      lines.push("盘中信号，收盘复核，可能失效；量能按半日 ×2 折算。");
    } else if (sec.type === "intraday_review") {
      const counts = sec.counts || {};
      lines.push("");
      lines.push(`盘中复核（${sec.date || ""}）：延续 ${countText(counts.continued)} ｜ 失效 ${countText(counts.invalidated)} ｜ 新增 ${countText(counts.new)}`);
      (Array.isArray(sec.invalidated) ? sec.invalidated : []).slice(0, 5).forEach(it => {
        lines.push(`· 失效 ${it.code || ""} ${it.name || ""} ${pushNumText(it.intraday_price)} → ${pushNumText(it.close_price)}${it.reason ? "（" + (REVIEW_REASON_TEXT[it.reason] || it.reason) + "）" : ""}`);
      });
      (Array.isArray(sec.new) ? sec.new : []).slice(0, 3).forEach(it => {
        lines.push(`· 新增 ${it.code || ""} ${it.name || ""} 现价 ${pushNumText(it.price)} ${pushNumText(it.pct_chg, 2, true)}%`);
      });
    } else if (sec.type === "notice" || sec.type === "disclaimer") {
      if (sec.text) { lines.push(""); lines.push(sec.text); }
    }
  });
  return lines.join("\n").replace(/\n{3,}/g, "\n\n").trim();
}
async function copyPlainText(text) {
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch (e) { /* 回退到 execCommand */ }
  const ta = document.createElement("textarea");
  ta.value = text;
  ta.style.position = "fixed";
  ta.style.top = "-1000px";
  ta.style.opacity = "0";
  document.body.appendChild(ta);
  ta.select();
  let ok = false;
  try { ok = document.execCommand("copy"); } catch (e) { ok = false; }
  ta.remove();
  return ok;
}

$("#btnBell").addEventListener("click", () => $('.tab[data-tab="push"]').click());
$("#btnPushReload").addEventListener("click", () => loadPush());
$("#btnPushReadAll").addEventListener("click", markAllPushRead);
$("#pushOutcomeWindow").addEventListener("click", e => {
  const btn = e.target.closest("button[data-window]");
  if (!btn) return;
  $$("#pushOutcomeWindow button").forEach(x => x.classList.remove("active"));
  btn.classList.add("active");
  pushState.outcomes.window = Number(btn.dataset.window) || 0;
  loadPushOutcomeSummary();
});
$("#pushFilterSeg").addEventListener("click", e => {
  const btn = e.target.closest("button");
  if (!btn) return;
  $$("#pushFilterSeg button").forEach(x => x.classList.remove("active"));
  btn.classList.add("active");
  pushState.filter = btn.dataset.filter;
  loadPushMessages();
});
$("#pushList").addEventListener("click", e => {
  const item = e.target.closest("[data-push-id]");
  if (!item) return;
  selectPushMessage(item.dataset.pushId);
});
document.addEventListener("click", e => {
  const open = e.target.closest("[data-push-open]");
  if (open) { openPushMessage(open.dataset.pushOpen); return; }
  const act = e.target.closest("[data-push-act]");
  if (!act) return;
  const action = act.dataset.pushAct;
  if (action === "retry") { loadPush(); return; }
  if (action === "back-list") { backToPushList(); return; }
  if (action === "mark-read") {
    const msg = pushState.detailCache.get(String(pushState.selId));
    if (msg) markPushRead(msg.id);
    return;
  }
  if (action === "copy") {
    const msg = pushState.detailCache.get(String(pushState.selId));
    if (!msg) { toast("详情尚未加载", true); return; }
    const text = msg.text || pushPlainText(msg);
    copyPlainText(text).then(ok => toast(ok ? "已复制纯文本" : "复制失败，请手动选择文本", !ok));
  }
});

/* ================= 持仓与自选 ================= */
const HOLD_COLS = 18;
/* 持仓 v2 本地 UI 状态：编辑中的标的、展开的明细、编辑中的单笔、行内错误、后端能力探测 */
const holdUI = {
  v2: null, editingId: null, expanded: new Set(), lotEditId: null,
  rowErr: {}, lotErr: {},
};
function holdItem(id) {
  return ((state.holdings && state.holdings.items) || []).find(x => String(x.id) === String(id)) || null;
}
function holdLotCount(x) {
  if (x.lot_count !== null && x.lot_count !== undefined) return Number(x.lot_count);
  return Array.isArray(x.lots) ? x.lots.length : 0;
}
function holdIsMulti(x) { return holdLotCount(x) >= 2; }

async function loadHoldings() {
  try {
    const r = await api("/api/portfolio");
    state.holdings = r;
    if (!Array.isArray(r.items)) r.items = [];
    // 契约 §14.1 步骤 6：GET 必须内联 lots 与 portfolio_total，才算 v2 后端
    holdUI.v2 = r.items.every(x => Array.isArray(x.lots))
      && Object.prototype.hasOwnProperty.call(r, "portfolio_total");
    holdUI.editingId = null; holdUI.lotEditId = null; holdUI.rowErr = {}; holdUI.lotErr = {};
    const keep = new Set(r.items.map(x => String(x.id)));
    Array.from(holdUI.expanded).forEach(id => { if (!keep.has(String(id))) holdUI.expanded.delete(id); });
    renderHoldSummary();
    renderHoldAlerts();
    renderHoldTable();
    renderHoldApiHint();
    $("#holdCaliber").textContent = `口径：${r.caliber || "-"} ｜ 数据日期 ${r.as_of || "-"}`;
  } catch (e) { toast("持仓加载失败：" + e.message, true); }
}

function renderHoldSummary() {
  const r = state.holdings || {};
  const items = r.items || [];
  $("#holdSummary").textContent =
    `持仓 ${r.holds == null ? items.filter(x => x.kind === "hold").length : r.holds}`
    + ` ｜ 自选 ${r.watches == null ? items.filter(x => x.kind !== "hold").length : r.watches}`
    + ` ｜ 触发提醒 ${r.alerts == null ? 0 : r.alerts}`;
  const t = r.portfolio_total;
  const el = $("#holdTotal");
  if (!t) {
    el.textContent = "组合合计 --";
    el.title = "组合合计由持仓 v2 后端实时派生（契约 §5.2 portfolio_total）";
    return;
  }
  const pnl = t.pnl_amount == null ? "--" : fmt(t.pnl_amount);
  const pct = t.pnl_pct == null ? "--" : fmt(t.pnl_pct, 2, "%");
  el.textContent = `组合市值 ${t.market_value == null ? "--" : fmt(t.market_value)} ｜ 浮盈 ${pnl}（${pct}）`;
  el.title = `组合合计：仓位占比分母=${t.weight_basis || "market_value"}，覆盖 ${t.covered_items == null ? "-" : t.covered_items} 只`;
}

function renderHoldAlerts() {
  const alerts = [];
  ((state.holdings && state.holdings.items) || []).forEach(x => (x.triggers || []).forEach(t => alerts.push(
    `<div class="hint"><b>${escHtml(x.code)} ${escHtml(x.name || "")}</b><span>[${escHtml(t.action)}] `
    + `${escHtml(t.type)}：${escHtml(t.detail)}</span></div>`)));
  $("#holdAlerts").innerHTML = alerts.length
    ? `<div class="hint-title">今日触发提醒（${alerts.length} 条）</div>` + alerts.join("") : "";
}

function renderHoldApiHint() {
  const el = $("#holdApiHint");
  const btn = $("#btnHoldAdd");
  if (!el) return;
  if (btn) {
    btn.disabled = !holdUI.v2;
    btn.title = holdUI.v2 ? "" : "后端未升级到持仓 v2，暂不能新增（避免旧 POST 的空值覆盖）";
  }
  if (holdUI.v2) { el.classList.add("hidden"); el.innerHTML = ""; return; }
  el.innerHTML = "<b>只读模式</b>：当前后端未返回 <span class=\"mono\">lots / portfolio_total</span>"
    + "（仍是 r11-final），没有 PATCH 与明细接口。为避免保存失败或整行覆盖，本页的编辑、明细与新增暂不启用；"
    + "后端按契约 §14.1 上线后自动恢复。";
  el.classList.remove("hidden");
}

function renderHoldTable() {
  const table = $("#holdTable");
  table.querySelectorAll("tbody").forEach(t => t.remove());
  const items = (state.holdings && state.holdings.items) || [];
  if (!items.length) {
    const tb = document.createElement("tbody");
    tb.innerHTML = `<tr><td colspan="${HOLD_COLS}" class="empty">尚未添加持仓或自选</td></tr>`;
    table.appendChild(tb);
    return;
  }
  items.forEach(x => table.appendChild(buildHoldGroup(x)));
}

function buildHoldGroup(x) {
  const tb = document.createElement("tbody");
  tb.className = "hold-group";
  tb.dataset.hid = String(x.id);
  tb.innerHTML = holdGroupRows(x);
  return tb;
}
function holdGroupRows(x) {
  let html = holdMainRow(x);
  if (holdUI.editingId === x.id) html += holdEditRow(x);
  if (holdUI.expanded.has(x.id)) html += holdLotsRow(x);
  return html;
}
function rerenderHoldGroup(id) {
  const g = $(`#holdTable tbody.hold-group[data-hid="${id}"]`);
  const x = holdItem(id);
  if (!g || !x) { renderHoldTable(); return; }
  g.innerHTML = holdGroupRows(x);
}
function flashHoldRow(id) {
  const row = $(`#holdTable tr.hold-row[data-hid="${id}"]`);
  if (!row) return;
  row.classList.add("seen-highlight");
  setTimeout(() => row.classList.remove("seen-highlight"), 2000);
}

function holdTargetHtml(x) {
  const out = [];
  if (x.take_profit_price !== null && x.take_profit_price !== undefined) {
    out.push(`<span class="target tp${x.hit_take_profit ? " hit" : ""}" title="止盈价 ${fmt(x.take_profit_price)}">`
      + `止盈 ${fmt(x.take_profit_price)}${x.hit_take_profit ? " · 已到" : ""}</span>`);
  }
  if (x.stop_loss_price !== null && x.stop_loss_price !== undefined) {
    out.push(`<span class="target sl${x.hit_stop_loss ? " hit" : ""}" title="止损价 ${fmt(x.stop_loss_price)}">`
      + `止损 ${fmt(x.stop_loss_price)}${x.hit_stop_loss ? " · 已到" : ""}</span>`);
  }
  return out.length ? `<div class="target-list">${out.join("")}</div>` : '<span class="muted">--</span>';
}
function holdDaysText(x) {
  if (x.hold_days === null || x.hold_days === undefined) return "--";
  const partial = x.hold_days_partial
    ? '<span class="partial-tag" title="存在未填买入日期的笔，实际天数可能更长">≥</span>' : "";
  return `${x.hold_days} 天${partial}`;
}

function holdMainRow(x) {
  const lotCount = holdLotCount(x);
  const isHold = x.kind ? x.kind === "hold" : lotCount > 0;
  const cost = (x.avg_cost !== null && x.avg_cost !== undefined) ? x.avg_cost : x.cost;
  const editing = holdUI.editingId === x.id;
  const expanded = holdUI.expanded.has(x.id);
  const trig = (x.triggers || []).map(t =>
    `<span class="trigger ${t.level === "warn" ? "warn" : ""}" title="${escHtml(t.detail || "")}">`
    + `${escHtml(t.type)} · ${escHtml(t.action)}</span>`).join("")
    || '<span class="muted small">无触发</span>';
  const ops = [];
  if (holdUI.v2) {
    ops.push(`<button class="btn tiny ghost hold-edit" data-id="${x.id}">${editing ? "编辑中" : "编辑"}</button>`);
    ops.push(`<button class="btn tiny ghost hold-expand" data-id="${x.id}" aria-expanded="${expanded}">`
      + `明细${lotCount ? "·" + lotCount : ""}</button>`);
  }
  ops.push(`<button class="btn tiny ghost hold-del" data-id="${x.id}">移除</button>`);
  return `<tr class="hold-row${x.triggers && x.triggers.length ? " alert-row" : ""}${editing ? " editing" : ""}"
      data-hid="${x.id}" data-code="${escHtml(x.code)}">
    <td class="mono"><a class="code-link" data-code="${escHtml(x.code)}">${escHtml(x.code)}</a>${isHold ? "" : '<span class="kind-tag">自选</span>'}</td>
    <td>${escHtml(x.name || "")}</td>
    <td class="mono">${fmt(x.price)}</td>
    <td class="mono ${pctClass(x.pct_chg)}">${fmt(x.pct_chg, 2, "%")}</td>
    <td class="mono">${cost === null || cost === undefined ? '<span class="muted">--</span>' : fmt(cost)}${lotCount >= 2 ? `<span class="lot-badge" title="多笔买入（${lotCount} 笔），按股数加权">${lotCount}笔</span>` : ""}</td>
    <td class="mono">${x.shares === null || x.shares === undefined ? "--" : fmt(x.shares, 0)}</td>
    <td class="mono">${x.position_value === null || x.position_value === undefined ? "--" : fmt(x.position_value)}</td>
    <td class="mono ${pctClass(x.pnl_amount)}">${x.pnl_amount === null || x.pnl_amount === undefined ? "--" : fmt(x.pnl_amount)}${x.pnl_partial ? '<span class="partial-tag" title="部分股数未录成本，未计入浮盈">部分</span>' : ""}</td>
    <td class="mono ${pctClass(x.pnl_pct)}">${x.pnl_pct === null || x.pnl_pct === undefined ? "--" : fmt(x.pnl_pct, 2, "%")}</td>
    <td class="mono" data-cell="weight">${x.weight_pct === null || x.weight_pct === undefined ? "--" : fmt(x.weight_pct, 2, "%")}</td>
    <td class="mono">${holdDaysText(x)}</td>
    <td class="target-cell">${holdTargetHtml(x)}</td>
    <td class="mono">${fmt(x.ma3)}</td>
    <td class="mono">${fmt(x.ma21)}</td>
    <td class="mono">${x.limit_low === null || x.limit_low === undefined ? "--" : fmt(x.limit_low)}
      <div class="muted small">${escHtml(x.limit_day || "")}</div></td>
    <td class="trig-cell">${trig}${x.error ? `<div class="muted small">${escHtml(x.error)}</div>` : ""}</td>
    <td class="muted small note-cell">${escHtml(x.note || "")}</td>
    <td class="hold-ops">${ops.join("")}</td>
  </tr>`;
}

function holdEditRow(x) {
  const lots = Array.isArray(x.lots) ? x.lots : [];
  const multi = holdIsMulti(x);
  const lot0 = lots[0] || {};
  const cost = (x.avg_cost !== null && x.avg_cost !== undefined) ? x.avg_cost : x.cost;
  const err = holdUI.rowErr[x.id];
  const ro = multi ? ' readonly aria-readonly="true"' : "";
  return `<tr class="hold-edit-row" data-hid="${x.id}"><td colspan="${HOLD_COLS}">
    <form class="hold-edit-form" data-hid="${x.id}">
      <div class="he-line">
        <label>成本价 <input data-f="cost" type="number" step="0.01" min="0" inputmode="decimal"
          value="${cost === null || cost === undefined ? "" : cost}"${ro}></label>
        <label>股数 <input data-f="shares" type="number" step="1" min="0" inputmode="numeric"
          value="${x.shares === null || x.shares === undefined ? "" : x.shares}"${ro}></label>
        <label class="grow">备注 <input data-f="note" maxlength="60" value="${escHtml(x.note || "")}"
          placeholder="打板 / 低吸 / 接力"></label>
      </div>
      <div class="he-line">
        <label>买入日期 <input data-f="buy_date" type="date" value="${escHtml(lot0.buy_date || "")}"${ro}></label>
        <label>止盈价 <input data-f="take_profit_price" type="number" step="0.01" min="0" inputmode="decimal"
          value="${x.take_profit_price === null || x.take_profit_price === undefined ? "" : x.take_profit_price}"></label>
        <label>止损价 <input data-f="stop_loss_price" type="number" step="0.01" min="0" inputmode="decimal"
          value="${x.stop_loss_price === null || x.stop_loss_price === undefined ? "" : x.stop_loss_price}"></label>
        <span class="he-actions">
          <button class="btn tiny primary" data-act="hold-save" data-id="${x.id}">保存</button>
          <button class="btn tiny ghost" data-act="hold-cancel" data-id="${x.id}">取消</button>
        </span>
      </div>
      <div class="he-hint">${multi
        ? "该标的有 " + holdLotCount(x) + " 笔买入：成本价 / 股数 / 买入日期请在「明细」里逐笔修改（此处只读）。"
        : "只提交改动过的字段；清空某项才会显式清除该项。Enter 保存，Esc 取消。"}</div>
      ${err ? `<div class="hold-err" role="alert">${escHtml(err.msg)}</div>` : ""}
    </form>
  </td></tr>`;
}

function holdLotsRow(x) {
  const lots = (Array.isArray(x.lots) ? x.lots.slice() : []).sort((a, b) => Number(a.id) - Number(b.id));
  const rows = lots.map(l => {
    if (holdUI.lotEditId === l.id) {
      return `<tr class="lot-edit" data-lot="${l.id}">
        <td><input data-lf="buy_date" type="date" value="${escHtml(l.buy_date || "")}"></td>
        <td><input data-lf="price" type="number" step="0.01" min="0" inputmode="decimal" value="${l.price === null || l.price === undefined ? "" : l.price}"></td>
        <td><input data-lf="shares" type="number" step="1" min="0" inputmode="numeric" value="${l.shares === null || l.shares === undefined ? "" : l.shares}"></td>
        <td class="mono">${l.price != null && l.shares != null ? fmt(l.price * l.shares) : "--"}</td>
        <td class="lot-ops">
          <button class="btn tiny primary" data-act="lot-save" data-id="${x.id}" data-lot="${l.id}">保存</button>
          <button class="btn tiny ghost" data-act="lot-cancel" data-id="${x.id}">取消</button>
        </td>
      </tr>`;
    }
    return `<tr data-lot="${l.id}">
      <td>${l.buy_date ? escHtml(l.buy_date) : '<span class="muted">未填</span>'}</td>
      <td class="mono">${l.price === null || l.price === undefined ? "--" : fmt(l.price)}</td>
      <td class="mono">${l.shares === null || l.shares === undefined ? "--" : fmt(l.shares, 0)}</td>
      <td class="mono">${l.price != null && l.shares != null ? fmt(l.price * l.shares) : "--"}</td>
      <td class="lot-ops">
        <button class="btn tiny ghost" data-act="lot-edit" data-id="${x.id}" data-lot="${l.id}">改</button>
        <button class="btn tiny ghost" data-act="lot-del" data-id="${x.id}" data-lot="${l.id}">删</button>
      </td>
    </tr>`;
  }).join("");
  return `<tr class="hold-lots-row" data-hid="${x.id}"><td colspan="${HOLD_COLS}">
    <div class="lots-box">
      <div class="lots-head">
        <b>买入明细（${lots.length} 笔）</b>
        <span class="muted small">加权成本 ${(x.avg_cost === null || x.avg_cost === undefined) ? "--" : fmt(x.avg_cost)}
          ｜ 合计股数 ${(x.shares === null || x.shares === undefined) ? "--" : fmt(x.shares, 0)}
          ｜ 止盈/止损为标的级，不按笔设置</span>
      </div>
      <table class="lots-table">
        <thead><tr><th>买入日期</th><th>成本价</th><th>股数</th><th>金额</th><th>操作</th></tr></thead>
        <tbody>${rows || '<tr><td colspan="5" class="empty">暂无买入记录（自选）</td></tr>'}</tbody>
      </table>
      <div class="lot-add">
        <input data-la="buy_date" type="date" title="买入日期">
        <input data-la="price" type="number" step="0.01" min="0" inputmode="decimal" placeholder="成本价">
        <input data-la="shares" type="number" step="1" min="0" inputmode="numeric" placeholder="股数">
        <button class="btn tiny primary" data-act="lot-add" data-id="${x.id}">追加一笔</button>
      </div>
      <div class="lot-err" role="alert"></div>
    </div>
  </td></tr>`;
}

/* ---------- 写请求：只发改动字段（契约 §14.2 三条铁律） ---------- */
function holdPatchError(msg, field) {
  const e = new Error(msg);
  e.fieldErr = true;
  e.field = field || "";
  return e;
}
function buildHoldPatch(x, form) {
  const lots = Array.isArray(x.lots) ? x.lots : [];
  const multi = holdIsMulti(x);
  const body = {};
  const get = f => {
    const el = form.querySelector(`[data-f="${f}"]`);
    return el ? String(el.value).trim() : "";
  };
  const note = get("note");
  const origNote = x.note == null ? "" : String(x.note);
  if (note !== origNote) {
    if (note.length > 50) throw holdPatchError("备注最多 50 字", "note");
    body.note = note === "" ? null : note;
  }
  ["take_profit_price", "stop_loss_price"].forEach(k => {
    const raw = get(k);
    const orig = (x[k] === null || x[k] === undefined || x[k] === "") ? null : Number(x[k]);
    if (raw === "") { if (orig !== null) body[k] = null; return; }
    const n = Number(raw);
    if (!Number.isFinite(n) || n <= 0) {
      throw holdPatchError(k === "take_profit_price" ? "止盈价需大于 0" : "止损价需大于 0", k);
    }
    if (orig === null || Math.abs(orig - n) > 1e-9) body[k] = Math.round(n * 100) / 100;
  });
  const tp = ("take_profit_price" in body) ? body.take_profit_price
    : (x.take_profit_price == null ? null : Number(x.take_profit_price));
  const sl = ("stop_loss_price" in body) ? body.stop_loss_price
    : (x.stop_loss_price == null ? null : Number(x.stop_loss_price));
  if (tp !== null && sl !== null && tp <= sl) throw holdPatchError("止盈价需大于止损价", "take_profit_price");
  if (multi) return body;   // 多笔：成本/股数/日期禁发，否则后端 409
  const rawCost = get("cost");
  const origCost = (x.avg_cost === null || x.avg_cost === undefined)
    ? (x.cost === null || x.cost === undefined ? null : Number(x.cost)) : Number(x.avg_cost);
  if (rawCost === "") { if (origCost !== null) body.cost = null; }
  else {
    const n = Number(rawCost);
    if (!Number.isFinite(n) || n <= 0) throw holdPatchError("成本价需大于 0，最多 2 位小数", "cost");
    if (Math.abs(n * 100 - Math.round(n * 100)) > 1e-6) throw holdPatchError("成本价最多 2 位小数", "cost");
    if (origCost === null || Math.abs(origCost - n) > 1e-9) body.cost = Math.round(n * 100) / 100;
  }
  const rawShares = get("shares");
  const origShares = (x.shares === null || x.shares === undefined) ? null : Number(x.shares);
  if (rawShares === "") { if (origShares !== null) body.shares = null; }
  else {
    const n = Number(rawShares);
    if (!Number.isFinite(n) || !Number.isInteger(n) || n <= 0) throw holdPatchError("股数需为正整数", "shares");
    if (origShares === null || origShares !== n) body.shares = n;
  }
  const rawDate = get("buy_date");
  const origDate = (lots[0] && lots[0].buy_date) || "";
  if (rawDate !== origDate) {
    if (rawDate && rawDate > localDayStr()) throw holdPatchError("买入日期不合法，且不能晚于今天", "buy_date");
    body.buy_date = rawDate === "" ? null : rawDate;
  }
  return body;
}

function applyHoldResult(data) {
  const item = data && data.item;
  if (!item || !state.holdings) return;
  const items = state.holdings.items || (state.holdings.items = []);
  const idx = items.findIndex(x => String(x.id) === String(item.id));
  if (idx >= 0) items[idx] = item; else items.push(item);
  if (data.totals) {
    state.holdings.portfolio_total = data.totals;
    const mv = Number(data.totals.market_value);
    items.forEach(x => {
      if (x === item) return;   // 服务端已按同一分母算好
      x.weight_pct = (x.position_value != null && Number.isFinite(mv) && mv > 0)
        ? Math.round(x.position_value / mv * 10000) / 100 : null;
    });
  }
  state.holdings.holds = items.filter(x => x.kind === "hold").length;
  state.holdings.watches = items.filter(x => x.kind !== "hold").length;
  renderHoldSummary();
  renderHoldAlerts();
  if (!$(`#holdTable tbody.hold-group[data-hid="${item.id}"]`)) renderHoldTable();
  else rerenderHoldGroup(item.id);
  // 其它行的仓位占比随分母变化，逐格更新（不整表重渲染）
  items.forEach(x => {
    const cell = $(`#holdTable tbody.hold-group[data-hid="${x.id}"] [data-cell="weight"]`);
    if (cell) cell.innerHTML = x.weight_pct == null ? "--" : fmt(x.weight_pct, 2, "%");
  });
}

function holdErrorText(r) {
  const d = (r.data && typeof r.data === "object") ? r.data : {};
  return { code: d.code || "", detail: d.detail || "", field: d.field || "" };
}
function handleHoldWriteError(r, id, scope) {
  const { code, detail, field } = holdErrorText(r);
  const msg = detail || `保存失败（HTTP ${r.status}）`;
  if (r.status === 400) {
    if (code === "EMPTY_PATCH" || code === "UNKNOWN_FIELD") {
      toast("保存失败，请刷新重试", true);
      return;
    }
    if (scope === "lot") { holdSetLotErr(id, msg); toast(msg, true); return; }
    // 400：保持编辑态与已填内容，只额外显示行内红字（契约 §14.4）
    const form = $(`#holdTable tbody.hold-group[data-hid="${id}"] .hold-edit-form`);
    const typed = form ? holdFormValues(form) : null;
    holdUI.rowErr[id] = { msg, field };
    rerenderHoldGroup(id);
    if (typed) holdRestoreValues(id, typed);
    toast(msg, true);
    return;
  }
  if (r.status === 404) {
    toast(`${msg || "条目不存在，可能已被移除"}，已重新拉取`, true);
    loadHoldings();
    return;
  }
  if (r.status === 409 && code === "PORTFOLIO_MULTI_LOT") {
    toast(msg || "该股票有多笔买入，请展开明细逐笔修改", true);
    holdUI.expanded.add(id);
    // 不重建表单：已填内容必须保留，只把成本/股数/日期改只读并补出明细
    const g = $(`#holdTable tbody.hold-group[data-hid="${id}"]`);
    if (g) {
      g.querySelectorAll('.hold-edit-form [data-f="cost"], .hold-edit-form [data-f="shares"], .hold-edit-form [data-f="buy_date"]')
        .forEach(el => { el.readOnly = true; el.setAttribute("aria-readonly", "true"); });
      const hint = g.querySelector(".hold-edit-form .he-hint");
      if (hint) hint.textContent = "该股票有多笔买入：成本价 / 股数 / 买入日期请在「明细」里逐笔修改（此处只读）。";
      if (!g.querySelector(".hold-lots-row")) g.insertAdjacentHTML("beforeend", holdLotsRow(holdItem(id)));
    }
    return;
  }
  if (r.status === 409 && code === "PORTFOLIO_EXISTS") {
    toast(msg || "该股票已在列表中，请点该行「编辑」修改", true);
    flashHoldRow(id);
    return;
  }
  toast(detail || "保存失败，请重试", true);
}

function holdSetBusy(scopeEl, busy) {
  if (!scopeEl) return;
  scopeEl.querySelectorAll("button").forEach(b => { b.disabled = !!busy; });
}

async function saveHoldRow(id) {
  const x = holdItem(id);
  const g = $(`#holdTable tbody.hold-group[data-hid="${id}"]`);
  const form = g && g.querySelector(".hold-edit-form");
  if (!x || !form) return;
  let body;
  try { body = buildHoldPatch(x, form); }
  catch (e) {
    if (e.fieldErr) {
      holdUI.rowErr[id] = { msg: e.message, field: e.field };
      const keepVals = holdFormValues(form);
      rerenderHoldGroup(id);
      holdRestoreValues(id, keepVals);
      return;
    }
    toast(e.message, true);
    return;
  }
  if (!Object.keys(body).length) {
    holdUI.rowErr[id] = { msg: "没有需要保存的字段（未做任何改动）", field: "" };
    rerenderHoldGroup(id);
    return;
  }
  holdSetBusy(form, true);
  const r = await apiResult(`/api/portfolio/${id}`, { method: "PATCH", body: JSON.stringify(body) });
  if (r.ok && r.data && r.data.item) {
    holdUI.editingId = null;
    delete holdUI.rowErr[id];
    applyHoldResult(r.data);
    toast("已保存");
    flashHoldRow(id);
    return;
  }
  handleHoldWriteError(r, id, "row");
}
function holdFormValues(form) {
  const out = {};
  form.querySelectorAll("[data-f]").forEach(el => { out[el.dataset.f] = el.value; });
  return out;
}
function holdRestoreValues(id, vals) {
  const form = $(`#holdTable tbody.hold-group[data-hid="${id}"] .hold-edit-form`);
  if (!form) return;
  Object.keys(vals).forEach(f => {
    const el = form.querySelector(`[data-f="${f}"]`);
    if (el) el.value = vals[f];
  });
  const err = holdUI.rowErr[id];
  if (err && err.field) {
    const el = form.querySelector(`[data-f="${err.field}"]`);
    if (el && el.focus) el.focus();
  }
}

function holdSetLotErr(id, msg) {
  holdUI.lotErr[id] = { msg };
  const el = $(`#holdTable tbody.hold-group[data-hid="${id}"] .lot-err`);
  if (el) el.textContent = msg;
}

async function saveHoldLot(id, lotId) {
  const g = $(`#holdTable tbody.hold-group[data-hid="${id}"]`);
  const tr = g && g.querySelector(`tr.lot-edit[data-lot="${lotId}"]`);
  const x = holdItem(id);
  if (!tr || !x) return;
  const lot = (x.lots || []).find(l => String(l.id) === String(lotId)) || {};
  const body = {};
  const get = f => {
    const el = tr.querySelector(`[data-lf="${f}"]`);
    return el ? String(el.value).trim() : "";
  };
  try {
    const rawPrice = get("price");
    const origPrice = (lot.price === null || lot.price === undefined) ? null : Number(lot.price);
    if (rawPrice === "") { if (origPrice !== null) body.price = null; }
    else {
      const n = Number(rawPrice);
      if (!Number.isFinite(n) || n <= 0) throw holdPatchError("成本价需大于 0，最多 2 位小数", "price");
      if (origPrice === null || Math.abs(origPrice - n) > 1e-9) body.price = Math.round(n * 100) / 100;
    }
    const rawShares = get("shares");
    const origShares = (lot.shares === null || lot.shares === undefined) ? null : Number(lot.shares);
    if (rawShares === "") { if (origShares !== null) body.shares = null; }
    else {
      const n = Number(rawShares);
      if (!Number.isFinite(n) || !Number.isInteger(n) || n <= 0) throw holdPatchError("股数需为正整数", "shares");
      if (origShares !== n) body.shares = n;
    }
    const rawDate = get("buy_date");
    const origDate = lot.buy_date || "";
    if (rawDate !== origDate) {
      if (rawDate && rawDate > localDayStr()) throw holdPatchError("买入日期不合法，且不能晚于今天", "buy_date");
      body.buy_date = rawDate === "" ? null : rawDate;
    }
  } catch (e) {
    holdSetLotErr(id, e.message);
    return;
  }
  if (!Object.keys(body).length) { holdSetLotErr(id, "没有需要保存的字段（未做任何改动）"); return; }
  holdSetBusy(tr, true);
  const r = await apiResult(`/api/portfolio/${id}/lots/${lotId}`, { method: "PATCH", body: JSON.stringify(body) });
  if (r.ok && r.data && r.data.item) {
    holdUI.lotEditId = null;
    delete holdUI.lotErr[id];
    applyHoldResult(r.data);
    toast("该笔已保存");
    return;
  }
  handleHoldWriteError(r, id, "lot");
  if (!r.ok) holdSetBusy(tr, false);
}

async function addHoldLot(id) {
  const g = $(`#holdTable tbody.hold-group[data-hid="${id}"]`);
  const box = g && g.querySelector(".lot-add");
  if (!box) return;
  const body = {};
  const rawDate = box.querySelector('[data-la="buy_date"]').value.trim();
  const rawPrice = box.querySelector('[data-la="price"]').value.trim();
  const rawShares = box.querySelector('[data-la="shares"]').value.trim();
  try {
    if (rawPrice) {
      const n = Number(rawPrice);
      if (!Number.isFinite(n) || n <= 0) throw holdPatchError("成本价需大于 0，最多 2 位小数", "price");
      body.price = Math.round(n * 100) / 100;
    }
    if (rawShares) {
      const n = Number(rawShares);
      if (!Number.isFinite(n) || !Number.isInteger(n) || n <= 0) throw holdPatchError("股数需为正整数", "shares");
      body.shares = n;
    }
    if (rawDate) {
      if (rawDate > localDayStr()) throw holdPatchError("买入日期不合法，且不能晚于今天", "buy_date");
      body.buy_date = rawDate;
    }
  } catch (e) {
    holdSetLotErr(id, e.message);
    return;
  }
  if (!Object.keys(body).length) { holdSetLotErr(id, "每笔至少填写成本价或股数"); return; }
  holdSetBusy(box, true);
  const r = await apiResult(`/api/portfolio/${id}/lots`, { method: "POST", body: JSON.stringify(body) });
  if (r.ok && r.data && r.data.item) {
    holdUI.expanded.add(id);
    holdUI.lotEditId = null;
    delete holdUI.lotErr[id];
    applyHoldResult(r.data);
    toast("已追加一笔");
    return;
  }
  handleHoldWriteError(r, id, "lot");
  if (!r.ok) holdSetBusy(box, false);
}

async function deleteHoldLot(id, lotId) {
  if (!confirm("删除这一笔买入记录？")) return;
  const r = await apiResult(`/api/portfolio/${id}/lots/${lotId}`, { method: "DELETE" });
  if (r.ok && r.data && r.data.item) {
    holdUI.lotEditId = null;
    delete holdUI.lotErr[id];
    applyHoldResult(r.data);
    toast(r.data.item.lot_count === 0 ? "该笔已删除，标的自选保留" : "该笔已删除");
    return;
  }
  if (r.status === 404) { toast("该笔买入记录不存在，已重新拉取", true); loadHoldings(); return; }
  toast(holdErrorText(r).detail || "删除失败，请重试", true);
}

async function deleteHoldItem(id) {
  if (!confirm("移除该持仓/自选？其全部买入明细会一并删除。")) return;
  const r = await apiResult(`/api/portfolio/${id}`, { method: "DELETE" });
  if (r.ok) {
    holdUI.expanded.delete(id);
    if (holdUI.editingId === id) holdUI.editingId = null;
    const items = (state.holdings && state.holdings.items) || [];
    const idx = items.findIndex(x => String(x.id) === String(id));
    if (idx >= 0) items.splice(idx, 1);
    const g = $(`#holdTable tbody.hold-group[data-hid="${id}"]`);
    if (g) g.remove();
    if (!items.length) renderHoldTable();
    renderHoldSummary();
    renderHoldAlerts();
    toast("已移除");
    return;
  }
  if (r.status === 404) { toast("条目不存在，可能已被移除，已重新拉取", true); loadHoldings(); return; }
  toast(holdErrorText(r).detail || "移除失败，请重试", true);
}

$("#holdTable").addEventListener("click", e => {
  const act = e.target.closest("[data-act]");
  if (act) {
    const id = Number(act.dataset.id);
    const lotId = act.dataset.lot ? Number(act.dataset.lot) : null;
    if (act.dataset.act === "hold-save") saveHoldRow(id);
    else if (act.dataset.act === "hold-cancel") { holdUI.editingId = null; delete holdUI.rowErr[id]; rerenderHoldGroup(id); }
    else if (act.dataset.act === "lot-edit") { holdUI.lotEditId = lotId; rerenderHoldGroup(id); }
    else if (act.dataset.act === "lot-cancel") { holdUI.lotEditId = null; rerenderHoldGroup(id); }
    else if (act.dataset.act === "lot-save") saveHoldLot(id, lotId);
    else if (act.dataset.act === "lot-del") deleteHoldLot(id, lotId);
    else if (act.dataset.act === "lot-add") addHoldLot(id);
    return;
  }
  const edit = e.target.closest(".hold-edit");
  if (edit) {
    const id = Number(edit.dataset.id);
    holdUI.editingId = holdUI.editingId === id ? null : id;
    delete holdUI.rowErr[id];
    rerenderHoldGroup(id);
    const form = $(`#holdTable tbody.hold-group[data-hid="${id}"] .hold-edit-form`);
    const first = form && form.querySelector('[data-f="cost"]:not([readonly])');
    if (first) first.focus();
    return;
  }
  const exp = e.target.closest(".hold-expand, .lot-badge");
  if (exp) {
    const id = Number(exp.dataset.id || (exp.closest("tr") && exp.closest("tr").dataset.hid));
    if (!id) return;
    if (holdUI.expanded.has(id)) holdUI.expanded.delete(id); else holdUI.expanded.add(id);
    rerenderHoldGroup(id);
    return;
  }
  const del = e.target.closest(".hold-del");
  if (del) { deleteHoldItem(Number(del.dataset.id)); }
});

$("#holdTable").addEventListener("keydown", e => {
  const form = e.target.closest(".hold-edit-form");
  if (form) {
    if (e.key === "Enter") { e.preventDefault(); saveHoldRow(Number(form.dataset.hid)); }
    else if (e.key === "Escape") {
      e.preventDefault();
      const id = Number(form.dataset.hid);
      holdUI.editingId = null; delete holdUI.rowErr[id];
      rerenderHoldGroup(id);
    }
    return;
  }
  const lotEdit = e.target.closest("tr.lot-edit");
  if (lotEdit && e.target.matches("input")) {
    const gid = Number(lotEdit.closest("tbody.hold-group").dataset.hid);
    if (e.key === "Enter") { e.preventDefault(); saveHoldLot(gid, Number(lotEdit.dataset.lot)); }
    else if (e.key === "Escape") { e.preventDefault(); holdUI.lotEditId = null; rerenderHoldGroup(gid); }
    return;
  }
  const addBox = e.target.closest(".lot-add");
  if (addBox && e.target.matches("input") && e.key === "Enter") {
    e.preventDefault();
    addHoldLot(Number(addBox.closest("tbody.hold-group").dataset.hid));
  }
});

$("#btnHoldExpandAll").addEventListener("click", () => {
  const items = (state.holdings && state.holdings.items) || [];
  const allOpen = items.length > 0 && items.every(x => holdUI.expanded.has(x.id));
  items.forEach(x => { if (allOpen) holdUI.expanded.delete(x.id); else holdUI.expanded.add(x.id); });
  $("#btnHoldExpandAll").textContent = allOpen ? "展开明细" : "收起明细";
  renderHoldTable();
});

async function addNewHolding() {
  const errEl = $("#holdAddError");
  const showErr = (msg, sel) => {
    errEl.textContent = msg;
    errEl.classList.remove("hidden");
    const el = sel && $(sel);
    if (el && el.focus) el.focus();
  };
  errEl.classList.add("hidden");
  if (!holdUI.v2) { toast("后端未升级到持仓 v2，暂不能新增（避免空值覆盖）", true); return; }
  const code = $("#holdCode").value.trim();
  if (!/^\d{6}$/.test(code)) { showErr("请输入 6 位股票代码", "#holdCode"); return; }
  const body = { code };
  const cost = $("#holdCost").value.trim();
  const shares = $("#holdShares").value.trim();
  const note = $("#holdNote").value.trim();
  if (cost) {
    const n = Number(cost);
    if (!Number.isFinite(n) || n <= 0) { showErr("成本价需大于 0，最多 2 位小数", "#holdCost"); return; }
    body.cost = Math.round(n * 100) / 100;
  }
  if (shares) {
    const n = Number(shares);
    if (!Number.isFinite(n) || !Number.isInteger(n) || n <= 0) { showErr("股数需为正整数", "#holdShares"); return; }
    body.shares = n;
  }
  if (note) {
    if (note.length > 50) { showErr("备注最多 50 字", "#holdNote"); return; }
    body.note = note;
  }
  const exists = ((state.holdings && state.holdings.items) || []).find(x => x.code === code);
  if (exists) { showErr("该股票已在列表中，请点该行「编辑」修改", "#holdCode"); flashHoldRow(exists.id); return; }
  const r = await apiResult("/api/portfolio", { method: "POST", body: JSON.stringify(body) });
  if (r.ok && r.data && r.data.item) {
    ["#holdCode", "#holdCost", "#holdShares", "#holdNote"].forEach(s => { $(s).value = ""; });
    applyHoldResult(r.data);
    toast(`已加入 ${r.data.item.code} ${r.data.item.name || ""}`);
    flashHoldRow(r.data.item.id);
    return;
  }
  const { code: ecode, detail } = holdErrorText(r);
  if (r.status === 409 && ecode === "PORTFOLIO_EXISTS") {
    toast(detail || "该股票已在列表中，请点该行「编辑」修改", true);
    const hit = ((state.holdings && state.holdings.items) || []).find(x => x.code === code);
    if (hit) flashHoldRow(hit.id); else loadHoldings();
    return;
  }
  if (r.status === 400) {
    const sel = (ecode === "INVALID_CODE" || ecode === "STOCK_NOT_FOUND") ? "#holdCode"
      : (ecode === "INVALID_SHARES" ? "#holdShares" : (ecode === "INVALID_COST" ? "#holdCost" : "#holdNote"));
    showErr(detail || "输入不合法", sel);
    return;
  }
  toast(detail || `加入失败（HTTP ${r.status}）`, true);
}
$("#btnHoldAdd").addEventListener("click", addNewHolding);
$("#holdCode").addEventListener("keydown", e => { if (e.key === "Enter") addNewHolding(); });
$("#btnHoldReload").addEventListener("click", () => { loadHoldings(); toast("已刷新持仓数据"); });

document.addEventListener("click", async e => {
  const add = e.target.closest(".hold-add");
  if (add) {
    e.preventDefault();
    const code = add.dataset.code;
    if (!code) return;
    // 已在列表时不发请求：旧后端 POST 是 upsert，会把已填成本/备注覆盖成 NULL（契约 §6.1）
    const exists = ((state.holdings && state.holdings.items) || []).find(x => x.code === code);
    const markRow = () => {
      const tr = add.closest("tr");
      if (!tr) return;
      tr.classList.add("seen-highlight");
      setTimeout(() => tr.classList.remove("seen-highlight"), 2000);
    };
    if (exists) {
      toast("该股票已在列表中，请点该行「编辑」修改", true);
      markRow();
      if (state.holdings && state.holdings.items) { flashHoldRow(exists.id); }
      return;
    }
    const r = await apiResult("/api/portfolio", { method: "POST", body: JSON.stringify({ code }) });
    if (r.ok && r.data && r.data.item) {
      toast("已加入自选，可在「持仓与自选」页补成本价/股数/买入日期");
      markRow();
      if (holdUI.v2) applyHoldResult(r.data); else loadHoldings();
      return;
    }
    const { detail } = holdErrorText(r);
    toast(detail || `加入失败（HTTP ${r.status}）`, true);
    return;
  }
});

/* ================= 回测 ================= */
async function runBacktest() {
  const sids = $$(".bt-stg:checked").map(x => x.value);
  if (!sids.length) { toast("请至少选择一个策略", true); return; }
  const universeSel = $("#btUniverse").value;
  const universe = universeSel === "all" ? "all" : "top";
  const limit = universeSel === "top800" ? 800 : 300;
  const btn = $("#btnBacktest");
  btn.disabled = true; btn.textContent = "回测中…";
  $("#btHint").textContent = "正在逐只计算信号与模拟交易，请稍候…";
  try {
    const res = await post("/api/backtest", {
      strategies: sids, start: $("#btStart").value, end: $("#btEnd").value,
      universe, limit,
    });
    renderBacktest(res);
  } catch (e) { toast(e.message, true); }
  btn.disabled = false; btn.textContent = "开始回测";
}

function renderBacktest(res) {
  $("#btResults").classList.remove("hidden");
  $("#btMeta").textContent = `回测区间 ${res.range[0]} ~ ${res.range[1]} ｜ 股票池 ${res.universe_size} 只 ｜ ${res.note}`;
  const cards = $("#btResults").querySelectorAll(".bt-cards");
  const cardsHtml = `<div class="bt-cards">` + Object.values(res.results).map(r => `
    <div class="bt-card">
      <h3>${r.strategy_name}</h3>
      <div class="kv">
        <div>信号数<b>${r.signals}</b></div>
        <div>可交易<b>${r.trades}</b></div>
        <div>胜率<b>${r.win_rate === null ? "--" : r.win_rate + "%"}</b></div>
        <div>平均盈亏比<b>${r.profit_loss_ratio ?? "--"}</b></div>
        <div>平均收益<b class="${pctClass(r.avg_ret)}">${r.avg_ret === null ? "--" : r.avg_ret + "%"}</b></div>
        <div>最大回撤<b>${r.max_drawdown === null ? "--" : r.max_drawdown + "%"}</b></div>
      </div>
      <div class="hdist">${Object.entries(r.hold_dist || {}).map(([k, v]) => {
        const max = Math.max(...Object.values(r.hold_dist || { a: 1 }));
        return `<div><div class="bar"><i style="height:${Math.max(3, (v / max) * 32)}px"></i></div>${k}<br>${v}</div>`;
      }).join("")}</div>
    </div>`).join("") + `</div>`;
  const summaryPanel = $("#btResults").querySelector(".panel");
  $("#btSummaryTable tbody").innerHTML = Object.values(res.results).map(r => `<tr>
    <td>${r.strategy_name}</td>
    <td class="mono">${r.signals}</td>
    <td class="mono">${r.trades}${r.skipped ? "（剔除" + r.skipped + "）" : ""}</td>
    <td class="mono">${r.win_rate === null ? "--" : r.win_rate + "%"}</td>
    <td class="mono ${pctClass(r.avg_ret)}">${r.avg_ret === null ? "--" : r.avg_ret + "%"}</td>
    <td class="mono">${r.profit_loss_ratio ?? "--"}</td>
    <td class="mono">${r.max_drawdown === null ? "--" : r.max_drawdown + "%"}</td>
    <td class="mono">${r.avg_days ?? "--"} 天</td>
    <td class="mono">${Object.entries(r.hold_dist || {}).map(([k, v]) => k + ":" + v).join(" ")}</td>
  </tr>`).join("");
  // 插入卡片
  const old = $("#btResults").querySelector(".bt-cards");
  if (old) old.remove();
  summaryPanel.insertAdjacentHTML("afterend", cardsHtml);
  $("#btTradeTable tbody").innerHTML = (res.trades || []).map(t => `<tr>
    <td><span class="tag ${t.strategy}">${t.strategy_name}</span></td>
    <td><a class="code-link" data-code="${t.code}">${t.code}</a></td>
    <td>${t.name}</td>
    <td class="mono">${t.trigger_date}</td>
    <td class="mono">${t.entry_date}</td>
    <td class="mono">${fmt(t.entry)}</td>
    <td class="mono">${t.exit_date}</td>
    <td class="mono">${fmt(t.exit)}</td>
    <td class="mono ${pctClass(t.ret)}">${t.ret}%</td>
    <td class="mono">${t.days}</td>
    <td class="muted">${t.reason}</td>
  </tr>`).join("") || `<tr><td colspan="11" class="empty">区间内没有成交</td></tr>`;
}
$("#btnBacktest").addEventListener("click", runBacktest);
$("#btnBtExport").addEventListener("click", () => {
  const sids = $$(".bt-stg:checked").map(x => x.value).join(",");
  const universeSel = $("#btUniverse").value;
  const qs = new URLSearchParams({
    strategies_q: sids, start: $("#btStart").value, end: $("#btEnd").value,
    universe: universeSel === "all" ? "all" : "top",
    limit: universeSel === "top800" ? 800 : 300,
  });
  download("/api/backtest/export?" + qs.toString());
});

/* 全局：股票代码打开右侧抽屉（不再整页跳转） */
document.addEventListener("click", e => {
  const recent = e.target.closest("[data-recent]");
  if (recent) {
    e.preventDefault();
    openStockDrawer(recent.dataset.recent, { source: "最近查看" });
    return;
  }
  const a = e.target.closest(".code-link");
  if (!a) return;
  e.preventDefault();
  const code = a.dataset.code;
  openStockDrawer(code, { origin: { el: a, code }, source: describeCodeSource(a) });
});

/* ================= 初始化 ================= */
(async function init() {
  await loadStatus();
  await initScreener();
  await loadTactics();
  const s = window.__status || {};
  const dataDate = s.data_date || new Date().toISOString().slice(0, 10);
  const start = new Date(dataDate);
  start.setFullYear(start.getFullYear() - 1);
  $("#btStart").value = start.toISOString().slice(0, 10);
  $("#btEnd").value = dataDate;
  try {
    const sch = await api("/api/schedule");
    const la = sch.installed
      ? `✅ launchd 定时任务已安装：每个工作日 15:30（${sch.schedule}）<br>
         任务文件：<span class="mono">${sch.plist}</span><br>
         上次执行：${sch.last_run || "尚未执行"}${
           sch.tcc_blocked ? `<br><span style="color:#f0a020">⚠️ 最近一次由 launchd 启动失败：macOS 限制后台进程访问「文稿」目录。
           请在 系统设置 → 隐私与安全性 → 完全磁盘访问权限 中把项目内的 <span class="mono">.venv/bin/python</span> 加入白名单；未授权时请依赖下方「应用内置调度」。</span>` : ""
         }`
      : `⚠️ 未检测到 launchd 任务，可执行 <span class="mono">bash setup_schedule.sh</span> 安装（工作日 15:30）。`;
    const ia = sch.in_app || {};
    $("#schedInfo").innerHTML = la + `<div style="margin-top:8px">🕒 应用内置调度：${ia.enabled ? "运行中" : "未启用"}${ia.reason ? `（${ia.reason}）` : ""}${ia.enabled ? `，触发时间 ${ia.next_run || "-"}` : ""}；
      最近一次触发 ${ia.last_run || "无"}；最近一次结果 ${ia.last_result ? JSON.stringify(ia.last_result).slice(0, 120) : "无"}</div>
      <div class="note">防重复：两个调度器共用 <span class="mono">data/scan.lock</span> 文件锁，同一时刻只允许一个扫描进程；已安装 launchd 时内置调度默认自动让位。</div>
      <div class="note">日志：<span class="mono">${sch.log}</span> ｜ <span class="mono">logs/daily_job.log</span></div>`;
  } catch (e) { $("#schedInfo").textContent = "定时任务状态获取失败：" + e.message; }
  loadPremarket();
  loadHoldings();
  loadPushUnread();
  loadPushStrategies();
  renderRecentStocks();
  setInterval(() => { if (document.visibilityState === "visible") loadPushUnread(); }, 60000);
  const hash = (location.hash || "").replace("#", "");
  const hashed = hash ? document.querySelector(`.tab[data-tab="${hash}"]`) : null;
  activateTab(hashed ? hash : "today");
  if (hashed && hash === "push") loadToday();
  window.addEventListener("resize", () => Object.values(state.charts).forEach(c => c && c.resize()));
})();
