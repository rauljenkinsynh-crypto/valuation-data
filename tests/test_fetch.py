# -*- coding: utf-8 -*-
"""估值管线离线测试（Python 标准库 unittest，不联网）。

fixture 说明：tests/fixtures/ 下每个文件头都注明“fixture，非真实数据”；
test_pilot_reproduce 里的年报行取自三只试点报告公布的数（nvda-recalc /
mu-pilot / intc-pilot），只用来验证引擎复现试点结论，不代表 live 取数。

运行：cd <仓库根目录> && python3 -m unittest discover -s tests -v
"""
import contextlib
import datetime
import io
import json
import os
import re
import sys
import tempfile
import unittest
import urllib.error

HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPTS = os.path.join(os.path.dirname(HERE), "scripts")
FIXTURES = os.path.join(HERE, "fixtures")
STUBS = os.path.join(HERE, "stubs")
sys.path.insert(0, SCRIPTS)

import sec_edgar as edgar_mod  # noqa: E402
import market as market_mod  # noqa: E402
import rates as rates_mod  # noqa: E402
import valuations as val_mod  # noqa: E402
from fetch_all import Pipeline, SourceNotConfigured, retry  # noqa: E402
import fetch_all as fetch_all_mod  # noqa: E402 - 测 log() 与 retry 打桩用模块级引用


def _hide_scripts():
    """把 scripts/ 从 sys.path 全部移走（模拟依赖模块未就位），返回移走的份数。

    真实模块已在 scripts/ 时，只 pop sys.modules 不足以模拟“未就位”，
    因为 import 会从 scripts/ 重新找到它；须同时移走路径，import 才会失败。
    """
    n = 0
    while SCRIPTS in sys.path:
        sys.path.remove(SCRIPTS)
        n += 1
    return n


def _restore_scripts(n):
    for _ in range(n):
        sys.path.insert(0, SCRIPTS)


def load_fixture(name):
    with open(os.path.join(FIXTURES, name), "r", encoding="utf-8") as f:
        return json.load(f)


def load_fixture_text(name):
    with open(os.path.join(FIXTURES, name), "r", encoding="utf-8") as f:
        return f.read()


def _row(end, rev, gp, op, net, ocf, capex, cash, debt, sh, eq=None, da=None):
    fcf = (ocf - capex) if (ocf is not None and capex is not None) else None
    return {"fiscal_year_end": end, "revenue": rev, "gross_profit": gp,
            "operating_income": op, "net_income": net, "ocf": ocf,
            "capex": capex, "fcf": fcf, "cash": cash, "debt": debt,
            "shares_diluted": sh, "equity": eq, "depreciation_amortization": da,
            "gross_margin": (gp / rev if gp is not None and rev else None),
            "operating_margin": (op / rev if op is not None and rev else None),
            "net_margin": (net / rev if net is not None and rev else None),
            "revenue_yoy": None}


def _qrow(end, fp, rev, gp, op, net, ocf, capex, cash, debt, sh):
    r = _row(end, rev, gp, op, net, ocf, capex, cash, debt, sh)
    r["period_end"] = end
    r["fiscal_period"] = fp
    del r["fiscal_year_end"]
    return r


class TestFallbackMapping(unittest.TestCase):
    """回退映射表取数（probe 报告第 1 节铁律）。"""

    def test_contract_revenue_and_productive_assets_capex(self):
        doc = load_fixture("companyfacts_mini.json")
        fin = edgar_mod.build_financials("MU", doc)
        self.assertEqual(len(fin["annual"]), 2)
        latest = fin["annual"][-1]
        # Revenues 标签缺失 → 用 RevenueFromContractWithCustomerExcludingAssessedTax
        self.assertEqual(latest["revenue"], 133188)
        # PP&E 标签只有旧年 → 最新财年 Capex 用 PaymentsToAcquireProductiveAssets
        self.assertEqual(latest["capex"], 30712)
        # 上一年 PP&E 仍在役 → 用 PP&E
        self.assertEqual(fin["annual"][0]["capex"], 15857)
        # OCF 用 NetCashProvidedByUsedInOperatingActivities；现金用 CarryingValue 标签
        self.assertEqual(latest["ocf"], 89675)
        self.assertEqual(latest["cash"], 38364)
        # 债务后备：无 LongTermDebtNoncurrent 时 LongTermDebt + DebtCurrent
        self.assertEqual(latest["debt"], 3283)
        self.assertEqual(fin["annual"][0]["debt"], 12093)
        # FCF 与利润率由提取值算出
        self.assertEqual(latest["fcf"], 58963)
        self.assertAlmostEqual(latest["operating_margin"], 99340 / 133188, places=6)

    def test_quarterly_picks_cumulative_and_prior_year(self):
        doc = load_fixture("companyfacts_mini.json")
        fin = edgar_mod.build_financials("MU", doc)
        self.assertEqual(len(fin["quarterly"]), 2)
        # 最新 10-Q 为累计值（2026-05-28，78,959），不是单季值
        self.assertEqual(fin["quarterly"][1]["period_end"], "2026-05-28")
        self.assertEqual(fin["quarterly"][1]["revenue"], 78959)
        # 一年前同期 10-Q
        self.assertEqual(fin["quarterly"][0]["period_end"], "2025-05-29")
        self.assertEqual(fin["quarterly"][0]["revenue"], 26063)

    def test_intc_cash_override(self):
        # companyfacts 里缺 INTC FY2023 现金 → 用 assumptions.py 的 10-K 原文补丁 7,079
        doc = {"facts": {"us-gaap": {
            "RevenueFromContractWithCustomerExcludingAssessedTax": {"units": {"USD": [
                {"end": "2023-12-30", "filed": "2024-01-26", "form": "10-K", "fp": "FY",
                 "fy": 2023, "start": "2023-01-01", "val": 54228000000, "accn": "x"}]}},
            "GrossProfit": {"units": {"USD": [
                {"end": "2023-12-30", "filed": "2024-01-26", "form": "10-K", "fp": "FY",
                 "fy": 2023, "start": "2023-01-01", "val": 21711000000, "accn": "x"}]}},
            "OperatingIncomeLoss": {"units": {"USD": [
                {"end": "2023-12-30", "filed": "2024-01-26", "form": "10-K", "fp": "FY",
                 "fy": 2023, "start": "2023-01-01", "val": 93000000, "accn": "x"}]}},
            "NetIncomeLoss": {"units": {"USD": [
                {"end": "2023-12-30", "filed": "2024-01-26", "form": "10-K", "fp": "FY",
                 "fy": 2023, "start": "2023-01-01", "val": 1689000000, "accn": "x"}]}},
            "NetCashProvidedByUsedInOperatingActivities": {"units": {"USD": [
                {"end": "2023-12-30", "filed": "2024-01-26", "form": "10-K", "fp": "FY",
                 "fy": 2023, "start": "2023-01-01", "val": 11471000000, "accn": "x"}]}},
            "PaymentsToAcquirePropertyPlantAndEquipment": {"units": {"USD": [
                {"end": "2023-12-30", "filed": "2024-01-26", "form": "10-K", "fp": "FY",
                 "fy": 2023, "start": "2023-01-01", "val": 25750000000, "accn": "x"}]}},
            "DebtCurrent": {"units": {"USD": [
                {"end": "2023-12-30", "filed": "2024-01-26", "form": "10-K", "fp": "FY",
                 "fy": 2023, "start": "2023-01-01", "val": 2288000000, "accn": "x"}]}},
            "LongTermDebtNoncurrent": {"units": {"USD": [
                {"end": "2023-12-30", "filed": "2024-01-26", "form": "10-K", "fp": "FY",
                 "fy": 2023, "start": "2023-01-01", "val": 46978000000, "accn": "x"}]}},
            "WeightedAverageNumberOfDilutedSharesOutstanding": {"units": {"shares": [
                {"end": "2023-12-30", "filed": "2024-01-26", "form": "10-K", "fp": "FY",
                 "fy": 2023, "start": "2023-01-01", "val": 4212000000, "accn": "x"}]}},
        }}}
        fin = edgar_mod.build_financials("INTC", doc)
        self.assertEqual(fin["annual"][0]["cash"], 7079)
        self.assertEqual(fin["annual"][0]["debt"], 49266)

    def test_intc_da_subcomponent_tag_not_used(self):
        # INTC 的 DepreciationAndAmortization 标签只有约 2 亿美元的分项值
        # （不是折旧摊销合计），不进回退链；该字段应记 null，不编数。
        doc = {"facts": {"us-gaap": {
            "RevenueFromContractWithCustomerExcludingAssessedTax": {"units": {"USD": [
                {"end": "2018-12-29", "filed": "2019-02-01", "form": "10-K", "fp": "FY",
                 "fy": 2018, "start": "2018-01-01", "val": 70848000000, "accn": "x"}]}},
            "DepreciationAndAmortization": {"units": {"USD": [
                {"end": "2018-12-29", "filed": "2019-02-01", "form": "10-K", "fp": "FY",
                 "fy": 2018, "start": "2018-01-01", "val": 200000000, "accn": "x"}]}},
            "NetIncomeLoss": {"units": {"USD": [
                {"end": "2018-12-29", "filed": "2019-02-01", "form": "10-K", "fp": "FY",
                 "fy": 2018, "start": "2018-01-01", "val": 21119000000, "accn": "x"}]}},
        }}}
        fin = edgar_mod.build_financials("INTC", doc)
        self.assertEqual(fin["annual"][0]["revenue"], 70848)
        self.assertIsNone(fin["annual"][0]["depreciation_amortization"])


class TestDivergenceRule(unittest.TestCase):
    """目标价 30% 分歧规则：>30% 只给区间、不给单点；≤30% 给单点。"""

    def test_divergence_pct(self):
        self.assertAlmostEqual(val_mod.divergence_pct(257.75, 233.88), 0.1021, places=3)
        self.assertAlmostEqual(val_mod.divergence_pct(84.49, 62.23), 0.3577, places=3)
        self.assertAlmostEqual(val_mod.divergence_pct(50.33, 47.90), 0.0507, places=3)
        # 边界：恰好 30% 给单点（规则是“超 30%”才只给区间）
        self.assertAlmostEqual(val_mod.divergence_pct(130.0, 100.0), 0.30, places=6)
        self.assertLessEqual(val_mod.divergence_pct(130.0, 100.0), 0.30)
        self.assertGreater(val_mod.divergence_pct(130.01, 100.0), 0.30)
        self.assertIsNone(val_mod.divergence_pct(None, 100.0))


class TestDamodaranParse(unittest.TestCase):
    """Damodaran home.htm 解析：先去标签再匹配日期与百分比。"""

    def test_parse_ok(self):
        html = load_fixture_text("damodaran_home_snippet.html")
        out = rates_mod.parse_damodaran_home_html(html)
        self.assertAlmostEqual(out["value"], 0.0441, places=4)
        self.assertEqual(out["date"], "2026-11-01")
        self.assertEqual(out["raw_date"], "November 1, 2026")

    def test_parse_missing(self):
        with self.assertRaises(ValueError):
            rates_mod.parse_damodaran_home_html("<html><body>no erp here</body></html>")


class TestFredParse(unittest.TestCase):
    """FRED CSV 解析：取最后一行有数值的观测，'.' 视为缺失跳过。"""

    def test_csv_ok(self):
        text = load_fixture_text("fred_dgs10.csv")
        out = rates_mod.parse_fred_csv(text)
        self.assertEqual(out["date"], "2026-11-25")
        self.assertAlmostEqual(out["value"], 0.0485, places=4)

    def test_csv_all_missing(self):
        with self.assertRaises(ValueError):
            rates_mod.parse_fred_csv("DATE,DGS10\n2026-11-25,.\n2026-11-26,.\n")

    def test_api_json_ok(self):
        doc = {"observations": [{"date": "2026-11-25", "value": "4.85"},
                                {"date": "2026-11-24", "value": "4.91"}]}
        out = rates_mod.parse_fred_api_json(doc)
        self.assertEqual(out["date"], "2026-11-25")
        self.assertAlmostEqual(out["value"], 0.0485, places=4)
        with self.assertRaises(ValueError):
            rates_mod.parse_fred_api_json({"observations": [{"date": "2026-11-25", "value": "."}]})


class TestBetaRegression(unittest.TestCase):
    """beta 回归：股票收益恒为市场 2 倍时 beta=2.0、相关系数=1.0。"""

    def test_beta_exact_two(self):
        fx = load_fixture("weekly_returns.json")
        r = market_mod.ols_beta(fx["stock_log_returns"], fx["market_log_returns"])
        self.assertAlmostEqual(r["beta"], 2.0, places=9)
        self.assertAlmostEqual(r["correlation"], 1.0, places=9)
        self.assertEqual(r["n"], 12)

    def test_beta_truncates_to_shorter(self):
        # ols_beta 按尾部对齐：较长序列多出的部分须在头部（更早的日期），
        # 尾部 12 个点与股票序列一一对应，beta 仍为 2.0。
        stock = [0.02, -0.04, 0.03, 0.01, -0.02, 0.04, -0.01, 0.024, 0.016, -0.028, 0.006, 0.034]
        market = [0.009, -0.004, 0.011,
                  0.01, -0.02, 0.015, 0.005, -0.01, 0.02, -0.005, 0.012, 0.008, -0.014, 0.003, 0.017]
        r = market_mod.ols_beta(stock, market)
        self.assertAlmostEqual(r["beta"], 2.0, places=9)
        self.assertEqual(r["n"], 12)

    def test_beta_too_few_samples(self):
        with self.assertRaises(ValueError):
            market_mod.ols_beta([0.01] * 5, [0.01] * 5)


class _FakeResp:
    """urlopen 返回的最小替身：status + json.load 能读的 read()。"""

    def __init__(self, doc, status=200):
        self._doc = doc
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self):
        return json.dumps(self._doc).encode("utf-8")


class _FakeHist:
    """yfinance history 返回的最小替身：index + 列访问 + empty。"""

    def __init__(self, dates, closes, adjcloses=None):
        self.index = dates
        self._cols = {"Close": list(closes)}
        if adjcloses is not None:
            self._cols["Adj Close"] = list(adjcloses)
        self.empty = len(dates) == 0

    def __contains__(self, key):
        return key in self._cols

    def __getitem__(self, key):
        return list(self._cols[key])


class _FakeYFinance:
    """sys.modules['yfinance'] 的替身：按 symbol 返回不同的 history。"""

    def __init__(self, by_symbol):
        self._by_symbol = by_symbol

    def Ticker(self, symbol):
        hist = self._by_symbol[symbol]

        class _T:
            def history(self, period=None, interval=None):
                return hist

        return _T()


def _http_error(url, code):
    return urllib.error.HTTPError(url, code, "err", {}, None)


def _weekly_hist(log_returns, start_price=100.0):
    """按对数收益率序列造 13 根周线（12 个收益点），供 beta 兜底测试用。"""
    dates = [datetime.datetime(2026, 9, 7, tzinfo=datetime.timezone.utc)
             + datetime.timedelta(weeks=i) for i in range(len(log_returns) + 1)]
    closes = [start_price]
    for r in log_returns:
        import math
        closes.append(closes[-1] * math.exp(r))
    return _FakeHist(dates, closes)


class TestChartRateLimit(unittest.TestCase):
    """chart v8 限流修复（2026-11-28 Actions 首次运行 price 源 429）：host 轮换 +
    429 退避重试 + 同趟缓存去重 + yfinance 兜底。全部离线，不联网。"""

    def setUp(self):
        market_mod._CHART_CACHE.clear()
        self._orig_urlopen = urllib.request.urlopen

    def tearDown(self):
        urllib.request.urlopen = self._orig_urlopen
        market_mod._CHART_CACHE.clear()
        sys.modules.pop("yfinance", None)

    def test_429_retries_with_host_rotation_then_succeeds(self):
        canned = {"chart": {"result": [{"ok": True}]}}
        urls = []
        sleeps = []
        calls = []

        def flaky(req, timeout=None):
            urls.append(req.full_url)
            calls.append(1)
            if len(calls) <= 2:
                raise _http_error(req.full_url, 429)
            return _FakeResp(canned)

        urllib.request.urlopen = flaky
        out = market_mod._chart_json("NVDA", "1mo", "1d", sleep_fn=sleeps.append)
        self.assertEqual(out, canned)
        self.assertEqual(len(calls), 3)
        # host 轮换：query2 → query1 → query2；退避 5s/10s + 0–2s 抖动
        self.assertIn("query2.finance.yahoo.com", urls[0])
        self.assertIn("query1.finance.yahoo.com", urls[1])
        self.assertIn("query2.finance.yahoo.com", urls[2])
        self.assertEqual(len(sleeps), 2)
        self.assertTrue(5.0 <= sleeps[0] < 7.0)
        self.assertTrue(10.0 <= sleeps[1] < 12.0)

    def test_404_fails_fast_without_retry(self):
        calls = []

        def not_found(req, timeout=None):
            calls.append(1)
            raise _http_error(req.full_url, 404)

        urllib.request.urlopen = not_found
        with self.assertRaises(urllib.error.HTTPError):
            market_mod._chart_json("NVDA", "1mo", "1d", sleep_fn=lambda s: None)
        self.assertEqual(len(calls), 1)

    def test_cache_dedupes_same_series_within_run(self):
        canned = {"chart": {"result": [{"ok": True}]}}
        calls = []

        def ok(req, timeout=None):
            calls.append(1)
            return _FakeResp(canned)

        urllib.request.urlopen = ok
        first = market_mod._chart_json("^GSPC", "5y", "1wk", sleep_fn=lambda s: None)
        second = market_mod._chart_json("^GSPC", "5y", "1wk", sleep_fn=lambda s: None)
        self.assertIs(first, second)
        self.assertEqual(len(calls), 1)

    def test_fetch_price_falls_back_to_yfinance_and_marks_source(self):
        # chart 一律 429 → 走 yfinance history，source 标明兜底
        def always_429(req, timeout=None):
            raise _http_error(req.full_url, 429)

        urllib.request.urlopen = always_429
        dates = [datetime.datetime(2026, 11, 25, tzinfo=datetime.timezone.utc)
                 + datetime.timedelta(days=i) for i in range(3)]
        sys.modules["yfinance"] = _FakeYFinance(
            {"NVDA": _FakeHist(dates, [100.0, 101.0, 102.0])})
        out = market_mod.fetch_price("NVDA")
        self.assertEqual(out["price"], 102.0)
        self.assertEqual(out["date"], "2026-11-27")
        self.assertEqual(out["previous_close"], 101.0)
        self.assertIn("yfinance", out["source"])

    def test_fetch_beta_falls_back_to_yfinance(self):
        def always_429(req, timeout=None):
            raise _http_error(req.full_url, 429)

        urllib.request.urlopen = always_429
        fx = load_fixture("weekly_returns.json")
        sys.modules["yfinance"] = _FakeYFinance({
            "NVDA": _weekly_hist(fx["stock_log_returns"]),
            "^GSPC": _weekly_hist(fx["market_log_returns"]),
        })
        out = market_mod.fetch_beta("NVDA", freq="1wk", rng="5y")
        self.assertAlmostEqual(out["beta"], 2.0, places=9)
        self.assertEqual(out["n"], 12)
        self.assertIn("yfinance", out["source"])

    def test_year_end_prices_fall_back_to_yfinance(self):
        def always_429(req, timeout=None):
            raise _http_error(req.full_url, 429)

        urllib.request.urlopen = always_429
        dates = [datetime.datetime(2022, 1, 28, tzinfo=datetime.timezone.utc),
                 datetime.datetime(2022, 1, 31, tzinfo=datetime.timezone.utc)]
        sys.modules["yfinance"] = _FakeYFinance(
            {"NVDA": _FakeHist(dates, [21.85, 22.0])})
        out = market_mod.fetch_year_end_prices("NVDA", ["2022-01-30"])
        self.assertEqual(out["2022-01-30"]["price"], 21.85)
        self.assertEqual(out["2022-01-30"]["trade_date"], "2022-01-28")


def _bars(log_returns, step_days=7, start_price=100.0):
    """按对数收益率序列造 (timestamp, 收盘价) 列表，供 _series/_yf_closes 桩用。

    len(log_returns)+1 根 K 线，n = len(log_returns) 个收益点；股票与市场用
    同一起点与步长时时间戳完全对齐，回归样本数即收益点数。
    """
    import math
    start = datetime.datetime(2026, 9, 7, tzinfo=datetime.timezone.utc)
    bars = []
    p = start_price
    for i in range(len(log_returns) + 1):
        ts = (start + datetime.timedelta(days=step_days * i)).timestamp()
        bars.append((ts, p))
        if i < len(log_returns):
            p = p * math.exp(log_returns[i])
    return bars


class _FakeInfoTicker:
    """_yf_ticker 替身：只提供 info（beta 回退链第 4 档用）。"""

    def __init__(self, info):
        self._info = info

    @property
    def info(self):
        return self._info


def _chart_doc_split_gap():
    """SNDK 式拆股后断档（2026-11-28 实测）：11-19 收盘 94.39 美元，
    11-20/23/24/25/27 五根收盘全为 null（adjclose 与 close 同为 null）。"""
    days = [("2026-11-18", 90.0), ("2026-11-19", 94.39),
            ("2026-11-20", None), ("2026-11-23", None), ("2026-11-24", None),
            ("2026-11-25", None), ("2026-11-27", None)]
    ts = [int(datetime.datetime.fromisoformat(d + "T12:00:00+00:00").timestamp())
          for d, _ in days]
    closes = [c for _, c in days]
    return {"chart": {"result": [{"timestamp": ts,
                                  "indicators": {"quote": [{"close": list(closes)}],
                                                 "adjclose": [{"adjclose": list(closes)}]}}]}}


def _chart_doc_normal_close():
    """正常日线：11-27 收盘 150.49 美元，无断档。"""
    days = [("2026-11-25", 148.0), ("2026-11-26", None), ("2026-11-27", 150.49)]
    ts = [int(datetime.datetime.fromisoformat(d + "T12:00:00+00:00").timestamp())
          for d, _ in days]
    closes = [c for _, c in days]
    return {"chart": {"result": [{"timestamp": ts,
                                  "indicators": {"quote": [{"close": list(closes)}],
                                                 "adjclose": [{"adjclose": list(closes)}]}}]}}


class _FakeInfoModule:
    """sys.modules['yfinance'] 替身：Ticker 只提供 info（现价补齐用）。

    forbid=True 时 Ticker 一被实例化即失败——用于断言正常路径完全不碰 info。
    """

    def __init__(self, info_by_symbol=None, forbid=False):
        self._info_by_symbol = info_by_symbol or {}
        self._forbid = forbid

    def Ticker(self, symbol):
        if self._forbid:
            raise AssertionError("info 不应被调用：%s" % symbol)
        info = self._info_by_symbol[symbol]

        class _T:
            @property
            def info(self):
                return info

            def history(self, period=None, interval=None):
                raise AssertionError("history 不应被调用：%s" % symbol)

        return _T()


def _sndk_info(market_date="2026-11-27", price=85.36):
    """SNDK info 替身：currentPrice 85.36，regularMarketTime 为给定交易日 21:00 UTC。"""
    ts = int(datetime.datetime.fromisoformat(
        market_date + "T21:00:00+00:00").timestamp())
    return {"currentPrice": price, "regularMarketTime": ts, "previousClose": 73.61}


class TestFetchPriceSplitGap(unittest.TestCase):
    """拆股后收盘断档修复（2026-11-28 数据核对 §1c，SNDK 不通过）：
    8:1 拆股后 chart v8 日线 11-20/23/24/25/27 五根收盘全为 null，
    _closes 丢 null 行后旧代码静默取了 11-19 的 94.39 美元、估值日被悄悄写成
    2026-11-19。修复后：估值日收盘取不到时优先用 Yahoo info 现价补齐（须核对
    regularMarketTime 日期），补不到抛错（由 run_price 记 error、_price_beta
    标 stale），不得静默取旧价。全部离线：桩 urlopen + 桩 yfinance info。"""

    def setUp(self):
        market_mod._CHART_CACHE.clear()
        self._orig_urlopen = urllib.request.urlopen
        self._orig_today = market_mod._today_utc
        self.addCleanup(self._restore)

    def _restore(self):
        urllib.request.urlopen = self._orig_urlopen
        market_mod._today_utc = self._orig_today
        market_mod._CHART_CACHE.clear()
        sys.modules.pop("yfinance", None)

    def _stub_chart(self, doc):
        urllib.request.urlopen = lambda req, timeout=None: _FakeResp(doc)

    def test_asof_split_gap_fills_from_info(self):
        # as_of=2026-11-27：chart 最后可用收盘 11-19（94.39）→ info 补齐 85.36
        self._stub_chart(_chart_doc_split_gap())
        sys.modules["yfinance"] = _FakeInfoModule({"SNDK": _sndk_info()})
        out = market_mod.fetch_price("SNDK", as_of="2026-11-27")
        self.assertEqual(out["price"], 85.36)
        self.assertEqual(out["date"], "2026-11-27")
        self.assertEqual(out["previous_close"], 73.61)
        self.assertTrue(out["price_filled_from_info"])
        self.assertEqual(out["chart_last_close_date"], "2026-11-19")
        self.assertIn("info", out["source"])
        self.assertIn("补齐", out["source"])
        self.assertIn("2026-11-19", out["source"])

    def test_asof_split_gap_info_date_mismatch_raises(self):
        # info 现价对应交易日 11-25，不是估值日 11-27：不许拿 11-25 的价冒充
        # 11-27 收盘，也不许回落到 11-19 的旧价——抛错，标 stale。
        self._stub_chart(_chart_doc_split_gap())
        sys.modules["yfinance"] = _FakeInfoModule(
            {"SNDK": _sndk_info(market_date="2026-11-25")})
        with self.assertRaises(ValueError) as ctx:
            market_mod.fetch_price("SNDK", as_of="2026-11-27")
        self.assertIn("不静默取旧价", str(ctx.exception))
        self.assertIn("2026-11-19", str(ctx.exception))

    def test_asof_split_gap_info_missing_raises(self):
        # info 也无现价：抛错，不静默取旧价。
        self._stub_chart(_chart_doc_split_gap())
        sys.modules["yfinance"] = _FakeInfoModule({"SNDK": {}})
        with self.assertRaises(ValueError) as ctx:
            market_mod.fetch_price("SNDK", as_of="2026-11-27")
        self.assertIn("不静默取旧价", str(ctx.exception))

    def test_asof_normal_close_does_not_touch_info(self):
        # 估值日收盘正常取到：原样返回，info 一次也不碰。
        self._stub_chart(_chart_doc_normal_close())
        sys.modules["yfinance"] = _FakeInfoModule(forbid=True)
        out = market_mod.fetch_price("NVDA", as_of="2026-11-27")
        self.assertEqual(out["price"], 150.49)
        self.assertEqual(out["date"], "2026-11-27")
        self.assertFalse(out["price_filled_from_info"])
        self.assertEqual(out["chart_last_close_date"], "2026-11-27")

    def test_latest_split_gap_fills_from_info(self):
        # as_of=None（Actions 实跑口径）：今天 2026-11-28（周六），chart 最后
        # 可用收盘 11-19，info 交易日 11-27 更新 → 补齐 85.36、日期 11-27。
        self._stub_chart(_chart_doc_split_gap())
        sys.modules["yfinance"] = _FakeInfoModule({"SNDK": _sndk_info()})
        market_mod._today_utc = lambda: datetime.date(2026, 11, 28)
        out = market_mod.fetch_price("SNDK")
        self.assertEqual(out["price"], 85.36)
        self.assertEqual(out["date"], "2026-11-27")
        self.assertTrue(out["price_filled_from_info"])
        self.assertEqual(out["chart_last_close_date"], "2026-11-19")

    def test_latest_weekend_no_fill(self):
        # as_of=None，周六：chart 最后收盘 11-27（周五），info 交易日同为 11-27，
        # 只是周末无新交易——不补齐、不抛错，原样返回周五收盘。
        self._stub_chart(_chart_doc_normal_close())
        sys.modules["yfinance"] = _FakeInfoModule(
            {"NVDA": _sndk_info(market_date="2026-11-27", price=150.49)})
        market_mod._today_utc = lambda: datetime.date(2026, 11, 28)
        out = market_mod.fetch_price("NVDA")
        self.assertEqual(out["price"], 150.49)
        self.assertEqual(out["date"], "2026-11-27")
        self.assertFalse(out["price_filled_from_info"])

    def test_latest_split_gap_info_missing_raises(self):
        # as_of=None，chart 断档且 info 取不到：抛错，不静默取 11-19 旧价。
        self._stub_chart(_chart_doc_split_gap())
        sys.modules["yfinance"] = _FakeInfoModule({"SNDK": {}})
        market_mod._today_utc = lambda: datetime.date(2026, 11, 28)
        with self.assertRaises(ValueError) as ctx:
            market_mod.fetch_price("SNDK")
        self.assertIn("不静默取旧价", str(ctx.exception))

    def test_latest_short_gap_info_missing_keeps_bar(self):
        # 间隔 ≤4 天（周一，今天 2026-11-23，最后收盘 11-19）且 info 取不到：
        # 无法证实断档（可能是正常周末），沿用日线、不为一次 info 抖动杀死
        # 周末趟。生产上 info 与共识同源，共识能跑时 info 一定在。
        self._stub_chart(_chart_doc_split_gap())
        sys.modules["yfinance"] = _FakeInfoModule({"SNDK": {}})
        market_mod._today_utc = lambda: datetime.date(2026, 11, 23)
        out = market_mod.fetch_price("SNDK")
        self.assertEqual(out["price"], 94.39)
        self.assertEqual(out["date"], "2026-11-19")
        self.assertFalse(out["price_filled_from_info"])

    def test_latest_long_gap_info_without_market_date_raises(self):
        # 间隔 >4 天（今天 2026-11-28，最后收盘 11-19）且 info 无
        # regularMarketTime、无法核对交易日：抛错，不静默取旧价。
        self._stub_chart(_chart_doc_split_gap())
        sys.modules["yfinance"] = _FakeInfoModule(
            {"SNDK": {"currentPrice": 85.36, "previousClose": 73.61}})
        market_mod._today_utc = lambda: datetime.date(2026, 11, 28)
        with self.assertRaises(ValueError) as ctx:
            market_mod.fetch_price("SNDK")
        self.assertIn("不静默取旧价", str(ctx.exception))

    def test_consensus_uses_run_price(self):
        # 同一趟一个现价：run_price 已取到 SNDK 85.36（info 补齐）时，共识的
        # info 现价（本测桩成 94.39，模拟 run #8 的分歧）须被 run_price 覆盖。
        with tempfile.TemporaryDirectory() as tmp:
            pipe = Pipeline(tmp)
            pipe.run["price"] = {
                "SNDK": {"price": {"price": 85.36, "date": "2026-11-27",
                                   "source": "Yahoo/yfinance info currentPrice（补齐）",
                                   "price_filled_from_info": True}},
                "NVDA": {"price": {"price": 150.49, "date": "2026-11-27",
                                   "source": "Yahoo chart v8",
                                   "price_filled_from_info": False}},
            }
            orig = market_mod.fetch_consensus
            market_mod.fetch_consensus = lambda s, as_of=None: {
                "ticker": s, "price": 94.39 if s == "SNDK" else 150.49}
            try:
                out = pipe.run_consensus()
            finally:
                market_mod.fetch_consensus = orig
            self.assertEqual(out["tickers"]["SNDK"]["price"], 85.36)
            self.assertIn("run_price", out["tickers"]["SNDK"]["price_source"])
            self.assertIn("与 valuations 同一现价",
                          out["tickers"]["SNDK"]["price_source"])
            self.assertEqual(out["tickers"]["NVDA"]["price"], 150.49)

    def test_consensus_keeps_own_price_without_run_price(self):
        # run_price 未跑（如 --only consensus）：共识保留自己的 info 现价。
        with tempfile.TemporaryDirectory() as tmp:
            pipe = Pipeline(tmp)
            orig = market_mod.fetch_consensus
            market_mod.fetch_consensus = lambda s, as_of=None: {
                "ticker": s, "price": 85.36}
            try:
                out = pipe.run_consensus()
            finally:
                market_mod.fetch_consensus = orig
            self.assertEqual(out["tickers"]["SNDK"]["price"], 85.36)
            self.assertNotIn("price_source", out["tickers"]["SNDK"])

    def test_valuations_carries_info_fill_price_source(self):
        # info 补齐的现价来源须进 valuations.json：模型未写 price_source 时补
        # live 来源；补齐的票一律以补齐来源为准。
        with tempfile.TemporaryDirectory() as tmp:
            fin = {"tickers": {t: {"annual": [], "quarterly": []}
                               for t in fetch_all_mod.TICKERS}}
            with open(os.path.join(tmp, "financials.json"), "w") as f:
                json.dump(fin, f)
            pipe = Pipeline(tmp)
            fill_src = ("Yahoo/yfinance info currentPrice（chart v8 日线自 2026-11-19 "
                        "起收盘缺失，info 现价补齐，交易日 2026-11-27）")
            pipe.run["price"] = {
                t: {"price": {"price": 100.0, "date": "2026-11-27",
                              "source": fill_src,
                              "price_filled_from_info": True}}
                for t in fetch_all_mod.TICKERS}
            orig_peer = market_mod.fetch_peer_info
            market_mod.fetch_peer_info = lambda syms: {}
            orig_compute = {name: getattr(val_mod, name) for name in
                            ("compute_nvda", "compute_mu", "compute_sndk",
                             "compute_intc", "compute_hood", "compute_spcx",
                             "compute_xe")}
            for name in orig_compute:
                setattr(val_mod, name, lambda *a, **k: {})
            try:
                def fake_price_beta(ticker):
                    return ({"price": {"price": 100.0, "date": "2026-11-27"},
                             "beta_weekly_5y": {"beta": 2.0, "correlation": 0.5,
                                                "n": 261, "freq": "1wk",
                                                "estimated": False,
                                                "basis": "measured"},
                             "beta_monthly_5y": None, "beta_weekly_2y": None,
                             "year_end_prices": None}, False)

                pipe._price_beta = fake_price_beta
                out = pipe.run_valuations()
            finally:
                market_mod.fetch_peer_info = orig_peer
                for name, fn in orig_compute.items():
                    setattr(val_mod, name, fn)
            for t in fetch_all_mod.TICKERS:
                self.assertEqual(out["tickers"][t]["price_source"], fill_src)


class TestPriceBetaIsolation(unittest.TestCase):
    """价格与 beta 彻底拆开（2026-11-28 run #6 教训）：run_price 里任一只票
    beta 失败曾杀死整源，retry 整源重跑把 price 源烧到 34 分钟。修复后每只票
    的价格单独 try/except、三个 beta 各自单独 try/except；beta 全失败也不
    影响该只的价格落盘，更不杀整源。全部离线：桩 market.fetch_*。"""

    def setUp(self):
        self._orig = {}
        for name in ("fetch_price", "fetch_beta", "fetch_year_end_prices"):
            self._orig[name] = getattr(market_mod, name)
        self.addCleanup(self._restore)

    def _restore(self):
        for name, fn in self._orig.items():
            setattr(market_mod, name, fn)

    def _canned_beta(self):
        return {"beta": 2.0, "correlation": 0.5, "n": 261, "freq": "1wk",
                "source": "test", "estimated": False, "basis": "measured"}

    def test_beta_failure_does_not_kill_price_or_other_tickers(self):
        # SPCX 三个 beta 全失败：该只价格照常落盘、beta 记 None + error；
        # 其余票的 price 与 beta 不受影响；run_price 不抛错。
        market_mod.fetch_price = lambda s, as_of=None, timeout=60: {
            "price": 100.0, "date": "2026-11-27", "previous_close": 99.0,
            "source": "test"}

        def beta_spcx_fails(symbol, as_of=None, timeout=90, freq="1wk",
                            rng="5y", peer_symbols=None):
            if symbol == "SPCX":
                raise RuntimeError("beta 回归样本不足：n=4")
            return self._canned_beta()

        market_mod.fetch_beta = beta_spcx_fails
        market_mod.fetch_year_end_prices = lambda s, dates, timeout=60: {}
        with tempfile.TemporaryDirectory() as tmp:
            pipe = Pipeline(tmp)
            out = pipe.run_price()
        self.assertEqual(out["SPCX"]["price"]["price"], 100.0)
        for key in ("beta_weekly_5y", "beta_monthly_5y", "beta_weekly_2y"):
            self.assertIsNone(out["SPCX"][key])
            self.assertIn("beta 回归样本不足", out["SPCX"][key + "_error"])
            self.assertIn("fetch_beta", out["SPCX"][key + "_error"])
        for t in fetch_all_mod.TICKERS:
            if t == "SPCX":
                continue
            self.assertEqual(out[t]["price"]["price"], 100.0)
            self.assertEqual(out[t]["beta_weekly_5y"]["beta"], 2.0)

    def test_price_failure_does_not_kill_other_tickers(self):
        # XE 价格取不到：该只 price 记 None + error（写清 fetch_price），
        # beta 照常取；其余票不受影响；run_price 不抛错。
        def price_xe_fails(symbol, as_of=None, timeout=60):
            if symbol == "XE":
                raise RuntimeError("Yahoo chart 无日线数据：XE")
            return {"price": 8.31, "date": "2026-11-27", "previous_close": 8.0,
                    "source": "test"}

        market_mod.fetch_price = price_xe_fails
        market_mod.fetch_beta = lambda s, as_of=None, timeout=90, freq="1wk", \
            rng="5y", peer_symbols=None: self._canned_beta()
        market_mod.fetch_year_end_prices = lambda s, dates, timeout=60: {}
        with tempfile.TemporaryDirectory() as tmp:
            pipe = Pipeline(tmp)
            out = pipe.run_price()
        self.assertIsNone(out["XE"]["price"])
        self.assertIn("fetch_price", out["XE"]["price_error"])
        self.assertIn("无日线数据", out["XE"]["price_error"])
        self.assertEqual(out["XE"]["beta_weekly_5y"]["beta"], 2.0)
        for t in fetch_all_mod.TICKERS:
            if t == "XE":
                continue
            self.assertEqual(out[t]["price"]["price"], 8.31)


class TestBetaFallbackChain(unittest.TestCase):
    """beta 六档回退链（market.fetch_beta）：主口径 5 年周回归 → yfinance 周线
    重取 → akshare 周线（同花顺开源，只补历史）→ 日频回归 → Yahoo info 自身
    beta → 行业 beta；都取不到才抛单只错。每档的 source 写清实际口径，basis
    标实测/回退/估算。全部离线：桩 _series / _yf_closes / _akshare_weekly_bars /
    _yf_ticker / fetch_peer_info。"""

    def setUp(self):
        self._orig = {name: getattr(market_mod, name) for name in
                      ("_series", "_yf_closes", "_yf_ticker", "fetch_peer_info",
                       "_akshare_weekly_bars")}
        self.addCleanup(self._restore)
        # 默认桩：akshare 档无数据（各测试按需覆盖；避免真调 akshare 或依赖其安装）
        market_mod._akshare_weekly_bars = self._akshare_no_data

    @staticmethod
    def _akshare_no_data(symbol, rng="5y", as_of=None):
        raise ValueError("akshare 无历史数据（测试桩）：%s" % symbol)

    def _restore(self):
        for name, fn in self._orig.items():
            setattr(market_mod, name, fn)

    def _short_series(self, symbol, rng, freq, timeout=60):
        # 5 个收益点 → n=5 < 10，回归必抛错（模拟 Yahoo 截断，如 SPCX n=4）
        fx = load_fixture("weekly_returns.json")
        rets = (fx["stock_log_returns"][:5] if symbol != "^GSPC"
                else fx["market_log_returns"][:5])
        return _bars(rets), "Yahoo chart v8"

    def _long_yf(self, symbol, period, interval):
        fx = load_fixture("weekly_returns.json")
        rets = (fx["stock_log_returns"] if symbol != "^GSPC"
                else fx["market_log_returns"])
        return _bars(rets)

    def _short_yf(self, symbol, period, interval):
        fx = load_fixture("weekly_returns.json")
        rets = (fx["stock_log_returns"][:5] if symbol != "^GSPC"
                else fx["market_log_returns"][:5])
        return _bars(rets)

    def test_fallback_to_yfinance_weekly_when_chart_truncated(self):
        # chart 周线截断（n=5）→ yfinance 同窗口周线取到更长序列（n=12），beta 2.0
        market_mod._series = self._short_series
        market_mod._yf_closes = self._long_yf
        out = market_mod.fetch_beta("NVDA")
        self.assertAlmostEqual(out["beta"], 2.0, places=9)
        self.assertEqual(out["n"], 12)
        self.assertEqual(out["freq"], "1wk")
        self.assertFalse(out["estimated"])
        self.assertEqual(out["basis"], "fallback_regression")
        self.assertIn("yfinance", out["source"])

    def test_fallback_to_akshare_weekly(self):
        # Yahoo 两路都短（n=5）→ akshare 周线取到更长序列（n=12），beta 2.0
        market_mod._series = self._short_series
        market_mod._yf_closes = self._short_yf

        def akshare_bars(symbol, rng="5y", as_of=None):
            fx = load_fixture("weekly_returns.json")
            rets = (fx["stock_log_returns"] if symbol != ".INX"
                    else fx["market_log_returns"])
            return _bars(rets), "akshare-test"

        market_mod._akshare_weekly_bars = akshare_bars
        out = market_mod.fetch_beta("SPCX")
        self.assertAlmostEqual(out["beta"], 2.0, places=9)
        self.assertEqual(out["n"], 12)
        self.assertEqual(out["freq"], "1wk")
        self.assertFalse(out["estimated"])
        self.assertEqual(out["basis"], "fallback_regression")
        self.assertIn("akshare", out["source"])
        # 用户立规：新浪端点是国内静态接口、上游行情商未核实，source 里须带中转标注
        self.assertIn("经新浪财经静态接口中转，上游行情商未核实", out["source"])

    def test_akshare_truncates_xe_gap(self):
        # XE 式断档：2016 年 3 根、断约 3400 天、2026 年 5 根 → 只剩 2026 段 5 根；
        # 连续交易日不触发截断。
        day = 86400
        old_start = datetime.datetime(2016, 12, 28, tzinfo=datetime.timezone.utc).timestamp()
        old = [(old_start + i * day, 10.0 + i) for i in range(3)]
        new_start = datetime.datetime(2026, 4, 24, tzinfo=datetime.timezone.utc).timestamp()
        new = [(new_start + i * day, 20.0 + i) for i in range(5)]
        kept = market_mod._truncate_daily_gaps(old + new)
        self.assertEqual(len(kept), 5)
        self.assertEqual(kept[0][0], new_start)
        self.assertEqual(len(market_mod._truncate_daily_gaps(new)), 5)

    def test_weekly_synthesis_from_daily(self):
        # 10 个连续交易日（两周，周一到周五）→ 2 根周线，时间戳为周一，收盘为周五收盘
        start = datetime.datetime(2026, 11, 9, tzinfo=datetime.timezone.utc)  # 周一
        daily = []
        for i in range(10):
            d = start + datetime.timedelta(days=i if i < 5 else i + 2)
            daily.append((d.timestamp(), 100.0 + i))
        weeks = market_mod._weekly_bars_from_daily(daily)
        self.assertEqual(len(weeks), 2)
        self.assertEqual(weeks[0][0], start.timestamp())
        self.assertEqual(weeks[0][1], 104.0)  # 第一周周五收盘
        self.assertEqual(weeks[1][0],
                         (start + datetime.timedelta(days=7)).timestamp())
        self.assertEqual(weeks[1][1], 109.0)  # 第二周周五收盘

    def test_akshare_skipped_for_monthly(self):
        # 月频调用不走 akshare 档（只在周频用）：_akshare_weekly_bars 被调即失败
        market_mod._series = self._short_series
        market_mod._yf_closes = self._short_yf

        def boom(symbol, rng="5y", as_of=None):
            raise AssertionError("akshare tier must be skipped for freq=1mo")

        market_mod._akshare_weekly_bars = boom
        market_mod._yf_ticker = lambda s: _FakeInfoTicker({"beta": 1.5})
        out = market_mod.fetch_beta("NVDA", freq="1mo", rng="5y")
        self.assertEqual(out["beta"], 1.5)
        self.assertTrue(out["estimated"])

    def test_fallback_to_daily_when_weekly_short(self):
        # 周线两路都短（n=5）→ 日频回归取到 12 个点，freq 标 1d
        def mixed_series(symbol, rng, freq, timeout=60):
            fx = load_fixture("weekly_returns.json")
            if freq == "1d":
                rets = (fx["stock_log_returns"] if symbol != "^GSPC"
                        else fx["market_log_returns"])
                return _bars(rets, step_days=1), "Yahoo chart v8"
            return self._short_series(symbol, rng, freq, timeout)

        market_mod._series = mixed_series
        market_mod._yf_closes = self._short_yf
        out = market_mod.fetch_beta("NVDA")
        self.assertAlmostEqual(out["beta"], 2.0, places=9)
        self.assertEqual(out["n"], 12)
        self.assertEqual(out["freq"], "1d")
        self.assertFalse(out["estimated"])
        self.assertEqual(out["basis"], "fallback_regression")
        self.assertIn("日频", out["source"])

    def test_fallback_to_info_beta(self):
        # 回归三路都短 → Yahoo info 自身 beta，估算档
        market_mod._series = self._short_series
        market_mod._yf_closes = self._short_yf
        market_mod._yf_ticker = lambda s: _FakeInfoTicker({"beta": 1.5})
        out = market_mod.fetch_beta("NVDA")
        self.assertEqual(out["beta"], 1.5)
        self.assertIsNone(out["correlation"])
        self.assertIsNone(out["n"])
        self.assertTrue(out["estimated"])
        self.assertEqual(out["basis"], "estimated")
        self.assertIn("info", out["source"])

    def test_fallback_to_industry_beta(self):
        # info 也无 beta → 同业 info beta 中位数（1.0/2.0/3.0 → 2.0），估算档
        market_mod._series = self._short_series
        market_mod._yf_closes = self._short_yf
        market_mod._yf_ticker = lambda s: _FakeInfoTicker({"beta": None})
        market_mod.fetch_peer_info = lambda syms: {
            "AMD": {"fetched": True, "beta": 1.0},
            "AVGO": {"fetched": True, "beta": 2.0},
            "TSM": {"fetched": True, "beta": 3.0},
            "MU": {"fetched": False, "error": "no info"}}
        out = market_mod.fetch_beta("NVDA", peer_symbols=("AMD", "AVGO", "TSM", "MU"))
        self.assertEqual(out["beta"], 2.0)
        self.assertEqual(out["peers_n"], 3)
        self.assertTrue(out["estimated"])
        self.assertEqual(out["basis"], "estimated")
        self.assertIn("行业 beta", out["source"])

    def test_all_fallbacks_fail_raises(self):
        # 六档全空（无 info beta、无同业）：抛单只 ValueError，由 run_price 接住
        market_mod._series = self._short_series
        market_mod._yf_closes = self._short_yf
        market_mod._yf_ticker = lambda s: _FakeInfoTicker({})
        with self.assertRaises(ValueError) as ctx:
            market_mod.fetch_beta("NVDA")
        self.assertIn("全部回退失败", str(ctx.exception))


class TestValuationsSkipsTickerWithoutPrice(unittest.TestCase):
    """run_valuations 单只隔离：某只票拿不到现价且无上次好值时，跳过该只并记
    error，不杀死其余票的估值（run #6 教训：SNDK 无现价杀死整源）。
    全部离线：桩 _price_beta 与 compute_*，同业取数桩成空。"""

    def test_skips_ticker_without_price_and_keeps_others(self):
        with tempfile.TemporaryDirectory() as tmp:
            fin = {"tickers": {t: {"annual": [], "quarterly": []}
                               for t in fetch_all_mod.TICKERS}}
            with open(os.path.join(tmp, "financials.json"), "w") as f:
                json.dump(fin, f)
            pipe = Pipeline(tmp)
            orig_peer = market_mod.fetch_peer_info
            market_mod.fetch_peer_info = lambda syms: {}
            orig_compute = {name: getattr(val_mod, name) for name in
                            ("compute_nvda", "compute_mu", "compute_sndk",
                             "compute_intc", "compute_hood", "compute_spcx",
                             "compute_xe")}
            for name in orig_compute:
                setattr(val_mod, name, lambda *a, **k: {"stub": True})
            try:
                def fake_price_beta(ticker):
                    if ticker == "SNDK":
                        raise ValueError(
                            "SNDK 无现价：本次 price 源未取到且无上次 valuations.json 好值")
                    return ({"price": {"price": 100.0, "date": "2026-11-27"},
                             "beta_weekly_5y": {"beta": 2.0, "correlation": 0.5,
                                                "n": 261, "freq": "1wk",
                                                "estimated": False,
                                                "basis": "measured"},
                             "beta_monthly_5y": None, "beta_weekly_2y": None,
                             "year_end_prices": None}, False)

                pipe._price_beta = fake_price_beta
                out = pipe.run_valuations()
            finally:
                market_mod.fetch_peer_info = orig_peer
                for name, fn in orig_compute.items():
                    setattr(val_mod, name, fn)
            self.assertIn("error", out["tickers"]["SNDK"])
            self.assertIn("SNDK", out["tickers"]["SNDK"]["error"])
            for t in fetch_all_mod.TICKERS:
                if t == "SNDK":
                    continue
                self.assertEqual(out["tickers"][t], {"stub": True})
            with open(os.path.join(tmp, "valuations.json")) as f:
                saved = json.load(f)
            self.assertEqual(saved["tickers"]["SNDK"]["error"],
                             out["tickers"]["SNDK"]["error"])


class TestWaccEstimatedFlag(unittest.TestCase):
    """WACC 估算标注：用回退/估算 beta 算出的 WACC 记 wacc_estimated=True；
    实测 beta 算出的记 False。MU/SNDK 的月 beta 腿另记 wacc_month5_estimated /
    wacc_month_estimated。输入复用试点复现的 fixture。"""

    def _nvda_out(self, beta):
        rf, erp = _rf_erp()
        return val_mod.compute_nvda(
            150.49, "2026-11-27", beta,
            {"beta_monthly_5y": {"beta": 2.44}, "beta_weekly_2y": {"beta": 2.04},
             "beta_yahoo": 2.247},
            rf, erp, 3633882.0,
            {"AMD": 24.11, "AVGO": 16.16, "TSM": 15.09, "MU": 3.16},
            {"AMD": 61.90, "AVGO": 29.21, "MU": 6.37},
            _nvda_fin(),
            {d: {"price": p} for d, p in
             {"2022-01-30": 21.85, "2023-01-29": 19.74, "2024-01-28": 61.44,
              "2025-01-26": 146.84, "2026-01-25": 184.41}.items()},
            trailing_eps=9.31)

    def test_measured_beta_wacc_not_estimated(self):
        beta = {"beta": 2.08, "correlation": 0.715, "n": 261, "freq": "1wk",
                "source": "Yahoo chart v8", "estimated": False, "basis": "measured"}
        self.assertFalse(self._nvda_out(beta)["wacc_estimated"])

    def test_estimated_beta_marks_wacc(self):
        beta = {"beta": 1.82, "correlation": None, "n": None, "freq": "1wk",
                "source": "Yahoo/yfinance info 自身 beta（回归样本不足，估算）",
                "estimated": True, "basis": "estimated"}
        self.assertTrue(self._nvda_out(beta)["wacc_estimated"])

    def test_monthly_beta_marks_only_month_leg(self):
        rf, erp = _rf_erp()
        peers = {
            "Samsung": {"forward_pe": 2.31, "trail_pe": None, "ev_ebitda": 3.03, "pb": 2.80, "roe": 0.4158},
            "Hynix": {"forward_pe": 2.06, "trail_pe": None, "ev_ebitda": 3.21, "pb": 6.46, "roe": 0.9254},
            "WDC": {"forward_pe": 7.34, "trail_pe": 10.27, "ev_ebitda": 17.26, "pb": 11.69, "roe": 1.2960},
            "STX": {"forward_pe": 7.92, "trail_pe": 26.73, "ev_ebitda": 20.18, "pb": 33.91, "roe": 2.5935},
            "SNDK": {"forward_pe": 2.38, "trail_pe": 5.46, "ev_ebitda": 4.35, "pb": 5.42, "roe": 1.4117},
            "MU": {"roe": 0.8826, "forward_pe": 3.16},
        }
        beta_w = {"beta": 2.02, "correlation": 0.588, "n": 260, "freq": "1wk",
                  "estimated": False, "basis": "measured"}
        beta_m = {"beta": 2.32, "correlation": 0.580, "n": 59, "freq": "1mo",
                  "estimated": True, "basis": "estimated"}
        out = val_mod.compute_mu(
            646.95, "2026-11-27", beta_w, beta_m,
            {"beta_weekly_2y": {"beta": 2.68}, "beta_yahoo": 2.398},
            rf, erp, 734246.0, peers, _mu_fin(),
            {d: {"price": p} for d, p in
             {"2019-08-29": 44.67, "2020-09-03": 46.33, "2021-09-02": 73.99,
              "2022-09-01": 57.31, "2023-08-31": 69.94, "2024-08-29": 95.57,
              "2025-08-28": 122.00, "2026-09-03": 958.16}.items()})
        self.assertFalse(out["wacc_estimated"])
        self.assertTrue(out["wacc_month5_estimated"])


class _FakeConsensusTicker:
    """fetch_consensus 测试用替身：info + recommendations + upgrades_downgrades。"""

    def __init__(self, info, ud, rec=None):
        self._info = info
        self._ud = ud
        self._rec = rec

    @property
    def info(self):
        return self._info

    @property
    def recommendations(self):
        return self._rec

    @property
    def upgrades_downgrades(self):
        return self._ud


class _FakeYFinanceConsensus:
    """sys.modules['yfinance'] 的替身：Ticker 返回同一只假票。"""

    def __init__(self, ticker):
        self._ticker = ticker

    def Ticker(self, symbol):
        return self._ticker


class TestConsensusUpgradesDowngrades(unittest.TestCase):
    """共识上下调回归（2026-11-28 实测 bug）：yfinance 的 upgrades_downgrades 里
    GradeDate 是索引不是列，旧代码 row.get("GradeDate") 永远取不到，线上三只票
    全是 count 0、latest null；且 priceTargetAction 列名是小写，旧代码大写
    取不到，raises/lowers 恒为 0。全部离线，不联网。"""

    def tearDown(self):
        sys.modules.pop("yfinance", None)

    def _ud_frame(self, grade_as_index=True):
        import pandas as pd
        rows = [
            # 窗口内（as_of 2026-11-28，窗口 2026-10-29 起）
            ("2026-11-12 18:17:25", "Melius Research", "Hold", "Buy", "down", "Lowers", 185.0, 315.0),
            ("2026-11-12 18:13:07", "DA Davidson", "Buy", "Buy", "main", "Lowers", 200.0, 300.0),
            ("2026-11-05 10:00:00", "Test Firm", "Buy", "Buy", "reit", "Raises", 250.0, 220.0),
            ("2026-11-20 09:30:00", "Test Firm", "Buy", "Hold", "up", "Raises", 260.0, 200.0),
            # 窗口外（2026-10-22，早于窗口起点，只计 latest 不计 count）
            ("2026-10-22 12:59:44", "Rosenblatt", "Buy", "Buy", "main", "Maintains", 1900.0, 1900.0),
        ]
        cols = ["Firm", "ToGrade", "FromGrade", "Action", "priceTargetAction",
                "currentPriceTarget", "priorPriceTarget"]
        if grade_as_index:
            idx = pd.DatetimeIndex([pd.Timestamp(r[0]) for r in rows], name="GradeDate")
            return pd.DataFrame([r[1:] for r in rows], index=idx, columns=cols)
        df = pd.DataFrame(rows, columns=["GradeDate"] + cols)
        df["GradeDate"] = pd.to_datetime(df["GradeDate"])
        return df

    def _run(self, ud):
        info = {"currentPrice": 150.49, "targetMedianPrice": 240.0,
                "targetMeanPrice": 242.43, "targetHighPrice": 425.0,
                "targetLowPrice": 130.0, "numberOfAnalystOpinions": 59,
                "recommendationKey": "buy"}
        sys.modules["yfinance"] = _FakeYFinanceConsensus(
            _FakeConsensusTicker(info, ud))
        return market_mod.fetch_consensus("NVDA", as_of="2026-11-28")

    def test_grade_date_from_index_counts_rows(self):
        out = self._run(self._ud_frame(grade_as_index=True))
        ud30 = out["upgrades_downgrades_30d"]
        self.assertIsNotNone(ud30)
        self.assertEqual(ud30["count"], 4)
        self.assertEqual(ud30["up"], 1)
        self.assertEqual(ud30["down"], 1)
        self.assertEqual(ud30["maintain"], 1)
        self.assertEqual(ud30["reiterate"], 1)
        self.assertEqual(ud30["initiate"], 0)
        self.assertEqual(ud30["price_target_raises"], 2)
        self.assertEqual(ud30["price_target_lowers"], 2)
        self.assertEqual(ud30["latest_record_date"], "2026-11-20")

    def test_grade_date_as_column_still_works(self):
        out = self._run(self._ud_frame(grade_as_index=False))
        ud30 = out["upgrades_downgrades_30d"]
        self.assertIsNotNone(ud30)
        self.assertEqual(ud30["count"], 4)
        self.assertEqual(ud30["latest_record_date"], "2026-11-20")


class TestRetryAndStatus(unittest.TestCase):
    """重试上限与失败保留旧文件。"""

    def test_retry_succeeds_on_third_attempt(self):
        calls = []

        def flaky():
            calls.append(1)
            if len(calls) < 3:
                raise RuntimeError("boom")
            return "ok"

        ok, val = retry(flaky, attempts=3, backoff_base=0, sleep_fn=lambda s: None)
        self.assertTrue(ok)
        self.assertEqual(val, "ok")
        self.assertEqual(len(calls), 3)

    def test_retry_stops_after_max_attempts(self):
        calls = []

        def always_fail():
            calls.append(1)
            raise RuntimeError("boom")

        ok, err = retry(always_fail, attempts=3, backoff_base=0, sleep_fn=lambda s: None)
        self.assertFalse(ok)
        self.assertIn("boom", err)
        self.assertEqual(len(calls), 3)

    def test_failed_source_keeps_old_file_and_marks_stale(self):
        with tempfile.TemporaryDirectory() as tmp:
            good = {"tickers": {"NVDA": {"price": 150.49}}}
            with open(os.path.join(tmp, "consensus.json"), "w") as f:
                json.dump(good, f)
            pipe = Pipeline(tmp)
            pipe.mark("consensus", "failed", error="boom")
            entry = pipe.status["sources"]["consensus"]
            self.assertEqual(entry["status"], "failed")
            self.assertTrue(entry["stale"])
            self.assertIsNone(entry["last_ok"])
            with open(os.path.join(tmp, "consensus.json")) as f:
                self.assertEqual(json.load(f), good)

    def test_partial_run_keeps_other_sources_status(self):
        # 只跑部分源时，未跑源的 status 条目沿用上次（否则每日只跑 price/consensus
        # 的定时趟会把其他源从 status.json 里抹掉，空间误判它们缺失）。
        with tempfile.TemporaryDirectory() as tmp:
            prev_status = {"fetched_at": "2026-11-27T00:00:00Z", "sources": {
                "price": {"status": "ok", "error": None,
                          "fetched_at": "2026-11-27T00:00:00Z",
                          "last_ok": "2026-11-27T00:00:00Z"},
                "edgar": {"status": "ok", "error": None,
                          "fetched_at": "2026-11-27T00:00:00Z",
                          "last_ok": "2026-11-27T00:00:00Z"},
            }, "review_needed": []}
            with open(os.path.join(tmp, "status.json"), "w") as f:
                json.dump(prev_status, f)
            pipe = Pipeline(tmp)
            pipe.run_price = lambda: {"NVDA": {}}
            code = pipe.execute(["price"])
            self.assertEqual(code, 0)
            self.assertEqual(pipe.status["sources"]["price"]["status"], "ok")
            self.assertEqual(pipe.status["sources"]["edgar"]["status"], "ok")
            self.assertEqual(pipe.status["sources"]["edgar"]["last_ok"],
                             "2026-11-27T00:00:00Z")

    def test_exit_codes(self):
        with tempfile.TemporaryDirectory() as tmp:
            pipe = Pipeline(tmp)
            pipe.run_price = lambda: (_ for _ in ()).throw(RuntimeError("no network"))
            code = pipe.execute(["price"])
            self.assertEqual(code, 1)
            pipe2 = Pipeline(tmp)
            pipe2.run_price = lambda: {"NVDA": {}}
            pipe2.run_consensus = lambda: (_ for _ in ()).throw(RuntimeError("no yfinance"))
            code2 = pipe2.execute(["price", "consensus"])
            self.assertEqual(code2, 2)


class TestNoEdgarShadowing(unittest.TestCase):
    """回归防护：scripts/ 里不许有 edgar.py——它会遮住 edgartools 的 import 名 edgar，
    导致 fetch_financials/fetch_ownership 在管线里 import 失败（2026-11-28 集成实测）。
    本地 EDGAR 取数模块改名 sec_edgar.py。"""

    def test_no_edgar_py_in_scripts(self):
        self.assertFalse(os.path.exists(os.path.join(SCRIPTS, "edgar.py")),
                         "scripts/edgar.py 会遮住 edgartools 的 edgar 包，改名 sec_edgar.py")


class TestEdgartoolsCallpoint(unittest.TestCase):
    """financials_edgartools 调用点：按约定签名调 fetch_financials.fetch。"""

    def test_stub_module_writes_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            sys.path.insert(0, STUBS)
            try:
                pipe = Pipeline(tmp)
                out = pipe.run_financials_edgartools()
            finally:
                sys.path.remove(STUBS)
                sys.modules.pop("fetch_financials", None)
            self.assertEqual(out["tickers"]["NVDA"]["annual"][0]["revenue"], 215938)
            with open(os.path.join(tmp, "financials_edgartools.json")) as f:
                saved = json.load(f)
            self.assertEqual(saved["tickers"]["MU"]["quarterly"][0]["revenue"], 177837)

    def test_missing_module_raises_not_configured(self):
        sys.modules.pop("fetch_financials", None)
        n = _hide_scripts()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                pipe = Pipeline(tmp)
                with self.assertRaises(SourceNotConfigured):
                    pipe.run_financials_edgartools()
        finally:
            _restore_scripts(n)
            sys.modules.pop("fetch_financials", None)

    def test_single_ticker_error_kept_without_blocking_others(self):
        # 单只失败：error 记录原样保留，其他只照常写出，不抛错。
        with tempfile.TemporaryDirectory() as tmp:
            stub_dir = os.path.join(tmp, "stubmod")
            os.mkdir(stub_dir)
            with open(os.path.join(stub_dir, "fetch_financials.py"), "w") as f:
                f.write("def fetch(tickers=('NVDA', 'MU', 'INTC')):\n"
                        "    return {'NVDA': {'ticker': 'NVDA', 'annual': [{'revenue': 215938}], 'quarterly': []},\n"
                        "            'MU': {'ticker': 'MU', 'error': 'edgartools timeout'},\n"
                        "            'INTC': {'ticker': 'INTC', 'annual': [], 'quarterly': []}}\n")
            sys.path.insert(0, stub_dir)
            try:
                pipe = Pipeline(os.path.join(tmp, "data"))
                out = pipe.run_financials_edgartools()
            finally:
                sys.path.remove(stub_dir)
                sys.modules.pop("fetch_financials", None)
            self.assertEqual(out["tickers"]["NVDA"]["annual"][0]["revenue"], 215938)
            self.assertEqual(out["tickers"]["MU"]["error"], "edgartools timeout")
            self.assertEqual(out["tickers"]["INTC"]["annual"], [])


class TestOwnershipCallpoint(unittest.TestCase):
    """ownership 调用点：按约定签名调 fetch_ownership.fetch。"""

    def test_stub_module_writes_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            sys.path.insert(0, STUBS)
            try:
                pipe = Pipeline(tmp)
                out = pipe.run_ownership()
            finally:
                sys.path.remove(STUBS)
                sys.modules.pop("fetch_ownership", None)
            # NVDA 正常记录：内部人交易与机构持仓齐全，每个数带日期与来源
            nvda = out["tickers"]["NVDA"]
            self.assertEqual(len(nvda["insider_trades"]), 2)
            self.assertEqual(nvda["insider_trades"][0]["date"], "2026-11-20")
            self.assertEqual(nvda["institutional_holdings"]["as_of"], "2026-09-30")
            self.assertEqual(nvda["institutional_holdings"]["n_holders"], 5123)
            self.assertEqual(nvda["institutional_holdings"]["top_holders"][0]["holder_name"],
                             "Vanguard Group Inc")
            # 被排除的管理人原样透传（空间展示覆盖缺口用）
            self.assertEqual(nvda["institutional_holdings"]["excluded_holders"][0]["holder_name"],
                             "State Street Corp")
            self.assertEqual(nvda["fetched_at"], "2026-11-28T00:00:00Z")
            # MU 取不到：两字段均为 null，不编数
            self.assertIsNone(out["tickers"]["MU"]["insider_trades"])
            self.assertIsNone(out["tickers"]["MU"]["institutional_holdings"])
            # INTC 单只失败：error 字典原样保留，不抛错
            self.assertIn("error", out["tickers"]["INTC"])
            self.assertEqual(out["tickers"]["INTC"]["ticker"], "INTC")
            # 落盘文件与返回值一致
            with open(os.path.join(tmp, "ownership.json")) as f:
                saved = json.load(f)
            self.assertEqual(saved, out)
            self.assertEqual(saved["source"], "edgartools 6.4.0 / SEC EDGAR（fetch_ownership.fetch）")

    def test_missing_module_raises_not_configured(self):
        sys.modules.pop("fetch_ownership", None)
        n = _hide_scripts()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                pipe = Pipeline(tmp)
                with self.assertRaises(SourceNotConfigured):
                    pipe.run_ownership()
        finally:
            _restore_scripts(n)
            sys.modules.pop("fetch_ownership", None)

    def test_missing_module_is_blocked_not_counted(self):
        # 模块未就位：execute 里记 blocked，不计入退出码统计——price 成功则退出码为 0。
        sys.modules.pop("fetch_ownership", None)
        n = _hide_scripts()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                pipe = Pipeline(tmp)
                pipe.run_price = lambda: {"NVDA": {}}
                code = pipe.execute(["ownership", "price"])
        finally:
            _restore_scripts(n)
            sys.modules.pop("fetch_ownership", None)
        self.assertEqual(code, 0)
        self.assertEqual(pipe.status["sources"]["ownership"]["status"], "blocked")
        self.assertEqual(pipe.status["sources"]["price"]["status"], "ok")

    def test_module_error_marks_source_failed_without_blocking_others(self):
        # 桩模块抛错时 execute 记 failed、退出码 2，同一批里其他源照常跑完。
        with tempfile.TemporaryDirectory() as tmp:
            stub_dir = os.path.join(tmp, "stubmod")
            os.mkdir(stub_dir)
            with open(os.path.join(stub_dir, "fetch_ownership.py"), "w") as f:
                f.write("def fetch(tickers=('NVDA', 'MU', 'INTC')):\n"
                        "    raise RuntimeError('edgartools boom')\n")
            sys.path.insert(0, stub_dir)
            try:
                pipe = Pipeline(os.path.join(tmp, "data"))
                pipe.run_price = lambda: {"NVDA": {}}
                code = pipe.execute(["ownership", "price"])
            finally:
                sys.path.remove(stub_dir)
                sys.modules.pop("fetch_ownership", None)
            self.assertEqual(code, 2)
            self.assertEqual(pipe.status["sources"]["ownership"]["status"], "failed")
            self.assertEqual(pipe.status["sources"]["price"]["status"], "ok")
            self.assertFalse(os.path.exists(os.path.join(tmp, "data", "ownership.json")))


# ---------------- 试点复现：引擎输入取自试点报告公布的数 ----------------

def _nvda_fin():
    rows = [
        _row("2022-01-30", 26914, 17475, 10041, 9752, 9108, 976, 1990, 10946, 2535, eq=26612, da=1174),
        _row("2023-01-29", 26974, 15356, 4224, 4368, 5641, 1833, 3389, 10953, 2507, eq=22101, da=1544),
        _row("2024-01-28", 60922, 44301, 32972, 29760, 28090, 1069, 7280, 9709, 2494, eq=42978, da=1508),
        _row("2025-01-26", 130497, 97858, 81453, 72880, 64089, 3236, 8589, 8463, 24804, eq=79327, da=1864),
        _row("2026-01-25", 215938, 153463, 130387, 120067, 102718, 6042, 10605, 8468, 24514, eq=157293, da=2843),
    ]
    q = [_qrow("2025-07-27", "Q2", 90805, None, 50078, 45197, 42779, 3122, 11639, 8466, 24571),
         _qrow("2026-07-26", "Q2", 177837, None, 117270, 118010, 74421, 4434, 22443, 33366, 24338)]
    return {"ticker": "NVDA", "annual": rows, "quarterly": q}


def _mu_fin():
    rows = [
        _row("2019-08-29", 23406, 10702, 7376, 6313, 13189, 9780, 7152, None, 1143, eq=35881, da=5424),
        _row("2020-09-03", 21435, 6552, 3003, 2687, 8306, 8223, 7624, 6157, 1131, eq=38996, da=5650),
        _row("2021-09-02", 27705, 10423, 6283, 5861, 12468, 10030, 7763, 5968, 1141, eq=43933, da=6214),
        _row("2022-09-01", 30758, 13898, 9702, 8687, 15181, 12067, 8262, 6123, 1122, eq=49907, da=7116),
        _row("2023-08-31", 15540, -1416, -5745, -5833, 1559, 7676, 8577, 12327, 1093, eq=44120, da=7756),
        _row("2024-08-29", 25111, 5613, 1304, 778, 8507, 8386, 7041, 11774, 1118, eq=45131, da=7780),
        _row("2025-08-28", 37378, 14873, 9770, 8539, 17525, 15857, 9642, 12093, 1125, eq=54165, da=8352),
        _row("2026-09-03", 133188, 107504, 99340, 84969, 89675, 30712, 38364, 3283, 1143, eq=138378, da=9503),
    ]
    q = [_qrow("2025-05-29", "Q3", 26063, 9819, 6116, 5338, 11795, 10199, 10163, 12972, 1123),
         _qrow("2026-05-28", "Q3", 78959, 60457, 55589, 47268, 45702, 19602, 24995, 5722, 1142)]
    return {"ticker": "MU", "annual": rows, "quarterly": q}


def _intc_fin():
    rows = [
        _row("2021-12-25", 79024, 43815, 19456, 19868, 29456, 18733, 4827, 38101, 4090, eq=95391),
        _row("2022-12-31", 63054, 26866, 2334, 8014, 15433, 24844, 11144, 42051, 4123, eq=101423),
        _row("2023-12-30", 54228, 21711, 93, 1689, 11471, 25750, 7079, 49266, 4212, eq=105590),
        _row("2024-12-28", 53101, 17345, -11678, -18756, 8288, 23944, 8249, 50011, 4280, eq=99270),
        _row("2025-12-27", 52853, 18375, -2214, -267, 9697, 14646, 14265, 46585, 4530, eq=114281),
    ]
    q = [_qrow("2025-09-27", "Q3", 39179, 13432, -2794, 324, 5409, 11158, 11141, 46553, 4434),
         _qrow("2026-09-26", "Q3", 46218, 18952, 1182, -11441, 13184, 10216, 21846, 50134, 5144)]
    return {"ticker": "INTC", "annual": rows, "quarterly": q}


def _hood_fin():
    # 取自 hood_model.py 的 hist（营业利润 = 营收 − 营业费用；毛利标签缺失，记 None）
    rows = [
        _row("2021-12-31", 1815, None, -1641, -3687, -885, 83, 6253, 0, 492.38, eq=7293),
        _row("2022-12-31", 1358, None, -1011, -1028, -852, 57, 6339, 0, 878.63, eq=6956),
        _row("2023-12-31", 1865, None, -536, -541, 1181, 21, 4835, 0, 890.86, eq=6696),
        _row("2024-12-31", 2951, None, 1054, 1411, -157, 50, 4332, 0, 906.17, eq=7972),
        _row("2025-12-31", 4473, None, 2094, 1883, 1638, 54, 4261, 0, 918.78, eq=9151),
    ]
    return {"ticker": "HOOD", "annual": rows, "quarterly": []}


def _sndk_fin():
    # 取自 sndk 试点 JSON hist（拆股后口径股数：FY2023–FY2025 为 145×8=1160，FY2026 为 155×8=1240）
    rows = [
        _row("2023-06-30", 6086, 430, -2035, -2143, -713, 219, None, None, 1160, eq=11439, da=448),
        _row("2024-06-28", 6663, 1072, -468, -672, -309, 166, 328, 0, 1160, eq=11082, da=224),
        _row("2025-06-27", 7355, 2212, -1377, -1641, 84, 204, 1481, 1849, 1160, eq=9216, da=163),
        _row("2026-07-03", 20248, 14472, 12389, 11433, 11671, 177, 4762, 0, 1240, eq=15736, da=149),
    ]
    return {"ticker": "SNDK", "annual": rows, "quarterly": []}


def _rf_erp():
    return ({"value": 0.0485, "date": "2026-11-25", "source": "FRED DGS10", "stale": False},
            {"value": 0.0441, "date": "2026-11-01", "source": "Damodaran home.htm", "stale": False})


class TestPilotReproduce(unittest.TestCase):
    """引擎复现试点结论：输入取自试点报告，输出须与试点逐项一致（±0.02 美元/股）。"""

    def test_nvda(self):
        rf, erp = _rf_erp()
        out = val_mod.compute_nvda(
            150.49, "2026-11-27",
            {"beta": 2.08, "correlation": 0.715, "n": 261, "freq": "1wk"},
            {"beta_monthly_5y": {"beta": 2.44}, "beta_weekly_2y": {"beta": 2.04},
             "beta_yahoo": 2.247},
            rf, erp, 3633882.0,
            {"AMD": 24.11, "AVGO": 16.16, "TSM": 15.09, "MU": 3.16},
            {"AMD": 61.90, "AVGO": 29.21, "MU": 6.37},
            _nvda_fin(),
            {d: {"price": p} for d, p in
             {"2022-01-30": 21.85, "2023-01-29": 19.74, "2024-01-28": 61.44,
              "2025-01-26": 146.84, "2026-01-25": 184.41}.items()},
            trailing_eps=9.31)
        self.assertAlmostEqual(out["scenarios"]["base"]["ps"], 226.93, delta=0.02)
        self.assertAlmostEqual(out["scenarios"]["optimistic"]["ps"], 421.48, delta=0.02)
        self.assertAlmostEqual(out["scenarios"]["pessimistic"]["ps"], 105.60, delta=0.02)
        self.assertAlmostEqual(out["target_price"]["dcf"], 257.75, delta=0.02)
        self.assertAlmostEqual(out["target_price"]["multiple"], 233.88, delta=0.02)
        self.assertAlmostEqual(out["target_price"]["single"], 245.81, delta=0.02)
        self.assertIsNone(out["target_price"]["range"])
        self.assertAlmostEqual(out["target_price"]["divergence_pct"], 0.1021, delta=0.001)
        # PE-history：输入用 EDGAR 原始 10-K 股数（FY2024 为拆股前 2,494 百万股 ×10），
        # 故中位数为 51.5 倍、历史口径目标价 770.22 美元/股；试点报告用拆股后重述值
        # 25,070 百万股得 51.8 倍 / 774.71 美元/股，差额只在历史腿（权重为零），不影响目标价。
        self.assertAlmostEqual(out["pe_history"]["median"], 51.5, delta=0.05)
        self.assertAlmostEqual(out["target_price"]["hist_crosscheck"], 770.69, delta=0.05)
        self.assertAlmostEqual(out["reverse_dcf"]["g5_revenue"], 0.194, delta=0.002)
        self.assertAlmostEqual(out["reverse_dcf"]["g28_only"], 0.016, delta=0.002)
        self.assertAlmostEqual(out["reverse_dcf"]["g28_only"], 0.016, delta=0.002)
        self.assertEqual(out["confidence"], "低至中等")

    def test_mu(self):
        rf, erp = _rf_erp()
        peers = {
            "Samsung": {"forward_pe": 2.31, "trail_pe": None, "ev_ebitda": 3.03, "pb": 2.80, "roe": 0.4158},
            "Hynix": {"forward_pe": 2.06, "trail_pe": None, "ev_ebitda": 3.21, "pb": 6.46, "roe": 0.9254},
            "WDC": {"forward_pe": 7.34, "trail_pe": 10.27, "ev_ebitda": 17.26, "pb": 11.69, "roe": 1.2960},
            "STX": {"forward_pe": 7.92, "trail_pe": 26.73, "ev_ebitda": 20.18, "pb": 33.91, "roe": 2.5935},
            "SNDK": {"forward_pe": 2.38, "trail_pe": 5.46, "ev_ebitda": 4.35, "pb": 5.42, "roe": 1.4117},
            "MU": {"roe": 0.8826, "forward_pe": 3.16},
        }
        out = val_mod.compute_mu(
            646.95, "2026-11-27",
            {"beta": 2.02, "correlation": 0.588, "n": 260, "freq": "1wk"},
            {"beta": 2.32, "correlation": 0.580, "n": 59, "freq": "1mo"},
            {"beta_weekly_2y": {"beta": 2.68}, "beta_yahoo": 2.398},
            rf, erp, 734246.0, peers, _mu_fin(),
            {d: {"price": p} for d, p in
             {"2019-08-29": 44.67, "2020-09-03": 46.33, "2021-09-02": 73.99,
              "2022-09-01": 57.31, "2023-08-31": 69.94, "2024-08-29": 95.57,
              "2025-08-28": 122.00, "2026-09-03": 958.16}.items()})
        self.assertAlmostEqual(out["multiple"]["base"], 55.17, delta=0.02)
        self.assertAlmostEqual(out["normalized_eps"]["base"], 4.60, delta=0.02)
        self.assertAlmostEqual(out["scenarios_dcf"]["base"]["ps"], 74.74, delta=0.02)
        self.assertAlmostEqual(out["scenarios_dcf"]["optimistic"]["ps"], 82.14, delta=0.02)
        self.assertAlmostEqual(out["scenarios_dcf"]["pessimistic"]["ps"], 68.35, delta=0.02)
        self.assertIsNone(out["target_price"]["single"])
        self.assertEqual(out["target_price"]["range"], [62.23, 84.49])
        self.assertAlmostEqual(out["target_price"]["divergence_pct"], 0.3577, delta=0.002)
        self.assertAlmostEqual(out["target_price"]["hist"], 70.84, delta=0.02)
        self.assertAlmostEqual(out["target_price"]["evebitda_crosscheck"], 127.87, delta=0.05)
        self.assertAlmostEqual(out["reverse_dcf"]["eps_implied"], 53.91, delta=0.02)
        self.assertEqual(out["confidence"], "低")

    def test_intc(self):
        rf, erp = _rf_erp()
        out = val_mod.compute_intc(
            57.40, "2026-11-27",
            {"beta": 1.68, "correlation": 0.499, "n": 261, "freq": "1wk"},
            {"beta_monthly_5y": {"beta": 1.92}, "beta_weekly_2y": {"beta": 2.09},
             "beta_yahoo": 2.426},
            rf, erp, 305081.0, 2.87, _intc_fin())
        self.assertAlmostEqual(out["sotp"]["base"]["ps"], 44.83, delta=0.02)
        self.assertAlmostEqual(out["sotp"]["optimistic"]["ps"], 57.84, delta=0.02)
        self.assertAlmostEqual(out["sotp"]["pessimistic"]["ps"], 31.83, delta=0.02)
        self.assertAlmostEqual(out["scenarios_dcf"]["base"]["ps"], 10.90, delta=0.02)
        self.assertAlmostEqual(out["scenarios_dcf"]["optimistic"]["ps"], 19.80, delta=0.02)
        self.assertAlmostEqual(out["scenarios_dcf"]["pessimistic"]["ps"], 0.61, delta=0.02)
        self.assertAlmostEqual(out["target_price"]["single"], 49.60, delta=0.02)
        self.assertAlmostEqual(out["target_price"]["sotp"], 50.33, delta=0.02)
        self.assertAlmostEqual(out["target_price"]["evs_floor"], 47.90, delta=0.02)
        self.assertAlmostEqual(out["target_price"]["pb_floor"], 19.43, delta=0.02)
        self.assertAlmostEqual(out["floors"]["ev_sales"]["ps"], 42.67, delta=0.02)
        self.assertAlmostEqual(out["floors"]["tangible_book"]["ps"], 17.31, delta=0.02)
        self.assertAlmostEqual(out["reverse_sotp"]["implied_ifs_success_prob"], 1.372, delta=0.005)
        self.assertIsNone(out["target_price"]["range"])
        self.assertEqual(out["confidence"], "低")

    def test_hood(self):
        rf, erp = _rf_erp()
        out = val_mod.compute_hood(
            67.92, "2026-11-27",
            {"beta": 2.174, "correlation": 0.715, "n": 261, "freq": "1wk"},
            {"beta_monthly_5y": {"beta": 2.578}, "beta_weekly_2y": {"beta": 2.896},
             "beta_yahoo": 2.528},
            rf, erp, 61161.0,
            {"SCHW": 12.06, "IBKR": 23.58, "COIN": 42.02, "SOFI": 14.86,
             "MS": 12.53, "GS": 10.93},
            _hood_fin(),
            {d: {"price": p} for d, p in
             {"2021-12-31": 17.76, "2022-12-31": 8.14, "2023-12-31": 12.74,
              "2024-12-31": 37.26, "2025-12-31": 113.10}.items()},
            trailing_eps=1984 / 911)
        self.assertAlmostEqual(out["scenarios"]["base"]["ps"], 28.41, delta=0.02)
        self.assertAlmostEqual(out["scenarios"]["optimistic"]["ps"], 52.31, delta=0.02)
        self.assertAlmostEqual(out["scenarios"]["pessimistic"]["ps"], 16.67, delta=0.02)
        self.assertAlmostEqual(out["target_price"]["dcf"], 32.51, delta=0.02)
        self.assertAlmostEqual(out["target_price"]["multiple"], 34.23, delta=0.02)
        self.assertAlmostEqual(out["target_price"]["single"], 33.37, delta=0.02)
        self.assertIsNone(out["target_price"]["range"])
        self.assertAlmostEqual(out["target_price"]["divergence_pct"], 0.0529, delta=0.001)
        self.assertAlmostEqual(out["pe_history"]["median"], 39.56, delta=0.02)
        self.assertAlmostEqual(out["target_price"]["hist_crosscheck"], 98.87, delta=0.02)
        self.assertAlmostEqual(out["target_price"]["eps_fy27e"], 2.50, delta=0.02)
        self.assertAlmostEqual(out["wacc_raw"], 0.14019, delta=0.0005)
        self.assertAlmostEqual(out["reverse_dcf"]["g5_revenue"], 0.3435, delta=0.002)
        self.assertIsNone(out["reverse_dcf"]["g27_only"])
        self.assertAlmostEqual(out["reverse_dcf"]["fcf5_cagr_at_solution"], 0.2887, delta=0.002)
        self.assertEqual(out["confidence"], "低至中等")

    def test_sndk(self):
        rf, erp = _rf_erp()
        peers = {
            "Samsung": {"forward_pe": 2.31, "trail_pe": None, "ev_ebitda": 3.03, "pb": 2.80, "roe": 0.4158},
            "Hynix": {"forward_pe": 2.06, "trail_pe": None, "ev_ebitda": 3.21, "pb": 6.46, "roe": 0.9254},
            "WDC": {"forward_pe": 7.34, "trail_pe": 9.58, "ev_ebitda": 17.26, "pb": 11.69, "roe": 1.2960},
            "STX": {"forward_pe": 7.80, "trail_pe": 26.73, "ev_ebitda": 20.18, "pb": 33.91, "roe": 2.5935},
            "MU": {"forward_pe": 3.16, "trail_pe": 8.09, "ev_ebitda": 6.37, "pb": 5.29, "roe": 0.8826},
            "SNDK": {"roe": 1.4117, "forward_pe": 2.38},
        }
        out = val_mod.compute_sndk(
            85.36, "2026-11-27",
            {"beta": 2.64, "correlation": 0.433, "n": 93, "freq": "1wk"},
            {"beta": 5.28, "correlation": None, "n": 21, "freq": "1mo"},
            {"beta_monthly_5y": {"beta": 5.28}, "beta_weekly_2y": {"beta": 2.93},
             "beta_yahoo": None},
            rf, erp, 97166.0, peers, _sndk_fin(),
            {d: {"price": p} for d, p in
             {"2025-06-27": 5.89, "2026-07-02": 218.12}.items()})
        self.assertAlmostEqual(out["normalized_eps"]["base"], 0.02, delta=0.005)
        self.assertAlmostEqual(out["multiple"]["base"], 0.29, delta=0.02)
        self.assertAlmostEqual(out["multiple"]["optimistic"], 4.52, delta=0.02)
        self.assertAlmostEqual(out["scenarios_dcf"]["base"]["ps"], 9.27, delta=0.02)
        self.assertAlmostEqual(out["scenarios_dcf"]["optimistic"]["ps"], 12.96, delta=0.02)
        self.assertAlmostEqual(out["scenarios_dcf"]["pessimistic"]["ps"], 4.22, delta=0.02)
        self.assertAlmostEqual(out["target_price"]["dcf"], 10.79, delta=0.02)
        self.assertAlmostEqual(out["target_price"]["multiple"], 0.34, delta=0.02)
        self.assertAlmostEqual(out["target_price"]["hist"], 0.66, delta=0.02)
        self.assertAlmostEqual(out["target_price"]["evebitda_crosscheck"], 7.51, delta=0.05)
        self.assertIsNone(out["target_price"]["single"])
        self.assertEqual(out["target_price"]["range"], [0.34, 10.79])
        self.assertAlmostEqual(out["target_price"]["divergence_pct"], 30.74, delta=0.05)
        self.assertAlmostEqual(out["pb_roe_regression"]["coef"][0], -2.1619, delta=0.001)
        self.assertAlmostEqual(out["pb_roe_regression"]["coef"][1], 9.9119, delta=0.001)
        self.assertAlmostEqual(out["pb_roe_regression"]["value_norm"], -19.04, delta=0.05)
        self.assertAlmostEqual(out["reverse_dcf"]["fcf0_implied"], 11491.0, delta=50.0)
        self.assertAlmostEqual(out["reverse_dcf"]["eps_implied"], 7.11, delta=0.02)
        self.assertEqual(out["confidence"], "低")

    def test_spcx(self):
        rf, erp = _rf_erp()
        out = val_mod.compute_spcx(
            133.59, "2026-11-27",
            {"beta": 1.8203, "correlation": 0.5096, "n": 24, "freq": "1wk"},
            # 上市仅 24 周，月贝塔/2 年周贝塔无独立样本（与 5 年窗口同为这 24 周），记 None
            {"beta_monthly_5y": None, "beta_weekly_2y": None,
             "beta_yahoo": None},
            rf, erp, 1814294.3,
            {"LUNR": 3.76, "AVAV": 2.56, "IRDM": 7.49, "VSAT": 3.06, "CRWV": 8.75,
             "NBIS": 15.93, "MSFT": 10.77, "GOOGL": 6.97, "META": 6.79},
            None)
        self.assertAlmostEqual(out["sotp"]["base"]["ps"], 21.54, delta=0.02)
        self.assertAlmostEqual(out["sotp"]["optimistic"]["ps"], 27.57, delta=0.02)
        self.assertAlmostEqual(out["sotp"]["pessimistic"]["ps"], 15.66, delta=0.02)
        self.assertAlmostEqual(out["scenarios_dcf"]["base"]["ps"], 3.79, delta=0.02)
        self.assertAlmostEqual(out["scenarios_dcf"]["optimistic"]["ps"], 14.35, delta=0.02)
        self.assertAlmostEqual(out["scenarios_dcf"]["pessimistic"]["ps"], 1.00, delta=0.02)
        self.assertAlmostEqual(out["floors"]["ev_sales"]["ps"], 15.55, delta=0.02)
        self.assertAlmostEqual(out["floors"]["tangible_book"]["ps"], 8.98, delta=0.02)
        self.assertAlmostEqual(out["target_price"]["sotp"], 24.31, delta=0.02)
        self.assertAlmostEqual(out["target_price"]["evs_floor"], 17.56, delta=0.02)
        self.assertAlmostEqual(out["target_price"]["pb_floor"], 10.14, delta=0.02)
        self.assertIsNone(out["target_price"]["single"])
        self.assertEqual(out["target_price"]["range"], [17.56, 24.31])
        self.assertAlmostEqual(out["target_price"]["divergence_pct"], 0.3848, delta=0.001)
        self.assertAlmostEqual(out["reverse_sotp"]["implied_blended_ev_sales"], 55.03, delta=0.05)
        self.assertAlmostEqual(out["reverse_sotp"]["implied_si_ev_sales"], 137.29, delta=0.05)
        self.assertAlmostEqual(out["reverse_sotp"]["implied_connectivity_ev_sales"], 102.47, delta=0.05)
        self.assertAlmostEqual(out["reverse_dcf"]["g5_revenue"], 1.269, delta=0.005)
        self.assertAlmostEqual(out["reverse_dcf"]["normalized_margin"], 2.341, delta=0.005)
        self.assertEqual(out["confidence"], "低")

    def test_xe(self):
        rf, erp = _rf_erp()
        out = val_mod.compute_xe(
            8.31, "2026-11-27",
            {"beta": 2.7559, "correlation": 0.553, "n": 31, "freq": "1wk"},
            # 上市仅 31 周，月贝塔/2 年周贝塔无独立样本，记 None
            {"beta_monthly_5y": None, "beta_weekly_2y": None,
             "beta_yahoo": None},
            rf, erp, 3375.572,
            {"CCJ": 8.05, "LEU": 1.55, "UUUU": 11.47, "BWXT": 3.37},
            None)
        self.assertAlmostEqual(out["ev_sales"]["scenarios"]["base"]["ps"], 7.20, delta=0.02)
        self.assertAlmostEqual(out["ev_sales"]["scenarios"]["optimistic"]["ps"], 10.05, delta=0.02)
        self.assertAlmostEqual(out["ev_sales"]["scenarios"]["pessimistic"]["ps"], 5.14, delta=0.02)
        self.assertAlmostEqual(out["scenarios_dcf"]["base"]["ps"], -2.94, delta=0.02)
        self.assertAlmostEqual(out["scenarios_dcf"]["optimistic"]["ps"], -3.77, delta=0.02)
        self.assertAlmostEqual(out["scenarios_dcf"]["pessimistic"]["ps"], -1.68, delta=0.02)
        self.assertAlmostEqual(out["floors"]["tangible_book"]["ps"], 3.66, delta=0.02)
        self.assertAlmostEqual(out["target_price"]["evs"]["base"], 8.42, delta=0.02)
        self.assertAlmostEqual(out["target_price"]["evs"]["optimistic"], 11.75, delta=0.02)
        self.assertAlmostEqual(out["target_price"]["evs"]["pessimistic"], 6.02, delta=0.02)
        self.assertAlmostEqual(out["target_price"]["dcf"]["base"], -3.44, delta=0.02)
        self.assertIsNone(out["target_price"]["single"])
        self.assertEqual(out["target_price"]["range"], [6.02, 11.75])
        self.assertIsNone(out["target_price"]["divergence_pct"])
        self.assertEqual(out["confidence"], "极低")


class TestExecuteLogging(unittest.TestCase):
    """管线日志（2026-11-28 run 46155737052 教训）：全量重跑 19 分 50 秒被
    timeout-minutes: 20 掐掉，日志只有 3 行——旧代码只在每源完成后才 print，
    且无 flush、无 -u，Actions 非终端输出下是块缓冲，进度随进程被杀全丢。
    修复后每源开始前打 [start]、完成后打带耗时秒数的 [ok]/[failed]/[blocked]，
    每行带 UTC 时间戳并 flush。全部离线：monkeypatch 的 run 方法 + 捕获 stdout。"""

    def _capture_execute(self, pipe, sources):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = pipe.execute(sources)
        return code, buf.getvalue()

    def test_log_prints_utc_timestamp(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            fetch_all_mod.log("hello")
        self.assertRegex(buf.getvalue(),
                         r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z hello\n$")

    def test_ok_lines_have_start_and_elapsed(self):
        with tempfile.TemporaryDirectory() as tmp:
            pipe = Pipeline(tmp)
            pipe.run_price = lambda: {"NVDA": {}}
            pipe.run_consensus = lambda: {"tickers": {}}
            code, out = self._capture_execute(pipe, ["price", "consensus"])
        self.assertEqual(code, 0)
        for name in ("price", "consensus"):
            self.assertRegex(out, r"\[start\] %s" % name)
            self.assertRegex(out, r"\[ok\] %s in \d+\.\ds" % name)
            # [start] 在同源的 [ok] 之前
            self.assertLess(out.index("[start] %s" % name),
                            out.index("[ok] %s" % name))

    def test_failed_line_has_elapsed(self):
        # 真实 retry 但退避归零，否则一次失败要等 2s+4s 的真实退避。
        orig_retry = fetch_all_mod.retry
        fetch_all_mod.retry = lambda fn: orig_retry(fn, attempts=3, backoff_base=0,
                                                    sleep_fn=lambda s: None)
        try:
            with tempfile.TemporaryDirectory() as tmp:
                pipe = Pipeline(tmp)
                pipe.run_price = lambda: (_ for _ in ()).throw(RuntimeError("no network"))
                code, out = self._capture_execute(pipe, ["price"])
        finally:
            fetch_all_mod.retry = orig_retry
        self.assertEqual(code, 1)
        self.assertRegex(out, r"\[start\] price")
        self.assertRegex(out, r"\[failed\] price in \d+\.\ds: .*no network")

    def test_blocked_line_has_elapsed(self):
        with tempfile.TemporaryDirectory() as tmp:
            pipe = Pipeline(tmp)
            pipe.run_price = lambda: (_ for _ in ()).throw(
                SourceNotConfigured("fetch_financials 模块尚未就位"))
            code, out = self._capture_execute(pipe, ["price"])
        self.assertEqual(code, 1)
        self.assertEqual(pipe.status["sources"]["price"]["status"], "blocked")
        self.assertRegex(out, r"\[start\] price")
        self.assertRegex(out, r"\[blocked\] price in \d+\.\ds: .*尚未就位")


def _consensus_rec(ticker, as_of="2026-11-30", median=100.0, price=90.0):
    """共识记录桩：分布 0m 为 strong_buy 2 / buy 3 / hold 4 / sell 1 / strong_sell 0，
    upgrades_downgrades_30d latest 为 2026-11-20。"""
    return {"ticker": ticker, "as_of": as_of, "price": price,
            "target": {"mean": median + 1.0, "median": median,
                       "high": median + 10.0, "low": median - 10.0},
            "analysts": {"count": 10},
            "distribution": {"0m": {"strong_buy": 2, "buy": 3, "hold": 4,
                                    "sell": 1, "strong_sell": 0, "total": 10}},
            "upgrades_downgrades_30d": {"count": 2, "latest_record_date": "2026-11-20"}}


class TestConsensusHistory(unittest.TestCase):
    """共识历史序列（data/consensus_history.json）：run_consensus 成功后把当天
    每只票追加一行（date 取该票 as_of）；同一天重复跑更新不重复记；旧文件先读
    后追加不断链；种子行标记正确；consensus 源失败时不追加、不覆盖旧文件。
    全部离线：桩 market.fetch_consensus。"""

    def setUp(self):
        self._orig = market_mod.fetch_consensus
        self.addCleanup(self._restore)

    def _restore(self):
        market_mod.fetch_consensus = self._orig

    def _stub_consensus(self, recs):
        market_mod.fetch_consensus = lambda s, as_of=None: dict(recs[s])

    def _run_consensus(self, tmp):
        pipe = Pipeline(tmp)
        return pipe.run_consensus()

    def test_first_run_creates_history_file(self):
        # 新文件首次创建：7 只票各一行，字段按 build_consensus_history_row 口径，
        # seed 恒为 False、source 为 Yahoo。
        with tempfile.TemporaryDirectory() as tmp:
            self._stub_consensus({t: _consensus_rec(t) for t in fetch_all_mod.TICKERS})
            self._run_consensus(tmp)
            with open(os.path.join(tmp, "consensus_history.json")) as f:
                hist = json.load(f)
        self.assertEqual(sorted(hist["tickers"]), sorted(fetch_all_mod.TICKERS))
        for t in fetch_all_mod.TICKERS:
            rows = hist["tickers"][t]
            self.assertEqual(len(rows), 1)
            row = rows[0]
            self.assertEqual(row["date"], "2026-11-30")
            self.assertEqual(row["median"], 100.0)
            self.assertEqual(row["mean"], 101.0)
            self.assertEqual(row["high"], 110.0)
            self.assertEqual(row["low"], 90.0)
            self.assertEqual(row["price"], 90.0)
            self.assertEqual(row["n_analysts"], 10)
            self.assertEqual(row["buy"], 5)   # strong_buy 2 + buy 3
            self.assertEqual(row["hold"], 4)
            self.assertEqual(row["sell"], 1)  # sell 1 + strong_sell 0
            self.assertEqual(row["latest_record_date"], "2026-11-20")
            self.assertEqual(row["source"], "Yahoo")
            self.assertFalse(row["seed"])

    def test_same_day_rerun_updates_without_duplicating(self):
        # 同一天重复跑：同 date 的行更新为最新一趟（median 100→120），不产生两行。
        with tempfile.TemporaryDirectory() as tmp:
            self._stub_consensus({t: _consensus_rec(t) for t in fetch_all_mod.TICKERS})
            self._run_consensus(tmp)
            self._stub_consensus({t: _consensus_rec(t, median=120.0)
                                  for t in fetch_all_mod.TICKERS})
            self._run_consensus(tmp)
            with open(os.path.join(tmp, "consensus_history.json")) as f:
                hist = json.load(f)
        for t in fetch_all_mod.TICKERS:
            self.assertEqual(len(hist["tickers"][t]), 1)
            self.assertEqual(hist["tickers"][t][0]["median"], 120.0)
            self.assertEqual(hist["tickers"][t][0]["date"], "2026-11-30")

    def test_prev_history_preserved_and_new_date_appended(self):
        # 旧文件读后追加不断链：预置 2026-11-28 种子行（seed True），新跑
        # 2026-11-30 追加为第二行，旧行原样保留（含 seed 标记与 seed_note）。
        with tempfile.TemporaryDirectory() as tmp:
            seed = {"source": "Yahoo/yfinance",
                    "note": "seed",
                    "tickers": {t: [{"date": "2026-11-28", "median": 240.0,
                                     "mean": None, "high": None, "low": None,
                                     "price": 150.49, "n_analysts": 59,
                                     "buy": 49, "hold": 12, "sell": 2,
                                     "latest_record_date": "2026-11-12",
                                     "source": "Yahoo", "seed": True,
                                     "seed_note": "种子点，见记录"}]
                                for t in fetch_all_mod.TICKERS}}
            with open(os.path.join(tmp, "consensus_history.json"), "w") as f:
                json.dump(seed, f)
            self._stub_consensus({t: _consensus_rec(t) for t in fetch_all_mod.TICKERS})
            self._run_consensus(tmp)
            with open(os.path.join(tmp, "consensus_history.json")) as f:
                hist = json.load(f)
        for t in fetch_all_mod.TICKERS:
            rows = hist["tickers"][t]
            self.assertEqual([r["date"] for r in rows], ["2026-11-28", "2026-11-30"])
            self.assertTrue(rows[0]["seed"])
            self.assertEqual(rows[0]["seed_note"], "种子点，见记录")
            self.assertEqual(rows[0]["median"], 240.0)
            self.assertFalse(rows[1]["seed"])
            self.assertEqual(rows[1]["median"], 100.0)

    def test_missing_fields_recorded_as_null(self):
        # 取不到的字段记 null，不编数：distribution 与 upgrades_downgrades_30d
        # 整体缺失时 buy/hold/sell/latest 全为 null；target 只有 median 时其余为 null。
        with tempfile.TemporaryDirectory() as tmp:
            rec = {"ticker": "NVDA", "as_of": "2026-11-30", "price": 90.0,
                   "target": {"median": 100.0, "mean": None, "high": None, "low": None},
                   "analysts": {"count": None},
                   "distribution": None, "upgrades_downgrades_30d": None}
            self._stub_consensus({t: (rec if t == "NVDA" else _consensus_rec(t))
                                  for t in fetch_all_mod.TICKERS})
            self._run_consensus(tmp)
            with open(os.path.join(tmp, "consensus_history.json")) as f:
                hist = json.load(f)
        row = hist["tickers"]["NVDA"][0]
        self.assertEqual(row["median"], 100.0)
        self.assertIsNone(row["mean"])
        self.assertIsNone(row["high"])
        self.assertIsNone(row["low"])
        self.assertIsNone(row["n_analysts"])
        self.assertIsNone(row["buy"])
        self.assertIsNone(row["hold"])
        self.assertIsNone(row["sell"])
        self.assertIsNone(row["latest_record_date"])

    def test_consensus_failure_does_not_touch_history(self):
        # consensus 源失败时不追加、不覆盖旧历史文件：预置旧文件字节，fetch 抛错，
        # run_consensus 抛错后旧文件字节原样不动；无旧文件时也不凭空建文件。
        with tempfile.TemporaryDirectory() as tmp:
            seed_bytes = b'{"tickers": {"NVDA": [{"date": "2026-11-28", "seed": true}]}}\n'
            with open(os.path.join(tmp, "consensus_history.json"), "wb") as f:
                f.write(seed_bytes)
            market_mod.fetch_consensus = lambda s, as_of=None: (_ for _ in ()).throw(
                RuntimeError("yfinance 取不到"))
            pipe = Pipeline(tmp)
            with self.assertRaises(RuntimeError):
                pipe.run_consensus()
            with open(os.path.join(tmp, "consensus_history.json"), "rb") as f:
                self.assertEqual(f.read(), seed_bytes)
            self.assertFalse(os.path.exists(os.path.join(tmp, "consensus.json")))
        with tempfile.TemporaryDirectory() as tmp:
            market_mod.fetch_consensus = lambda s, as_of=None: (_ for _ in ()).throw(
                RuntimeError("yfinance 取不到"))
            pipe = Pipeline(tmp)
            with self.assertRaises(RuntimeError):
                pipe.run_consensus()
            self.assertFalse(os.path.exists(os.path.join(tmp, "consensus_history.json")))

    def test_committed_seed_file(self):
        # 仓库里已提交的种子文件：7 只票各一行、date 全为 2026-11-28、seed 全为 True、
        # seed_note 注明四个提交、中位数与 run #9（2026-11-28 估值日）一致。
        repo_root = os.path.dirname(HERE)
        path = os.path.join(repo_root, "data", "consensus_history.json")
        with open(path, "r", encoding="utf-8") as f:
            hist = json.load(f)
        self.assertEqual(sorted(hist["tickers"]), sorted(fetch_all_mod.TICKERS))
        expected_median = {"NVDA": 240.0, "MU": 1540.0, "INTC": 85.0, "HOOD": 120.0,
                           "SNDK": 250.0, "SPCX": 247.5, "XE": 25.0}
        for t in fetch_all_mod.TICKERS:
            rows = hist["tickers"][t]
            self.assertEqual(len(rows), 1)
            row = rows[0]
            self.assertEqual(row["date"], "2026-11-28")
            self.assertTrue(row["seed"])
            self.assertEqual(row["median"], expected_median[t])
            self.assertEqual(row["source"], "Yahoo")
            for sha in ("cdd175b", "d35e8fb", "78853de", "9d00295"):
                self.assertIn(sha, row["seed_note"])


if __name__ == "__main__":
    unittest.main()
