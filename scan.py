"""每日全市场扫描：从 universe.txt 里按技术评分选出前 N 只，再交给 predict 做完整分析。
评分只是相对排序的启发式规则，不是上涨概率；真正的好坏由预测记录和回测来检验。
"""
import os, time
from concurrent.futures import ThreadPoolExecutor
from predict import sma, rsi, daily_vol

HERE = os.path.dirname(os.path.abspath(__file__))


def _read(name):
    p = os.path.join(HERE, name)
    return set(open(p, encoding="utf-8").read().split()) if os.path.exists(p) else set()


def load_universe(data=None):
    """候选池 = SEC 上市公司名单（纽交所、纳斯达克、Cboe）+ etfs.txt。取不到 SEC 名单就退回 universe.txt。
    设置环境变量 UNIVERSE=file 可以强制只用 universe.txt（更快）。"""
    etfs = _read("etfs.txt")
    if data is not None and os.environ.get("UNIVERSE", "sec") != "file":
        try:
            sec = data.sec_universe()
            if len(sec) > 500:
                return sorted(set(sec) | etfs)
        except Exception:
            pass
    return sorted(_read("universe.txt") | etfs)


def clip(x, lo, hi):
    return max(lo, min(hi, x))


BASE_W = {"trend": 1.0, "mom": 1.0, "rel": 0.5, "rsi": 1.0, "vol": 1.0}


def load_weights():
    """读取 scorer.json（研发流程在严格条件下才会写入），没有就用基础权重。"""
    import json
    try:
        d = json.load(open(os.path.join(HERE, "scorer.json"), encoding="utf-8"))
        return d.get("name", "custom"), {**BASE_W, **d["weights"]}
    except Exception:
        return "base", dict(BASE_W)


def score(c, voo, w=None):
    """c：个股收盘价序列；voo：基准序列。数据不够返回 None。w：各项权重。"""
    w = w or BASE_W
    if len(c) < 200 or c[-1] < 5:
        return None
    p, s50, s200, r = c[-1], sma(c, 50), sma(c, 200), rsi(c)
    ret20 = (p / c[-21] - 1) * 100
    ret60 = (p / c[-61] - 1) * 100
    rel = ret60 - (voo[-1] / voo[-61] - 1) * 100       # 相对大盘的强弱
    v = daily_vol(c) or 0.02
    pts, why = 50.0, []
    if p > s50: pts += 10 * w["trend"]; why.append("站上50日线")
    if s50 > s200: pts += 10 * w["trend"]; why.append("50日线在200日线上方")
    pts += clip(ret20, -15, 15) * w["mom"]
    pts += clip(rel, -15, 15) * w["rel"]
    if 45 <= r <= 65: pts += 10 * w["rsi"]; why.append("RSI 处于健康区间")
    elif r > 75: pts -= 15 * w["rsi"]; why.append("RSI 严重超买")
    elif r > 70: pts -= 8 * w["rsi"]; why.append("RSI 超买")
    elif r < 30: pts -= 5 * w["rsi"]; why.append("RSI 超卖")
    if v > 0.035: pts -= 10 * w["vol"]; why.append("波动很大")
    elif v > 0.025: pts -= 5 * w["vol"]
    return {"score": round(pts, 1), "price": round(p, 2), "rsi": round(r, 1), "ret20_pct": round(ret20, 1),
            "rel60_pct": round(rel, 1), "why": why}


MIN_DOLLAR_VOL = 2e7   # 近 20 日平均成交额低于 2000 万美元的不选，太冷门


def scan_universe(data, universe, exclude=(), benchmark="VOO", budget_s=2400, workers=6):
    """一遍扫描，返回 (按评分排序的全部结果, 超跌候选, 统计)。"""
    voo = data.closes(benchmark, 250)
    wname, wts = load_weights()
    todo = [t for t in universe if t not in exclude]
    rows, ovs, st = [], [], {"scorer": wname, "universe": len(todo), "scanned": 0, "failed": 0, "illiquid": 0, "short": 0}
    t0 = time.time()

    def one(t):
        try:
            b = data.fetch_bars(t, "1y")
        except Exception:
            return ("failed", None, None)
        c, v = [x[1] for x in b], [x[2] for x in b]
        adv = sum(a * b2 for a, b2 in zip(c[-20:], v[-20:])) / 20 if len(c) >= 20 else 0
        if len(c) >= 20 and adv < MIN_DOLLAR_VOL:
            return ("illiquid", None, None)
        sc = score(c, voo, wts)
        if not sc:
            return ("short", None, None)
        dd = (c[-1] / max(c[-252:]) - 1) * 100
        ov = None
        if dd <= -25 and sc["rsi"] <= 40:              # 超跌：离一年高点跌了 25% 以上，且 RSI 偏低
            ov = {"ticker": t, "price": sc["price"], "drawdown_pct": round(dd, 1), "rsi": sc["rsi"],
                  "ret5_pct": round((c[-1] / c[-6] - 1) * 100, 1), "ret20_pct": sc["ret20_pct"],
                  "adv_usd_m": round(adv / 1e6, 1), "vol": daily_vol(c)}
        return ("ok", sc, ov)

    for i in range(0, len(todo), 120):
        if time.time() - t0 > budget_s:
            st["stopped_early"] = True
            break
        batch = todo[i:i + 120]
        with ThreadPoolExecutor(workers) as ex:
            for t, (kind, sc, ov) in zip(batch, ex.map(one, batch)):
                if kind == "ok":
                    st["scanned"] += 1
                    rows.append({"ticker": t, **sc})
                    if ov:
                        ovs.append(ov)
                else:
                    st[kind] += 1
        tried = st["scanned"] + st["failed"] + st["illiquid"] + st["short"]
        if tried >= 240 and st["failed"] > 0.6 * tried:
            st["error"] = "行情接口大量失败，可能被限速。已停止扫描。"
            break
    rows.sort(key=lambda r: -r["score"])
    st["oversold_candidates"] = len(ovs)
    return rows, ovs, st


def top_n(data, universe, n=5, **kw):
    rows, _, st = scan_universe(data, universe, **kw)
    return rows[:n], st


if __name__ == "__main__":   # 自测：造一个强势股和一个弱势股
    import random
    random.seed(5)
    def path(drift):
        x = [100.0]
        for _ in range(249): x.append(x[-1] * (1 + random.gauss(drift, 0.012)))
        return x
    series = {"VOO": path(0.0004), "UP": path(0.003), "DOWN": path(-0.003), "FLAT": path(0.0)}
    for k in series:   # 给每条序列补上成交量，并拉长到 250 天以上
        series[k] = series[k] + [series[k][-1]] * 0
    class D:
        def closes(self, t, n): return series[t][-n:]
        def fetch_bars(self, t, rng):
            if t == "BROKEN": raise ValueError("x")
            return [("d", c, 1e6) for c in series[t]]
    rows, info = top_n(D(), ["UP", "DOWN", "FLAT", "BROKEN"], n=3)
    print([(r["ticker"], r["score"]) for r in rows], info)
