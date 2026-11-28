# -*- coding: utf-8 -*-
"""无风险利率与 ERP：FRED DGS10 + Damodaran 隐含 ERP。

FRED 优先免 key CSV（https://fred.stlouisfed.org/graph/fredgraph.csv?id=DGS10）；
CSV 不通且配了 FRED_API_KEY 时走 FRED API（series/observations，file_type=json）。
API key 只从环境变量 FRED_API_KEY 读，缺 key 时 API 路径跳过、不编 key、不阻塞其他源。
本机沙箱实测：CSV 持续超时（probe-report-20261127.md §3），FRED 记 failed 是预期结果。

Damodaran 每月更新：plain urllib 取 home.htm，解析
"Implied ERP on <日期>" 的百分比（先去 HTML 标签再匹配，页面里日期与等号之间
隔着 </strong> 标签，直接对原文做正则匹配不到）。
"""
import os
import re
import urllib.parse
import urllib.request

from market import CHROME_UA

FRED_CSV_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv?id=DGS10"
FRED_API_URL = ("https://api.stlouisfed.org/fred/series/observations"
                "?series_id=DGS10&file_type=json&sort_order=desc&limit=5")
DAMODARAN_HOME_URL = "https://pages.stern.nyu.edu/~adamodar/New_Home_Page/home.htm"


def _http_text(url, headers, timeout=30):
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        if resp.status != 200:
            raise ValueError("HTTP %s: %s" % (resp.status, url))
        raw = resp.read()
    return raw.decode("utf-8", "replace")


def parse_fred_csv(text):
    """解析 fredgraph.csv：取最后一行有数值的 (date, value)。值 "." 表示缺失，跳过。"""
    last = None
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("DATE"):
            continue
        parts = line.split(",")
        if len(parts) < 2:
            continue
        date, val = parts[0].strip(), parts[1].strip()
        if val in ("", "."):
            continue
        try:
            last = (date, float(val) / 100.0)
        except ValueError:
            continue
    if last is None:
        raise ValueError("FRED CSV 里没有可用的 DGS10 数值行")
    return {"date": last[0], "value": last[1]}


def parse_fred_api_json(doc):
    """解析 FRED API observations：取 observations 里第一个有数值的观测。"""
    for obs in (doc or {}).get("observations", []):
        val = obs.get("value")
        if val in (None, "", "."):
            continue
        try:
            return {"date": obs["date"], "value": float(val) / 100.0}
        except (ValueError, KeyError):
            continue
    raise ValueError("FRED API observations 里没有可用的 DGS10 数值")


def fetch_fred(timeout=30):
    """取 DGS10。返回 {"value", "date", "route": "csv"|"api", "source"}。

    CSV 先行；CSV 失败且有 FRED_API_KEY 时走 API；都没通抛错。
    key 值绝不写进返回结果、日志与文件（URL 里也不带）。
    """
    try:
        text = _http_text(FRED_CSV_URL, CHROME_UA, timeout=timeout)
        out = parse_fred_csv(text)
        out["route"] = "csv"
        out["source"] = "FRED DGS10 免 key CSV（fred.stlouisfed.org/graph/fredgraph.csv?id=DGS10）"
        return out
    except Exception as csv_exc:  # noqa: BLE001 - CSV 失败转 API
        api_key = os.environ.get("FRED_API_KEY")
        if not api_key:
            raise ValueError("FRED CSV 不通（%s）；FRED_API_KEY 未配置，API 路径跳过"
                             % repr(csv_exc)[:160])
        url = FRED_API_URL + "&api_key=" + urllib.parse.quote(api_key)
        try:
            import json
            req = urllib.request.Request(url, headers=CHROME_UA)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                if resp.status != 200:
                    raise ValueError("FRED API HTTP %s" % resp.status)
                doc = json.load(resp)
            out = parse_fred_api_json(doc)
            out["route"] = "api"
            out["source"] = "FRED API series/observations（series_id=DGS10，需 key；key 未写入文件）"
            return out
        except Exception as api_exc:  # noqa: BLE001
            raise ValueError("FRED CSV 与 API 均失败：CSV（%s）；API（%s）"
                             % (repr(csv_exc)[:120], repr(api_exc)[:120]))


def parse_damodaran_home_html(html):
    """从 Damodaran 主页 HTML 解析隐含 ERP。

    先去标签（页面里 "Implied ERP on November 1, 2026 </strong>= 4.41<span>%"），
    再匹配 "Implied ERP on <月 日, 年> = <数字>%"。返回 {"value", "date", "raw_date"}。
    date 为 ISO 日期（"2026-11-01"），raw_date 为页面原文。
    """
    text = re.sub(r"<[^>]+>", " ", html)
    text = re.sub(r"\s+", " ", text)
    m = re.search(r"Implied ERP on\s+([A-Za-z]+\s+\d{1,2},\s*\d{4})\s*=\s*([\d.]+)\s*%",
                  text)
    if not m:
        raise ValueError("Damodaran 主页未找到 'Implied ERP on <日期> = <数字>%'")
    months = {"January": 1, "February": 2, "March": 3, "April": 4, "May": 5, "June": 6,
              "July": 7, "August": 8, "September": 9, "October": 10, "November": 11,
              "December": 12}
    raw = re.sub(r"\s+", " ", m.group(1)).strip()
    parts = raw.replace(",", "").split()
    try:
        iso = "%04d-%02d-%02d" % (int(parts[2]), months[parts[0]], int(parts[1]))
    except (KeyError, IndexError, ValueError):
        raise ValueError("Damodaran ERP 日期无法解析：%s" % raw)
    return {"value": float(m.group(2)) / 100.0, "date": iso, "raw_date": raw}


def fetch_damodaran(timeout=30):
    """plain urllib 取 Damodaran 主页 home.htm，解析隐含 ERP（Trailing 12 month, with adjusted payout）。"""
    html = _http_text(DAMODARAN_HOME_URL, CHROME_UA, timeout=timeout)
    out = parse_damodaran_home_html(html)
    out["source"] = ("Damodaran NYU Stern 主页 home.htm，"
                     "Implied ERP（Trailing 12 month, with adjusted payout）")
    return out
