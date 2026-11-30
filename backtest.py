"""预测存档 + 回测。只用标准库。
用法：
  conn = open_db("preds.db")
  add_prediction(conn, ...)            # 生成预测时调用
  evaluate_due(conn, get_price, today) # 每天跑一次，写入到期结果
  report(conn)                         # 网页“预测记录”页的数据
"""
import hashlib, json, math, sqlite3
from datetime import datetime, timezone

NEUTRAL_BAND = 1.5   # 中性判断：五日涨跌幅绝对值不超过 1.5% 算命中
MIN_SAMPLES = 30     # 少于这个数，必须标注“样本不足”
GENESIS = "0" * 64


def open_db(path, schema="schema.sql"):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    if not conn.execute("select 1 from sqlite_master where name='predictions'").fetchone():
        conn.executescript(open(schema, encoding="utf-8").read())
    return conn


def _hash(prev, payload):
    return hashlib.sha256((prev + json.dumps(payload, sort_keys=True, ensure_ascii=False)).encode()).hexdigest()


def add_prediction(conn, ticker, price, direction, confidence, thesis, inputs,
                   model_version, prompt_version, horizon_days=5, created_at=None):
    created_at = created_at or datetime.now(timezone.utc).isoformat(timespec="seconds")
    row = conn.execute("select content_hash from predictions order by id desc limit 1").fetchone()
    prev = row["content_hash"] if row else GENESIS
    payload = dict(ticker=ticker, created_at=created_at, horizon_days=int(horizon_days), price=float(price),
                   direction=direction, confidence=float(confidence), thesis=thesis, inputs=inputs,
                   model=model_version, prompt=prompt_version)
    h = _hash(prev, payload)
    cur = conn.execute(
        "insert into predictions (ticker,created_at,horizon_days,price_at_pred,direction,confidence,"
        "thesis_json,model_version,prompt_version,input_json,prev_hash,content_hash) values (?,?,?,?,?,?,?,?,?,?,?,?)",
        (ticker, created_at, horizon_days, price, direction, confidence,
         json.dumps(thesis, ensure_ascii=False), model_version, prompt_version,
         json.dumps(inputs, ensure_ascii=False), prev, h))
    conn.commit()
    return cur.lastrowid


def verify_chain(conn):
    """逐条重算哈希，任何一条被改过都会发现。返回出错的 id，没有问题返回 None。"""
    prev = GENESIS
    for r in conn.execute("select * from predictions order by id"):
        payload = dict(ticker=r["ticker"], created_at=r["created_at"], horizon_days=r["horizon_days"],
                       price=r["price_at_pred"], direction=r["direction"], confidence=r["confidence"],
                       thesis=json.loads(r["thesis_json"]), inputs=json.loads(r["input_json"]),
                       model=r["model_version"], prompt=r["prompt_version"])
        if r["prev_hash"] != prev or _hash(prev, payload) != r["content_hash"]:
            return r["id"]
        prev = r["content_hash"]
    return None


def is_hit(direction, ret):
    if direction == "bull":
        return ret > 0
    if direction == "bear":
        return ret < 0
    return abs(ret) <= NEUTRAL_BAND


def evaluate_due(conn, get_price, add_trading_days, today, benchmark="VOO"):
    """get_price(ticker, date_str)->float；add_trading_days(date_str, n)->date_str。"""
    n = 0
    for p in conn.execute("select * from v_pending").fetchall():
        start = p["created_at"][:10]
        due = add_trading_days(start, p["horizon_days"])
        if due > today:
            continue
        px = get_price(p["ticker"], due)
        ret = (px / p["price_at_pred"] - 1) * 100
        b0, b1 = get_price(benchmark, start), get_price(benchmark, due)
        bret = (b1 / b0 - 1) * 100
        conn.execute("insert into outcomes values (?,?,?,?,?,?)",
                     (p["id"], due, px, round(ret, 3), round(bret, 3), int(is_hit(p["direction"], ret))))
        n += 1
    conn.commit()
    return n


def wilson(hits, n, z=1.96):
    """命中率 95% 置信区间。样本少时区间很宽，这才是诚实的。"""
    if n == 0:
        return (0.0, 1.0)
    p = hits / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    m = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return (round(c - m, 3), round(c + m, 3))


def report(conn, model_version=None):
    q = ("select p.direction, p.confidence, o.* from outcomes o join predictions p on p.id=o.prediction_id")
    args = ()
    if model_version:
        q += " where p.model_version=?"
        args = (model_version,)
    rows = conn.execute(q, args).fetchall()
    n = len(rows)
    if n == 0:
        return {"n": 0, "note": "还没有已验收的预测"}
    hits = sum(r["hit"] for r in rows)
    # 基准 1：永远看多（等于买入持有）的命中率
    base_bull = sum(1 for r in rows if r["return_pct"] > 0) / n
    # 基准 2：同期 VOO 上涨的比例
    base_mkt = sum(1 for r in rows if r["benchmark_pct"] > 0) / n
    # 看多/看空判断的平均超额收益（相对 VOO，看空取反）
    ex = [(r["return_pct"] - r["benchmark_pct"]) * (-1 if r["direction"] == "bear" else 1)
          for r in rows if r["direction"] != "neutral"]
    # Brier 分数：衡量置信度准不准，越低越好，0.25 约等于瞎猜
    brier = sum((r["confidence"] - r["hit"]) ** 2 for r in rows) / n
    lo, hi = wilson(hits, n)
    return {
        "n": n,
        "hit_rate": round(hits / n, 3),
        "hit_rate_95ci": [lo, hi],
        "baseline_always_bull": round(base_bull, 3),
        "baseline_market_up": round(base_mkt, 3),
        "avg_excess_return_pct": round(sum(ex) / len(ex), 3) if ex else None,
        "brier": round(brier, 3),
        "enough_samples": n >= MIN_SAMPLES,
        "note": "" if n >= MIN_SAMPLES else f"样本不足 {MIN_SAMPLES} 条，成绩仅供参考",
    }


if __name__ == "__main__":  # 自测：python backtest.py
    import random, tempfile, os
    random.seed(1)
    path = os.path.join(tempfile.mkdtemp(), "t.db")
    conn = open_db(path, os.path.join(os.path.dirname(__file__) or ".", "schema.sql"))
    prices = {}

    def gp(t, d):
        return prices.setdefault((t, d), 100 * (1 + random.uniform(-0.05, 0.06)))

    def atd(d, n):  # 自测里用日历日代替交易日
        from datetime import date, timedelta
        return (date.fromisoformat(d) + timedelta(days=n)).isoformat()

    for i in range(40):
        d = atd("2026-09-01", i)
        prices[("X", d)] = 100
        prices[("VOO", d)] = 100
        add_prediction(conn, "X", 100, random.choice(["bull", "bear", "neutral"]), 0.6,
                       {"bull": ["a"], "bear": ["b"]}, {"snap": i}, "m1", "p1",
                       created_at=d + "T14:00:00+00:00")
    print("写入后哈希链检查:", verify_chain(conn))
    print("到期结果写入:", evaluate_due(conn, gp, atd, "2026-12-31"), "条")
    print(json.dumps(report(conn), ensure_ascii=False, indent=1))
    try:
        conn.execute("update predictions set direction='bull' where id=1")
    except sqlite3.DatabaseError as e:
        print("尝试修改预测 ->", e)
