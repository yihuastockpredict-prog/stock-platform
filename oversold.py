"""超跌股栏目：先找出超跌的股票，再按“优秀股票”标准检查基本面，最后给出建议买入价和数量。
流程（和你的偏好一致）：
  1. 找下跌原因：run_daily 里让 AI 联网检索（结果标明未经核实）
  2. 对照“优秀股票”标准逐项检查（标准在 criteria.json 里，可以直接改）
  3. 给出建议买入价区间、止损位、数量
入选条件：离一年高点跌幅 ≥ 25% 且 RSI ≤ 40（在 scan.py 里判断），再加上基本面四项里至少满足 need_pass 项。
"""
import json, math, os

HERE = os.path.dirname(os.path.abspath(__file__))
CRIT = {"revenue_yoy_pct": 10, "gross_margin_pct": 40, "max_dilution_pct": 3, "need_pass": 3, "max_per_stock_usd": 10000}


def load_criteria():
    try:
        return {**CRIT, **json.load(open(os.path.join(HERE, "criteria.json"), encoding="utf-8"))}
    except Exception:
        return dict(CRIT)


def check(f, c):
    """对照“优秀股票”标准，返回四项检查结果。缺数据算不通过。"""
    ry, gm, fcf, dil = (f.get(k) for k in ("revenue_yoy_pct", "gross_margin_pct", "fcf_annual_usd_m", "diluted_shares_yoy_pct"))
    return [
        {"label": f"营收同比 ≥ {c['revenue_yoy_pct']}%", "value": ry, "ok": ry is not None and ry >= c["revenue_yoy_pct"]},
        {"label": f"毛利率 ≥ {c['gross_margin_pct']}%", "value": gm, "ok": gm is not None and gm >= c["gross_margin_pct"]},
        {"label": "年度自由现金流为正", "value": fcf, "ok": fcf is not None and fcf > 0},
        {"label": f"股份稀释 ≤ {c['max_dilution_pct']}%", "value": dil, "ok": dil is not None and dil <= c["max_dilution_pct"]},
    ]


def pick(data, cands, n=5, pool=30, exclude=(), crit=None):
    crit = crit or load_criteria()
    cands = sorted((c for c in cands if c["ticker"] not in exclude), key=lambda c: c["drawdown_pct"])
    out = []
    for c in cands[:pool]:                          # 只查跌得最深的前 pool 只的财报，省时间
        try:
            f = data.fundamentals(c["ticker"])
        except Exception:
            f = {}
        ch = check(f, crit)
        passed = sum(x["ok"] for x in ch)
        if passed < crit["need_pass"]:
            continue
        s5 = c["price"] * (c.get("vol") or 0.03) * math.sqrt(5)
        qty = int(crit["max_per_stock_usd"] // c["price"])
        out.append({**c, "criteria": ch, "passed": passed, "buy_low": round(c["price"] - 0.5 * s5, 2),
                    "buy_high": c["price"], "stop": round(c["price"] - 1.5 * s5, 2), "qty": qty,
                    "cost_usd": round(qty * c["price"])})
    out.sort(key=lambda x: (-x["passed"], x["drawdown_pct"]))
    for x in out:
        x.pop("vol", None)
    return out[:n]


if __name__ == "__main__":
    class D:
        def fundamentals(self, t):
            return {"GOOD": {"revenue_yoy_pct": 20, "gross_margin_pct": 60, "fcf_annual_usd_m": 50, "diluted_shares_yoy_pct": 1},
                    "OKAY": {"revenue_yoy_pct": 12, "gross_margin_pct": 45, "fcf_annual_usd_m": -5, "diluted_shares_yoy_pct": 2},
                    "BAD": {"revenue_yoy_pct": -5, "gross_margin_pct": 20}}.get(t, {"note": "ETF"})
    cands = [{"ticker": t, "price": 40.0, "drawdown_pct": d, "rsi": 30, "vol": 0.03} for t, d in
             (("GOOD", -35), ("OKAY", -45), ("BAD", -60), ("ETFX", -50))]
    for r in pick(D(), cands):
        print(r["ticker"], "通过", r["passed"], "/4 | 买入", r["buy_low"], "-", r["buy_high"], "| 止损", r["stop"], "| 数量", r["qty"], "| 约", r["cost_usd"], "美元")
