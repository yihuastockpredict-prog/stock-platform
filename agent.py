"""运维智能体：体检、自动修复、汇报。每个交易日在 daily 跑完后自动运行，也有每日例行汇报。
它做的事（全部有明确规则、可预测）：
  1. 体检：最近一次运行是否失败、数据是否过期、AI 和行情接口是否出错、全市场扫描是否正常、存档有没有被改动、成绩如何
  2. 自愈：运行失败时自动重跑（每天最多 2 次，AI 额度用完这类重跑没用的情况除外）；AI 模型不可用时已在运行内自动换模型
  3. 汇报：写入 health.json（网页顶部状态条）并在仓库的“自动汇报”议题里留言，GitHub 会按你的通知设置发邮件
它不会自己改代码，也不会自动改动预测规则（规则调整只由 research.py 在严格门槛下进行）。
"""
import json, os, subprocess, sys
from datetime import date, datetime, timezone

LV = {"ok": 0, "info": 0, "warn": 1, "bad": 2}
ICON = {0: "🟢 正常", 1: "🟡 需要注意", 2: "🔴 有故障"}
TITLE = "美股投研台：自动汇报"


def classify(texts):
    t = " ".join(texts)
    if "Gemini" in t and ("429" in t or "quota" in t.lower() or "RESOURCE_EXHAUSTED" in t):
        return "gemini_quota", "Gemini 免费额度或限速。每天额度用完要等第二天恢复，已自动放慢调用并尝试换模型。"
    if "Gemini" in t:
        return "gemini_other", "Gemini 接口出错，请看详细错误。"
    if "没有" in t and "行情" in t:
        return "price", "行情接口（Yahoo）取数失败。"
    if "HTTPError" in t or "URLError" in t:
        return "network", "网络或接口临时故障，通常重跑可以恢复。"
    return "other", "其他错误，请看详细信息。"


def evaluate(rep, runs, chain_bad, today, research=None):
    """返回问题列表。runs：gh 取到的最近几次 daily 运行（可为 None）。"""
    I = []
    add = lambda lv, title, detail="", fix="": I.append({"level": lv, "title": title, "detail": detail, "fix": fix})
    rerun = False
    done = [r for r in (runs or []) if r.get("status") == "completed"]
    if done and done[0].get("conclusion") != "success":
        add("bad", "最近一次自动运行失败", f"结束状态：{done[0].get('conclusion')}（{done[0].get('createdAt', '')}）", "自动重跑")
        rerun = True
    if rep is None:
        add("bad", "还没有 report.json", "每日任务可能从未成功运行")
        return I, rerun
    try:
        age = (today - date.fromisoformat(rep["generated"])).days
    except Exception:
        age = 99
    if age >= 4:
        add("bad", f"数据已经 {age} 天没有更新", "", "自动重跑")
        rerun = True
    elif age >= 2 and today.weekday() in (1, 2, 3, 4):
        add("warn", f"数据 {age} 天没有更新", "工作日里数据应该每天更新")
    me = rep.get("latest", {})
    bad = {t: r for t, r in me.items() if not r.get("ok")}
    if bad:
        kind, expl = classify([e for r in bad.values() for e in r.get("errors", [])])
        lv = "bad" if len(bad) == len(me) else "warn"
        add(lv, f"个人分析有 {len(bad)}/{len(me)} 只没有生成", expl + " 失败的：" + "、".join(bad), "额度类问题等明天自动恢复" if kind == "gemini_quota" else "自动重跑")
        if kind != "gemini_quota":
            rerun = True
    si, picks = rep.get("scan_info", {}), rep.get("scan", [])
    if si.get("error"):
        add("warn", "全市场扫描异常", si["error"])
    elif si.get("universe", 0) > 1000 and si.get("scanned", 0) < 500:
        add("warn", "扫描到的股票太少", f"候选 {si.get('universe')}，只完成评分 {si.get('scanned')}")
    pbad = [p for p in picks if not p.get("ok")]
    if picks and pbad:
        kind, expl = classify([e for p in pbad for e in p.get("errors", [])])
        add("warn" if len(pbad) < len(picks) else "bad", f"系统推荐有 {len(pbad)}/{len(picks)} 只没有生成 AI 分析", expl)
    if chain_bad:
        add("bad", "预测存档的校验失败", f"第 {chain_bad} 条记录对不上，存档可能被改动或损坏")
    r = rep.get("report", {})
    if r.get("n", 0) >= 30 and r.get("hit_rate_95ci") and r["hit_rate_95ci"][1] < r["baseline_always_bull"]:
        add("bad", "AI 预测成绩不如“永远看多”", f"命中率 {r['hit_rate']:.0%}，区间上限 {r['hit_rate_95ci'][1]:.0%}，低于基准 {r['baseline_always_bull']:.0%}", "建议暂停对外使用预测，只参考技术评分")
    elif r.get("n", 0) < 30:
        add("info", f"预测样本还不够（{r.get('n', 0)}/30）", "样本满 30 条之前不能判断 AI 预测好坏")
    return I, rerun


def build_md(h, rep, research):
    L = [f"## {ICON[LV[h['status']] if h['status'] in LV else 0]}　{h['generated']}", ""]
    if rep:
        me = rep.get("latest", {})
        L.append(f"**个人分析** {sum(1 for r in me.values() if r.get('ok'))}/{len(me)} 只成功")
        for t, r in me.items():
            if r.get("ok"):
                L.append(f"- {t}：{ {'bull': '看多', 'bear': '看空', 'neutral': '中性'}.get(r['direction'], r['direction']) }，置信度 {round(r['confidence'] * 100)}%")
        sc, si = rep.get("scan", []), rep.get("scan_info", {})
        L += ["", f"**系统推荐**（候选 {si.get('universe', '—')}，评分 {si.get('scanned', '—')}，规则：{si.get('scorer', '—')}）"]
        for p in sc:
            d = {'bull': '看多', 'bear': '看空', 'neutral': '中性'}.get(p.get("direction"), "AI 未生成") if p.get("ok") else "AI 未生成"
            L.append(f"- {p['ticker']}：评分 {p.get('score')}，{d}")
        ac = rep.get("account")
        if ac:
            L += ["", f"**虚拟账户**（第 {ac['day']} 个交易日）总市值 ${ac['total']:,.0f}，总收益 {ac['total_return_pct']:+.2f}%；系统推荐组 {ac['system']['return_pct']:+.2f}%，超跌组 {ac['oversold']['return_pct']:+.2f}%，VOO {ac['voo_pct']:+.2f}%"]
        r = rep.get("report", {})
        L += ["", "**预测成绩** " + (f"已验收 {r['n']} 条，命中率 {r['hit_rate']:.0%}（基准 {r['baseline_always_bull']:.0%}）" if r.get("n") else "还没有已验收的预测")]
    if research:
        v = research.get("variants", {}).get(research.get("current"), {})
        L += ["", f"**研发**（{research.get('generated')}）：当前规则“{research.get('current')}”超额收益 {v.get('mean')} 个百分点（{v.get('n')} 个样本日），"
              + (f"本次自动改用“{research['adopted']}”。" if research.get("adopted") else "本次没有变更。")]
    L += ["", "**问题与处理**"]
    L += [f"- {'🔴' if i['level'] == 'bad' else '🟡' if i['level'] == 'warn' else 'ℹ️'} {i['title']}　{i['detail']}　{('→ ' + i['fix']) if i['fix'] else ''}" for i in h["issues"]] or ["- 无"]
    if h["actions"]:
        L += ["", "**已自动执行**"] + [f"- {a}" for a in h["actions"]]
    return "\n".join(L)


def gh(*args):
    try:
        r = subprocess.run(["gh", *args], capture_output=True, text=True, timeout=120)
        return r.returncode, r.stdout, r.stderr
    except Exception as e:
        return 1, "", str(e)


def main():
    today = datetime.now(timezone.utc).date()
    load = lambda p: json.load(open(p, encoding="utf-8")) if os.path.exists(p) else None
    rep, research, prev = load("report.json"), load("research.json"), load("health.json") or {}
    if rep == {}:
        rep = None
    chain_bad = None
    if os.path.exists("preds.db"):
        try:
            from backtest import open_db, verify_chain
            chain_bad = verify_chain(open_db("preds.db"))
        except Exception:
            pass
    runs = None
    if os.environ.get("GITHUB_ACTIONS"):
        code, out, _ = gh("run", "list", "--workflow", "daily.yml", "--limit", "6", "--json", "conclusion,status,createdAt,event")
        runs = json.loads(out) if code == 0 and out.strip() else None
    issues, rerun = evaluate(rep, runs, chain_bad, today, research)
    retry = prev.get("retry", {})
    count = retry.get("count", 0) if retry.get("date") == today.isoformat() else 0
    actions = []
    if rerun and os.environ.get("GITHUB_ACTIONS") and count < 2:
        code, _, err = gh("workflow", "run", "daily.yml", "-f", f"scan={'true' if count == 0 else 'false'}")
        if code == 0:
            count += 1
            actions.append(f"已自动重跑 daily（今天第 {count} 次，最多 2 次）")
        else:
            issues.append({"level": "warn", "title": "自动重跑没有成功", "detail": err[:120], "fix": ""})
    elif rerun and count >= 2:
        issues.append({"level": "bad", "title": "今天已经自动重跑 2 次仍未恢复", "detail": "不再继续重跑，避免无限循环", "fix": "需要人工查看 Actions 日志"})
    if (rep or {}).get("llm_model"):
        actions.append(f"AI 模型：{rep['llm_model']}")
    worst = max([LV[i["level"]] for i in issues] or [0])
    status = {0: "ok", 1: "warn", 2: "bad"}[worst]
    h = {"generated": today.isoformat(), "checked_at": datetime.now(timezone.utc).isoformat(timespec="minutes"),
         "status": status, "issues": issues, "actions": actions, "retry": {"date": today.isoformat(), "count": count},
         "research": (research or {}).get("adopted") and f"自动改用评分规则“{research['adopted']}”" or None}
    json.dump(h, open("health.json", "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    md = build_md(h, rep, research)
    open("health.md", "w", encoding="utf-8").write(md)
    print(md)
    event = os.environ.get("EVENT", "")
    quiet = event == "workflow_run" and status == "ok" and not actions       # 一切正常的联动检查不打扰你
    if os.environ.get("GITHUB_ACTIONS") and not quiet:
        code, out, _ = gh("issue", "list", "--state", "open", "--search", f'"{TITLE}" in:title', "--json", "number,title", "--limit", "5")
        num = None
        try:
            num = next((i["number"] for i in json.loads(out) if i["title"] == TITLE), None)
        except Exception:
            pass
        if num is None:
            code, out, _ = gh("issue", "create", "--title", TITLE, "--body", "这里是自动汇报。每个交易日会在下面留言，GitHub 会按你的通知设置发邮件。")
            num = out.strip().rstrip("/").split("/")[-1] if code == 0 else None
        if num:
            gh("issue", "comment", str(num), "--body-file", "health.md")


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        t = date(2026, 12, 2)
        rep = {"generated": "2026-12-01", "latest": {"AMD": {"ok": False, "errors": ["Gemini 接口（m）HTTP 429：quota"]},
               "NVDA": {"ok": True, "direction": "neutral", "confidence": 0.5}},
               "scan": [{"ticker": "X", "ok": False, "errors": ["Gemini 接口（m）HTTP 429"], "score": 90}],
               "scan_info": {"universe": 7000, "scanned": 2000, "scorer": "base"}, "report": {"n": 12}}
        runs = [{"status": "completed", "conclusion": "failure", "createdAt": "2026-12-01T22:30Z"}]
        I, rr = evaluate(rep, runs, None, t)
        for i in I: print(i["level"], "|", i["title"], "|", i["detail"])
        print("需要重跑:", rr)
        I2, rr2 = evaluate(dict(rep, latest={"NVDA": {"ok": True}}, scan=[], report={"n": 40, "hit_rate": 0.4, "hit_rate_95ci": [0.3, 0.5], "baseline_always_bull": 0.56}), None, 3, t)
        print([i["title"] for i in I2], rr2)
        I3, _ = evaluate(None, None, None, t); print(I3[0]["title"])
    else:
        main()
