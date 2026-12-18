"""持仓 v2 领域层：多笔买入（portfolio_lots）、加权成本、盈亏与仓位、止盈止损。

口径以《契约增量-持仓v2-数据模型与API-v2.1》§5/§7 为准：
- 列表仍一行一只（portfolio 为标的行），lots 内联；
- 写接口只拼装提交字段（缺省 ≠ 清空），标的行 + lot + 镜像列同一事务；
- kind / 加权成本 / 盈亏 / 仓位 / 持有天数全部实时派生，不落库。
"""
import logging
import math
import re
from datetime import date, datetime

from . import db, market, refresh

logger = logging.getLogger("ashare.portfolio")

MAX_PRICE = 100000
MAX_SHARES = 1000000000
NOTE_MAX = 50

PATCH_FIELDS = ("note", "take_profit_price", "stop_loss_price", "cost", "shares",
                "buy_date", "id")
LOT_FIELDS = ("buy_date", "price", "shares")

CALIBER = ("止盈止损为规则化提醒，按本地缓存的最新日线与快照计算；"
           "「涨停日低点」取最近 60 个交易日内最近一次涨停 K 线的最低价；"
           "多笔买入按股数加权计算成本价；仓位占比分母为组合总市值；"
           "未填成本价的条目仅作自选跟踪。")


class ApiError(Exception):
    """接口层可直接映射为 {detail, code, field} 的错误。"""

    def __init__(self, status, code, detail, field=None):
        super().__init__(detail)
        self.status = status
        self.code = code
        self.detail = detail
        self.field = field


# ---------------------------------------------------------------- 校验
def _blank(v):
    if v is None:
        return None
    if isinstance(v, str):
        s = v.strip()
        return None if s in ("", "-") else s
    return v


def _price(v, field, err_code, detail):
    v = _blank(v)
    if v is None:
        return None
    if isinstance(v, bool):
        raise ApiError(400, err_code, detail, field)
    try:
        f = float(v)
    except (TypeError, ValueError):
        raise ApiError(400, err_code, detail, field)
    if (not math.isfinite(f) or f <= 0 or f > MAX_PRICE
            or abs(round(f, 2) - f) > 1e-9):
        raise ApiError(400, err_code, detail, field)
    return round(f, 2)


def _shares(v, field="shares"):
    v = _blank(v)
    if v is None:
        return None
    if isinstance(v, bool):
        raise ApiError(400, "INVALID_SHARES", "股数需为正整数", field)
    try:
        f = float(v)
    except (TypeError, ValueError):
        raise ApiError(400, "INVALID_SHARES", "股数需为正整数", field)
    if (not math.isfinite(f) or not f.is_integer()
            or f <= 0 or f > MAX_SHARES):
        raise ApiError(400, "INVALID_SHARES", "股数需为正整数", field)
    return int(f)


def _buy_date(v):
    v = _blank(v)
    if v is None:
        return None
    if not isinstance(v, str):
        raise ApiError(400, "INVALID_DATE", "买入日期不合法，且不能晚于今天", "buy_date")
    try:
        d = datetime.strptime(v, "%Y-%m-%d").date()
    except ValueError:
        raise ApiError(400, "INVALID_DATE", "买入日期不合法，且不能晚于今天", "buy_date")
    if d > date.today():
        raise ApiError(400, "INVALID_DATE", "买入日期不合法，且不能晚于今天", "buy_date")
    return d.isoformat()


def _note(v):
    if v is None:
        return None
    if not isinstance(v, str):
        raise ApiError(400, "INVALID_NOTE", "备注最多 50 字", "note")
    s = v.strip()
    if not s:
        return None
    if len(s) > NOTE_MAX:
        raise ApiError(400, "INVALID_NOTE", "备注最多 50 字", "note")
    return s


def _target(v, field):
    return _price(v, field, "INVALID_TARGET", "止盈价需大于止损价")


def _check_targets(tp, sl):
    if tp is not None and sl is not None and tp <= sl:
        raise ApiError(400, "INVALID_TARGET", "止盈价需大于止损价", "take_profit_price")


def _check_code(code):
    code = str(_blank(code) or "")
    if not re.match(r"^\d{6}$", code):
        raise ApiError(400, "INVALID_CODE", "请输入 6 位股票代码", "code")
    return code


def _as_body(body):
    """请求体非对象（如 JSON null）时按空 body 处理，避免 500。"""
    return body if isinstance(body, dict) else {}


# ---------------------------------------------------------------- 聚合（§7.2–§7.6）
def _aggregate(lots):
    """返回 shares_total / shares_paired / cost_basis / avg_cost（未取整）。"""
    pairs = []
    for lot in lots:
        try:
            p = float(lot.get("price") or 0)
        except (TypeError, ValueError):
            p = 0.0
        try:
            s = int(lot.get("shares") or 0)
        except (TypeError, ValueError):
            s = 0
        pairs.append((p, s))

    paired = [(p, s) for p, s in pairs if p > 0 and s > 0]
    shares_values = [s for _, s in pairs if s > 0]
    shares_total = sum(shares_values) if shares_values else None
    shares_paired = sum(s for _, s in paired) if paired else None

    raw_cb = sum(p * s for p, s in paired)
    cost_basis = round(raw_cb, 2) if paired else None

    avg_cost = None
    if paired:
        avg_cost = raw_cb / shares_paired
    else:
        price_lots = [p for p, _ in pairs if p > 0]
        if len(price_lots) == 1 and shares_total is None:
            avg_cost = price_lots[0]

    return {"shares_total": shares_total, "shares_paired": shares_paired,
            "cost_basis": cost_basis, "avg_cost": avg_cost}


def _lot_out(lot):
    return {"id": lot["id"], "buy_date": lot.get("buy_date"), "price": lot.get("price"),
            "shares": lot.get("shares"), "created_at": lot.get("created_at"),
            "updated_at": lot.get("updated_at")}


def _quote_for(code, name):
    try:
        m = market._position_metrics(code, name, None)
    except Exception as e:  # 行情异常不得吞掉手工数据（F5/V-19）
        logger.warning("持仓行情计算 %s 失败：%s", code, e)
        m = {"triggers": [], "error": str(e)[:80], "price": None,
             "price_source": None, "price_time": None, "pct_chg": None,
             "amplitude": None, "turnover": None, "data_date": None, "live": False,
             "ma3": None, "ma21": None, "limit_day": None, "limit_low": None}
    if m is None:
        m = dict(market.quote(code))
        m.update({"triggers": [], "error": "无日线缓存", "ma3": None, "ma21": None,
                  "limit_day": None, "limit_low": None})
    return m


def _build_item(row, lots=None):
    lots = _lots(row["id"]) if lots is None else lots
    agg = _aggregate(lots)
    kind = "hold" if any((l.get("price") or 0) > 0 or (l.get("shares") or 0) > 0
                         for l in lots) else "watch"
    m = _quote_for(row["code"], row.get("name") or "")
    price = m.get("price")
    shares_total = agg["shares_total"]
    shares_paired = agg["shares_paired"]
    cost_basis = agg["cost_basis"]
    avg_cost = agg["avg_cost"]

    position_value = (round(price * shares_total, 2)
                      if price is not None and shares_total else None)
    pnl_amount = (round(price * shares_paired - cost_basis, 2)
                  if price is not None and shares_paired and cost_basis is not None
                  else None)
    pnl_pct = (round((price / avg_cost - 1) * 100, 2)
               if price is not None and avg_cost else None)
    pnl_partial = bool(shares_paired is not None and shares_total is not None
                       and shares_paired < shares_total)

    dated = [l["buy_date"] for l in lots if l.get("buy_date")]
    first_buy_date = min(dated) if dated else None
    hold_days = None
    if first_buy_date:
        hold_days = (date.today() - datetime.strptime(first_buy_date, "%Y-%m-%d").date()).days
    hold_days_partial = bool(lots) and any(not l.get("buy_date") for l in lots)

    tp = row.get("take_profit_price")
    sl = row.get("stop_loss_price")
    hit_tp = kind == "hold" and price is not None and tp is not None and price >= tp
    hit_sl = kind == "hold" and price is not None and sl is not None and price <= sl
    target_state = "stop_loss" if hit_sl else ("take_profit" if hit_tp else None)

    item = {
        "id": row["id"], "code": row["code"], "name": row.get("name"),
        "kind": kind, "note": row.get("note"),
        "cost": round(avg_cost, 2) if avg_cost is not None else None,
        "avg_cost": round(avg_cost, 2) if avg_cost is not None else None,
        "shares": shares_total,
        "cost_basis": cost_basis,
        "position_value": position_value,
        "pnl_amount": pnl_amount,
        "pnl_pct": pnl_pct,
        "pnl_partial": pnl_partial,
        "weight_pct": None,
        "lot_count": len(lots),
        "first_buy_date": first_buy_date,
        "hold_days": hold_days,
        "hold_days_partial": hold_days_partial,
        "take_profit_price": tp,
        "stop_loss_price": sl,
        "hit_take_profit": hit_tp,
        "hit_stop_loss": hit_sl,
        "target_state": target_state,
        "price": price,
        "price_source": m.get("price_source"),
        "price_time": m.get("price_time"),
        "data_date": m.get("data_date"),
        "pct_chg": m.get("pct_chg"),
        "amplitude": m.get("amplitude"),
        "live": bool(m.get("live")),
        "ma3": m.get("ma3"),
        "ma21": m.get("ma21"),
        "limit_day": m.get("limit_day"),
        "limit_low": m.get("limit_low"),
        "triggers": m.get("triggers") or [],
        "lots": [_lot_out(l) for l in lots],
        "created_at": row.get("created_at"),
        "updated_at": row.get("updated_at"),
        "error": m.get("error"),
    }
    return item


# ---------------------------------------------------------------- 读取
def _lots(pid, conn=None):
    sql = "SELECT * FROM portfolio_lots WHERE portfolio_id=? ORDER BY id"
    rows = (conn or db.get_conn()).execute(sql, (pid,)).fetchall()
    return [dict(r) for r in rows]


def _portfolio_row(pid, conn=None):
    row = (conn or db.get_conn()).execute(
        "SELECT * FROM portfolio WHERE id=?", (pid,)).fetchone()
    if row is None:
        raise ApiError(404, "PORTFOLIO_NOT_FOUND", "条目不存在，可能已被移除")
    return dict(row)


def portfolio_list():
    rows = [dict(r) for r in db.query("SELECT * FROM portfolio ORDER BY id")]
    items = [_build_item(r) for r in rows]

    total_mv = round(sum(i["position_value"] for i in items
                         if i["position_value"] and i["position_value"] > 0), 2)
    cbs = [i["cost_basis"] for i in items if i["cost_basis"] is not None]
    total_cb = round(sum(cbs), 2) if cbs else None

    for it in items:
        pv = it["position_value"]
        it["weight_pct"] = (round(pv / total_mv * 100, 2)
                            if pv is not None and total_mv > 0 else None)

    items.sort(key=lambda x: (-len(x.get("triggers") or []), x["code"]))
    snap_at = db.query("SELECT MAX(updated) AS u FROM snapshot")
    totals = {
        "market_value": total_mv,
        "cost_basis": total_cb,
        "pnl_amount": round(total_mv - total_cb, 2) if total_cb else None,
        "pnl_pct": round((total_mv / total_cb - 1) * 100, 2) if total_cb else None,
        "weight_basis": "market_value",
        "covered_items": sum(1 for i in items
                             if i["position_value"] and i["position_value"] > 0),
    }
    return {
        "items": items,
        "alerts": sum(1 for i in items if i.get("triggers")),
        "holds": sum(1 for i in items if i["kind"] == "hold"),
        "watches": sum(1 for i in items if i["kind"] == "watch"),
        "portfolio_total": totals,
        "price_times": {"snapshot": snap_at[0]["u"] if snap_at else None,
                        "daily": refresh.data_date()},
        "rules": market.PORTFOLIO_RULES,
        "as_of": refresh.data_date(),
        "caliber": CALIBER,
    }


def _payload(pid):
    data = portfolio_list()
    item = next((x for x in data["items"] if x["id"] == pid), None)
    if item is None:
        raise ApiError(404, "PORTFOLIO_NOT_FOUND", "条目不存在，可能已被移除")
    return {"ok": True, "item": item, "totals": data["portfolio_total"]}


# ---------------------------------------------------------------- 写入
def _recompute_mirror(conn, pid):
    """兼容镜像列 cost/shares 恒等于 lots 汇总（只写不读），同事务内重算。"""
    agg = _aggregate(_lots(pid, conn=conn))
    avg = agg["avg_cost"]
    conn.execute("UPDATE portfolio SET cost=?, shares=?, updated_at=? WHERE id=?",
                 (round(avg, 4) if avg is not None else None,
                  agg["shares_total"], db.now_str(), pid))


def _stock_name(conn, code):
    row = conn.execute("SELECT name FROM stock WHERE code=?", (code,)).fetchone()
    if row is None:
        raise ApiError(400, "STOCK_NOT_FOUND", "股票池中没有该代码，请先刷新行情", "code")
    return row["name"]


def create_position(body):
    """E2：仅新增；重复 code 直接 409，绝不 upsert。"""
    body = _as_body(body)
    code = _check_code(body.get("code"))
    cost = _price(body.get("cost"), "cost", "INVALID_COST", "成本价需大于 0，最多 2 位小数")
    shares = _shares(body.get("shares"))
    buy_date = _buy_date(body.get("buy_date"))
    note = _note(body.get("note"))
    tp = _target(body.get("take_profit_price"), "take_profit_price")
    sl = _target(body.get("stop_loss_price"), "stop_loss_price")
    _check_targets(tp, sl)

    conn = db.get_conn()
    with db._write_lock:
        try:
            dup = conn.execute("SELECT id FROM portfolio WHERE code=?", (code,)).fetchone()
            if dup is not None:
                raise ApiError(409, "PORTFOLIO_EXISTS",
                               "该股票已在列表中，请点该行「编辑」修改", "code")
            name = _stock_name(conn, code)
            now = db.now_str()
            cur = conn.execute(
                "INSERT INTO portfolio(code,name,note,take_profit_price,stop_loss_price,"
                "created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                (code, name, note, tp, sl, now, now))
            pid = cur.lastrowid
            if cost is not None or shares is not None:
                conn.execute(
                    "INSERT INTO portfolio_lots(portfolio_id,code,buy_date,price,shares,"
                    "created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                    (pid, code, buy_date, cost, shares, now, now))
            _recompute_mirror(conn, pid)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return _payload(pid)


def patch_position(pid, body):
    """E3：部分更新；缺省不改、显式 null 清空；多笔标的成本/股数/日期只读。"""
    body = _as_body(body)
    unknown = [k for k in body if k not in PATCH_FIELDS]
    if unknown:
        raise ApiError(400, "UNKNOWN_FIELD", "不支持的字段：%s" % unknown[0], unknown[0])
    if body.get("id") is not None:
        try:
            body_id = int(body["id"])
        except (TypeError, ValueError):
            raise ApiError(400, "UNKNOWN_FIELD", "不支持的字段：id", "id")
        if body_id != pid:
            raise ApiError(400, "UNKNOWN_FIELD", "不支持的字段：id", "id")
    if not [k for k in body if k != "id"]:
        raise ApiError(400, "EMPTY_PATCH", "没有需要保存的字段")

    vals = {}
    if "note" in body:
        vals["note"] = _note(body["note"])
    if "take_profit_price" in body:
        vals["take_profit_price"] = _target(body["take_profit_price"], "take_profit_price")
    if "stop_loss_price" in body:
        vals["stop_loss_price"] = _target(body["stop_loss_price"], "stop_loss_price")
    if "cost" in body:
        vals["cost"] = _price(body["cost"], "cost", "INVALID_COST",
                              "成本价需大于 0，最多 2 位小数")
    if "shares" in body:
        vals["shares"] = _shares(body["shares"])
    if "buy_date" in body:
        vals["buy_date"] = _buy_date(body["buy_date"])

    lot_touched = [k for k in ("cost", "shares", "buy_date") if k in vals]

    conn = db.get_conn()
    with db._write_lock:
        try:
            row = _portfolio_row(pid, conn=conn)
            lots = _lots(pid, conn=conn)
            tp = vals["take_profit_price"] if "take_profit_price" in vals \
                else row.get("take_profit_price")
            sl = vals["stop_loss_price"] if "stop_loss_price" in vals \
                else row.get("stop_loss_price")
            _check_targets(tp, sl)
            if len(lots) >= 2 and lot_touched:
                raise ApiError(409, "PORTFOLIO_MULTI_LOT",
                               "该股票有多笔买入，请展开明细逐笔修改")

            sets, params = [], []
            for col in ("note", "take_profit_price", "stop_loss_price"):
                if col in vals:
                    sets.append("%s=?" % col)
                    params.append(vals[col])
            if sets:
                params += [db.now_str(), pid]
                conn.execute("UPDATE portfolio SET %s, updated_at=? WHERE id=?"
                             % ", ".join(sets), params)

            if not lots:
                if vals.get("cost") is not None or vals.get("shares") is not None:
                    now = db.now_str()
                    conn.execute(
                        "INSERT INTO portfolio_lots(portfolio_id,code,buy_date,price,shares,"
                        "created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                        (pid, row["code"], vals.get("buy_date"), vals.get("cost"),
                         vals.get("shares"), now, now))
            elif len(lots) == 1 and lot_touched:
                lot = lots[0]
                price = vals["cost"] if "cost" in vals else lot.get("price")
                shares = vals["shares"] if "shares" in vals else lot.get("shares")
                if price is None and shares is None:
                    conn.execute("DELETE FROM portfolio_lots WHERE id=?", (lot["id"],))
                else:
                    ls, lp = [], []
                    for col, key in (("buy_date", "buy_date"), ("price", "cost"),
                                     ("shares", "shares")):
                        if key in vals:
                            ls.append("%s=?" % col)
                            lp.append(vals[key])
                    lp += [db.now_str(), lot["id"]]
                    conn.execute("UPDATE portfolio_lots SET %s, updated_at=? WHERE id=?"
                                 % ", ".join(ls), lp)

            _recompute_mirror(conn, pid)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return _payload(pid)


def add_lot(pid, body):
    """E5：追加一笔买入。"""
    body = _as_body(body)
    unknown = [k for k in body if k not in LOT_FIELDS]
    if unknown:
        raise ApiError(400, "UNKNOWN_FIELD", "不支持的字段：%s" % unknown[0], unknown[0])
    price = _price(body.get("price"), "price", "INVALID_COST",
                   "成本价需大于 0，最多 2 位小数")
    shares = _shares(body.get("shares"))
    buy_date = _buy_date(body.get("buy_date"))
    if price is None and shares is None:
        raise ApiError(400, "LOT_EMPTY", "每笔至少填写成本价或股数", "price")

    conn = db.get_conn()
    with db._write_lock:
        try:
            row = _portfolio_row(pid, conn=conn)
            now = db.now_str()
            conn.execute(
                "INSERT INTO portfolio_lots(portfolio_id,code,buy_date,price,shares,"
                "created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                (pid, row["code"], buy_date, price, shares, now, now))
            _recompute_mirror(conn, pid)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return _payload(pid)


def _lot_row(pid, lot_id, conn):
    row = conn.execute("SELECT * FROM portfolio_lots WHERE id=? AND portfolio_id=?",
                       (lot_id, pid)).fetchone()
    if row is None:
        raise ApiError(404, "LOT_NOT_FOUND", "该笔买入记录不存在")
    return dict(row)


def patch_lot(pid, lot_id, body):
    """E6：改某一笔；缺省不改；改后成本与股数皆空 → 400 LOT_EMPTY。"""
    body = _as_body(body)
    unknown = [k for k in body if k not in LOT_FIELDS]
    if unknown:
        raise ApiError(400, "UNKNOWN_FIELD", "不支持的字段：%s" % unknown[0], unknown[0])
    if not body:
        raise ApiError(400, "EMPTY_PATCH", "没有需要保存的字段")

    vals = {}
    if "price" in body:
        vals["price"] = _price(body["price"], "price", "INVALID_COST",
                               "成本价需大于 0，最多 2 位小数")
    if "shares" in body:
        vals["shares"] = _shares(body["shares"])
    if "buy_date" in body:
        vals["buy_date"] = _buy_date(body["buy_date"])

    conn = db.get_conn()
    with db._write_lock:
        try:
            _portfolio_row(pid, conn=conn)
            lot = _lot_row(pid, lot_id, conn)
            price = vals["price"] if "price" in vals else lot.get("price")
            shares = vals["shares"] if "shares" in vals else lot.get("shares")
            if price is None and shares is None:
                raise ApiError(400, "LOT_EMPTY", "每笔至少填写成本价或股数", "price")
            ls, lp = [], []
            for col in LOT_FIELDS:
                if col in vals:
                    ls.append("%s=?" % col)
                    lp.append(vals[col])
            lp += [db.now_str(), lot_id]
            conn.execute("UPDATE portfolio_lots SET %s, updated_at=? WHERE id=?"
                         % ", ".join(ls), lp)
            _recompute_mirror(conn, pid)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return _payload(pid)


def delete_lot(pid, lot_id):
    """E7：删一笔；删到 0 笔即转自选，note/止盈止损保留。"""
    conn = db.get_conn()
    with db._write_lock:
        try:
            _portfolio_row(pid, conn=conn)
            _lot_row(pid, lot_id, conn)
            conn.execute("DELETE FROM portfolio_lots WHERE id=? AND portfolio_id=?",
                         (lot_id, pid))
            _recompute_mirror(conn, pid)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    data = _payload(pid)
    data["deleted"] = 1
    return data


def delete_position(pid):
    """E4：删标的 + 级联删其所有 lot。"""
    conn = db.get_conn()
    with db._write_lock:
        try:
            _portfolio_row(pid, conn=conn)
            cur = conn.execute("DELETE FROM portfolio_lots WHERE portfolio_id=?", (pid,))
            deleted_lots = cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
            conn.execute("DELETE FROM portfolio WHERE id=?", (pid,))
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return {"ok": True, "deleted_lots": deleted_lots}
