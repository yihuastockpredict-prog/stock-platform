"""每天跑一次：
  1. 给自选股生成预测并存档
  2. 验收所有到期的旧预测
  3. 导出 report.json，给网页使用

用法：
  export GEMINI_API_KEY=你的免费密钥   # 在 Google AI Studio 申请
  export GEMINI_MODEL=模型名           # 在 AI Studio 里选一个 Flash 类模型
  export PRED_MODEL=$GEMINI_MODEL
  python run_daily.py AMD NVDA QQQ VOO MU
"""
import json, os, sys, urllib.request
from datetime import date

import predict, scan
from backtest import open_db, evaluate_due, report
from providers import Data


def anthropic_llm(prompt):
    key, model = os.environ["ANTHROPIC_API_KEY"], os.environ["PRED_MODEL"]
    body = json.dumps({"model": model, "max_tokens": 1500, "temperature": 0,
                       "messages": [{"role": "user", "content": prompt}]}).encode()
    req = urllib.request.Request("https://api.anthropic.com/v1/messages", body, {
        "x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"})
    with urllib.request.urlopen(req, timeout=120) as r:
        parts = json.load(r)["content"]
    text = "".join(p.get("text", "") for p in parts)
    return text[text.find("{"): text.rfind("}") + 1]      # 去掉模型可能加的多余文字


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
    # 默认用免费的 Gemini；只有明确设置 LLM_PROVIDER=anthropic 才会用付费接口
    return (anthropic_llm if os.environ.get("LLM_PROVIDER") == "anthropic" else gemini_llm)(prompt)


def run(tickers, db_path="preds.db", out="report.json", llm=default_llm, data=None, today=None, do_scan=True):
    data = data or Data()
    today = today or date.today().isoformat()
    predict.MODEL_VERSION = os.environ.get("PRED_MODEL", predict.MODEL_VERSION)
    conn = open_db(db_path)
    results = {}
    for t in tickers:
        try:
            results[t] = predict.predict(conn, t, today, data.bundle(), llm, portfolio=tickers)
        except Exception as e:                            # 单只股票出错不影响其他
            results[t] = {"ok": False, "ticker": t, "errors": [f"{type(e).__name__}: {e}"]}
    picks = []
    if do_scan:
        try:
            top, info = scan.top_n(data, scan.load_universe(), n=5, exclude=set(tickers))
        except Exception as e:
            top, info = [], {"error": f"{type(e).__name__}: {e}"}
        for it in top:
            try:
                res = predict.predict(conn, it["ticker"], today, data.bundle(), llm, portfolio=tickers, source="scan")
            except Exception as e:
                res = {"ok": False, "ticker": it["ticker"], "errors": [f"{type(e).__name__}: {e}"]}
            res.update(score=it["score"], why=it["why"], rsi=it["rsi"], ret20_pct=it["ret20_pct"])
            picks.append(res)
    else:
        info = {}
    done = evaluate_due(conn, data.get_price, data.add_trading_days, today)
    rows = [dict(r) for r in conn.execute(
        "select p.created_at, p.ticker, p.direction, o.return_pct, o.hit from predictions p "
        "left join outcomes o on o.prediction_id=p.id order by p.id desc limit 30")]
    payload = {"generated": today, "newly_evaluated": done, "report": report(conn),
               "latest": results, "scan": picks, "scan_info": info, "log": rows}
    with open(out, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1, default=str)
    return payload


if __name__ == "__main__":
    if len(sys.argv) > 1:
        args = [a for a in sys.argv[1:] if not a.startswith("--")]
        p = run([t.upper() for t in args], do_scan="--no-scan" not in sys.argv)
        for t, r in p["latest"].items():
            print(t, "->", r["direction"] if r["ok"] else "失败：" + "；".join(r["errors"]))
        for r in p["scan"]:
            print("推荐", r["ticker"], "->", r["direction"] if r["ok"] else "失败：" + "；".join(r["errors"]))
        print("本次新验收", p["newly_evaluated"], "条；成绩：", p["report"].get("note") or p["report"])
    else:   # 自测：假数据 + 假 AI
        import tempfile, providers
        px = "Date,Open,High,Low,Close,Volume\n" + "\n".join(
            f"2026-{(i // 28) + 1:02d}-{(i % 28) + 1:02d},1,1,1,{100 + i * 0.1 + (i % 7)},1" for i in range(250))
        fake = lambda url: json.dumps({"0": {"cik_str": 1, "ticker": "NVDA"}}) if "tickers" in url else (
            json.dumps({"facts": {"us-gaap": {}}}) if "facts" in url else px)
        llm = lambda p: json.dumps({"direction": "neutral", "confidence": 0.5,
                                    "bull": [{"text": "价格在近期区间内", "evidence": ["price"]}],
                                    "bear": [{"text": "基本面数据缺失", "evidence": ["fund.note"]}], "summary": "示例"},
                                   ensure_ascii=False)
        d = tempfile.mkdtemp()
        os.chdir(d)
        import shutil
        shutil.copy(os.path.join(os.path.dirname(os.path.abspath(providers.__file__)), "schema.sql"), d)
        p = run(["NVDA", "QQQ"], llm=llm, data=Data(fake), today="2026-12-01", do_scan=False)
        print({t: (r["direction"] if r["ok"] else r["errors"]) for t, r in p["latest"].items()})
        print("report.json 已生成：", os.path.exists("report.json"), "| 成绩：", p["report"])
