# -*- coding: utf-8 -*-
"""估值管线编排器：分源取数，各源独立、任一失败不阻塞其他源。

源与输出文件：
  price                 -> valuations.json 里的现价与 beta（Yahoo chart v8）
  consensus             -> data/consensus.json（yfinance）
  consensus_history     -> data/consensus_history.json（共识历史序列：run_consensus
                           每次成功后把当天每只票追加一行，同日重复跑更新不重复记；
                           种子点见文件内 seed_note，不编历史数据）
  edgar                 -> data/financials.json + data/filings.json（companyfacts + submissions）
  fred                  -> data/rates.json 里的 fred（免 key CSV 优先，API 备选）
  damodaran             -> data/rates.json 里的 damodaran（每月更新，home.htm）
  valuations            -> data/valuations.json（七只模型重算）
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
from assumptions import (CIK, ERP_LAST_GOOD, HOOD, INTC, MU, NVDA, RF_LAST_GOOD,
                         SNDK, SPCX, TICKERS, XE)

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
HOOD_PEER_SYMBOLS = ("SCHW", "IBKR", "COIN", "SOFI", "MS", "GS")
SNDK_PEER_NAMES = ("Samsung", "Hynix", "WDC", "STX", "MU")
SNDK_PEER_TICKERS = {"Samsung": "005930.KS", "Hynix": "000660.KS", "WDC": "WDC",
                     "STX": "STX", "MU": "MU"}
SPCX_PEER_SYMBOLS = ("LUNR", "AVAV", "IRDM", "VSAT", "CRWV", "NBIS",
                     "MSFT", "GOOGL", "META")
XE_PEER_SYMBOLS = ("CCJ", "LEU", "UUUU", "BWXT")

# 行业 beta 回退档用的同业清单（market.fetch_beta 的 peer_symbols 参数）：
# 每只票的同业代码与 valuations 同业取数口径一致（MU/SNDK 用代码值）。
TICKER_PEER_SYMBOLS = {
    "NVDA": NVDA_PEER_SYMBOLS,
    "MU": tuple(MU_PEER_TICKERS.values()),
    "INTC": INTC_PEER_SYMBOLS,
    "HOOD": HOOD_PEER_SYMBOLS,
    "SNDK": tuple(SNDK_PEER_TICKERS.values()),
    "SPCX": SPCX_PEER_SYMBOLS,
    "XE": XE_PEER_SYMBOLS,
}


def utcnow_iso():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def log(msg):
    """带 UTC 时间戳的行日志，立即 flush。

    背景：2026-11-28 全量重跑 run 46155737052 在 19 分 50 秒时被工作流
    timeout-minutes: 20 掐掉，日志只有 3 行——旧代码只在每源完成后才 print，
    且无 flush、无 -u，Actions 非终端输出下是块缓冲，进度随进程被杀全丢。
    此后每源开始前打 [start]、完成后打带耗时的 [ok]/[failed]/[blocked]，
    每行都 flush，main() 里另开行缓冲，双保险。
    """
    print("%s %s" % (utcnow_iso(), msg), flush=True)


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


def build_consensus_history_row(ticker, rec):
    """consensus.json 里一只票的记录 → 历史序列里的一行（一天一行）。

    buy = strong_buy + buy，sell = sell + strong_sell（当期 0m 分布）；
    某一项取不到时按其余可取项加总，两项都取不到才记 null，不编数。
    distribution / upgrades_downgrades_30d 整体缺失时相关字段记 null。
    seed 恒为 False：种子行只由建种子的脚本写，不由日常追加产生。
    """
    rec = rec or {}
    target = rec.get("target") or {}
    dist = (rec.get("distribution") or {}).get("0m") or {}
    ud = rec.get("upgrades_downgrades_30d") or {}

    def _sum_or_none(*keys):
        vals = [dist.get(k) for k in keys]
        vals = [v for v in vals if v is not None]
        return sum(vals) if vals else None

    return {
        "date": rec.get("as_of"),
        "median": target.get("median"),
        "mean": target.get("mean"),
        "high": target.get("high"),
        "low": target.get("low"),
        "price": rec.get("price"),
        "n_analysts": (rec.get("analysts") or {}).get("count"),
        "buy": _sum_or_none("strong_buy", "buy"),
        "hold": dist.get("hold"),
        "sell": _sum_or_none("sell", "strong_sell"),
        "latest_record_date": ud.get("latest_record_date"),
        "source": "Yahoo",
        "seed": False,
    }


class Pipeline:
    def __init__(self, out_dir, as_of=None):
        self.out_dir = out_dir
        self.as_of = as_of  # YYYY-MM-DD 或 None（最新）
        os.makedirs(out_dir, exist_ok=True)
        self.prev = {}
        for name in ("valuations", "consensus", "consensus_history", "financials",
                     "filings", "rates", "financials_edgartools", "status"):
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
        """现价 + beta：价格与 beta 彻底拆开，单只隔离。

        每只票的价格单独 try/except 取，三个 beta 各自单独 try/except 取：
        beta 全失败也不影响该只的价格落盘，更不杀整源（run #6 教训：任一只票
        beta 失败即整源失败，retry 整源重跑又把 7 只票 × 4 次取数烧了 3 遍，
        price 源烧了 34 分钟）。失败的调用记该只的 error 记录（写清哪个调用、
        什么错），其余票照常产出。beta 本身另有五档回退链（见 market.fetch_beta），
        五档都取不到该档才记 None。
        """
        out = {}
        for t in TICKERS:
            rec = {}
            try:
                rec["price"] = market_mod.fetch_price(t, as_of=self.as_of)
            except Exception as exc:  # noqa: BLE001 - 单只价格失败只记，不阻塞
                rec["price"] = None
                rec["price_error"] = "fetch_price：%s" % repr(exc)[:300]
            for key, kwargs in (("beta_weekly_5y", {"freq": "1wk", "rng": "5y"}),
                                ("beta_monthly_5y", {"freq": "1mo", "rng": "5y"}),
                                ("beta_weekly_2y", {"freq": "1wk", "rng": "2y"})):
                try:
                    rec[key] = market_mod.fetch_beta(
                        t, as_of=self.as_of,
                        peer_symbols=TICKER_PEER_SYMBOLS.get(t), **kwargs)
                except Exception as exc:  # noqa: BLE001 - 单只 beta 失败只记，不阻塞
                    rec[key] = None
                    rec[key + "_error"] = "fetch_beta(%s)：%s" % (
                        ", ".join("%s=%s" % kv for kv in sorted(kwargs.items())),
                        repr(exc)[:300])
            out[t] = rec
        # 财年年末收盘价（NVDA/MU/HOOD 历史市盈率用；取不到的日期记 None）
        for t, dates in (("NVDA", sorted(NVDA["pe_hist_year_end_price"])),
                         ("MU", sorted(MU["pe_hist_year_end_price"])),
                         ("HOOD", sorted(HOOD["pe_hist_year_end_price"]))):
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
            rec = market_mod.fetch_consensus(t, as_of=self.as_of)
            # 同一趟一个现价：valuations 用 run_price 的现价，共识的 info 现价只作
            # 后备——run #8 教训：consensus 取 85.36、valuations 取 94.39，同一趟
            # 两个现价（SNDK 拆股后 chart 日线断档）。run_price 未跑或该只取不到
            # 时保留共识自己的 info 现价。
            p = (self.run.get("price") or {}).get(t) or {}
            pr = p.get("price") or {}
            if pr.get("price") is not None:
                rec["price"] = pr["price"]
                rec["price_source"] = "run_price（与 valuations 同一现价：%s，%s）" % (
                    pr.get("source"), pr.get("date"))
            out["tickers"][t] = rec
        write_json_atomic(self._out("consensus.json"), out)
        self.run["consensus"] = out
        self.append_consensus_history(out)
        return out

    def append_consensus_history(self, consensus_out):
        """把本次共识追加进 data/consensus_history.json（一天一行）。

        旧文件先读（__init__ 已进 self.prev）后追加，不断链；无旧文件或旧文件
        损坏时从空序列起步（损坏不抛错、不丢本次行）。同一天重复跑时同 date 的
        行更新为最新一趟，不产生两行；无 as_of 的票跳过（不编日期）。
        只在 run_consensus 成功写盘后调用：consensus 源失败时本函数不跑，
        旧历史文件原样不动。
        """
        prev_hist = self.prev.get("consensus_history")
        if isinstance(prev_hist, dict) and isinstance(prev_hist.get("tickers"), dict):
            hist = {"source": prev_hist.get("source") or
                    "Yahoo/yfinance（info / recommendations / upgrades_downgrades）",
                    "note": prev_hist.get("note") or
                    "共识历史序列：每只票每天一行，date 取该票 consensus as_of。",
                    "tickers": {t: [dict(r) for r in rows if isinstance(r, dict)]
                                for t, rows in prev_hist["tickers"].items()
                                if isinstance(rows, list)}}
            if prev_hist.get("seed_note"):
                hist["seed_note"] = prev_hist["seed_note"]
        else:
            hist = {"source": "Yahoo/yfinance（info / recommendations / upgrades_downgrades）",
                    "note": "共识历史序列：每只票每天一行，date 取该票 consensus as_of。",
                    "tickers": {}}
        for t in TICKERS:
            rec = (consensus_out.get("tickers") or {}).get(t)
            if not isinstance(rec, dict):
                continue
            row = build_consensus_history_row(t, rec)
            if row["date"] is None:
                continue
            rows = hist["tickers"].setdefault(t, [])
            for i, old in enumerate(rows):
                if old.get("date") == row["date"]:
                    rows[i] = row
                    break
            else:
                rows.append(row)
            rows.sort(key=lambda r: r.get("date") or "")
        write_json_atomic(self._out("consensus_history.json"), hist)
        self.run["consensus_history"] = hist
        return hist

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
            ("HOOD", "latest_10q", HOOD["review_trigger_latest_10q_filing_date"],
             "HOOD 的净现金快照（2026-09-30，3,169 百万美元）与 FY2026E 的 Q4 估算须用新 10-Q 复核"),
            ("SNDK", "latest_10k", SNDK["review_trigger_latest_10k_filing_date"],
             "SNDK 的净现金快照（FY2026 末 6,539 百万美元）与周期均值须用新 10-K 复核"),
            ("SPCX", "latest_10q", SPCX["review_trigger_latest_10q_filing_date"],
             "SPCX 分部数据与净现金（TTM 至 2026-09-30）须用新 10-Q 复核；首份 10-K（FY2026）提交后年报数改用 10-K"),
            ("XE", "latest_10q", XE["review_trigger_latest_10q_filing_date"],
             "XE 的股数（A+B 合计）与净现金（2026-09-30）须用新 10-Q 复核；首份 10-K（FY2026）提交后年报数改用 10-K"),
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
        """Rf/ERP：本次 rates → 上次 rates.json → 上次 valuations.json → assumptions pinned 值。

        上次 valuations.json 的 fallback 从任一只票的记录里取（Rf/ERP 是全管线共用的数，
        每只票的记录里存的都是同一份值），不写死某一只票。
        """
        rates = self.run.get("rates") or (self.prev.get("rates") or {})
        prev_val = (self.prev.get("valuations") or {}).get("tickers", {})
        rf = erp = None
        rf_stale = erp_stale = False
        if rates.get("fred"):
            rf = {"value": rates["fred"]["value"], "date": rates["fred"]["date"],
                  "source": rates["fred"]["source"], "stale": False}
        else:
            for t in TICKERS:
                if prev_val.get(t, {}).get("rf"):
                    rf = dict(prev_val[t]["rf"])
                    rf["stale"] = True
                    break
            if rf is None:
                rf = {"value": RF_LAST_GOOD["value"], "date": RF_LAST_GOOD["as_of"],
                      "source": RF_LAST_GOOD["source"], "stale": True, "fallback": "pinned"}
        if rates.get("damodaran"):
            erp = {"value": rates["damodaran"]["value"], "date": rates["damodaran"]["date"],
                   "source": rates["damodaran"]["source"], "stale": False}
        else:
            for t in TICKERS:
                if prev_val.get(t, {}).get("erp"):
                    erp = dict(prev_val[t]["erp"])
                    erp["stale"] = True
                    break
            if erp is None:
                erp = {"value": ERP_LAST_GOOD["value"], "date": ERP_LAST_GOOD["as_of"],
                       "source": ERP_LAST_GOOD["source"], "stale": True, "fallback": "pinned"}
        return rf, erp

    def _price_beta(self, ticker):
        """现价/beta：本次 price 源 → 上次 valuations.json（标 stale）。

        价格与 beta 分开回退：价格取到了、某档 beta 缺（None）时，只回退该档
        beta 到上次好值，不丢价格；价格本身没取到且无上次好值时才抛错（由
        run_valuations 的单只隔离接住，跳过该只、不杀其余票）。上次记录本身是
        error 记录（无 price/beta）时同样视为无好值，抛错不编数。
        """
        prev_val = (self.prev.get("valuations") or {}).get("tickers", {}).get(ticker)
        if "price" in self.run:
            p = self.run["price"].get(ticker) or {}
            price = p.get("price")
            if price is None:
                if prev_val is None or prev_val.get("price") is None:
                    raise ValueError("%s 无现价：本次 price 源未取到且无上次 valuations.json 好值" % ticker)
                price = {"price": prev_val["price"], "date": prev_val["price_date"],
                         "previous_close": None,
                         "source": "上一次 valuations.json（stale）"}
                beta_w = prev_val.get("beta")
                beta_m = prev_val.get("beta_monthly_5y") or (prev_val.get("beta_crosscheck") or {}).get("beta_monthly_5y")
                beta_2y = (prev_val.get("beta_crosscheck") or {}).get("beta_weekly_2y")
                return {"price": price, "beta_weekly_5y": beta_w, "beta_monthly_5y": beta_m,
                        "beta_weekly_2y": beta_2y,
                        "year_end_prices": None}, True
            # 价格取到了：缺失的 beta 档逐档回退到上次好值（标 stale）
            stale = False
            prev_betas = {
                "beta_weekly_5y": prev_val.get("beta") if prev_val else None,
                "beta_monthly_5y": (prev_val.get("beta_monthly_5y")
                    or (prev_val.get("beta_crosscheck") or {}).get("beta_monthly_5y")) if prev_val else None,
                "beta_weekly_2y": ((prev_val.get("beta_crosscheck") or {}).get("beta_weekly_2y")) if prev_val else None,
            }
            betas = {}
            for key in ("beta_weekly_5y", "beta_monthly_5y", "beta_weekly_2y"):
                v = p.get(key)
                if v is None and prev_betas[key] is not None:
                    v = prev_betas[key]
                    stale = True
                betas[key] = v
            return {"price": price,
                    "beta_weekly_5y": betas["beta_weekly_5y"],
                    "beta_monthly_5y": betas["beta_monthly_5y"],
                    "beta_weekly_2y": betas["beta_weekly_2y"],
                    "year_end_prices": p.get("year_end_prices")}, stale
        if prev_val is None or prev_val.get("price") is None or prev_val.get("beta") is None:
            raise ValueError("%s 无现价：本次 price 源未跑且无上次 valuations.json 好值" % ticker)
        price = {"price": prev_val["price"], "date": prev_val["price_date"],
                 "previous_close": None,
                 "source": "上一次 valuations.json（stale）"}
        beta_w = prev_val["beta"]
        beta_m = prev_val.get("beta_monthly_5y") or (prev_val.get("beta_crosscheck") or {}).get("beta_monthly_5y")
        beta_2y = (prev_val.get("beta_crosscheck") or {}).get("beta_weekly_2y")
        return {"price": price, "beta_weekly_5y": beta_w, "beta_monthly_5y": beta_m,
                "beta_weekly_2y": beta_2y,
                "year_end_prices": None}, True

    def _market_cap_m(self, ticker, price):
        cons = self.run.get("consensus") or (self.prev.get("consensus") or {})
        tick = (cons.get("tickers") or {}).get(ticker) or {}
        mc = tick.get("market_cap_usd")
        if mc:
            return mc / 1e6, "Yahoo/yfinance marketCap"
        shares_out = {"NVDA": 24100.0, "MU": 1131.4, "INTC": 5315.0,
                      "HOOD": 901.0, "SNDK": 1171.4, "SPCX": 13581.06,
                      "XE": 406.206}[ticker]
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

    def _mu_style_peers(self, ticker):
        """MU/SNDK 共用的同业取数：{name: {forward_pe, trail_pe, ev_ebitda, pb, roe, fetched}}。

        live yfinance → assumptions 上一期好值（标 stale_*），仍取不到记 None，不编数；
        交叉同业行（MU 的表里有 SNDK 行，SNDK 的表里有 MU 行）只取 live 值。
        """
        if ticker == "MU":
            names, tickers_map, assump, self_sym, self_roe = (
                MU_PEER_NAMES, MU_PEER_TICKERS, MU, "SNDK", 0.8826)
        else:
            names, tickers_map, assump, self_sym, self_roe = (
                SNDK_PEER_NAMES, SNDK_PEER_TICKERS, SNDK, "MU", None)
        peers_live = {}
        try:
            raw = market_mod.fetch_peer_info(
                [tickers_map[n] for n in names] + [ticker])
        except Exception:
            raw = {}
        for name in names:
            lg = assump["peers_last_good"][name]
            r = raw.get(tickers_map[name]) or {}
            cur = {}
            for field, lg_key in (("forward_pe", "fwdPE"), ("trail_pe", "trailPE"),
                                  ("ev_ebitda", "ev_ebitda"), ("pb", "pb"), ("roe", "roe")):
                v = r.get(field)
                if v is None and lg.get(lg_key) is not None:
                    v = lg[lg_key]
                    cur["stale_" + field] = True
                cur[field] = v
            cur["fetched"] = bool(r.get("fetched"))
            peers_live[name] = cur
        self_roe_live = (raw.get(ticker) or {}).get("roe")
        peers_live[ticker] = {
            "roe": self_roe_live if self_roe_live is not None else self_roe,
            "forward_pe": (raw.get(ticker) or {}).get("forward_pe")}
        return peers_live

    def run_valuations(self):
        financials = self.run.get("financials") or (self.prev.get("financials") or {})
        if not financials.get("tickers"):
            raise ValueError("无 financials 数据：本次 edgar 源未跑且无上次 financials.json")
        rf, erp = self._last_good_rf_erp()
        out = {"fetched_at": utcnow_iso(),
               "valuation_date": None,
               "source": "本仓库 scripts/valuations.py（七只试点模型移植）；实时输入为现价与 beta，其余假设见 scripts/assumptions.py",
               "inputs": {"rf": rf, "erp": erp},
               "tickers": {}}
        stale_inputs = []
        if rf.get("stale"):
            stale_inputs.append("rf")
        if erp.get("stale"):
            stale_inputs.append("erp")
        # 共识数据七只共用，提到块之前：NVDA 块失败也不让 cons 未定义拖垮其余块。
        cons = (self.run.get("consensus") or self.prev.get("consensus") or {}).get("tickers", {})

        # 单只隔离：每只票的估值各自 try/except，某只无现价（且无上次好值）或
        # 计算失败时只记该只 error，不杀死其余票（run #6 教训：SNDK 无现价杀死整源）。
        try:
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

        except Exception as exc:  # noqa: BLE001 - 单只估值失败只记，不阻塞其他只
            out["tickers"]["NVDA"] = {"ticker": "NVDA",
                                      "error": "NVDA 估值失败：%s" % repr(exc)[:300]}
        try:
            # MU
            pb, pb_stale = self._price_beta("MU")
            if pb_stale:
                stale_inputs.append("MU price/beta")
            mc, _mcsrc = self._market_cap_m("MU", pb["price"]["price"])
            # MU 同业：live yfinance → 上一期好值（assumptions.py，2026-11-27）
            mu_peers_live = self._mu_style_peers("MU")
            yep_mu = (pb.get("year_end_prices") or
                      {d: {"price": p} for d, p in MU["pe_hist_year_end_price"].items()})
            beta_meta_mu = {"beta_monthly_5y": pb["beta_monthly_5y"],
                            "beta_weekly_2y": pb["beta_weekly_2y"],
                            "beta_yahoo": (cons.get("MU") or {}).get("beta_yahoo")}
            out["tickers"]["MU"] = val_mod.compute_mu(
                pb["price"]["price"], pb["price"]["date"], pb["beta_weekly_5y"],
                pb["beta_monthly_5y"], beta_meta_mu, rf, erp, mc,
                mu_peers_live, financials["tickers"]["MU"], yep_mu)

        except Exception as exc:  # noqa: BLE001 - 单只估值失败只记，不阻塞其他只
            out["tickers"]["MU"] = {"ticker": "MU",
                                      "error": "MU 估值失败：%s" % repr(exc)[:300]}
        try:
            # SNDK（与 MU 同构的周期路；同业取数复用 _mu_style_peers）
            pb, pb_stale = self._price_beta("SNDK")
            if pb_stale:
                stale_inputs.append("SNDK price/beta")
            mc, _mcsrc = self._market_cap_m("SNDK", pb["price"]["price"])
            sndk_peers_live = self._mu_style_peers("SNDK")
            yep_sndk = (pb.get("year_end_prices") or
                        {d: {"price": p} for d, p in SNDK["pe_hist_year_end_price"].items()})
            beta_meta_sndk = {"beta_monthly_5y": pb["beta_monthly_5y"],
                              "beta_weekly_2y": pb["beta_weekly_2y"],
                              "beta_yahoo": (cons.get("SNDK") or {}).get("beta_yahoo")}
            out["tickers"]["SNDK"] = val_mod.compute_sndk(
                pb["price"]["price"], pb["price"]["date"], pb["beta_weekly_5y"],
                pb["beta_monthly_5y"], beta_meta_sndk, rf, erp, mc,
                sndk_peers_live, financials["tickers"]["SNDK"], yep_sndk)

        except Exception as exc:  # noqa: BLE001 - 单只估值失败只记，不阻塞其他只
            out["tickers"]["SNDK"] = {"ticker": "SNDK",
                                      "error": "SNDK 估值失败：%s" % repr(exc)[:300]}
        try:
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

        except Exception as exc:  # noqa: BLE001 - 单只估值失败只记，不阻塞其他只
            out["tickers"]["INTC"] = {"ticker": "INTC",
                                      "error": "INTC 估值失败：%s" % repr(exc)[:300]}
        try:
            # HOOD
            pb, pb_stale = self._price_beta("HOOD")
            if pb_stale:
                stale_inputs.append("HOOD price/beta")
            mc, _mcsrc = self._market_cap_m("HOOD", pb["price"]["price"])
            prev_hood = (self.prev.get("valuations") or {}).get("tickers", {}).get("HOOD", {})
            fwdpe_h, fwdpe_h_stale = self._peer_values(
                HOOD_PEER_SYMBOLS, "forward_pe", HOOD["peers_fwdpe_last_good"],
                prev_values=(prev_hood.get("peers") or {}).get("forward_pe"))
            if fwdpe_h_stale:
                stale_inputs.append("HOOD peers")
            yep_h = (pb.get("year_end_prices") or
                     {d: {"price": p} for d, p in HOOD["pe_hist_year_end_price"].items()})
            beta_meta_hood = {"beta_monthly_5y": pb["beta_monthly_5y"],
                              "beta_weekly_2y": pb["beta_weekly_2y"],
                              "beta_yahoo": (cons.get("HOOD") or {}).get("beta_yahoo")}
            out["tickers"]["HOOD"] = val_mod.compute_hood(
                pb["price"]["price"], pb["price"]["date"], pb["beta_weekly_5y"],
                beta_meta_hood, rf, erp, mc,
                {k: v for k, v in fwdpe_h.items() if not k.endswith("__source")},
                financials["tickers"]["HOOD"], yep_h,
                trailing_eps=(cons.get("HOOD") or {}).get("trailing_eps"))

        except Exception as exc:  # noqa: BLE001 - 单只估值失败只记，不阻塞其他只
            out["tickers"]["HOOD"] = {"ticker": "HOOD",
                                      "error": "HOOD 估值失败：%s" % repr(exc)[:300]}
        try:
            # SPCX（SOTP 倍数取自 assumptions.py 的试点锚定值；同业 EV/Sales 只作交叉核对）
            pb, pb_stale = self._price_beta("SPCX")
            if pb_stale:
                stale_inputs.append("SPCX price/beta")
            mc, _mcsrc = self._market_cap_m("SPCX", pb["price"]["price"])
            prev_spcx = (self.prev.get("valuations") or {}).get("tickers", {}).get("SPCX", {})
            evs_s, evs_s_stale = self._peer_values(
                SPCX_PEER_SYMBOLS, "ev_sales", SPCX["peers_evs_last_good"],
                prev_values=(prev_spcx.get("peers_ev_sales") or {}))
            if evs_s_stale:
                stale_inputs.append("SPCX peers")
            beta_meta_spcx = {"beta_monthly_5y": pb["beta_monthly_5y"],
                              "beta_weekly_2y": pb["beta_weekly_2y"],
                              "beta_yahoo": (cons.get("SPCX") or {}).get("beta_yahoo")}
            out["tickers"]["SPCX"] = val_mod.compute_spcx(
                pb["price"]["price"], pb["price"]["date"], pb["beta_weekly_5y"],
                beta_meta_spcx, rf, erp, mc,
                {k: v for k, v in evs_s.items() if not k.endswith("__source")},
                financials["tickers"].get("SPCX"))

        except Exception as exc:  # noqa: BLE001 - 单只估值失败只记，不阻塞其他只
            out["tickers"]["SPCX"] = {"ticker": "SPCX",
                                      "error": "SPCX 估值失败：%s" % repr(exc)[:300]}
        try:
            # XE（EV/Sales 交叉主法；SOTP 不适用；DCF 只当情景）
            pb, pb_stale = self._price_beta("XE")
            if pb_stale:
                stale_inputs.append("XE price/beta")
            mc, _mcsrc = self._market_cap_m("XE", pb["price"]["price"])
            prev_xe = (self.prev.get("valuations") or {}).get("tickers", {}).get("XE", {})
            evs_x, evs_x_stale = self._peer_values(
                XE_PEER_SYMBOLS, "ev_sales", XE["peers_evs_last_good"],
                prev_values=(prev_xe.get("ev_sales") or {}).get("peers"))
            if evs_x_stale:
                stale_inputs.append("XE peers")
            beta_meta_xe = {"beta_monthly_5y": pb["beta_monthly_5y"],
                            "beta_weekly_2y": pb["beta_weekly_2y"],
                            "beta_yahoo": (cons.get("XE") or {}).get("beta_yahoo")}
            out["tickers"]["XE"] = val_mod.compute_xe(
                pb["price"]["price"], pb["price"]["date"], pb["beta_weekly_5y"],
                beta_meta_xe, rf, erp, mc,
                {k: v for k, v in evs_x.items() if not k.endswith("__source")},
                financials["tickers"].get("XE"))

        except Exception as exc:  # noqa: BLE001 - 单只估值失败只记，不阻塞其他只
            out["tickers"]["XE"] = {"ticker": "XE",
                                      "error": "XE 估值失败：%s" % repr(exc)[:300]}
        # 现价来源标注：模型未写 price_source 的票补 live 取数来源；info 补齐的票
        # 一律以补齐来源为准（SNDK 拆股断档修复后，该票的来源须写清补齐口径与日期）。
        # 价格走上次 valuations.json 回退的票（本次 price 源未取到）不在此列，
        # 其 stale 标记已由 _price_beta / stale_inputs 承担。
        for t in TICKERS:
            rec = out["tickers"].get(t)
            if not isinstance(rec, dict) or "error" in rec:
                continue
            pr = ((self.run.get("price") or {}).get(t) or {}).get("price") or {}
            if not pr.get("source"):
                continue
            if pr.get("price_filled_from_info") or "price_source" not in rec:
                rec["price_source"] = pr["source"]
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
                log("未知源：%s，跳过" % name)
                continue
            log("[start] %s" % name)
            started = time.monotonic()
            try:
                ok, res = retry(runners[name])
            except SourceNotConfigured as exc:
                # 未配置的源记 blocked，不计入退出码统计、不重试
                self.mark(name, "blocked", error=str(exc))
                log("[blocked] %s in %.1fs: %s" % (name, time.monotonic() - started, exc))
                continue
            attempted += 1
            elapsed = time.monotonic() - started
            if ok:
                extra = None
                if name == "valuations" and isinstance(res, dict) and res.get("stale_inputs"):
                    extra = {"stale_inputs": res["stale_inputs"]}
                self.mark(name, "ok", extra=extra)
                log("[ok] %s in %.1fs" % (name, elapsed))
            else:
                failed += 1
                self.mark(name, "failed", error=res)
                log("[failed] %s in %.1fs: %s" % (name, elapsed, res))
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
    try:
        # 行缓冲：每行日志写出即 flush，进程被超时掐掉时进度也不丢
        #（旧解释器无 reconfigure 时忽略，不阻塞运行）。
        sys.stdout.reconfigure(line_buffering=True)
    except Exception:  # noqa: BLE001 - 行缓冲只是加固，失败也不影响主流程
        pass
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
