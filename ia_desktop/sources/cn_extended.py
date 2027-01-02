"""Extended China A-share breadth, industry moneyflow, broad-ETF flows, CGB yields & PBOC OMO tracker.

All parsers are pure, deterministic, and offline-testable; network fetchers isolate errors per
dimension and never synthesize or zero-fill missing observations. Output is persisted to a
separate desktop file ``data/daily/cn_extended_YYYYMMDD.json`` so upstream ``china_YYYYMMDD.json``
and ``research_snapshot_YYYYMMDD.json`` schemas remain 100% untouched.
"""
from __future__ import annotations

import glob
import json
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from ia_desktop.core.paths import engine_root_dir
from ia_desktop.core.storage import atomic_write_json, read_json_file
from ia_desktop.sources import cn_datacenter as cndc

DEFAULT_EM_PUSH2_ULIST = "https://push2.eastmoney.com/api/qt/ulist.np/get"
DEFAULT_TENCENT_SQT_BASE = "https://qt.gtimg.cn/q="
DEFAULT_PBOC_OMO_INDEX = "http://www.pbc.gov.cn/zhengcehuobisi/125207/125213/125431/125475/index.html"
DEFAULT_PBOC_ORIGIN = "http://www.pbc.gov.cn"

# 20 major EastMoney industry boards (90.BKxxxx) fetched in a single ulist.np batch request
MAJOR_INDUSTRY_SECIDS: tuple[str, ...] = (
    "90.BK0475", "90.BK0473", "90.BK0474", "90.BK1036", "90.BK0448",
    "90.BK0447", "90.BK0737", "90.BK0428", "90.BK0457", "90.BK0738",
    "90.BK0481", "90.BK0465", "90.BK0438", "90.BK0478", "90.BK0437",
    "90.BK0464", "90.BK0451", "90.BK0480", "90.BK0545", "90.BK0456",
)

# 6 flagship broad-base A-share ETFs (EastMoney secids + Tencent SQT symbols)
BROAD_ETF_SECIDS: tuple[str, ...] = (
    "1.510300",  # 沪深300ETF
    "1.510050",  # 上证50ETF
    "1.510500",  # 中证500ETF
    "1.512100",  # 中证1000ETF
    "1.588000",  # 科创50ETF
    "0.159915",  # 创业板ETF
)
BROAD_ETF_SQT_CODES: tuple[str, ...] = (
    "sh510300",
    "sh510050",
    "sh510500",
    "sh512100",
    "sh588000",
    "sz159915",
)

_PBOC_LINK_RE = re.compile(r'href="(/zhengcehuobisi/125207/125213/125431/125475/\d+/index\.html)"')
_PBOC_DATE_RE = re.compile(r"(20\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日")
_PBOC_TABLE_OP_RE = re.compile(
    r"(7\s*天(?:期)?|14\s*天(?:期)?|隔夜)\s+([0-9]+(?:\.[0-9]+)?)\s*%\s+([0-9]+(?:\.[0-9]+)?)\s*亿元"
)
_PBOC_INLINE_RATE_RE = re.compile(
    r"(7\s*天(?:期)?|14\s*天(?:期)?|隔夜)[^。；\n]{0,80}?逆回购[^。；\n]{0,80}?(?:中标利率|操作利率)[^0-9]{0,10}([0-9]+(?:\.[0-9]+)?)\s*%?"
)
_PBOC_INLINE_AMT_RE = re.compile(r"开展了\s*([0-9]+(?:\.[0-9]+)?)\s*亿元\s*(?:7\s*天|14\s*天|隔夜)")


def _default_fetch_text(url: str, referer: str = "", timeout: float = 10.0) -> str:
    import requests

    sess = requests.Session()
    sess.trust_env = False
    try:
        resp = sess.get(
            url,
            headers={
                "User-Agent": cndc._BROWSER_UA,
                "Referer": referer or url,
                "Accept": "application/json, text/html, text/plain, */*",
            },
            timeout=timeout,
        )
        resp.raise_for_status()
        raw = resp.content
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            return raw.decode("gb18030", "replace")
    finally:
        sess.close()


def _extract_ulist_diff(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, str):
        payload = json.loads(payload)
    if not isinstance(payload, dict):
        return []
    data = payload.get("data")
    if not isinstance(data, dict):
        return []
    diff = data.get("diff")
    return [r for r in diff if isinstance(r, dict)] if isinstance(diff, list) else []


def parse_market_breadth(payload: Any) -> dict[str, Any] | None:
    """Parse SSE (`000001`) + SZSE (`399001`) advancer/decliner breadth from EastMoney ``ulist.np``."""
    by_code: dict[str, dict[str, Any]] = {}
    for item in _extract_ulist_diff(payload):
        code = str(item.get("f12") or "").strip()
        adv = cndc._finite_float(item.get("f104"))
        dec = cndc._finite_float(item.get("f105"))
        flat = cndc._finite_float(item.get("f106"))
        if code not in ("000001", "399001") or adv is None or dec is None:
            continue
        by_code[code] = {
            "name": str(item.get("f14") or code),
            "close": cndc._finite_float(item.get("f2")),
            "pct_chg": cndc._finite_float(item.get("f3")),
            "turnover_yi": round(float(item["f6"]) / 1e8, 2) if cndc._finite_float(item.get("f6")) is not None else None,
            "advancers": int(adv),
            "decliners": int(dec),
            "unchanged": int(flat or 0),
        }
    if "000001" not in by_code or "399001" not in by_code:
        return None
    tot_adv = by_code["000001"]["advancers"] + by_code["399001"]["advancers"]
    tot_dec = by_code["000001"]["decliners"] + by_code["399001"]["decliners"]
    tot_flat = by_code["000001"]["unchanged"] + by_code["399001"]["unchanged"]
    tot_all = tot_adv + tot_dec + tot_flat
    if tot_all <= 0:
        return None
    return {
        "sh": by_code["000001"],
        "sz": by_code["399001"],
        "total_advancers": tot_adv,
        "total_decliners": tot_dec,
        "total_unchanged": tot_flat,
        "total_active": tot_all,
        "adv_pct": round(tot_adv * 100.0 / tot_all, 2),
        "adv_dec_ratio": round(tot_adv / tot_dec, 3) if tot_dec > 0 else None,
        "source": "eastmoney_ulist",
    }


def parse_tencent_market_breadth(raw_text: str) -> dict[str, Any] | None:
    """Parse SSE + SZSE advancer/decliner breadth from Tencent ``qt.gtimg.cn/q=s_sh000001,s_sz399001,bkqtRank_A_sh,bkqtRank_A_sz``."""
    kv: dict[str, list[str]] = {}
    for raw_line in (raw_text or "").splitlines():
        line = raw_line.strip()
        if "=" not in line:
            continue
        lhs, rhs = line.split("=", 1)
        kv[lhs.strip()] = rhs.strip().strip(";").strip('"').split("~")
    r_sh = kv.get("v_bkqtRank_A_sh") or []
    r_sz = kv.get("v_bkqtRank_A_sz") or []
    if len(r_sh) < 6 or len(r_sz) < 6:
        return None
    sh_adv, sh_flat, sh_dec = cndc._finite_float(r_sh[2]), cndc._finite_float(r_sh[3]), cndc._finite_float(r_sh[4])
    sz_adv, sz_flat, sz_dec = cndc._finite_float(r_sz[2]), cndc._finite_float(r_sz[3]), cndc._finite_float(r_sz[4])
    if None in (sh_adv, sh_flat, sh_dec, sz_adv, sz_flat, sz_dec):
        return None

    def _idx_meta(key: str, default_name: str, adv: float, dec: float, flat: float) -> dict[str, Any]:
        fs = kv.get(key) or []
        turn_wan = cndc._finite_float(fs[7]) if len(fs) > 7 else None
        return {
            "name": fs[1].strip() if len(fs) > 1 and fs[1].strip() else default_name,
            "close": cndc._finite_float(fs[3]) if len(fs) > 3 else None,
            "pct_chg": cndc._finite_float(fs[5]) if len(fs) > 5 else None,
            "turnover_yi": round(turn_wan / 1e4, 2) if turn_wan is not None else None,
            "advancers": int(adv),
            "decliners": int(dec),
            "unchanged": int(flat),
        }

    sh_obj = _idx_meta("v_s_sh000001", "上证指数", float(sh_adv), float(sh_dec), float(sh_flat))
    sz_obj = _idx_meta("v_s_sz399001", "深证成指", float(sz_adv), float(sz_dec), float(sz_flat))
    tot_adv = sh_obj["advancers"] + sz_obj["advancers"]
    tot_dec = sh_obj["decliners"] + sz_obj["decliners"]
    tot_flat = sh_obj["unchanged"] + sz_obj["unchanged"]
    tot_all = tot_adv + tot_dec + tot_flat
    if tot_all <= 0:
        return None
    return {
        "sh": sh_obj,
        "sz": sz_obj,
        "total_advancers": tot_adv,
        "total_decliners": tot_dec,
        "total_unchanged": tot_flat,
        "total_active": tot_all,
        "adv_pct": round(tot_adv * 100.0 / tot_all, 2),
        "adv_dec_ratio": round(tot_adv / tot_dec, 3) if tot_dec > 0 else None,
        "source": "tencent_sqt_breadth",
    }


def parse_sector_flows(payload: Any) -> dict[str, Any] | None:
    """Parse industry board main-force net inflows (`f62` CNY -> 亿元) sorted descending."""
    rows: list[dict[str, Any]] = []
    for item in _extract_ulist_diff(payload):
        code = str(item.get("f12") or "").strip()
        name = str(item.get("f14") or "").strip()
        net_raw = cndc._finite_float(item.get("f62"))
        if not code or not name or net_raw is None:
            continue
        turn_raw = cndc._finite_float(item.get("f6"))
        rows.append({
            "code": code,
            "name": name,
            "pct_chg": cndc._finite_float(item.get("f3")),
            "net_inflow_yi": round(net_raw / 1e8, 2),
            "net_ratio_pct": cndc._finite_float(item.get("f184")),
            "turnover_yi": round(turn_raw / 1e8, 2) if turn_raw is not None else None,
        })
    if not rows:
        return None
    rows.sort(key=lambda r: r["net_inflow_yi"], reverse=True)
    return {
        "count": len(rows),
        "top_inflows": rows[:5],
        "top_outflows": list(reversed(rows[-5:])),
        "sectors": rows,
        "source": "eastmoney_ulist_bk",
    }


def parse_etf_flows(payload: Any) -> dict[str, Any] | None:
    """Parse flagship broad-base A-share ETF scale, implied shares, turnover & net main moneyflow."""
    rows: list[dict[str, Any]] = []
    for item in _extract_ulist_diff(payload):
        code = str(item.get("f12") or "").strip()
        name = str(item.get("f14") or "").strip()
        price = cndc._finite_float(item.get("f2"))
        if not code or not name or price is None or price <= 0:
            continue
        mcap = cndc._finite_float(item.get("f20"))
        turn = cndc._finite_float(item.get("f6"))
        net = cndc._finite_float(item.get("f62"))
        rows.append({
            "code": code,
            "name": name,
            "price": round(price, 4),
            "pct_chg": cndc._finite_float(item.get("f3")),
            "turnover_yi": round(turn / 1e8, 2) if turn is not None else None,
            "market_cap_yi": round(mcap / 1e8, 2) if mcap is not None else None,
            "est_shares_yi": round((mcap / price) / 1e8, 2) if mcap is not None and mcap > 0 else None,
            "net_main_inflow_yi": round(net / 1e8, 2) if net is not None else None,
        })
    if not rows:
        return None
    net_vals = [r["net_main_inflow_yi"] for r in rows if r["net_main_inflow_yi"] is not None]
    cap_vals = [r["market_cap_yi"] for r in rows if r["market_cap_yi"] is not None]
    return {
        "count": len(rows),
        "total_net_main_inflow_yi": round(sum(net_vals), 2) if net_vals else None,
        "total_market_cap_yi": round(sum(cap_vals), 2) if cap_vals else None,
        "etfs": rows,
        "source": "eastmoney_ulist_etf",
    }


def parse_tencent_etf_quotes(raw_text: str) -> dict[str, Any] | None:
    """Parse Tencent ``qt.gtimg.cn`` batch ETF quotes (``v_sh510300="..."``) with official fund shares."""
    rows: list[dict[str, Any]] = []
    for raw_line in (raw_text or "").splitlines():
        line = raw_line.strip()
        if "=" not in line:
            continue
        _lhs, rhs = line.split("=", 1)
        fs = rhs.strip().strip(";").strip('"').split("~")
        if len(fs) < 46:
            continue
        name = fs[1].strip()
        code = fs[2].strip()
        price = cndc._finite_float(fs[3])
        if not code or not name or price is None or price <= 0:
            continue
        pct = cndc._finite_float(fs[32])
        amt_wan = cndc._finite_float(fs[37])
        mcap_yi = cndc._finite_float(fs[45])
        shares_raw = cndc._finite_float(fs[72]) if len(fs) > 72 else None
        if shares_raw is not None and shares_raw > 0:
            shares_yi: float | None = round(shares_raw / 1e8, 2)
        elif mcap_yi is not None and mcap_yi > 0:
            shares_yi = round(mcap_yi / price, 2)
        else:
            shares_yi = None
        rows.append({
            "code": code,
            "name": name,
            "price": round(price, 4),
            "pct_chg": round(pct, 2) if pct is not None else None,
            "turnover_yi": round(amt_wan / 1e4, 2) if amt_wan is not None else None,
            "market_cap_yi": round(mcap_yi, 2) if mcap_yi is not None else None,
            "est_shares_yi": shares_yi,
            "net_main_inflow_yi": None,
        })
    if not rows:
        return None
    cap_vals = [r["market_cap_yi"] for r in rows if r["market_cap_yi"] is not None]
    return {
        "count": len(rows),
        "total_net_main_inflow_yi": None,
        "total_market_cap_yi": round(sum(cap_vals), 2) if cap_vals else None,
        "etfs": rows,
        "source": "tencent_sqt_etf",
    }


def parse_treasury_spreads(payload: Any) -> dict[str, Any] | None:
    """Parse ``RPTA_WEB_TREASURYYIELD`` CGB/UST yield curve and China-US 10Y spread (bp)."""
    best: dict[str, Any] | None = None
    for item in cndc._extract_rows(payload):
        ymd = cndc._norm_ymd(item.get("SOLAR_DATE"))
        cn10 = cndc._finite_float(item.get("EMM00166466"))
        us10 = cndc._finite_float(item.get("EMG00001310"))
        if not ymd or (cn10 is None and us10 is None):
            continue
        date_iso = cndc._fmt_iso(ymd)
        if best is not None and date_iso <= best["date"]:
            continue
        cn2 = cndc._finite_float(item.get("EMM00588704"))
        cn5 = cndc._finite_float(item.get("EMM00166462"))
        cn30 = cndc._finite_float(item.get("EMM00166469"))
        us2 = cndc._finite_float(item.get("EMG00001306"))
        us5 = cndc._finite_float(item.get("EMG00001308"))
        us30 = cndc._finite_float(item.get("EMG00001312"))
        best = {
            "date": date_iso,
            "cn_2y": round(cn2, 4) if cn2 is not None else None,
            "cn_5y": round(cn5, 4) if cn5 is not None else None,
            "cn_10y": round(cn10, 4) if cn10 is not None else None,
            "cn_30y": round(cn30, 4) if cn30 is not None else None,
            "us_2y": round(us2, 4) if us2 is not None else None,
            "us_5y": round(us5, 4) if us5 is not None else None,
            "us_10y": round(us10, 4) if us10 is not None else None,
            "us_30y": round(us30, 4) if us30 is not None else None,
            "cn_10y_2y_bp": round((cn10 - cn2) * 100.0, 1) if (cn10 is not None and cn2 is not None) else None,
            "cn_us_10y_spread_pct": round(cn10 - us10, 4) if (cn10 is not None and us10 is not None) else None,
            "cn_us_10y_spread_bp": round((cn10 - us10) * 100.0, 1) if (cn10 is not None and us10 is not None) else None,
            "source": "em_datacenter_RPTA_WEB_TREASURYYIELD",
        }
    return best


def _tenor_code(raw_tenor: str) -> str:
    t = re.sub(r"\s+", "", raw_tenor or "")
    if t.startswith("7天"):
        return "7D"
    if t.startswith("14天"):
        return "14D"
    return "ON" if "隔夜" in t else t


def parse_pboc_omo_article(html_or_text: str) -> list[dict[str, Any]]:
    """Extract reverse-repo operations from a single PBOC OMO announcement HTML/text."""
    cleaned = re.sub(r"<(script|style)[^>]*>.*?</\1>", "", html_or_text or "", flags=re.S | re.I)
    cleaned = re.sub(r"</?(?:td|tr|th|p|div|li|br|table|h\d)[^>]*>", " ", cleaned, flags=re.I)
    txt = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", cleaned))
    if "逆回购" not in txt:
        return []
    # Anchor date near the announcement body ("2026年12月23日中国人民银行...")
    body_m = re.search(r"(20\d{2})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日[^。]{0,120}?人民银行", txt)
    dm = body_m or _PBOC_DATE_RE.search(txt)
    if not dm:
        return []
    y, mo, d = int(dm.group(1)), int(dm.group(2)), int(dm.group(3))
    if not (1 <= mo <= 12 and 1 <= d <= 31):
        return []
    iso = f"{y:04d}-{mo:02d}-{d:02d}"
    cn_date = f"{y}年{mo}月{d}日"
    found: dict[str, dict[str, Any]] = {}

    for tm in _PBOC_TABLE_OP_RE.finditer(txt):
        tenor = _tenor_code(tm.group(1))
        rate = cndc._finite_float(tm.group(2))
        amt = cndc._finite_float(tm.group(3))
        if rate is None or not (0.1 <= rate <= 10.0):
            continue
        found[tenor] = {
            "date": iso,
            "tenor": tenor,
            "rate": round(rate, 4),
            "amount_yi": round(amt, 2) if amt is not None else None,
            "canonical_7d_line": f"{cn_date} 7天期逆回购操作 中标利率{rate:.2f}%" if tenor == "7D" else None,
        }

    if not found:
        for im in _PBOC_INLINE_RATE_RE.finditer(txt):
            tenor = _tenor_code(im.group(1))
            rate = cndc._finite_float(im.group(2))
            if rate is None or not (0.1 <= rate <= 10.0):
                continue
            am = _PBOC_INLINE_AMT_RE.search(txt)
            amt = cndc._finite_float(am.group(1)) if am else None
            found[tenor] = {
                "date": iso,
                "tenor": tenor,
                "rate": round(rate, 4),
                "amount_yi": round(amt, 2) if amt is not None else None,
                "canonical_7d_line": f"{cn_date} 7天期逆回购操作 中标利率{rate:.2f}%" if tenor == "7D" else None,
            }
    return list(found.values())


def fetch_pboc_omo_operations(
    *,
    max_articles: int = 3,
    text_fetcher: Callable[[str], str] | None = None,
) -> list[dict[str, Any]]:
    """Fetch recent PBOC OMO announcements concurrently and return sorted reverse-repo operations."""
    get_txt = text_fetcher or (lambda u: _default_fetch_text(u, referer=DEFAULT_PBOC_ORIGIN, timeout=6.0))
    idx_html = get_txt(DEFAULT_PBOC_OMO_INDEX)
    links: list[str] = []
    for lk in _PBOC_LINK_RE.findall(idx_html or ""):
        if lk not in links:
            links.append(lk)
    target_urls = [f"{DEFAULT_PBOC_ORIGIN}{lk}" for lk in links[: max(1, int(max_articles))]]
    ops: list[dict[str, Any]] = []
    if text_fetcher is None and len(target_urls) > 1:
        with ThreadPoolExecutor(max_workers=min(4, len(target_urls))) as pool:
            futs = [pool.submit(get_txt, u) for u in target_urls]
            for fut in futs:
                try:
                    ops.extend(parse_pboc_omo_article(fut.result()))
                except Exception:
                    continue
    else:
        for u in target_urls:
            try:
                ops.extend(parse_pboc_omo_article(get_txt(u)))
            except Exception:
                continue
    ops.sort(key=lambda r: (r["date"], r["tenor"]))
    return ops


def collect_cn_extended_snapshot(
    *,
    cfg: dict[str, Any] | None = None,
    json_fetcher: Callable[[str], Any] | None = None,
    text_fetcher: Callable[[str], str] | None = None,
    cached_omo_ops: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Collect all 5 extended CN market & macro liquidity sections concurrently with dual-source ETF fallback."""
    get_json = json_fetcher or (lambda u: cndc._default_fetch_json(u, timeout=6.0))
    get_txt = text_fetcher or (lambda u: _default_fetch_text(u, referer="https://gu.qq.com/", timeout=6.0))
    out: dict[str, Any] = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "breadth": None,
        "sector_flows": None,
        "etf_flows": None,
        "bond_spreads": None,
        "pboc_omo": None,
        "errors": {},
    }
    lock = threading.Lock()

    def _set(key: str, val: Any) -> None:
        with lock:
            out[key] = val

    def _set_err(key: str, msg: str) -> None:
        with lock:
            out["errors"][key] = msg

    def _job_breadth() -> None:
        em_err = ""
        try:
            u_b = f"{DEFAULT_EM_PUSH2_ULIST}?fltt=2&secids=1.000001,0.399001&fields=f12,f14,f2,f3,f6,f104,f105,f106"
            parsed = parse_market_breadth(get_json(u_b))
            if parsed:
                _set("breadth", parsed)
                return
        except Exception as exc:
            em_err = f"{type(exc).__name__}: {str(exc)[:80]}"
        try:
            sqt_b_url = f"{DEFAULT_TENCENT_SQT_BASE}s_sh000001,s_sz399001,bkqtRank_A_sh,bkqtRank_A_sz"
            sqt_b = parse_tencent_market_breadth(get_txt(sqt_b_url))
            if sqt_b:
                _set("breadth", sqt_b)
                return
        except Exception as sqt_exc:
            _set_err("breadth", f"em({em_err or 'empty'}); tencent({type(sqt_exc).__name__}: {str(sqt_exc)[:80]})")
            return
        if em_err:
            _set_err("breadth", em_err)

    def _job_sectors() -> None:
        try:
            u_s = f"{DEFAULT_EM_PUSH2_ULIST}?fltt=2&secids={','.join(MAJOR_INDUSTRY_SECIDS)}&fields=f12,f14,f2,f3,f6,f62,f184"
            _set("sector_flows", parse_sector_flows(get_json(u_s)))
        except Exception as exc:
            _set_err("sector_flows", f"{type(exc).__name__}: {str(exc)[:120]}")

    def _job_etfs() -> None:
        em_err = ""
        try:
            u_e = f"{DEFAULT_EM_PUSH2_ULIST}?fltt=2&secids={','.join(BROAD_ETF_SECIDS)}&fields=f12,f14,f2,f3,f6,f20,f62"
            parsed = parse_etf_flows(get_json(u_e))
            if parsed:
                _set("etf_flows", parsed)
                return
        except Exception as exc:
            em_err = f"{type(exc).__name__}: {str(exc)[:80]}"
        # Automatic fallback to Tencent SQT batch quote when EastMoney push2 returns 502 / timeout
        try:
            sqt_url = f"{DEFAULT_TENCENT_SQT_BASE}{','.join(BROAD_ETF_SQT_CODES)}"
            sqt_parsed = parse_tencent_etf_quotes(get_txt(sqt_url))
            if sqt_parsed:
                _set("etf_flows", sqt_parsed)
                return
        except Exception as sqt_exc:
            _set_err("etf_flows", f"em({em_err or 'empty'}); tencent({type(sqt_exc).__name__}: {str(sqt_exc)[:80]})")
            return
        if em_err:
            _set_err("etf_flows", em_err)

    def _job_bonds() -> None:
        try:
            u_t = cndc.build_datacenter_url(
                "RPTA_WEB_TREASURYYIELD",
                columns="ALL",
                sort_column="SOLAR_DATE",
                page_size=5,
                base_url=cndc._base_url(cfg),
            )
            _set("bond_spreads", parse_treasury_spreads(get_json(u_t)))
        except Exception as exc:
            _set_err("bond_spreads", f"{type(exc).__name__}: {str(exc)[:120]}")

    def _job_omo() -> None:
        try:
            ops = cached_omo_ops if cached_omo_ops is not None else fetch_pboc_omo_operations(text_fetcher=text_fetcher)
            if ops:
                by_tenor: dict[str, dict[str, Any]] = {}
                for op in ops:
                    by_tenor[op["tenor"]] = op
                _set("pboc_omo", {
                    "latest": ops[-1],
                    "latest_7d": by_tenor.get("7D"),
                    "latest_overnight": by_tenor.get("ON"),
                    "recent_count": len(ops),
                    "source": "pboc_pbc_gov_cn",
                })
        except Exception as exc:
            _set_err("pboc_omo", f"{type(exc).__name__}: {str(exc)[:120]}")

    jobs = (_job_breadth, _job_sectors, _job_etfs, _job_bonds, _job_omo)
    if json_fetcher is None and text_fetcher is None:
        with ThreadPoolExecutor(max_workers=5) as pool:
            for fut in [pool.submit(fn) for fn in jobs]:
                fut.result()
    else:
        for fn in jobs:
            fn()

    return out


def save_cn_extended_snapshot(
    root: Path | None = None,
    *,
    ymd: str | None = None,
    snapshot: dict[str, Any] | None = None,
    cached_omo_ops: list[dict[str, Any]] | None = None,
) -> tuple[Path, dict[str, Any]]:
    """Collect (if needed) and atomically persist ``data/daily/cn_extended_YYYYMMDD.json``."""
    base = root or engine_root_dir()
    date_s = ymd or datetime.now().strftime("%Y%m%d")
    doc = snapshot or collect_cn_extended_snapshot(cached_omo_ops=cached_omo_ops)
    target = base / "data" / "daily" / f"cn_extended_{date_s}.json"
    atomic_write_json(target, doc, indent=2)
    return target, doc


def load_latest_cn_extended(root: Path | None = None) -> dict[str, Any]:
    """Load most recent ``data/daily/cn_extended_*.json`` (or ``{}`` when none exists yet)."""
    base = root or engine_root_dir()
    files = sorted(glob.glob(str(base / "data" / "daily" / "cn_extended_*.json")))
    if not files:
        return {}
    doc = read_json_file(Path(files[-1]), default={})
    return doc if isinstance(doc, dict) else {}
