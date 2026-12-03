"""每天（或手动）运行：
  1. 个人分析：分析你输入的 1 到 5 只股票并存档预测
  2. 系统推荐：扫描全市场，选出评分最高的 5 只，做完整分析并存档
  3. 验收到期的旧预测，导出 report.json 给网页使用

环境变量：GEMINI_API_KEY、GEMINI_MODEL（免费方案），SEC_UA；
         TICKERS（个人分析代码，空格隔开）、SCAN（填 false 则不更新系统推荐）。
"""
import json, os, re, sys, time, urllib.error, urllib.request
from datetime import date

import account, oversold, predict, scan
from backtest import open_db, evaluate_due, report
from providers import Data

DEFAULT = ["AMD", "NVDA", "QQQ", "VOO", "MU"]


def anthropic_llm(prompt):
    key, model = os.environ["ANTHROPIC_API_KEY"], os.environ["PRED_MODEL"]
    body = json.dumps({"model": model, "max_tokens": 1500, "temperature": 0,
                       "messages": [{"role": "user", "content": prompt}]}).encode()
    req = urllib.request.Request("https://api.anthropic.com/v1/messages", body, {
        "x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"})
    with urllib.request.urlopen(req, timeout=120) as r:
        parts = json.load(r)["content"]
    text = "".join(p.get("text", "") for p in parts)
    return text[text.find("{"): text.rfind("}") + 1]


_last_call = [0.0]
_model = [None]      # 本次运行实际用到的模型（主模型失败后可能自动换）


def _gemini_call(key, model, prompt, search=False):
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    payload = {"contents": [{"parts": [{"text": prompt}]}],
               "generationConfig": {"temperature": 0} if search else {"temperature": 0, "responseMimeType": "application/json"}}
    if search:
        payload["tools"] = [{"google_search": {}}]       # 让 Gemini 联网检索
    body = json.dumps(payload).encode()
    gap = float(os.environ.get("LLM_MIN_INTERVAL", "13"))   # 免费层限速很严，调用之间留出间隔
    wait = gap - (time.time() - _last_call[0])
    if wait > 0:
        time.sleep(wait)
    err = ""
    for i in range(5):
        _last_call[0] = time.time()
        req = urllib.request.Request(url, body, {"x-goog-api-key": key, "content-type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                parts = json.load(r)["candidates"][0]["content"]["parts"]
            text = "".join(p.get("text", "") for p in parts)
            return text.strip() if search else text[text.find("{"): text.rfind("}") + 1]
        except urllib.error.HTTPError as e:
            msg = e.read().decode("utf-8", "ignore")[:160].replace("\n", " ")
            err = f"Gemini 接口（{model}）HTTP {e.code}：{msg}"
            if e.code in (429, 500, 503) and i < 4:
                ra = e.headers.get("Retry-After") if e.headers else None
                time.sleep(float(ra) if ra and ra.isdigit() else min(60, 5 * 2 ** i))
                continue
            raise RuntimeError(err)
    raise RuntimeError(err)


def _discover(key, tried):
    """自愈：主模型不可用时，向 Google 查询当前可用的 Flash 类模型，换一个试。"""
    try:
        req = urllib.request.Request("https://generativelanguage.googleapis.com/v1beta/models?pageSize=200",
                                     headers={"x-goog-api-key": key})
        with urllib.request.urlopen(req, timeout=30) as r:
            models = json.load(r).get("models", [])
    except Exception:
        return None
    names = [m["name"].split("/")[-1] for m in models if "generateContent" in m.get("supportedGenerationMethods", [])]
    bad = ("image", "tts", "live", "audio", "embedding", "thinking-exp", "vision")
    ok = [n for n in names if "flash" in n and not any(x in n for x in bad) and n not in tried]
    ok.sort(key=lambda n: ("lite" in n, n), reverse=False)   # 优先标准版，其次 lite 版
    return ok[0] if ok else None


def gemini_llm(prompt):
    """免费方案：Google Gemini API 免费层（在 AI Studio 申请密钥，不需要绑卡）。"""
    key = os.environ["GEMINI_API_KEY"]
    model, tried = _model[0] or os.environ["GEMINI_MODEL"], []
    while True:
        try:
            out = _gemini_call(key, model, prompt)
            _model[0] = model
            return out
        except RuntimeError:
            tried.append(model)
            alt = _discover(key, tried) if len(tried) < 3 else None
            if not alt:
                raise
            model = alt


def research_reason(o):
    """超跌股第一步：联网检索下跌原因。结果一律标明“未经核实”，只当线索。"""
    q = (f"美股 {o['ticker']} 近期股价大幅下跌（比一年内高点低 {abs(o['drawdown_pct'])}%）。请联网检索最近一两周的新闻和公告，"
         "用不超过 120 个中文字说明下跌的主要原因，并写出 1 到 2 个信息来源名称。查不到就写“未查到明确原因”，不要编造。")
    try:
        key = os.environ["GEMINI_API_KEY"]
        return _gemini_call(key, _model[0] or os.environ["GEMINI_MODEL"], q, search=True)[:400]
    except Exception as e:
        return f"未能联网检索下跌原因（{str(e)[:60]}）"


def default_llm(prompt):
    return (anthropic_llm if os.environ.get("LLM_PROVIDER") == "anthropic" else gemini_llm)(prompt)


def parse_tickers(raw):
    out = []
    for t in re.split(r"[\s,;，；]+", raw or ""):
        t = t.strip().upper()
        if re.fullmatch(r"[A-Z0-9.\-]{1,6}", t) and t not in out:
            out.append(t)
    return out[:5]


def analyze(conn, t, today, data, llm, portfolio, source, extra=None):
    try:
        return predict.predict(conn, t, today, data.bundle(), llm, portfolio=portfolio, source=source, extra=extra)
    except Exception as e:                       # 单只股票出错不影响其他
        return {"ok": False, "ticker": t, "errors": [f"{type(e).__name__}: {e}"]}


def run(tickers, db_path="preds.db", out="report.json", llm=default_llm, data=None, today=None, do_scan=True,
        reason_fn=research_reason):
    data = data or Data()
    today = today or date.today().isoformat()
    predict.MODEL_VERSION = os.environ.get("PRED_MODEL") or os.environ.get("GEMINI_MODEL") or predict.MODEL_VERSION
    conn = open_db(db_path)
    results = {t: analyze(conn, t, today, data, llm, tickers, "watch") for t in tickers}
    picks, ov_out, info, acct = [], [], {}, None
    if do_scan:
        try:
            rows, ov_cands, info = scan.scan_universe(data, scan.load_universe(data), exclude=set(tickers))
        except Exception as e:
            rows, ov_cands, info = [], [], {"error": f"{type(e).__name__}: {e}"}
        top = rows[:5]
        for it in top:
            res = analyze(conn, it["ticker"], today, data, llm, tickers, "scan")
            res.update(score=it["score"], why=it["why"], rsi=it["rsi"], ret20_pct=it["ret20_pct"], price=it["price"])
            picks.append(res)
        try:                                     # 超跌股栏目：找原因 -> 对照优秀股票标准 -> 买入价和数量
            ov = oversold.pick(data, ov_cands, n=5, exclude={t["ticker"] for t in top})
        except Exception as e:
            ov, info["oversold_error"] = [], f"{type(e).__name__}: {e}"
        for o in ov:
            why = reason_fn(o)
            extra = {"drawdown_pct": o["drawdown_pct"], "rsi": o["rsi"], "ret5_pct": o["ret5_pct"],
                     "criteria_passed": o["passed"], "why_fell": why}
            res = analyze(conn, o["ticker"], today, data, llm, tickers, "oversold", extra)
            res.update({k: o[k] for k in ("price", "drawdown_pct", "rsi", "ret5_pct", "passed", "criteria", "buy_low",
                                          "buy_high", "stop", "qty", "cost_usd")}, why_fell=why)
            ov_out.append(res)
        try:                                     # 虚拟账户：按今天的两组名单调仓并记账
            vs = data.series("VOO")
            tdate, voo_px = vs[-1]
            px = {x["ticker"]: x["price"] for x in picks + ov_out if x.get("price")}
            st = account.load() or account.new_state(os.environ.get("ACCOUNT_START", "2026-12-02"),
                                                     os.environ.get("ACCOUNT_END", "2026-12-09"))
            for t in st["positions"]:
                if t not in px:
                    try:
                        px[t] = data.get_price(t, tdate)
                    except Exception:
                        pass
            account.update(st, tdate, {"system": [x["ticker"] for x in picks], "oversold": [x["ticker"] for x in ov_out]},
                           px, voo_px)
            account.save(st)
            acct = account.summary(st, px)
        except Exception as e:
            info["account_error"] = f"{type(e).__name__}: {e}"
    done = evaluate_due(conn, data.get_price, data.add_trading_days, today)
    rows_ = [dict(r) for r in conn.execute(
        "select p.created_at, p.ticker, p.direction, o.return_pct, o.hit from predictions p "
        "left join outcomes o on o.prediction_id=p.id order by p.id desc limit 30")]
    payload = {"generated": today, "watchlist": tickers, "newly_evaluated": done, "report": report(conn),
               "llm_model": _model[0], "latest": results, "scan": picks, "scan_info": info, "oversold": ov_out,
               "account": acct, "log": rows_}
    if not do_scan and os.path.exists(out):     # 只更新个人分析时，保留上一次的系统推荐、超跌股和虚拟账户
        try:
            old = json.load(open(out, encoding="utf-8"))
            for k in ("scan", "scan_info", "oversold", "account"):
                payload[k] = old.get(k, payload[k])
        except Exception:
            pass
    with open(out, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1, default=str)
    return payload


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if args or os.environ.get("GITHUB_ACTIONS") or "--run" in sys.argv:
        tickers = parse_tickers(" ".join(args) or os.environ.get("TICKERS", ""))
        if not tickers and os.path.exists("watchlist.json"):
            tickers = parse_tickers(" ".join(json.load(open("watchlist.json", encoding="utf-8"))))
        tickers = tickers or DEFAULT
        json.dump(tickers, open("watchlist.json", "w", encoding="utf-8"), ensure_ascii=False)
        scan_on = "--no-scan" not in sys.argv and os.environ.get("SCAN", "true").lower() != "false"
        p = run(tickers, do_scan=scan_on)
        for t, r in p["latest"].items():
            print("个人", t, "->", r["direction"] if r["ok"] else "失败：" + "；".join(r["errors"]))
        for r in p["scan"]:
            print("推荐", r["ticker"], "->", r["direction"] if r["ok"] else "失败：" + "；".join(r["errors"]))
        print("扫描情况：", p["scan_info"])
        print("本次新验收", p["newly_evaluated"], "条；成绩：", p["report"].get("note") or p["report"])
    else:   # 自测：假数据 + 假 AI
        import shutil, tempfile, random, providers
        from datetime import datetime, timedelta, timezone
        random.seed(2)
        os.environ.update(ACCOUNT_START="2026-01-01", ACCOUNT_END="2027-12-31")

        def path(drift, crash=False):
            x = [100.0]
            for i in range(259):
                x.append(x[-1] * (1 + random.gauss(drift, 0.012)))
            if crash:                                   # 最后 30 天暴跌约 40%
                base = x[-31]
                for i in range(30):
                    x[-30 + i] = base * (1 - 0.40 * (i + 1) / 30) * (1 + random.gauss(0, 0.004))
            return x
        cache = {}

        def yj(closes):
            ts, d = [], datetime(2026, 1, 5, 14, 30, tzinfo=timezone.utc)
            while len(ts) < len(closes):
                if d.weekday() < 5:
                    ts.append(int(d.timestamp()))
                d += timedelta(days=1)
            return json.dumps({"chart": {"result": [{"meta": {"gmtoffset": 0}, "timestamp": ts, "indicators": {
                "quote": [{"close": closes, "volume": [5e6] * len(closes)}]}}]}})

        def q(end, start, val):
            return {"start": start, "end": end, "val": val, "filed": end}
        facts = {"facts": {"us-gaap": {
            "Revenues": {"units": {"USD": [q("2025-09-30", "2025-07-01", 100), q("2026-09-30", "2026-07-01", 125)]}},
            "GrossProfit": {"units": {"USD": [q("2026-09-30", "2026-07-01", 70)]}},
            "NetCashProvidedByUsedInOperatingActivities": {"units": {"USD": [q("2026-06-30", "2025-07-01", 5e8)]}},
            "PaymentsToAcquirePropertyPlantAndEquipment": {"units": {"USD": [q("2026-06-30", "2025-07-01", 1e8)]}},
            "WeightedAverageNumberOfDilutedSharesOutstanding": {"units": {"shares": [q("2025-06-30", "2024-07-01", 100), q("2026-06-30", "2025-07-01", 101)]}}}}}

        def fake(url):
            if "company_tickers_exchange" in url:
                return json.dumps({"fields": ["cik", "name", "ticker", "exchange"],
                                   "data": [[i + 1, "n", f"T{i}", "Nasdaq"] for i in range(600)]})
            if "company_tickers" in url:
                return json.dumps({str(i): {"cik_str": i + 1, "ticker": f"T{i}"} for i in range(600)})
            if "companyfacts" in url:
                return json.dumps(facts)
            sym = url.split("chart/")[1].split("?")[0]
            if sym not in cache:
                cache[sym] = path(random.uniform(-0.002, 0.003), crash=sym.startswith("T") and int(sym[1:] or 0) % 40 == 7)
            return yj(cache[sym])
        llm = lambda p: json.dumps({"direction": "bull", "confidence": 0.7,
                                    "bull": [{"text": "价格在近期区间内", "evidence": ["price"]}],
                                    "bear": [{"text": "短期技术指标偏弱", "evidence": ["tech.rsi14"]}], "summary": "示例"},
                                   ensure_ascii=False)
        d = tempfile.mkdtemp()
        shutil.copy(os.path.join(os.path.dirname(os.path.abspath(providers.__file__)), "schema.sql"), d)
        os.chdir(d)
        p = run(["AMD", "NVDA"], llm=llm, data=Data(fake), today="2026-12-01", reason_fn=lambda o: "测试：财报不及预期")
        print("个人:", {t: (r["direction"] if r["ok"] else r["errors"]) for t, r in p["latest"].items()})
        print("推荐:", [(r["ticker"], r.get("score"), r["ok"]) for r in p["scan"]])
        print("超跌:", [(r["ticker"], r.get("drawdown_pct"), f"{r.get('passed')}/4", r.get("qty"), r["ok"]) for r in p["oversold"]], p["scan_info"].get("oversold_candidates"))
        a = p["account"]
        print("账户: 第", a["day"], "天 | 持仓", len(a["positions"]), "只 | 现金", a["cash"], "| 总市值", a["total"], "| 错误:", p["scan_info"].get("account_error"))
        p2 = run(["TSLA"], llm=llm, data=Data(fake), today="2026-12-01", do_scan=False)
        print("只更新个人时保留:", len(p2["scan"]), len(p2["oversold"]), bool(p2["account"]), "| 个人:", list(p2["latest"]))
