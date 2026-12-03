"""自动研发：用过去几年的真实行情，回测“系统推荐”的评分规则，并比较几个变体。
不需要等 30 个交易日：历史数据里每 5 个交易日就是一个独立样本。

做法：每个历史日期，只用当时已有的数据给所有股票打分，取前 5 名，看之后 5 个交易日的平均涨幅，
再减去所有股票的平均涨幅（超额收益）。
调整评分权重有严格门槛，只有同时满足下面全部条件，才会写入 scorer.json 自动采用：
  1. 样本日期不少于 100 个；2. 前半段和后半段都比当前规则好至少 0.3 个百分点；3. t 值大于 1。
局限（报告里也会写明）：候选股票是今天仍然存在的大公司，有“幸存者偏差”，绝对收益会偏高，
但用“减去全体平均”后比较各变体仍有参考价值。过去表现不代表将来。
"""
import json, math, os, sys
from datetime import date

from providers import Data
from scan import BASE_W, HERE, load_universe, load_weights, score, _read

VARIANTS = {
    "base": BASE_W,
    "无RSI": {**BASE_W, "rsi": 0.0},
    "重趋势": {**BASE_W, "trend": 2.0, "mom": 0.5},
    "重动量": {**BASE_W, "mom": 1.5, "rel": 1.0},
    "重波动惩罚": {**BASE_W, "vol": 3.0},
}
H, STEP, WARM, WIN = 5, 5, 200, 252


def _align(bars, cal):
    m = {d: c for d, c, _ in bars}
    out, last = [], None
    for d in cal:
        last = m.get(d, last)
        out.append(last)
    return None if None in out else out


def evaluate(series, voo, variants, step=STEP):
    """series: {代码: 与 voo 对齐的收盘价列表}。返回每个变体的逐日超额收益。"""
    res = {k: [] for k in variants}
    n = len(voo)
    for i in range(WARM, n - H, step):
        lo = max(0, i - WIN + 1)
        v = voo[lo:i + 1]
        fwd, win = {}, {}
        for t, c in series.items():
            if c[i] and c[i + H]:
                fwd[t] = c[i + H] / c[i] - 1
                win[t] = c[lo:i + 1]
        if len(fwd) < 20:
            continue
        mean_all = sum(fwd.values()) / len(fwd)
        for name, w in variants.items():
            sc = []
            for t, cw in win.items():
                s = score(cw, v, w)
                if s:
                    sc.append((s["score"], t))
            if len(sc) < 20:
                continue
            sc.sort(reverse=True)
            top = [fwd[t] for _, t in sc[:5]]
            res[name].append((sum(top) / 5 - mean_all) * 100)
    return res


def stats(x):
    n = len(x)
    if n < 2:
        return {"n": n, "mean": None, "t": None}
    m = sum(x) / n
    sd = math.sqrt(sum((a - m) ** 2 for a in x) / (n - 1))
    return {"n": n, "mean": round(m, 3), "t": round(m / (sd / math.sqrt(n)), 2) if sd else None}


def decide(res, current):
    """只有同时满足全部门槛的变体才会被采用，否则保持不变。"""
    base = res[current]
    cur_h = (stats(base[: len(base) // 2])["mean"], stats(base[len(base) // 2:])["mean"])
    best = None
    for name, x in res.items():
        if name == current or len(x) < 100 or len(x) != len(base):
            continue
        h1, h2 = stats(x[: len(x) // 2])["mean"], stats(x[len(x) // 2:])["mean"]
        s = stats(x)
        if None in (h1, h2, *cur_h) or s["t"] is None:
            continue
        if h1 - cur_h[0] >= 0.3 and h2 - cur_h[1] >= 0.3 and s["t"] > 1:
            if best is None or s["mean"] > best[1]:
                best = (name, s["mean"])
    return best[0] if best else None


def run(data=None, universe=None, out="research.json", scorer_path=None, today=None):
    data = data or Data()
    today = today or date.today().isoformat()
    names = universe or sorted(_read("universe.txt") | _read("etfs.txt"))
    vb = data.fetch_bars("VOO", "5y")
    cal = [d for d, _, _ in vb]
    voo = [c for _, c, _ in vb]
    series, skipped = {}, 0
    for t in names:
        try:
            a = _align(data.fetch_bars(t, "5y"), cal)
        except Exception:
            a = None
        if a:
            series[t] = a
        else:
            skipped += 1
    cur_name, _ = load_weights()
    variants = dict(VARIANTS)
    if cur_name != "base" and cur_name not in variants:
        variants[cur_name] = load_weights()[1]
    res = evaluate(series, voo, variants)
    current = cur_name if cur_name in res else "base"
    adopt = decide(res, current)
    report = {"generated": today, "stocks_used": len(series), "skipped": skipped, "dates": len(res.get(current, [])),
              "current": current, "variants": {k: stats(v) for k, v in res.items()},
              "adopted": adopt, "note": "超额收益=推荐前五的5日平均涨幅减去全体平均，单位为百分点。候选股票有幸存者偏差，过去表现不代表将来。"}
    if adopt:
        path = scorer_path or os.path.join(HERE, "scorer.json")
        json.dump({"name": adopt, "weights": variants[adopt], "adopted_on": today,
                   "evidence": report["variants"][adopt]}, open(path, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    json.dump(report, open(out, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    return report


if __name__ == "__main__":
    if "--selftest" not in sys.argv:
        r = run()
        print(json.dumps(r, ensure_ascii=False, indent=1))
    else:   # 自测：合成数据，其中“动量”真的有效，看看研发能不能识别出来
        import random, tempfile
        random.seed(7)
        days = 700
        cal = [f"d{i:04d}" for i in range(days)]
        def walk(drift_fn):
            x, r = [100.0], 0.0
            for i in range(1, days):
                r = 0.9 * r + random.gauss(0, 0.004)          # 带持续性的趋势，动量才会有效
                x.append(x[-1] * (1 + drift_fn(i) + r * 0.3 + random.gauss(0, 0.008)))
            return x
        data_ = {"VOO": walk(lambda i: 0.0003)}
        for k in range(60):
            data_[f"S{k}"] = walk(lambda i: 0.0003)
        class D:
            def fetch_bars(self, t, rng): return [(cal[i], c, 5e6) for i, c in enumerate(data_[t])]
        d = tempfile.mkdtemp()
        rep = run(D(), [f"S{k}" for k in range(60)], out=os.path.join(d, "r.json"), scorer_path=os.path.join(d, "s.json"))
        print("样本日期", rep["dates"], "| 采用:", rep["adopted"])
        for k, v in rep["variants"].items():
            print(" ", k, v)
