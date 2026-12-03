"""虚拟账户：每家投入 10 万美元 = 系统推荐组 5 万 + 超跌组 5 万（每组 5 只，每只最多 1 万）。
比赛期：2026-12-02（建仓日，按当天收盘价）到 2026-12-09，不管选什么股票，最后比谁的总市值最高。
（另外两家 12-01 建仓、12-08 结束；本账户多给一天，每天的净值都有记录，12-08 当天的总市值也可以对照。）
规则（都写在这里，方便核对）：
  - 每天收盘价成交，不计手续费和滑点。
  - 每个交易日调仓：不在今日名单里的持仓卖出；新上榜的买入，每只最多 1 万美元，买整股，剩下的钱留作现金。
  - 同一只股票只能在一组里持有，系统推荐组优先。
  - 同一个交易日重复运行，只更新市值，不重复交易；比赛期之外不交易也不记账。
  - 总市值 = 现金 + 持仓市值；收益率 = 盈亏（已实现 + 未实现）÷ 5 万美元；对比基准为同期 VOO。
"""
import json, math

START_CASH, MAX_PER_STOCK, SLOTS = 100_000, 10_000, 5
GROUPS = ("system", "oversold")
BASE = SLOTS * MAX_PER_STOCK


def new_state(start="2026-12-02", end="2026-12-09"):
    return {"start": start, "end": end, "cash": START_CASH, "positions": {}, "trades": [], "curve": [],
            "realized": {g: 0.0 for g in GROUPS}, "last_trade_date": None, "voo0": None}


def load(path="account.json"):
    try:
        return json.load(open(path, encoding="utf-8"))
    except Exception:
        return None


def save(st, path="account.json"):
    json.dump(st, open(path, "w", encoding="utf-8"), ensure_ascii=False, indent=1)


def in_window(st, d):
    return st["start"] <= d <= st["end"]


def _sell(st, d, t, price, why):
    p = st["positions"].pop(t)
    st["cash"] += p["shares"] * price
    st["realized"][p["group"]] += (price - p["cost"]) * p["shares"]
    st["trades"].append({"date": d, "side": "卖出", "ticker": t, "group": p["group"], "shares": p["shares"],
                         "price": round(price, 2), "note": why})


def _buy(st, d, t, g, price):
    shares = math.floor(MAX_PER_STOCK / price)
    if shares < 1 or st["cash"] < shares * price:
        return False
    st["cash"] -= shares * price
    st["positions"][t] = {"group": g, "shares": shares, "cost": round(price, 4), "opened": d}
    st["trades"].append({"date": d, "side": "买入", "ticker": t, "group": g, "shares": shares,
                         "price": round(price, 2), "note": ""})
    return True


def rebalance(st, d, picks, px):
    """picks: {"system": [代码…], "oversold": [代码…]}；px: {代码: 当天收盘价}。"""
    if not in_window(st, d) or st["last_trade_date"] == d:
        return False
    want = {}
    for g in GROUPS:                                  # 系统推荐组先占位，超跌组不重复持有
        for t in picks.get(g, [])[:SLOTS]:
            if t not in want and t in px:
                want[t] = g
    for t in list(st["positions"]):
        if want.get(t) != st["positions"][t]["group"] and t in px:
            _sell(st, d, t, px[t], "不在今日名单")
    for t, g in want.items():
        if t not in st["positions"]:
            _buy(st, d, t, g, px[t])
    st["last_trade_date"] = d
    return True


def mark(st, d, px, voo):
    if not in_window(st, d):
        return None
    val, cost = {g: 0.0 for g in GROUPS}, {g: 0.0 for g in GROUPS}
    for t, p in st["positions"].items():
        val[p["group"]] += p["shares"] * px.get(t, p["cost"])
        cost[p["group"]] += p["shares"] * p["cost"]
    if st["voo0"] is None:
        st["voo0"] = voo
    row = {"date": d, "cash": round(st["cash"], 2), "voo": round(voo, 2)}
    for g in GROUPS:
        row[f"{g}_value"] = round(val[g], 2)
        row[f"{g}_pnl"] = round(st["realized"][g] + val[g] - cost[g], 2)
    row["total"] = round(row["cash"] + row["system_value"] + row["oversold_value"], 2)
    if st["curve"] and st["curve"][-1]["date"] == d:
        st["curve"][-1] = row
    else:
        st["curve"].append(row)
    return row


def update(st, d, picks, px, voo):
    traded = rebalance(st, d, picks, px)
    mark(st, d, px, voo)
    return traded


def summary(st, px=None):
    """给网页用的汇总。"""
    cv = st["curve"]
    last = cv[-1] if cv else None
    out = {"start": st["start"], "end": st["end"], "day": len(cv), "cash": round(st["cash"], 2),
           "final": bool(last and last["date"] >= st["end"]), "trades": st["trades"][-40:], "positions": [],
           "start_cash": START_CASH}
    for t, p in st["positions"].items():
        pr = (px or {}).get(t, p["cost"])
        out["positions"].append({"ticker": t, "group": p["group"], "shares": p["shares"], "cost": p["cost"],
                                 "price": round(pr, 2), "pnl_pct": round((pr / p["cost"] - 1) * 100, 2),
                                 "pnl_usd": round((pr / p["cost"] - 1) * p["cost"] * p["shares"], 2), "opened": p["opened"]})
    out["curve"] = [{"date": r["date"], "total": r["total"], "system_pct": round(r["system_pnl"] / BASE * 100, 2),
                     "oversold_pct": round(r["oversold_pnl"] / BASE * 100, 2),
                     "voo_pct": round((r["voo"] / st["voo0"] - 1) * 100, 2)} for r in cv]
    for g in GROUPS:
        out[g] = {"pnl_usd": last[f"{g}_pnl"] if last else 0.0, "return_pct": round(last[f"{g}_pnl"] / BASE * 100, 2) if last else 0.0,
                  "value": last[f"{g}_value"] if last else 0.0}
    out["total"] = last["total"] if last else START_CASH
    out["total_return_pct"] = round((out["total"] / START_CASH - 1) * 100, 2)
    out["voo_pct"] = out["curve"][-1]["voo_pct"] if cv else None
    return out


if __name__ == "__main__":   # 自测：手算核对
    st = new_state("2026-12-01", "2026-12-08")
    px = {"A": 100.0, "B": 50.0, "C": 200.0, "D": 20.0}
    assert update(st, "2026-11-30", {"system": ["A"]}, px, 500.0) is False and not st["curve"]        # 比赛前不交易
    update(st, "2026-12-01", {"system": ["A", "B"], "oversold": ["C", "A"]}, px, 500.0)
    assert st["positions"]["A"]["group"] == "system" and st["positions"]["B"]["shares"] == 200 and st["positions"]["C"]["shares"] == 50
    assert round(st["cash"]) == 100_000 - 10_000 - 10_000 - 10_000                                   # 买了三只，各 1 万
    px2 = {"A": 110.0, "B": 45.0, "C": 220.0, "D": 25.0}
    update(st, "2026-12-01", {"system": ["D"], "oversold": []}, px2, 505.0)                           # 同一天重复运行只更新市值
    assert len(st["trades"]) == 3
    update(st, "2026-12-02", {"system": ["A", "D"], "oversold": ["C"]}, px2, 505.0)                   # B 卖出（亏 1000），D 买入 400 股
    s = summary(st, px2)
    print("系统组:", s["system"], "| 超跌组:", s["oversold"], "| VOO:", s["voo_pct"], "| 总市值:", s["total"])
    assert s["system"]["pnl_usd"] == 0.0 and s["oversold"]["pnl_usd"] == 1000.0                      # 手算：-1000 + 1000(A) + 0(D)；C 涨 20×50
    assert s["total"] == 100_000 + 0 + 1000
    update(st, "2026-12-09", {"system": ["A"]}, px2, 510.0)
    assert st["curve"][-1]["date"] == "2026-12-02"                                                    # 比赛结束后不再记账
    update(st, "2026-12-08", {"system": ["A"], "oversold": ["C"]}, px2, 510.0)
    print("最终:", summary(st, px2)["final"], "| 记账天数:", len(st["curve"]))
