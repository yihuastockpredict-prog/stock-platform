"""取数模块：SEC EDGAR 财报 + Stooq 日线行情。只用标准库。
注意：SEC 要求请求头带上你的名字和邮箱，请改 SEC_UA。
"""
import csv, io, json, os, time, urllib.request
from datetime import date, timedelta

SEC_UA = os.environ.get("SEC_UA", "YourName your-email@example.com")   # 必须改成你自己的联系方式
TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
FACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"
STOOQ_URL = "https://stooq.com/q/d/l/?s={sym}.us&i=d"
ETFS = {"QQQ", "VOO", "SPY", "IVV", "VTI", "SMH", "SOXX"}


def http_get(url):
    time.sleep(0.15)   # SEC 限速：每秒不超过 10 次
    req = urllib.request.Request(url, headers={"User-Agent": SEC_UA})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read().decode("utf-8")


class Data:
    def __init__(self, fetch=http_get):
        self.fetch, self._cik, self._px, self._facts = fetch, None, {}, {}

    # ---------- 行情 ----------
    def series(self, ticker):
        if ticker not in self._px:
            txt = self.fetch(STOOQ_URL.format(sym=ticker.lower()))
            rows = [r for r in csv.DictReader(io.StringIO(txt)) if r.get("Close") not in (None, "", "null")]
            if not rows:
                raise ValueError(f"没有 {ticker} 的行情")
            self._px[ticker] = sorted((r["Date"], float(r["Close"])) for r in rows)
        return self._px[ticker]

    def closes(self, ticker, n=250):
        return [c for _, c in self.series(ticker)][-n:]

    def get_price(self, ticker, d):
        """d 当天或之前最近一个交易日的收盘价。"""
        last = None
        for dt, c in self.series(ticker):
            if dt > d:
                break
            last = c
        if last is None:
            raise ValueError(f"{ticker} 在 {d} 之前没有行情")
        return last

    def add_trading_days(self, d, n, ref="VOO"):
        """用真实交易日历加 n 个交易日；超出已有数据的部分按工作日估算。"""
        days = [dt for dt, _ in self.series(ref)]
        after = [x for x in days if x > d]
        if len(after) >= n:
            return after[n - 1]
        cur, left = date.fromisoformat(after[-1] if after else d), n - len(after)
        while left:
            cur += timedelta(days=1)
            if cur.weekday() < 5:
                left -= 1
        return cur.isoformat()

    # ---------- SEC 财报 ----------
    def _cik_of(self, ticker):
        if self._cik is None:
            raw = json.loads(self.fetch(TICKERS_URL))
            self._cik = {v["ticker"].upper(): v["cik_str"] for v in raw.values()}
        return self._cik.get(ticker.upper())

    def fundamentals(self, ticker):
        if ticker.upper() in ETFS:
            return {"note": "ETF，无单独财报"}
        cik = self._cik_of(ticker)
        if cik is None:
            return {"note": "数据缺失：SEC 里找不到该代码"}
        if ticker not in self._facts:
            self._facts[ticker] = json.loads(self.fetch(FACTS_URL.format(cik=cik)))
        return summarize(self._facts[ticker])

    # ---------- 暂未接入的数据：明确返回“缺失”，不让 AI 猜 ----------
    def analysts(self, ticker):
        return {"note": "数据缺失：评级数据源未接入"}

    def macro(self):
        return {"note": "数据缺失：宏观事件数据源未接入"}

    def catalysts(self, ticker):
        return {"note": "数据缺失：财报日历未接入"}

    def bundle(self):
        """直接交给 predict.predict 用的取数函数包。"""
        return {"closes": self.closes, "fundamentals": self.fundamentals, "analysts": self.analysts,
                "macro": self.macro, "catalysts": self.catalysts}


# ---------- 从 SEC companyfacts 里算几个关键指标 ----------
def _entries(cf, names):
    us = cf.get("facts", {}).get("us-gaap", {})
    for n in names:
        if n in us:
            u = us[n]["units"]
            return u.get("USD") or u.get("shares") or next(iter(u.values()))
    return []


def _span(e):
    return (date.fromisoformat(e["end"]) - date.fromisoformat(e["start"])).days


def _periods(entries, lo, hi):
    best = {}
    for e in entries:
        if "start" in e and lo <= _span(e) <= hi:
            if e["end"] not in best or e["filed"] > best[e["end"]]["filed"]:
                best[e["end"]] = e
    return [best[k] for k in sorted(best)]


def _prior(ps, latest):
    target = date.fromisoformat(latest["end"]) - timedelta(days=365)
    for e in ps:
        if abs((date.fromisoformat(e["end"]) - target).days) <= 20:
            return e


def _yoy(entries, lo, hi):
    ps = _periods(entries, lo, hi)
    if len(ps) < 2:
        return None, None
    p = _prior(ps, ps[-1])
    return ((ps[-1]["val"] / p["val"] - 1) * 100, ps[-1]) if p and p["val"] else (None, ps[-1])


REV = ["Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax", "SalesRevenueNet"]


def summarize(cf):
    rev = _entries(cf, REV)
    out = {}
    q_yoy, q = _yoy(rev, 80, 100)           # 最近一个季度同比
    a_yoy, a = _yoy(rev, 350, 380)          # 最近一个财年同比
    if q and (not a or q["end"] >= a["end"]):
        out["revenue_yoy_pct"], out["revenue_period_end"] = _r(q_yoy), q["end"]
    elif a:                                  # 最新是 Q4：季报里没有 Q4，改用全年
        out["revenue_yoy_pct"], out["revenue_period_end"] = _r(a_yoy), a["end"]
    gp = {e["end"]: e["val"] for e in _periods(_entries(cf, ["GrossProfit"]), 80, 100)}
    if q and q["end"] in gp and q["val"]:
        out["gross_margin_pct"] = _r(gp[q["end"]] / q["val"] * 100)
    ocf = {e["end"]: e["val"] for e in _periods(_entries(cf, ["NetCashProvidedByUsedInOperatingActivities"]), 350, 380)}
    cap = {e["end"]: e["val"] for e in _periods(_entries(cf, ["PaymentsToAcquirePropertyPlantAndEquipment"]), 350, 380)}
    if ocf:
        end = max(ocf)
        out["fcf_annual_usd_m"] = _r((ocf[end] - cap.get(end, 0)) / 1e6)
        out["fcf_period_end"] = end
    sh_yoy, sh = _yoy(_entries(cf, ["WeightedAverageNumberOfDilutedSharesOutstanding"]), 350, 380)
    if sh_yoy is not None:
        out["diluted_shares_yoy_pct"] = _r(sh_yoy)
    return out or {"note": "数据缺失：财报字段不全"}


def _r(x):
    return None if x is None else round(x, 1)


if __name__ == "__main__":   # 自测：用假的网络响应
    def q(end, start, val):
        return {"start": start, "end": end, "val": val, "filed": end}
    facts = {"facts": {"us-gaap": {
        "Revenues": {"units": {"USD": [q("2025-09-30", "2025-07-01", 100), q("2026-09-30", "2026-07-01", 125)]}},
        "GrossProfit": {"units": {"USD": [q("2026-09-30", "2026-07-01", 70)]}},
        "NetCashProvidedByUsedInOperatingActivities": {"units": {"USD": [q("2026-06-30", "2025-07-01", 5e8)]}},
        "PaymentsToAcquirePropertyPlantAndEquipment": {"units": {"USD": [q("2026-06-30", "2025-07-01", 1e8)]}}}}}
    csvtxt = "Date,Open,High,Low,Close,Volume\n" + "\n".join(
        f"2026-11-{d:02d},1,1,1,{100 + d},1" for d in (2, 3, 4, 5, 6, 9, 10))

    def fake(url):
        if "company_tickers" in url:
            return json.dumps({"0": {"cik_str": 1045810, "ticker": "NVDA", "title": "x"}})
        if "companyfacts" in url:
            return json.dumps(facts)
        return csvtxt
    d = Data(fake)
    print("基本面:", d.fundamentals("NVDA"))
    print("ETF:", d.fundamentals("QQQ"))
    print("价格:", d.get_price("VOO", "2026-11-08"), "| 五个交易日后:", d.add_trading_days("2026-11-02", 5))
