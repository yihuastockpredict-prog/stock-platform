"""每天（或手动）运行：
  1. 个人分析：分析你输入的 1 到 5 只股票并存档预测
  2. 系统推荐：扫描全市场，选出评分最高的 5 只，做完整分析并存档
  3. 验收到期的旧预测，导出 report.json 给网页使用

环境变量：GEMINI_API_KEY、GEMINI_MODEL（免费方案），SEC_UA；
         TICKERS（个人分析代码，空格隔开）、SCAN（填 false 则不更新系统推荐）。
"""
import json, os, re, sys, urllib.request
from datetime import date

import predict, scan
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


def gemini_llm(prompt):
    """免费方案：Google Gemini API 免费层（在 AI Studio 申请密钥，不需要绑卡）。"""
    key, model = os.environ["GEMINI_API_KEY"], os.environ["GEMINI_MODEL"]
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    body = json.dumps({"contents": [{"parts": [{"text": prompt}]}],
                       "generationConfig": {"temperature": 0, "responseMimeType": "application/json"}}).encode()
    req = urllib.request.Request(url, body, {"x-goog-api-key": key, "content-type": "application/json"})
    with urllib.request.urlopen(req, timeout=120) as r:
        parts = json.load(r)["candidates"][0]["content"]["parts"]
    text = "".join(p.get("text", "") for p in parts)
    return text[text.find("{"): text.rfind("}") + 1]


def default_llm(prompt):
    return (anthropic_llm if os.environ.get("LLM_PROVIDER") == "anthropic" else gemini_llm)(prompt)


def parse_tickers(raw):
    out = []
    for t in re.split(r"[\s,;，；]+", raw or ""):
        t = t.strip().upper()
        if re.fullmatch(r"[A-Z0-9.\-]{1,6}", t) and t not in out:
            out.append(t)
    return out[:5]


def analyze(conn, t, today, data, llm, portfolio, source):
    try:
        return predict.predict(conn, t, today, data.bundle(), llm, portfolio=portfolio, source=source)
    except Exception as e:                       # 单只股票出错不影响其他
        return {"ok": False, "ticker": t, "errors": [f"{type(e).__name__}: {e}"]}


def run(tickers, db_path="preds.db", out="report.json", llm=default_llm, data=None, today=None, do_scan=True):
    data = data or Data()
    today = today or date.today().isoformat()
    predict.MODEL_VERSION = os.environ.get("PRED_MODEL") or os.environ.get("GEMINI_MODEL") or predict.MODEL_VERSION
    conn = open_db(db_path)
    results = {t: analyze(conn, t, today, data, llm, tickers, "watch") for t in tickers}
    picks, info = [], {}
    if do_scan:
        try:
            top, info = scan.top_n(data, scan.load_universe(data), n=5, exclude=set(tickers))
        except Exception as e:
            top, info = [], {"error": f"{type(e).__name__}: {e}"}
        for it in top:
            res = analyze(conn, it["ticker"], today, data, llm, tickers, "scan")
            res.update(score=it["score"], why=it["why"], rsi=it["rsi"], ret20_pct=it["ret20_pct"])
            picks.append(res)
    done = evaluate_due(conn, data.get_price, data.add_trading_days, today)
    rows = [dict(r) for r in conn.execute(
        "select p.created_at, p.ticker, p.direction, o.return_pct, o.hit from predictions p "
        "left join outcomes o on o.prediction_id=p.id order by p.id desc limit 30")]
    payload = {"generated": today, "watchlist": tickers, "newly_evaluated": done, "report": report(conn),
               "latest": results, "scan": picks, "scan_info": info, "log": rows}
    if not do_scan and os.path.exists(out):     # 只更新个人分析时，保留上一次的系统推荐
        try:
            old = json.load(open(out, encoding="utf-8"))
            payload["scan"], payload["scan_info"] = old.get("scan", []), old.get("scan_info", {})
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

        def path(drift):
            x = [100.0]
            for _ in range(259):
                x.append(x[-1] * (1 + random.gauss(drift, 0.012)))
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

        def fake(url):
            if "company_tickers_exchange" in url:
                return json.dumps({"fields": ["cik", "name", "ticker", "exchange"],
                                   "data": [[i, "n", f"T{i}", "Nasdaq"] for i in range(600)]})
            if "company_tickers" in url:
                return json.dumps({"0": {"cik_str": 1, "ticker": "NVDA"}})
            if "companyfacts" in url:
                return json.dumps({"facts": {"us-gaap": {}}})
            sym = url.split("chart/")[1].split("?")[0]
            if sym not in cache:
                cache[sym] = path(random.uniform(-0.002, 0.003))
            return yj(cache[sym])
        llm = lambda p: json.dumps({"direction": "bull", "confidence": 0.7,
                                    "bull": [{"text": "价格在近期区间内", "evidence": ["price"]}],
                                    "bear": [{"text": "基本面数据缺失", "evidence": ["fund.note"]}], "summary": "示例"},
                                   ensure_ascii=False)
        d = tempfile.mkdtemp()
        shutil.copy(os.path.join(os.path.dirname(os.path.abspath(providers.__file__)), "schema.sql"), d)
        os.chdir(d)
        p = run(["AMD", "NVDA"], llm=llm, data=Data(fake), today="2026-12-01")
        print("个人:", {t: (r["direction"] if r["ok"] else r["errors"]) for t, r in p["latest"].items()})
        print("推荐:", [(r["ticker"], r.get("score"), r["ok"]) for r in p["scan"]], p["scan_info"])
        p2 = run(["TSLA"], llm=llm, data=Data(fake), today="2026-12-01", do_scan=False)
        print("只更新个人时保留系统推荐:", len(p2["scan"]), "条 | 个人:", list(p2["latest"]))
