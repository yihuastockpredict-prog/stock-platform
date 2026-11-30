"""每日全市场扫描：从 universe.txt 里按技术评分选出前 N 只，再交给 predict 做完整分析。
评分只是相对排序的启发式规则，不是上涨概率；真正的好坏由预测记录和回测来检验。
"""
import os
from predict import sma, rsi, daily_vol

HERE = os.path.dirname(os.path.abspath(__file__))


def load_universe(path=None):
    path = path or os.path.join(HERE, "universe.txt")
    return sorted(set(open(path, encoding="utf-8").read().split())) if os.path.exists(path) else []


def clip(x, lo, hi):
    return max(lo, min(hi, x))


def score(c, voo):
    """c：个股收盘价序列；voo：基准序列。数据不够返回 None。"""
    if len(c) < 200 or c[-1] < 5:
        return None
    p, s50, s200, r = c[-1], sma(c, 50), sma(c, 200), rsi(c)
    ret20 = (p / c[-21] - 1) * 100
    ret60 = (p / c[-61] - 1) * 100
    rel = ret60 - (voo[-1] / voo[-61] - 1) * 100       # 相对大盘的强弱
    v = daily_vol(c) or 0.02
    pts, why = 50.0, []
    if p > s50: pts += 10; why.append("站上50日线")
    if s50 > s200: pts += 10; why.append("50日线在200日线上方")
    pts += clip(ret20, -15, 15)
    pts += clip(rel, -15, 15) * 0.5
    if 45 <= r <= 65: pts += 10; why.append("RSI 处于健康区间")
    elif r > 75: pts -= 15; why.append("RSI 严重超买")
    elif r > 70: pts -= 8; why.append("RSI 超买")
    elif r < 30: pts -= 5; why.append("RSI 超卖")
    if v > 0.035: pts -= 10; why.append("波动很大")
    elif v > 0.025: pts -= 5
    return {"score": round(pts, 1), "rsi": round(r, 1), "ret20_pct": round(ret20, 1),
            "rel60_pct": round(rel, 1), "why": why}


def top_n(data, universe, n=5, exclude=(), benchmark="VOO"):
    voo = data.closes(benchmark, 250)
    rows, failed = [], 0
    for t in universe:
        if t in exclude:
            continue
        try:
            s = score(data.closes(t, 250), voo)
        except Exception:
            failed += 1                      # 单只取数失败不影响整体
            continue
        if s:
            rows.append({"ticker": t, **s})
    rows.sort(key=lambda r: -r["score"])
    return rows[:n], {"scanned": len(rows), "failed": failed}


if __name__ == "__main__":   # 自测：造一个强势股和一个弱势股
    import random
    random.seed(5)
    def path(drift):
        x = [100.0]
        for _ in range(249): x.append(x[-1] * (1 + random.gauss(drift, 0.012)))
        return x
    series = {"VOO": path(0.0004), "UP": path(0.003), "DOWN": path(-0.003), "FLAT": path(0.0)}
    class D:
        def closes(self, t, n): return series[t][-n:]
    rows, info = top_n(D(), ["UP", "DOWN", "FLAT"], n=3)
    print([(r["ticker"], r["score"]) for r in rows], info)
