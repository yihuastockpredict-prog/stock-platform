"""取数模块：Yahoo Finance 日线行情 + SEC EDGAR 财报。只用标准库。
Stooq 从 2026 年 3 月起要求 API 密钥，所以改用 Yahoo；如果你设置了环境变量 STOOQ_API_KEY，Yahoo 失败时会退回 Stooq。
注意：SEC 要求请求头带上你的名字和邮箱，请设置环境变量 SEC_UA。
"""
import csv, io, json, os, time, urllib.error, urllib.request
from datetime import date, datetime, timedelta, timezone

SEC_UA = os.environ.get("SEC_UA", "YourName your-email@example.com")
WEB_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
EXCH_URL = "https://www.sec.gov/files/company_tickers_exchange.json"
FACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"
YAHOO_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{sym}?range={rng}&interval=1d"
STOOQ_URL = "https://stooq.com/q/d/l/?s={sym}.us&i=d&apikey={key}"
ETFS = {"QQQ", "VOO", "SPY", "IVV", "VTI", "SMH", "SOXX"}


def _get(url, ua, delay=0.15, retries=3):
    last = None
    for i in range(retries):
        time.sleep(delay)
        req = urllib.request.Request(url, headers={"User-Agent": ua})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            last = e
            if e.code in (429, 500, 502, 503):      # 被限速或临时故障：等一等再试
                time.sleep(2 ** (i + 1))
                continue
            raise
        except urllib.error.URLError as e:
            last = e
            time.sleep(2 ** (i + 1))
    raise last


def http_get(url):          # 给 SEC 用，必须带联系方式
    return _get(url, SEC_UA)


def http_get_web(url):      # 给 Yahoo 用
    return _get(url, WEB_UA, delay=0.05)


class Data:
    def __init__(self, fetch=http_get, yfetch=None):
        self.fetch = fetch
        self.yfetch = yfetch or (http_get_web if fetch is http_get else fetch)
        self._cik, self._bars, self._facts = None, {}, {}

    # ---------- 行情 ----------
    def fetch_bars(self, ticker, rng="2y"):
        """不缓存，扫描几千只股票时用，避免内存爆掉。返回 [(日期, 收盘, 成交量)]。"""
        err = None
        try:
            res = json.loads(self.yfetch(YAHOO_URL.format(sym=ticker, rng=rng)))["chart"]["result"][0]
            off = res["meta"].get("gmtoffset", 0)
            q = res["indicators"]["quote"][0]
            rows = {}
            for ts, c, v in zip(res["timestamp"], q["close"], q["volume"]):
                if c is not None:
                    d = datetime.fromtimestamp(ts + off, timezone.utc).strftime("%Y-%m-%d")
                    rows[d] = (d, float(c), float(v or 0))
            if rows:
                return [rows[k] for k in sorted(rows)]
            err = "返回里没有价格"
        except Exception as e:
            err = f"{type(e).__name__}: {str(e)[:80]}"
        key = os.environ.get("STOOQ_API_KEY")
        if key:
            try:
                txt = self.fetch(STOOQ_URL.format(sym=ticker.lower(), key=key))
                rows = [(r["Date"], float(r["Close"]), float(r.get("Volume") or 0))
                        for r in csv.DictReader(io.StringIO(txt)) if r.get("Close") not in (None, "", "null")]
                if rows:
                    return sorted(rows)
            except Exception as e:
                err += f"；Stooq 也失败：{type(e).__name__}"
        raise ValueError(f"没有 {ticker} 的行情（{err}）")

    def bars(self, ticker):
        if ticker not in self._bars:
            self._bars[ticker] = self.fetch_bars(ticker, "2y")
        return self._bars[ticker]

    def series(self, ticker):
        return [(d, c) for d, c, _ in self.bars(ticker)]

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

    # ---------- 全市场名单（SEC 上市公司，纽交所、纳斯达克、Cboe） ----------
    def sec_universe(self):
        raw = json.loads(self.fetch(EXCH_URL))
        f = raw["fields"]
        ti, ei = f.index("ticker"), f.index("exchange")
        out = set()
        for row in raw["data"]:
            t, ex = str(row[ti]).upper(), str(row[ei])
            if ex.upper() in ("NASDAQ", "NYSE", "CBOE") and t.replace("-", "").isalnum() and len(t) <= 5:
                out.add(t)
        return sorted(out)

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
            return {"note": "数据缺失：SEC 里找不到该代码（可能是 ETF）"}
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

    def yahoo_json(closes):
        ts, d = [], datetime(2026, 11, 2, 14, 30, tzinfo=timezone.utc)
        while len(ts) < len(closes):
            if d.weekday() < 5:
                ts.append(int(d.timestamp()))
            d += timedelta(days=1)
        return json.dumps({"chart": {"result": [{"meta": {"gmtoffset": -18000}, "timestamp": ts,
                "indicators": {"quote": [{"close": closes, "volume": [1000] * len(closes)}]}}]}})

    def fake(url):
        if "company_tickers_exchange" in url:
            return json.dumps({"fields": ["cik", "name", "ticker", "exchange"], "data": [
                [1, "A", "NVDA", "Nasdaq"], [2, "B", "ZZZ", "OTC"], [3, "C", "IBM", "NYSE"]]})
        if "company_tickers" in url:
            return json.dumps({"0": {"cik_str": 1045810, "ticker": "NVDA", "title": "x"}})
        if "companyfacts" in url:
            return json.dumps(facts)
        if "finance/chart/BAD" in url:
            return "<html>Too Many Requests</html>"
        return yahoo_json([100 + d for d in (2, 3, 4, 5, 6, 9, 10)])
    d = Data(fake)
    print("基本面:", d.fundamentals("NVDA"))
    print("ETF:", d.fundamentals("QQQ"))
    print("价格:", d.get_price("VOO", "2026-11-08"), "| 五个交易日后:", d.add_trading_days("2026-11-02", 5))
    print("名单:", d.sec_universe())
    try:
        d.bars("BAD")
    except ValueError as e:
        print("坏响应的报错:", e)
