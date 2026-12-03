"""生成预测：数据快照 -> AI 解读 -> 严格校验 -> 风险计算 -> 存档。

和“直接问 ChatGPT”的区别：
1. 所有数字由代码取得和计算，AI 只负责解读，不负责产生数字。
2. AI 输出的每条理由都必须引用快照里的字段，数字对不上就拒收重试。
3. 必须同时给出看多和看空理由。
4. 买入区间、止损、仓位由代码按波动率算，不让 AI 凭感觉。
5. 置信度会按历史成绩自动压低，样本不足时有上限。
6. 同样的输入得到同样的结果（缓存），并全部存档，事后回测。
"""
import hashlib, json, math, re, statistics
from backtest import add_prediction, report

PROMPT_VERSION = "p1"
MODEL_VERSION = "set-your-model-name"
MAX_RETRY = 2
SEMIS = {"NVDA", "AMD", "MU", "TSM", "AVGO", "INTC", "QCOM"}

PROMPT = """你是严谨的美股研究员。只能使用下面“数据快照”里的信息，不得使用记忆中的数字，不得编造。
任务：判断 {ticker} 未来 {horizon} 个交易日的方向。
只输出 JSON，不要其他文字，格式：
{{"direction":"bull|bear|neutral","confidence":0到1的小数,
 "bull":[{{"text":"看多理由","evidence":["快照字段名"]}}],
 "bear":[{{"text":"看空理由","evidence":["快照字段名"]}}],
 "summary":"一句话结论"}}
规则：
- bull 和 bear 都必须至少一条，即使你的结论偏向一边，也要写出最强的反方理由。
- 每条理由的 evidence 必须是快照里真实存在的字段名。
- 理由里出现的数字必须与快照一致，原样照抄，不要自己改写或补小数位。
- 数据缺失就写明“数据缺失”，不要猜。
- 如果快照里有 oversold.why_fell，它来自联网检索、未经核实，只能当线索：引用时必须写明“据联网检索，未经核实”，并且不要复述其中的具体数字。
- 置信度要克制：不确定就接近 0.5。
数据快照：
{snapshot}"""


# ---------- 1. 数据快照（数字全部来自代码，不来自 AI） ----------
def sma(x, n):
    return sum(x[-n:]) / n if len(x) >= n else None


def rsi(x, n=14):
    if len(x) <= n:
        return None
    d = [x[i] - x[i - 1] for i in range(len(x) - n, len(x))]
    up = sum(v for v in d if v > 0) / n
    dn = -sum(v for v in d if v < 0) / n
    return 100.0 if dn == 0 else 100 - 100 / (1 + up / dn)


def daily_vol(x):
    r = [x[i] / x[i - 1] - 1 for i in range(1, len(x))]
    return statistics.pstdev(r[-60:]) if len(r) > 5 else None


def build_snapshot(ticker, asof, prov):
    """prov 是一组取数函数：closes, fundamentals, analysts, macro, catalysts。"""
    c = prov["closes"](ticker, 250)
    snap = {
        "ticker": ticker, "asof": asof, "price": round(c[-1], 2),
        "tech": {"sma50": sma(c, 50), "sma200": sma(c, 200), "rsi14": rsi(c),
                 "ret_5d_pct": (c[-1] / c[-6] - 1) * 100 if len(c) > 6 else None,
                 "ret_60d_pct": (c[-1] / c[-61] - 1) * 100 if len(c) > 61 else None},
        "fund": prov["fundamentals"](ticker),     # 来自 SEC EDGAR，缺失就是 None
        "analyst": prov["analysts"](ticker),      # 评级分布、目标价
        "macro": prov["macro"](),                 # 如 Polymarket 事件概率
        "catalysts": prov["catalysts"](ticker),   # 财报日等
    }
    snap = _round(snap)
    snap["_vol"] = daily_vol(c)
    return snap


def _round(x):
    """数字统一保留两位小数，免得 AI 把 21.524738735930924 这种长串原样抄给用户。"""
    if isinstance(x, float):
        return round(x, 2)
    if isinstance(x, dict):
        return {k: _round(v) for k, v in x.items()}
    return x


def flat(d, p=""):
    out = {}
    for k, v in d.items():
        key = f"{p}{k}"
        if isinstance(v, dict):
            out.update(flat(v, key + "."))
        else:
            out[key] = v
    return out


# ---------- 2. 校验 AI 输出 ----------
NUM = re.compile(r"-?\d+(?:\.\d+)?")


def _close(a, b):
    return abs(a - b) <= max(0.06, abs(b) * 0.01)


def validate(out, snap):
    err = []
    f = flat({k: v for k, v in snap.items() if not k.startswith("_")})
    nums = [float(v) for v in f.values() if isinstance(v, (int, float))]
    nums += [n * 100 for n in nums if abs(n) < 5]   # 小数也可能被写成百分比
    if out.get("direction") not in ("bull", "bear", "neutral"):
        err.append("direction 不合法")
    c = out.get("confidence")
    if not isinstance(c, (int, float)) or not 0 <= c <= 1:
        err.append("confidence 不在 0 到 1")
    for side in ("bull", "bear"):
        items = out.get(side) or []
        if not items:
            err.append(f"{side} 不能为空")
        for it in items:
            ev = it.get("evidence") or []
            if not ev:
                err.append(f"{side} 理由缺少 evidence")
            for e in ev:
                if e not in f:
                    err.append(f"evidence 字段不存在: {e}")
            for n in NUM.findall(it.get("text", "")):
                if not any(_close(float(n), m) for m in nums):
                    err.append(f"数字 {n} 在快照中找不到")
    return err


# ---------- 3. 风险计算（代码算，不让 AI 猜） ----------
def risk_plan(snap, direction, portfolio=()):
    p, v = snap["price"], snap["_vol"] or 0.02
    s5 = p * v * math.sqrt(5)                      # 五日典型波动幅度
    pos = min(0.08, max(0.02, 0.02 / v * 0.04))    # 波动越大仓位越小，限制在 2%–8%
    overlap = [t for t in portfolio if t in SEMIS and t != snap["ticker"]] if snap["ticker"] in SEMIS else []
    if overlap:
        pos *= 0.7                                  # 持仓里已有同板块，仓位打七折
    plan = {"max_position_pct": round(pos * 100, 1), "overlap_with": overlap}
    if direction == "bull":
        plan.update(buy_low=round(p - 0.5 * s5, 2), buy_high=round(p, 2), stop=round(p - 1.5 * s5, 2))
    elif direction == "bear":
        plan.update(note="看空：不建议新买入，已持有可考虑减仓", stop=round(p + 1.5 * s5, 2))
    else:
        plan.update(note="中性：等待更明确信号")
    return plan


# ---------- 4. 置信度校准 ----------
def calibrate(conf, conn):
    r = report(conn)
    if r["n"] == 0 or not r.get("enough_samples"):
        return min(conf, 0.65)                      # 没有成绩前，不允许高置信度
    if r["brier"] > 0.25:                           # 历史上比瞎猜还差，向 0.5 收缩
        return 0.5 + (conf - 0.5) * 0.5
    return conf


# ---------- 5. 主流程 ----------
_cache = {}


def predict(conn, ticker, asof, prov, llm, portfolio=(), horizon=5, source="watch", extra=None):
    row = conn.execute("select * from predictions where ticker=? and substr(created_at,1,10)=? order by id desc limit 1",
                       (ticker, asof)).fetchone()
    if row:     # 同一天重复运行：直接用已存档的，不重复存、也不浪费 AI 额度
        return {"ok": True, "id": row["id"], "ticker": ticker, "direction": row["direction"],
                "confidence": round(row["confidence"], 2), **json.loads(row["thesis_json"])}
    snap = build_snapshot(ticker, asof, prov)
    if extra:
        snap["oversold"] = extra
    shown = {k: v for k, v in snap.items() if not k.startswith("_")}
    prompt = PROMPT.format(ticker=ticker, horizon=horizon, snapshot=json.dumps(shown, ensure_ascii=False, default=str))
    key = hashlib.sha256((prompt + PROMPT_VERSION).encode()).hexdigest()
    if key in _cache:
        return _cache[key]
    last = []
    for _ in range(MAX_RETRY + 1):
        raw = llm(prompt + ("\n上次错误：" + "；".join(last) if last else ""))
        try:
            out = json.loads(raw)
        except Exception:
            last = ["输出不是合法 JSON"]
            continue
        last = validate(out, snap)
        if not last:
            break
    else:
        return {"ok": False, "ticker": ticker, "errors": last}   # 校验不过就不发布，也不存档
    conf = calibrate(out["confidence"], conn)
    thesis = {"source": source, "summary": out.get("summary", ""), "bull": out["bull"], "bear": out["bear"],
              "risk": risk_plan(snap, out["direction"], portfolio)}
    pid = add_prediction(conn, ticker, snap["price"], out["direction"], conf, thesis, shown,
                         MODEL_VERSION, PROMPT_VERSION, horizon_days=horizon)
    res = {"ok": True, "ticker": ticker, "id": pid, "direction": out["direction"], "confidence": round(conf, 2), **thesis}
    _cache[key] = res
    return res


if __name__ == "__main__":   # 自测：用假数据和假 AI 跑通整条流程
    import os, tempfile, random
    from backtest import open_db
    random.seed(3)
    px = [100.0]
    for _ in range(249):
        px.append(px[-1] * (1 + random.gauss(0.001, 0.02)))
    prov = {"closes": lambda t, n: px[-n:],
            "fundamentals": lambda t: {"revenue_yoy_pct": 22.5, "gross_margin_pct": 54.1},
            "analysts": lambda t: {"buy": 28, "hold": 12, "sell": 1},
            "macro": lambda: {"rate_cut_prob_pct": 62},
            "catalysts": lambda t: {"next_earnings": "示例日期"}}
    good = json.dumps({"direction": "bull", "confidence": 0.9,
                       "bull": [{"text": "营收同比增长 22.5%", "evidence": ["fund.revenue_yoy_pct"]}],
                       "bear": [{"text": "分析师中有 1 家给出卖出", "evidence": ["analyst.sell"]}],
                       "summary": "示例"}, ensure_ascii=False)
    bad = good.replace("22.5", "35")                     # 编造数字
    calls = iter([bad, good])
    here = os.path.dirname(os.path.abspath(__file__))
    conn = open_db(os.path.join(tempfile.mkdtemp(), "t.db"), os.path.join(here, "schema.sql"))
    r = predict(conn, "NVDA", "2026-12-01", prov, lambda p: next(calls), portfolio=["AMD", "MU"])
    print("编造数字被拒、重试后通过:", r["ok"], "| 置信度 0.9 被压到", r["confidence"])
    print("风险计划:", r["risk"])
    always_bad = lambda p: bad
    print("一直编造 ->", predict(conn, "AMD", "2026-12-01", prov, always_bad)["ok"], "(不存档)")
