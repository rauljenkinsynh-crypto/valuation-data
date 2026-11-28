# -*- coding: utf-8 -*-
"""估值管线编排器：分源取数，各源独立、任一失败不阻塞其他源。

源与输出文件：
  price                 -> valuations.json 里的现价与 beta（Yahoo chart v8）
  consensus             -> data/consensus.json（yfinance）
  edgar                 -> data/financials.json + data/filings.json（companyfacts + submissions）
  fred                  -> data/rates.json 里的 fred（免 key CSV 优先，API 备选）
  damodaran             -> data/rates.json 里的 damodaran（每月更新，home.htm）
  valuations            -> data/valuations.json（三只模型重算）
  financials_edgartools -> data/financials_edgartools.json（另一路交付的模块，见下）
  ownership             -> data/ownership.json（另一路交付的模块，见下）

ownership 源：调用另一路并行交付的 fetch_ownership.fetch(tickers)，
签名 fetch_ownership(tickers=("NVDA", "MU", "INTC")) -> dict，返回
{"NVDA": {"ticker", "fetched_at", "source": "edgartools 6.4.0 / SEC EDGAR",
           "insider_trades": [{date, insider_name, title, transaction_type,
                                shares, price, value, shares_owned_after,
                                form, source_url}, ...最近记录...],
           "institutional_holdings": {as_of, n_holders, pct_held,
                                      top_holders: [{holder_name, shares, pct,
                                                     value, report_date}, ...]}}, ...}，
取不到的字段记 null；单只失败时模块返回 {"ticker": ..., "error": "...原文..."}
不抛错。模块缺失时该源记 blocked、抛错时记 failed，不阻塞其他源；集成时把文件放进 scripts/ 即可。
每周日与 edgar 一起跑。

financials_edgartools 源：调用另一路并行交付的 fetch_financials.fetch(tickers)，
签名 fetch_financials(tickers=("NVDA", "MU", "INTC")) -> dict，返回
{"NVDA": {"ticker", "fetched_at", "source": "edgartools 6.4.0 / SEC EDGAR",
           "annual": [{fiscal_year_end, revenue, gross_profit, operating_income,
                       net_income, ocf, capex, fcf, cash, debt, shares_diluted,
                       gross_margin, operating_margin, net_margin, revenue_yoy}...5年],
           "quarterly": [...最近季度...]}, ...}，
金额统一百万美元、利润率为小数、缺失记 null。
模块缺失或抛错时该源记 failed、不阻塞其他源；集成时把文件放进 scripts/ 即可。

失败处理：
- 每源独立 try/except + 最多 3 次重试（指数退避 2s/4s/8s），不无限循环。
- 某源失败时保留上一次好的文件（不覆写），status.json 里标 stale=true。
- 退出码：0 = 本次尝试的源全部成功；2 = 部分成功；1 = 全部失败（未配置的源不计入）。

只用 Python 标准库 + yfinance（yfinance 由 workflow pip 安装；缺库时 consensus 与
同业倍数源记 failed，不阻塞其他源）。
"""
import argparse
import datetime
import importlib
import json
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import sec_edgar as edgar_mod
import market as market_mod
import rates as rates_mod
import valuations as val_mod
from assumptions import (CIK, ERP_LAST_GOOD, INTC, MU, NVDA, RF_LAST_GOOD,
                         TICKERS)

ALL_SOURCES = ("price", "consensus", "edgar", "fred", "damodaran",
               "valuations", "financials_edgartools", "ownership")
MAX_ATTEMPTS = 3
BACKOFF_BASE_S = 2.0

# 同业取数清单（yfinance 代码）
NVDA_PEER_SYMBOLS = ("AMD", "AVGO", "TSM", "MU")
NVDA_EVEB_PEER_SYMBOLS = ("AMD", "AVGO", "MU")  # TSM 的 EV/EBITDA 不可用，见 assumptions
MU_PEER_NAMES = ("Samsung", "Hynix", "WDC", "STX", "SNDK")
MU_PEER_TICKERS = {"Samsung": "005930.KS", "Hynix": "000660.KS", "WDC": "WDC",
                   "STX": "STX", "SNDK": "SNDK"}
INTC_PEER_SYMBOLS = ("QCOM", "GFS", "MU", "AMD", "AVGO", "NVDA")


def utcnow_iso():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class SourceNotConfigured(Exception):
    """源未配置（依赖模块尚未就位，如 fetch_financials / fetch_ownership 未交付）：
    记 blocked，不重试、不计入退出码统计。"""


def retry(fn, attempts=MAX_ATTEMPTS, backoff_base=BACKOFF_BASE_S,
          sleep_fn=time.sleep):
    """单源重试：最多 attempts 次，指数退避。返回 (ok, value_or_error_str)。"""
    last_err = None
    for i in range(attempts):
        try:
            return True, fn()
        except SourceNotConfigured:
            raise
        except Exception as exc:  # noqa: BLE001 - 重试要吞掉一切可重试异常
            last_err = repr(exc)[:300]
            if i < attempts - 1:
                sleep_fn(backoff_base * (2 ** i))
    return False, last_err


def load_json(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def write_json_atomic(path, data):
    """原子写：先写临时文件再替换，失败不留半截文件。"""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, path)


class Pipeline:
    def __init__(self, out_dir, as_of=None):
        self.out_dir = out_dir
        self.as_of = as_of  # YYYY-MM-DD 或 None（最新）
        os.makedirs(out_dir, exist_ok=True)
        self.prev = {}
        for name in ("valuations", "consensus", "financials", "filings",
                     "rates", "financials_edgartools", "status"):
            self.prev[name] = load_json(os.path.join(out_dir, name + ".json"))
        self.status = {"fetched_at": utcnow_iso(),
                       "valuation_date": as_of,
                       "sources": {}, "review_needed": []}
        self.run = {}  # 本次跑出的各源数据（供 valuations 源复用）

    # ---------------- status 工具 ----------------
    def mark(self, source, status, error=None, extra=None):
        entry = {"status": status, "error": error, "fetched_at": utcnow_iso()}
        prev_entry = (self.prev.get("status") or {}).get("sources", {}).get(source, {})
        if status == "ok":
            entry["last_ok"] = utcnow_iso()
            entry["stale"] = False
        else:
            entry["last_ok"] = prev_entry.get("last_ok")
            # 有上一次好文件可 fallback 时标 stale
            prev_file = {"price": None, "consensus": "consensus.json",
                         "edgar": "financials.json", "fred": "rates.json",
                         "damodaran": "rates.json", "valuations": "valuations.json",
                         "financials_edgartools": "financials_edgartools.json",
                         "ownership": "ownership.json"}.get(source)
            entry["stale"] = bool(prev_file and self.prev.get(prev_file[:-5]) is not None)
        if extra:
            entry.update(extra)
        self.status["sources"][source] = entry

    def _out(self, name):
        return os.path.join(self.out_dir, name)

    # ---------------- 各源 ----------------
    def run_price(self):
        """现价 + beta（5 年周/月、2 年周）+ 财年年末收盘价。"""
        out = {}
        for t in TICKERS:
            px = market_mod.fetch_price(t, as_of=self.as_of)
            beta_w = market_mod.fetch_beta(t, as_of=self.as_of, freq="1wk", rng="5y")
            beta_m = market_mod.fetch_beta(t, as_of=self.as_of, freq="1mo", rng="5y")
            beta_2y = market_mod.fetch_beta(t, as_of=self.as_of, freq="1wk", rng="2y")
            out[t] = {"price": px, "beta_weekly_5y": beta_w,
                      "beta_monthly_5y": beta_m, "beta_weekly_2y": beta_2y}
        # 财年年末收盘价（NVDA/MU 历史市盈率用；取不到的日期记 None）
        for t, dates in (("NVDA", sorted(NVDA["pe_hist_year_end_price"])),
                         ("MU", sorted(MU["pe_hist_year_end_price"]))):
            try:
                out[t]["year_end_prices"] = market_mod.fetch_year_end_prices(t, dates)
            except Exception as exc:  # noqa: BLE001 - 年末价失败只记，不阻塞现价
                out[t]["year_end_prices"] = {d: None for d in dates}
                out[t]["year_end_prices_error"] = repr(exc)[:200]
        self.run["price"] = out
        return out

    def run_consensus(self):
        out = {"fetched_at": utcnow_iso(),
               "source": "Yahoo/yfinance（info / recommendations / upgrades_downgrades）",
               "note": ("共识只用 Yahoo/yfinance，不用 Parallel；TipRanks/MarketBeat/Zacks 不进管线。"
                        "评级分布合计与 numberOfAnalystOpinions 口径可能不一致，原样并列，不调和。"),
               "tickers": {}}
        for t in TICKERS:
            out["tickers"][t] = market_mod.fetch_consensus(t, as_of=self.as_of)
        write_json_atomic(self._out("consensus.json"), out)
        self.run["consensus"] = out
        return out

    def run_edgar(self):
        financials = {"fetched_at": utcnow_iso(),
                      "source": ("SEC EDGAR companyfacts（回退映射表见 scripts/assumptions.py，"
                                 "probe-report-20261127.md 第 1 节）；金额统一百万美元，利润率为小数，缺失为 null"),
                      "tickers": {}}
        filings = {"fetched_at": utcnow_iso(),
                   "source": "SEC EDGAR submissions 接口（data.sec.gov/submissions）",
                   "tickers": {}}
        for t in TICKERS:
            facts = edgar_mod.fetch_companyfacts(t)
            financials["tickers"][t] = edgar_mod.build_financials(t, facts)
            subs = edgar_mod.fetch_submissions(t)
            filings["tickers"][t] = edgar_mod.latest_filings(t, subs)
        write_json_atomic(self._out("financials.json"), financials)
        write_json_atomic(self._out("filings.json"), filings)
        self.run["financials"] = financials
        self.run["filings"] = filings
        self._check_review_needed(filings)
        return financials

    def _check_review_needed(self, filings):
        """新 10-K/10-Q 提交时提醒复核 assumptions.py 里的配置数。"""
        checks = [
            ("NVDA", "latest_10q", NVDA["review_trigger_latest_10q_filing_date"],
             "NVDA 的 8-K 口径数（Q3 FY2027 净现金 65,360 百万美元、FY2027E）须用新 10-Q 复核"),
            ("MU", "latest_10k", MU["review_trigger_latest_10k_filing_date"],
             "MU 的净现金快照（FY2026 末 68,274 百万美元）须用新 10-K 复核"),
            ("INTC", "latest_10q", INTC["review_trigger_latest_10q_filing_date"],
             "INTC 分部数据（CCPG/DCAI/IFS，TTM 至 2026-09-26）须用新 10-Q 复核"),
            ("INTC", "latest_10k", INTC["review_trigger_latest_10k_filing_date"],
             "INTC 分部数据（FY2025）须用新 10-K 复核"),
        ]
        for ticker, key, trigger_date, msg in checks:
            got = (filings["tickers"].get(ticker) or {}).get(key) or {}
            if got.get("filing_date") and got["filing_date"] > trigger_date:
                self.status["review_needed"].append(
                    {"ticker": ticker, "filing": key,
                     "filing_date": got["filing_date"], "trigger_date": trigger_date,
                     "message": msg})

    def run_fred(self):
        res = rates_mod.fetch_fred()
        rates = self.run.get("rates") or (self.prev.get("rates") or {})
        rates = dict(rates)
        rates["fetched_at"] = utcnow_iso()
        rates["fred"] = {"value": res["value"], "date": res["date"],
                         "route": res["route"], "source": res["source"]}
        write_json_atomic(self._out("rates.json"), rates)
        self.run["rates"] = rates
        return rates["fred"]

    def run_damodaran(self):
        res = rates_mod.fetch_damodaran()
        rates = self.run.get("rates") or (self.prev.get("rates") or {})
        rates = dict(rates)
        rates["fetched_at"] = utcnow_iso()
        rates["damodaran"] = {"value": res["value"], "date": res["date"],
                              "raw_date": res["raw_date"], "source": res["source"]}
        write_json_atomic(self._out("rates.json"), rates)
        self.run["rates"] = rates
        return rates["damodaran"]

    def run_financials_edgartools(self):
        """调用另一路交付的 fetch_financials.fetch(tickers)；模块缺失或抛错记 failed。"""
        try:
            mod = importlib.import_module("fetch_financials")
        except ImportError as exc:
            raise SourceNotConfigured("fetch_financials 模块尚未就位（另一路并行交付中）：%s" % exc)
        data = mod.fetch(tickers=TICKERS)
        if not isinstance(data, dict):
            raise ValueError("fetch_financials.fetch 返回的不是 dict")
        tickers = {}
        for t in TICKERS:
            rec = data.get(t)
            if rec is None:
                tickers[t] = {"ticker": t, "fetched_at": utcnow_iso(),
                              "source": "edgartools 6.4.0 / SEC EDGAR",
                              "annual": None, "quarterly": None,
                              "error": "fetch_financials.fetch 未返回 %s 的记录" % t}
                continue
            if not isinstance(rec, dict):
                raise ValueError("fetch_financials.fetch 返回的 %s 不是 dict" % t)
            if "error" in rec:
                # 单只失败：原样保留 error 记录，不拖垮其他只（与 ownership 源一致）。
                rec = dict(rec)
                rec.setdefault("ticker", t)
                rec.setdefault("fetched_at", utcnow_iso())
                rec.setdefault("source", "edgartools 6.4.0 / SEC EDGAR")
                tickers[t] = rec
                continue
            if "annual" not in rec or "quarterly" not in rec:
                raise ValueError("fetch_financials.fetch 返回的 %s 缺 annual/quarterly" % t)
            tickers[t] = rec
        out = {"fetched_at": utcnow_iso(),
               "source": "edgartools 6.4.0 / SEC EDGAR（fetch_financials.fetch）",
               "tickers": tickers}
        write_json_atomic(self._out("financials_edgartools.json"), out)
        self.run["financials_edgartools"] = out
        return out

    def run_ownership(self):
        """调用另一路交付的 fetch_ownership.fetch(tickers)；模块缺失或抛错记 failed。

        单只失败时模块返回 {"ticker": ..., "error": "...原文..."} 不抛错，
        本函数原样保留该记录（补上 fetched_at 与 source）；模块整只缺失某票时
        同样记一条 per-ticker error，不让单只缺失拖垮整源。
        """
        try:
            mod = importlib.import_module("fetch_ownership")
        except ImportError as exc:
            raise SourceNotConfigured("fetch_ownership 模块尚未就位（另一路并行交付中）：%s" % exc)
        data = mod.fetch(tickers=TICKERS)
        if not isinstance(data, dict):
            raise ValueError("fetch_ownership.fetch 返回的不是 dict")
        tickers = {}
        for t in TICKERS:
            rec = data.get(t)
            if rec is None:
                tickers[t] = {"ticker": t, "fetched_at": utcnow_iso(),
                              "source": "edgartools 6.4.0 / SEC EDGAR",
                              "insider_trades": None, "institutional_holdings": None,
                              "error": "fetch_ownership.fetch 未返回 %s 的记录" % t}
                continue
            if not isinstance(rec, dict):
                raise ValueError("fetch_ownership.fetch 返回的 %s 不是 dict" % t)
            rec = dict(rec)
            rec.setdefault("ticker", t)
            rec.setdefault("fetched_at", utcnow_iso())
            rec.setdefault("source", "edgartools 6.4.0 / SEC EDGAR")
            tickers[t] = rec
        out = {"fetched_at": utcnow_iso(),
               "source": "edgartools 6.4.0 / SEC EDGAR（fetch_ownership.fetch）",
               "tickers": tickers}
        write_json_atomic(self._out("ownership.json"), out)
        self.run["ownership"] = out
        return out

    # ---------------- valuations 输入拼装 ----------------
    def _last_good_rf_erp(self):
        """Rf/ERP：本次 rates → 上次 rates.json → 上次 valuations.json → assumptions  pinned 值。"""
        rates = self.run.get("rates") or (self.prev.get("rates") or {})
        prev_val = (self.prev.get("valuations") or {}).get("tickers", {})
        rf = erp = None
        rf_stale = erp_stale = False
        if rates.get("fred"):
            rf = {"value": rates["fred"]["value"], "date": rates["fred"]["date"],
                  "source": rates["fred"]["source"], "stale": False}
        elif prev_val.get("NVDA", {}).get("rf"):
            rf = dict(prev_val["NVDA"]["rf"])
            rf["stale"] = True
        else:
            rf = {"value": RF_LAST_GOOD["value"], "date": RF_LAST_GOOD["as_of"],
                  "source": RF_LAST_GOOD["source"], "stale": True, "fallback": "pinned"}
        if rates.get("damodaran"):
            erp = {"value": rates["damodaran"]["value"], "date": rates["damodaran"]["date"],
                   "source": rates["damodaran"]["source"], "stale": False}
        elif prev_val.get("NVDA", {}).get("erp"):
            erp = dict(prev_val["NVDA"]["erp"])
            erp["stale"] = True
        else:
            erp = {"value": ERP_LAST_GOOD["value"], "date": ERP_LAST_GOOD["as_of"],
                   "source": ERP_LAST_GOOD["source"], "stale": True, "fallback": "pinned"}
        return rf, erp

    def _price_beta(self, ticker):
        """现价/beta：本次 price 源 → 上次 valuations.json（标 stale）。"""
        if "price" in self.run:
            p = self.run["price"][ticker]
            return p, False
        prev_val = (self.prev.get("valuations") or {}).get("tickers", {}).get(ticker)
        if prev_val is None:
            raise ValueError("%s 无现价：本次 price 源未跑且无上次 valuations.json" % ticker)
        price = {"price": prev_val["price"], "date": prev_val["price_date"],
                 "previous_close": None,
                 "source": "上一次 valuations.json（stale）"}
        beta_w = prev_val["beta"]
        beta_m = prev_val.get("beta_monthly_5y") or prev_val.get("beta_crosscheck", {}).get("beta_monthly_5y")
        beta_2y = prev_val.get("beta_crosscheck", {}).get("beta_weekly_2y")
        return {"price": price, "beta_weekly_5y": beta_w, "beta_monthly_5y": beta_m,
                "beta_weekly_2y": beta_2y,
                "year_end_prices": None}, True

    def _market_cap_m(self, ticker, price):
        cons = self.run.get("consensus") or (self.prev.get("consensus") or {})
        tick = (cons.get("tickers") or {}).get(ticker) or {}
        mc = tick.get("market_cap_usd")
        if mc:
            return mc / 1e6, "Yahoo/yfinance marketCap"
        shares_out = {"NVDA": 24100.0, "MU": 1131.4, "INTC": 5315.0}[ticker]
        return price * shares_out, "现价 × 流通股（yfinance marketCap 取不到时的后备）"

    def _peer_values(self, symbols, field, last_good, prev_values=None):
        """同业倍数：live yfinance → 上次 valuations.json → assumptions 上一期好值（标 stale）。"""
        live = {}
        try:
            live = market_mod.fetch_peer_info(symbols)
        except Exception:
            live = {}
        out, stale_any = {}, False
        for sym in symbols:
            v = (live.get(sym) or {}).get(field) if isinstance(live.get(sym), dict) else None
            src = "yfinance info（live）"
            stale = False
            if v is None:
                if isinstance(prev_values, dict) and prev_values.get(sym) is not None:
                    v = prev_values[sym]
                    src = "上一次 valuations.json（stale）"
                    stale = True
                elif last_good.get(sym) is not None:
                    v = last_good[sym]
                    src = "上一期好值 assumptions.py（stale，2026-11-27）"
                    stale = True
            out[sym] = v
            if stale:
                stale_any = True
            out[sym + "__source"] = src
        return out, stale_any

    def run_valuations(self):
        financials = self.run.get("financials") or (self.prev.get("financials") or {})
        if not financials.get("tickers"):
            raise ValueError("无 financials 数据：本次 edgar 源未跑且无上次 financials.json")
        rf, erp = self._last_good_rf_erp()
        out = {"fetched_at": utcnow_iso(),
               "valuation_date": None,
               "source": "本仓库 scripts/valuations.py（三只试点模型移植）；实时输入为现价与 beta，其余假设见 scripts/assumptions.py",
               "inputs": {"rf": rf, "erp": erp},
               "tickers": {}}
        stale_inputs = []
        if rf.get("stale"):
            stale_inputs.append("rf")
        if erp.get("stale"):
            stale_inputs.append("erp")

        # NVDA
        pb, pb_stale = self._price_beta("NVDA")
        if pb_stale:
            stale_inputs.append("NVDA price/beta")
        mc, _mcsrc = self._market_cap_m("NVDA", pb["price"]["price"])
        prev_nvda = (self.prev.get("valuations") or {}).get("tickers", {}).get("NVDA", {})
        fwdpe, fwdpe_stale = self._peer_values(
            NVDA_PEER_SYMBOLS, "forward_pe", NVDA["peers_fwdpe_last_good"],
            prev_values=(prev_nvda.get("peers") or {}).get("forward_pe"))
        evebitda, eveb_stale = self._peer_values(
            NVDA_EVEB_PEER_SYMBOLS, "ev_ebitda", NVDA["peers_evebitda_last_good"],
            prev_values=(prev_nvda.get("peers") or {}).get("ev_ebitda"))
        if fwdpe_stale or eveb_stale:
            stale_inputs.append("NVDA peers")
        yep = (pb.get("year_end_prices") or
               {d: {"price": p} for d, p in NVDA["pe_hist_year_end_price"].items()})
        cons = (self.run.get("consensus") or self.prev.get("consensus") or {}).get("tickers", {})
        beta_meta = {"beta_monthly_5y": pb["beta_monthly_5y"],
                     "beta_weekly_2y": pb["beta_weekly_2y"],
                     "beta_yahoo": (cons.get("NVDA") or {}).get("beta_yahoo")}
        out["tickers"]["NVDA"] = val_mod.compute_nvda(
            pb["price"]["price"], pb["price"]["date"], pb["beta_weekly_5y"], beta_meta,
            rf, erp, mc, {k: v for k, v in fwdpe.items() if not k.endswith("__source")},
            {k: v for k, v in evebitda.items() if not k.endswith("__source")},
            financials["tickers"]["NVDA"], yep,
            trailing_eps=(cons.get("NVDA") or {}).get("trailing_eps"))
        out["valuation_date"] = pb["price"]["date"]

        # MU
        pb, pb_stale = self._price_beta("MU")
        if pb_stale:
            stale_inputs.append("MU price/beta")
        mc, _mcsrc = self._market_cap_m("MU", pb["price"]["price"])
        # MU 同业：live yfinance → 上一期好值（assumptions.py，2026-11-27）
        mu_peers_live = {}
        try:
            raw = market_mod.fetch_peer_info(
                [MU_PEER_TICKERS[n] for n in MU_PEER_NAMES] + ["MU"])
        except Exception:
            raw = {}
        for name in MU_PEER_NAMES:
            lg = MU["peers_last_good"][name]
            r = raw.get(MU_PEER_TICKERS[name]) or {}
            cur = {}
            for field, lg_key in (("forward_pe", "fwdPE"), ("trail_pe", "trailPE"),
                                  ("ev_ebitda", "ev_ebitda"), ("pb", "pb"), ("roe", "roe")):
                v = r.get(field)
                if v is None and lg.get(lg_key) is not None:
                    v = lg[lg_key]
                    cur["stale_" + field] = True
                cur[field] = v
            cur["fetched"] = bool(r.get("fetched"))
            mu_peers_live[name] = cur
        mu_roe = (raw.get("MU") or {}).get("roe")
        mu_peers_live["MU"] = {"roe": mu_roe if mu_roe is not None else 0.8826,
                               "forward_pe": (raw.get("MU") or {}).get("forward_pe")}
        yep_mu = (pb.get("year_end_prices") or
                  {d: {"price": p} for d, p in MU["pe_hist_year_end_price"].items()})
        beta_meta_mu = {"beta_monthly_5y": pb["beta_monthly_5y"],
                        "beta_weekly_2y": pb["beta_weekly_2y"],
                        "beta_yahoo": (cons.get("MU") or {}).get("beta_yahoo")}
        out["tickers"]["MU"] = val_mod.compute_mu(
            pb["price"]["price"], pb["price"]["date"], pb["beta_weekly_5y"],
            pb["beta_monthly_5y"], beta_meta_mu, rf, erp, mc,
            mu_peers_live, financials["tickers"]["MU"], yep_mu)

        # INTC
        pb, pb_stale = self._price_beta("INTC")
        if pb_stale:
            stale_inputs.append("INTC price/beta")
        mc, _mcsrc = self._market_cap_m("INTC", pb["price"]["price"])
        gfs_live = {}
        try:
            gfs_live = market_mod.fetch_peer_info(["GFS"])
        except Exception:
            gfs_live = {}
        gfs_evs = (gfs_live.get("GFS") or {}).get("ev_sales")
        if gfs_evs is None:
            gfs_evs = INTC["sotp"]["gfs_evs_last_good"]
            stale_inputs.append("INTC GFS EV/Sales（上一期好值）")
        beta_meta_intc = {"beta_monthly_5y": pb["beta_monthly_5y"],
                          "beta_weekly_2y": pb["beta_weekly_2y"],
                          "beta_yahoo": (cons.get("INTC") or {}).get("beta_yahoo")}
        out["tickers"]["INTC"] = val_mod.compute_intc(
            pb["price"]["price"], pb["price"]["date"], pb["beta_weekly_5y"],
            beta_meta_intc, rf, erp, mc, gfs_evs, financials["tickers"]["INTC"])

        out["stale_inputs"] = sorted(set(stale_inputs))
        write_json_atomic(self._out("valuations.json"), out)
        self.run["valuations"] = out
        return out

    # ---------------- 主流程 ----------------
    def execute(self, sources):
        runners = {
            "price": self.run_price,
            "consensus": self.run_consensus,
            "edgar": self.run_edgar,
            "fred": self.run_fred,
            "damodaran": self.run_damodaran,
            "valuations": self.run_valuations,
            "financials_edgartools": self.run_financials_edgartools,
            "ownership": self.run_ownership,
        }
        attempted = failed = 0
        for name in sources:
            if name not in runners:
                print("未知源：%s，跳过" % name)
                continue
            try:
                ok, res = retry(runners[name])
            except SourceNotConfigured as exc:
                # 未配置的源记 blocked，不计入退出码统计、不重试
                self.mark(name, "blocked", error=str(exc))
                print("[blocked] %s: %s" % (name, exc))
                continue
            attempted += 1
            if ok:
                extra = None
                if name == "valuations" and isinstance(res, dict) and res.get("stale_inputs"):
                    extra = {"stale_inputs": res["stale_inputs"]}
                self.mark(name, "ok", extra=extra)
                print("[ok] %s" % name)
            else:
                failed += 1
                self.mark(name, "failed", error=res)
                print("[failed] %s: %s" % (name, res))
        # 未跑的源沿用上次 status 的条目（状态、last_ok、fetched_at 原样保留），
        # 否则每日只跑 price/consensus 的定时趟会把其他源从 status.json 里抹掉，
        # 空间会误判它们缺失。review_needed 同理沿用。
        prev_sources = (self.prev.get("status") or {}).get("sources", {})
        for name, entry in prev_sources.items():
            if name not in self.status["sources"]:
                self.status["sources"][name] = entry
        if not self.status["review_needed"]:
            self.status["review_needed"] = (self.prev.get("status") or {}).get("review_needed", [])
        write_json_atomic(self._out("status.json"), self.status)
        if attempted == 0:
            return 1
        if failed == 0:
            return 0
        if failed == attempted:
            return 1
        return 2


def parse_args(argv=None):
    p = argparse.ArgumentParser(description="估值管线：分源取数（见 README.md）")
    p.add_argument("--only", default="all",
                   help="只跑部分源，逗号分隔，如 price,consensus；默认 all")
    p.add_argument("--out-dir", default=None, help="输出目录，默认 <仓库根目录>/data")
    p.add_argument("--as-of", default=None,
                   help="估值日 YYYY-MM-DD：现价与 beta 取该日及之前的数据；默认最新")
    return p.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    out_dir = args.out_dir or os.path.join(repo_root, "data")
    if args.only.strip() == "all":
        sources = list(ALL_SOURCES)
    else:
        sources = [s.strip() for s in args.only.split(",") if s.strip()]
    pipe = Pipeline(out_dir, as_of=args.as_of)
    code = pipe.execute(sources)
    print("exit code: %d" % code)
    return code


if __name__ == "__main__":
    sys.exit(main())
