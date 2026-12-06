"""Data source interface & 5-Central-Bank live connector for Investment Agent."""
from __future__ import annotations

import csv
import io
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

import env_config

CONFIG_JSON_PATH = Path(env_config.DATA_DIR) / "data_sources_config.json"
CENTRAL_BANK_SNAPSHOT_PATH = Path(env_config.DATA_DIR) / "central_banks_live.json"
ENV_FILE_PATH = Path(env_config.PROJECT_ROOT) / ".env"

UA = "Mozilla/5.0 (compatible; Google-Agent; +https://developers.google.com/crawling/docs/crawlers-fetchers/google-agent)"

DEFAULT_SOURCES: dict[str, Any] = {
    "FRED_API_KEY": "",
    "FRED_BASE_URL": "https://api.stlouisfed.org/fred",
    "FED_ENDPOINT": "https://fred.stlouisfed.org/graph/fredgraph.csv",
    "HKMA_ENDPOINT": "https://api.hkma.gov.hk/public/market-data-and-statistics",
    "HKMA_BASE_URL": "https://api.hkma.gov.hk/public/market-data-and-statistics",
    "BOJ_ENDPOINT": "https://www.mof.go.jp/english/policy/jgbs/reference/interest_rate/jgbcme.csv",
    "BOJ_ESTAT_BASE_URL": "https://www.stat-search.boj.or.jp",
    "ECB_EUROSTAT_ENDPOINT": "https://data-api.ecb.europa.eu/service/data",
    "ECB_BASE_URL": "https://data-api.ecb.europa.eu/service/data",
    "EUROSTAT_BASE_URL": "https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data",
    "BIS_ENDPOINT": "https://stats.bis.org/api/v1/data",
    "BIS_BASE_URL": "https://stats.bis.org/api/v1/data",
    "TUSHARE_TOKEN": "",
    "AKSHARE_ENABLED": "true",
    "AKSHARE_EASTMONEY_ENABLED": "true",
    "AKSHARE_SINA_ENABLED": "true",
    "AKSHARE_THS_ENABLED": "true",
    "YFINANCE_ENABLED": "true",
    "YAHOO_PROXY": "",
    "YF_PROXY": "",
    "HTTP_PROXY": "",
    "HTTPS_PROXY": "",
    "FINNHUB_API_KEY": "",
    "ALPHAVANTAGE_API_KEY": "",
    "CUSTOM_SOURCE_URL": "",
    "WORLDBANK_BASE_URL": "https://api.worldbank.org/v2",
    "IMF_BASE_URL": "https://dataservices.imf.org/REST/SDMX_JSON.svc",
    "CUSTOM_SOURCES": [],
}


def load_data_source_config() -> dict[str, Any]:
    cfg: dict[str, Any] = dict(DEFAULT_SOURCES)
    if CONFIG_JSON_PATH.exists():
        try:
            saved = json.loads(CONFIG_JSON_PATH.read_text(encoding="utf-8"))
            if isinstance(saved, dict):
                for k, v in saved.items():
                    if v is not None and v != "":
                        cfg[k] = v
        except Exception:
            pass
    for key in DEFAULT_SOURCES:
        if key == "CUSTOM_SOURCES":
            continue
        env_val = os.environ.get(key)
        if env_val is not None and env_val != "":
            cfg[key] = env_val
    return cfg


def _write_env_keys(updates: dict[str, str]) -> None:
    lines: list[str] = []
    if ENV_FILE_PATH.exists():
        try:
            lines = ENV_FILE_PATH.read_text(encoding="utf-8").splitlines()
        except Exception:
            lines = []
    seen: set[str] = set()
    new_lines: list[str] = []
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            new_lines.append(line)
            continue
        k = stripped.split("=", 1)[0].strip()
        if k in updates:
            new_lines.append(f"{k}={updates[k]}")
            seen.add(k)
        else:
            new_lines.append(line)
    for k, v in updates.items():
        if k not in seen:
            new_lines.append(f"{k}={v}")
    try:
        ENV_FILE_PATH.write_text("\n".join(new_lines) + "\n", encoding="utf-8")
    except Exception:
        pass


def save_data_source_config(updates: dict[str, Any]) -> dict[str, Any]:
    cfg = load_data_source_config()
    for k, v in updates.items():
        if v != "" or k in ("FRED_API_KEY", "TUSHARE_TOKEN", "FINNHUB_API_KEY", "ALPHAVANTAGE_API_KEY", "YAHOO_PROXY", "CUSTOM_SOURCE_URL"):
            cfg[k] = v
    for k, def_v in DEFAULT_SOURCES.items():
        if not cfg.get(k) and def_v:
            cfg[k] = def_v
    yproxy = str(cfg.get("YAHOO_PROXY") or cfg.get("YF_PROXY") or "").strip()
    if yproxy and not yproxy.startswith(("http://", "https://")):
        yproxy = f"http://{yproxy}"
    if yproxy:
        cfg["YAHOO_PROXY"] = yproxy
        cfg["YF_PROXY"] = yproxy
        cfg["HTTP_PROXY"] = yproxy
        cfg["HTTPS_PROXY"] = yproxy
    CONFIG_JSON_PATH.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_JSON_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    env_updates: dict[str, str] = {}
    for k, v in cfg.items():
        if k == "CUSTOM_SOURCES":
            continue
        s = str(v or "")
        env_updates[k] = s
        if s:
            os.environ[k] = s
    _write_env_keys(env_updates)
    return cfg


def _http_get_text(url: str, headers: dict[str, str] | None = None, timeout: int = 12) -> tuple[bool, int, str, int]:
    hdrs = {"User-Agent": UA}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, headers=hdrs)
    t0 = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            ms = int((time.time() - t0) * 1000)
            body = resp.read().decode("utf-8", errors="replace")
            return True, resp.status, body, ms
    except urllib.error.HTTPError as exc:
        ms = int((time.time() - t0) * 1000)
        return False, exc.code, f"HTTP {exc.code}: {exc.reason}", ms
    except Exception as exc:
        ms = int((time.time() - t0) * 1000)
        return False, 0, str(exc), ms


def _fetch_fred_csv_tail(series_id: str, limit: int = 60) -> list[tuple[str, float]]:
    url = f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={series_id}"
    ok, _code, body, _ms = _http_get_text(url, timeout=12)
    if not ok or not body:
        return []
    out: list[tuple[str, float]] = []
    for line in body.splitlines()[1:]:
        parts = line.strip().split(",")
        if len(parts) >= 2 and parts[1] not in ("", "."):
            try:
                out.append((parts[0].strip(), float(parts[1].strip())))
            except ValueError:
                continue
    return out[-limit:]


def fetch_hkma_metrics() -> dict[str, Any]:
    """HKMA 香港金管局: 港元利率(HIBOR)、汇率(USD/HKD & EERI)、银行体系流动性(总结余 & 货币基础)"""
    cfg = load_data_source_config()
    base = str(cfg.get("HKMA_ENDPOINT") or DEFAULT_SOURCES["HKMA_ENDPOINT"]).rstrip("/")
    metrics: list[dict[str, Any]] = []
    errors: list[str] = []
    t0 = time.time()

    # 1. HIBOR 港元拆息
    u_hibor = f"{base}/monthly-statistical-bulletin/er-ir/hk-interbank-ir-daily?segment=hibor.fixing&pagesize=30"
    ok, _, body, _ = _http_get_text(u_hibor)
    if ok:
        try:
            recs = (json.loads(body).get("result") or {}).get("records") or []
            if recs:
                latest = recs[0]
                dt = str(latest.get("end_of_day") or "")
                if latest.get("ir_overnight") is not None:
                    metrics.append({
                        "id": "HKMA_HIBOR_ON", "region": "HK", "bank": "HKMA 香港金管局",
                        "category": "港元利率", "name": "香港隔夜 HIBOR 定盘利率",
                        "value": round(float(latest["ir_overnight"]), 4), "unit": "%", "date": dt, "status": "PASS",
                        "series": [float(r["ir_overnight"]) for r in reversed(recs) if r.get("ir_overnight") is not None],
                        "dates": [str(r.get("end_of_day")) for r in reversed(recs) if r.get("ir_overnight") is not None],
                    })
                if latest.get("ir_1m") is not None:
                    metrics.append({
                        "id": "HKMA_HIBOR_1M", "region": "HK", "bank": "HKMA 香港金管局",
                        "category": "港元利率", "name": "香港 1 个月 HIBOR 定盘利率",
                        "value": round(float(latest["ir_1m"]), 4), "unit": "%", "date": dt, "status": "PASS",
                        "series": [float(r["ir_1m"]) for r in reversed(recs) if r.get("ir_1m") is not None],
                        "dates": [str(r.get("end_of_day")) for r in reversed(recs) if r.get("ir_1m") is not None],
                    })
                if latest.get("ir_3m") is not None:
                    metrics.append({
                        "id": "HKMA_HIBOR_3M", "region": "HK", "bank": "HKMA 香港金管局",
                        "category": "港元利率", "name": "香港 3 个月 HIBOR 定盘利率",
                        "value": round(float(latest["ir_3m"]), 4), "unit": "%", "date": dt, "status": "PASS",
                    })
        except Exception as e:
            errors.append(f"HIBOR: {e}")
    else:
        errors.append(f"HIBOR: {body}")

    # 2. 港元汇率 USD/HKD & 港汇指数
    u_fx = f"{base}/monthly-statistical-bulletin/er-ir/er-eeri-daily?pagesize=30"
    ok, _, body, _ = _http_get_text(u_fx)
    if ok:
        try:
            recs = (json.loads(body).get("result") or {}).get("records") or []
            u_recs = [r for r in recs if r.get("usd") is not None]
            if u_recs:
                latest = u_recs[0]
                dt = str(latest.get("end_of_day") or "")
                metrics.append({
                    "id": "HKMA_USDHKD", "region": "HK", "bank": "HKMA 香港金管局",
                    "category": "港元汇率", "name": "美元兑港元汇率 (USD/HKD 联系汇率)",
                    "value": round(float(latest["usd"]), 4), "unit": "HKD", "date": dt, "status": "PASS",
                    "series": [float(r["usd"]) for r in reversed(u_recs)],
                    "dates": [str(r.get("end_of_day")) for r in reversed(u_recs)],
                })
            e_recs = [r for r in recs if r.get("Nominal_effective_exchange_rate_index") is not None or r.get("eeri_nominal") is not None]
            if e_recs:
                ev = e_recs[0].get("Nominal_effective_exchange_rate_index") or e_recs[0].get("eeri_nominal")
                metrics.append({
                    "id": "HKMA_EERI", "region": "HK", "bank": "HKMA 香港金管局",
                    "category": "港元汇率", "name": "港元名义有效汇率指数 (EERI)",
                    "value": round(float(ev), 2), "unit": "Index", "date": str(e_recs[0].get("end_of_day") or ""), "status": "PASS",
                })
        except Exception as e:
            errors.append(f"FX: {e}")

    # 3. 银行体系流动性 (总结余 Aggregate Balance & 货币基础 Monetary Base)
    u_mb = f"{base}/daily-monetary-statistics/daily-figures-monetary-base?pagesize=30"
    ok, _, body, _ = _http_get_text(u_mb)
    if ok:
        try:
            recs = (json.loads(body).get("result") or {}).get("records") or []
            if recs:
                latest = recs[0]
                dt = str(latest.get("end_of_date") or "")
                ab = latest.get("aggr_balance_bf_disc_win")
                mb = latest.get("mb_bf_disc_win_total")
                if ab is not None:
                    metrics.append({
                        "id": "HKMA_AGGR_BAL", "region": "HK", "bank": "HKMA 香港金管局",
                        "category": "银行流动性", "name": "香港银行体系总结余 (Aggregate Balance)",
                        "value": round(float(ab), 1), "unit": "百万港元", "date": dt, "status": "PASS",
                        "series": [float(r["aggr_balance_bf_disc_win"]) for r in reversed(recs) if r.get("aggr_balance_bf_disc_win") is not None],
                        "dates": [str(r.get("end_of_date")) for r in reversed(recs) if r.get("aggr_balance_bf_disc_win") is not None],
                    })
                if mb is not None:
                    metrics.append({
                        "id": "HKMA_MONETARY_BASE", "region": "HK", "bank": "HKMA 香港金管局",
                        "category": "银行流动性", "name": "香港港元货币基础总额 (Monetary Base)",
                        "value": round(float(mb) / 1000.0, 2), "unit": "十亿港元", "date": dt, "status": "PASS",
                    })
        except Exception as e:
            errors.append(f"Liquidity: {e}")

    ms = int((time.time() - t0) * 1000)
    return {"id": "hkma", "name": "HKMA 香港金管局", "ok": len(metrics) > 0, "latency_ms": ms, "metrics": metrics, "errors": errors}


def fetch_boj_metrics() -> dict[str, Any]:
    """BOJ 日本央行: 日元利率(无担保隔夜拆借/10Y JGB)、货币基础/央行总资产、TANKAN 企业景气、日元汇率"""
    t0 = time.time()
    metrics: list[dict[str, Any]] = []
    errors: list[str] = []

    series_specs = [
        ("BOJ_CALL_RATE", "IRSTCI01JPM156N", "日元利率", "日本央行无担保隔夜拆借利率 (TONA/Call Rate)", "%", 1.0),
        ("BOJ_JGB_10Y", "IRLTLT01JPM156N", "日元利率", "日本 10 年期国债收益率 (10Y JGB Yield)", "%", 1.0),
        ("BOJ_TOTAL_ASSETS", "JPNASSETS", "货币基础与资产", "日本央行总资产 / 货币基础规模 (BOJ Assets)", "十亿日元", 0.1),
        ("BOJ_TANKAN_BCI", "CSCICP03JPM665S", "TANKAN 景气", "日本企业与经济景气信心指数 (TANKAN/OECD BCI)", "Index", 1.0),
        ("BOJ_USDJPY", "DEXJPUS", "日元汇率", "美元兑日元即期汇率 (USD/JPY)", "JPY", 1.0),
    ]
    for mid, fred_id, cat, name, unit, scale in series_specs:
        pts = _fetch_fred_csv_tail(fred_id, limit=40)
        if pts:
            dt, val = pts[-1]
            metrics.append({
                "id": mid, "region": "JP", "bank": "BOJ 日本央行",
                "category": cat, "name": name,
                "value": round(val * scale, 4 if unit == "%" else 2), "unit": unit, "date": dt, "status": "PASS",
                "series": [round(p[1] * scale, 4) for p in pts],
                "dates": [p[0] for p in pts],
            })
        else:
            errors.append(f"{mid} ({fred_id}) empty")

    ms = int((time.time() - t0) * 1000)
    return {"id": "boj", "name": "BOJ 日本央行", "ok": len(metrics) > 0, "latency_ms": ms, "metrics": metrics, "errors": errors}


def fetch_fed_metrics() -> dict[str, Any]:
    """Federal Reserve 美联储: 美元利率(EFFR/SOFR)、货币供应量(M2/货币基础)、资产负债表(WALCL/TGA/RRP)"""
    t0 = time.time()
    metrics: list[dict[str, Any]] = []
    errors: list[str] = []

    series_specs = [
        ("FED_EFFR", "DFF", "美元利率", "美联储有效联邦基金利率 (EFFR)", "%", 1.0),
        ("FED_SOFR", "SOFR", "美元利率", "美国担保隔夜融资利率 (SOFR)", "%", 1.0),
        ("FED_M2_SL", "M2SL", "货币供应量", "美国 M2 广义货币供应量", "十亿美元", 1.0),
        ("FED_MONETARY_BASE", "BOGMBASE", "货币供应量", "美联储货币基础总额 (Monetary Base)", "十亿美元", 0.001),
        ("FED_WALCL", "WALCL", "资产负债表", "美联储资产负债表总资产 (Total Assets H.4.1)", "十亿美元", 0.001),
        ("FED_RRP", "RRPONTSYD", "资产负债表", "美联储隔夜逆回购规模 (ON RRP)", "十亿美元", 1.0),
    ]
    for mid, fred_id, cat, name, unit, scale in series_specs:
        pts = _fetch_fred_csv_tail(fred_id, limit=40)
        if pts:
            dt, val = pts[-1]
            metrics.append({
                "id": mid, "region": "US", "bank": "Federal Reserve 美联储",
                "category": cat, "name": name,
                "value": round(val * scale, 2), "unit": unit, "date": dt, "status": "PASS",
                "series": [round(p[1] * scale, 3) for p in pts],
                "dates": [p[0] for p in pts],
            })
        else:
            errors.append(f"{mid} ({fred_id}) empty")

    ms = int((time.time() - t0) * 1000)
    return {"id": "fed", "name": "Federal Reserve 美国美联储", "ok": len(metrics) > 0, "latency_ms": ms, "metrics": metrics, "errors": errors}


def fetch_ecb_metrics() -> dict[str, Any]:
    """European Central Bank 欧洲央行: 欧元利率(DFR/MRO)、货币统计(欧元区M3/总资产)、金融市场(EUR/USD & 10Y长端利率)"""
    t0 = time.time()
    metrics: list[dict[str, Any]] = []
    errors: list[str] = []

    series_specs = [
        ("ECB_DFR_RATE", "ECBDFR", "欧元利率", "欧洲央行存款便利利率 (ECB Deposit Facility Rate)", "%", 1.0),
        ("ECB_LONG_YIELD", "IRLTLT01EZM156N", "金融市场", "欧元区 10 年期主权公债基准收益率", "%", 1.0),
        ("ECB_M3_SUPPLY", "MABMM301EZM189S", "货币统计", "欧元区 M3 广义货币供应量", "十亿欧元", 1e-9),
        ("ECB_TOTAL_ASSETS", "ECBASSETSW", "货币统计", "欧元体系合并资产负债表总额 (Eurosystem Assets)", "十亿欧元", 0.001),
        ("ECB_EURUSD", "DEXUSEU", "金融市场", "欧元兑美元汇率 (EUR/USD)", "USD", 1.0),
    ]
    for mid, fred_id, cat, name, unit, scale in series_specs:
        pts = _fetch_fred_csv_tail(fred_id, limit=40)
        if pts:
            dt, val = pts[-1]
            metrics.append({
                "id": mid, "region": "EA", "bank": "ECB 欧洲央行",
                "category": cat, "name": name,
                "value": round(val * scale, 4 if unit in ("%", "USD") else 2), "unit": unit, "date": dt, "status": "PASS",
                "series": [round(p[1] * scale, 4) for p in pts],
                "dates": [p[0] for p in pts],
            })
        else:
            errors.append(f"{mid} ({fred_id}) empty")

    ms = int((time.time() - t0) * 1000)
    return {"id": "ecb", "name": "European Central Bank 欧洲央行", "ok": len(metrics) > 0, "latency_ms": ms, "metrics": metrics, "errors": errors}


def fetch_bis_metrics() -> dict[str, Any]:
    """BIS 国际清算银行: 全球央行政策利率(WS_CBPOL)、实际有效汇率指数(WS_EER)、私营非金融部门信贷/GDP(WS_TC)"""
    cfg = load_data_source_config()
    base = str(cfg.get("BIS_ENDPOINT") or DEFAULT_SOURCES["BIS_ENDPOINT"]).rstrip("/")
    t0 = time.time()
    metrics: list[dict[str, Any]] = []
    errors: list[str] = []
    hdrs = {"Accept": "application/vnd.sdmx.data+csv;version=1.0.0"}

    # 1. BIS 实际有效汇率 (WS_EER: US, XM, JP, CN, HK)
    u_eer = f"{base}/WS_EER/M.R.B.US+XM+JP+CN+HK?lastNObservations=12&detail=dataonly"
    ok, _, body, _ = _http_get_text(u_eer, headers=hdrs, timeout=15)
    if ok and body:
        try:
            by_area: dict[str, list[tuple[str, float]]] = {}
            reader = csv.DictReader(io.StringIO(body))
            for row in reader:
                area = row.get("REF_AREA", "")
                tp = row.get("TIME_PERIOD", "")
                val = row.get("OBS_VALUE", "")
                if area and tp and val:
                    by_area.setdefault(area, []).append((tp, float(val)))
            area_names = {"US": ("US", "美国美元"), "XM": ("EA", "欧元区欧元"), "JP": ("JP", "日本日元"), "CN": ("CN", "中国人民币"), "HK": ("HK", "中国香港港元")}
            for area_code, (reg_code, label) in area_names.items():
                pts = sorted(by_area.get(area_code, []), key=lambda x: x[0])
                if pts:
                    dt, v = pts[-1]
                    metrics.append({
                        "id": f"BIS_REER_{area_code}", "region": reg_code, "bank": "BIS 国际清算银行",
                        "category": "BIS 有效汇率", "name": f"BIS {label}实际有效汇率指数 (REER Broad)",
                        "value": round(v, 2), "unit": "Index(2020=100)", "date": dt, "status": "PASS",
                        "series": [p[1] for p in pts],
                        "dates": [p[0] for p in pts],
                    })
        except Exception as e:
            errors.append(f"WS_EER: {e}")
    else:
        errors.append(f"WS_EER: {body}")

    # 2. BIS 私营部门总信贷占 GDP 比重 (WS_TC)
    u_tc = f"{base}/WS_TC/Q.US+XM+JP+CN+HK.P.A.M.770.A?lastNObservations=8&detail=dataonly"
    ok, _, body, _ = _http_get_text(u_tc, headers=hdrs, timeout=15)
    if ok and body:
        try:
            by_area_tc: dict[str, list[tuple[str, float]]] = {}
            reader = csv.DictReader(io.StringIO(body))
            for row in reader:
                area = row.get("BORROWERS_CTY", "")
                tp = row.get("TIME_PERIOD", "")
                val = row.get("OBS_VALUE", "")
                if area and tp and val:
                    by_area_tc.setdefault(area, []).append((tp, float(val)))
            for area_code, reg_code, label in [("US", "US", "美国"), ("XM", "EA", "欧元区"), ("JP", "JP", "日本"), ("CN", "CN", "中国"), ("HK", "HK", "中国香港")]:
                pts = sorted(by_area_tc.get(area_code, []), key=lambda x: x[0])
                if pts:
                    dt, v = pts[-1]
                    metrics.append({
                        "id": f"BIS_CREDIT_GDP_{area_code}", "region": reg_code, "bank": "BIS 国际清算银行",
                        "category": "BIS 宏观信贷", "name": f"BIS {label}私营非金融部门信贷/GDP 比率",
                        "value": round(v, 1), "unit": "% of GDP", "date": dt, "status": "PASS",
                        "series": [p[1] for p in pts],
                        "dates": [p[0] for p in pts],
                    })
        except Exception as e:
            errors.append(f"WS_TC: {e}")

    ms = int((time.time() - t0) * 1000)
    return {"id": "bis", "name": "BIS 国际清算银行", "ok": len(metrics) > 0, "latency_ms": ms, "metrics": metrics, "errors": errors}


def fetch_and_cache_central_banks() -> dict[str, Any]:
    """拉取五大央行 (HKMA, BOJ, Fed, ECB, BIS) 全部实时指标并持久化到 data/central_banks_live.json"""
    results: dict[str, Any] = {}
    all_metrics: list[dict[str, Any]] = []
    for fn in (fetch_hkma_metrics, fetch_boj_metrics, fetch_fed_metrics, fetch_ecb_metrics, fetch_bis_metrics):
        try:
            res = fn()
            results[res["id"]] = res
            all_metrics.extend(res.get("metrics") or [])
        except Exception as exc:
            results[fn.__name__] = {"ok": False, "error": str(exc)}
    payload = {
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "banks": results,
        "metrics": all_metrics,
    }
    try:
        CENTRAL_BANK_SNAPSHOT_PATH.parent.mkdir(parents=True, exist_ok=True)
        CENTRAL_BANK_SNAPSHOT_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass
    return payload


def load_cached_central_banks() -> dict[str, Any]:
    if CENTRAL_BANK_SNAPSHOT_PATH.exists():
        try:
            return json.loads(CENTRAL_BANK_SNAPSHOT_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


def list_data_sources() -> list[dict[str, Any]]:
    cfg = load_data_source_config()
    items = [
        {"id": "hkma", "name": "HKMA 香港金管局 (港元利率/汇率/银行流动性)", "configured": True, "base_url": cfg.get("HKMA_ENDPOINT")},
        {"id": "boj", "name": "BOJ 日本央行 (日元利率/货币基础/TANKAN/汇率)", "configured": True, "base_url": cfg.get("BOJ_ENDPOINT")},
        {"id": "fed", "name": "Federal Reserve 美国美联储 (美元利率/M2/资产负债表)", "configured": True, "base_url": cfg.get("FED_ENDPOINT")},
        {"id": "ecb", "name": "European Central Bank 欧洲央行 (欧元利率/M3/金融市场)", "configured": True, "base_url": cfg.get("ECB_EUROSTAT_ENDPOINT")},
        {"id": "bis", "name": "BIS 国际清算银行 (全球政策利率/有效汇率/信贷占比)", "configured": True, "base_url": cfg.get("BIS_ENDPOINT")},
        {"id": "fred", "name": "FRED API (US/Global Macro Key)", "configured": bool(cfg.get("FRED_API_KEY")), "base_url": cfg.get("FRED_BASE_URL")},
        {"id": "akshare", "name": "AkShare (A股/港股/社融)", "configured": str(cfg.get("AKSHARE_ENABLED", "true")).lower() == "true", "base_url": "akshare://cn-hk-macro"},
        {"id": "tushare", "name": "Tushare Pro", "configured": bool(cfg.get("TUSHARE_TOKEN")), "base_url": "https://api.tushare.pro"},
        {"id": "yfinance", "name": "Yahoo Finance (全球股指/商品/美债)", "configured": str(cfg.get("YFINANCE_ENABLED", "true")).lower() == "true", "base_url": "https://query1.finance.yahoo.com"},
        {"id": "finnhub", "name": "Finnhub Market API", "configured": bool(cfg.get("FINNHUB_API_KEY")), "base_url": "https://finnhub.io/api/v1"},
        {"id": "alphavantage", "name": "Alpha Vantage API", "configured": bool(cfg.get("ALPHAVANTAGE_API_KEY")), "base_url": "https://www.alphavantage.co"},
    ]
    return items


def _http_probe(url: str, headers: dict[str, str] | None = None, timeout: int = 8) -> tuple[bool, int, str]:
    ok, status, body, ms = _http_get_text(url, headers=headers, timeout=timeout)
    if ok:
        return True, status, f"OK ({status}, {ms}ms)"
    return False, status, body


def test_data_source(source_id: str) -> dict[str, Any]:
    cfg = load_data_source_config()
    cb_fetchers = {
        "hkma": fetch_hkma_metrics,
        "boj": fetch_boj_metrics,
        "fed": fetch_fed_metrics,
        "ecb": fetch_ecb_metrics,
        "bis": fetch_bis_metrics,
    }
    if source_id in cb_fetchers:
        res = cb_fetchers[source_id]()
        m_list = res.get("metrics") or []
        sample_str = " | ".join(f"{m['name']}: {m['value']}{m['unit']} ({m['date']})" for m in m_list[:4])
        msg = f"连通成功 ({res.get('latency_ms', 0)}ms, 获取 {len(m_list)} 项实时指标) -> {sample_str}" if res.get("ok") else f"连接异常: {res.get('errors')}"
        try:
            cached = load_cached_central_banks()
            banks = cached.get("banks") or {}
            banks[source_id] = res
            merged_metrics = []
            for b in banks.values():
                if isinstance(b, dict):
                    merged_metrics.extend(b.get("metrics") or [])
            CENTRAL_BANK_SNAPSHOT_PATH.parent.mkdir(parents=True, exist_ok=True)
            CENTRAL_BANK_SNAPSHOT_PATH.write_text(
                json.dumps({"updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "banks": banks, "metrics": merged_metrics}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception:
            pass
        return {"id": source_id, "ok": bool(res.get("ok")), "status": 200 if res.get("ok") else 500, "message": msg, "metrics": m_list}

    if source_id == "fred":
        key = cfg.get("FRED_API_KEY", "")
        base = str(cfg.get("FRED_BASE_URL", DEFAULT_SOURCES["FRED_BASE_URL"])).rstrip("/")
        if not key:
            pts = _fetch_fred_csv_tail("DFF", limit=2)
            if pts:
                return {"id": source_id, "ok": True, "status": 200, "message": f"未配 FRED_API_KEY，已自动启用美联储免密钥公开 CSV 通道 (最新 EFFR={pts[-1][1]}% @ {pts[-1][0]})"}
            return {"id": source_id, "ok": False, "message": "Missing FRED_API_KEY"}
        ok, code, msg = _http_probe(f"{base}/series?series_id=GDP&api_key={key}&file_type=json")
        return {"id": source_id, "ok": ok, "status": code, "message": msg}
    if source_id == "yfinance":
        ok, code, msg = _http_probe("https://query1.finance.yahoo.com/v8/finance/chart/%5EGSPC?range=5d&interval=1d")
        return {"id": source_id, "ok": ok, "status": code, "message": msg}
    if source_id == "finnhub":
        key = cfg.get("FINNHUB_API_KEY", "")
        if not key:
            return {"id": source_id, "ok": False, "message": "未配置 FINNHUB_API_KEY (可选)"}
        ok, code, msg = _http_probe(f"https://finnhub.io/api/v1/quote?symbol=AAPL&token={key}")
        return {"id": source_id, "ok": ok, "status": code, "message": msg}
    if source_id == "alphavantage":
        key = cfg.get("ALPHAVANTAGE_API_KEY", "")
        if not key:
            return {"id": source_id, "ok": False, "message": "未配置 ALPHAVANTAGE_API_KEY (可选)"}
        ok, code, msg = _http_probe(f"https://www.alphavantage.co/query?function=TIME_SERIES_DAILY&symbol=IBM&apikey={key}")
        return {"id": source_id, "ok": ok, "status": code, "message": msg}
    if source_id == "akshare":
        try:
            import akshare  # noqa: F401
            return {"id": source_id, "ok": True, "message": "AkShare 模块就绪 (免密钥 A 股/港股/宏观采集可用)"}
        except Exception as exc:
            return {"id": source_id, "ok": False, "message": f"akshare unavailable: {exc}"}
    if source_id == "tushare":
        return {"id": source_id, "ok": bool(cfg.get("TUSHARE_TOKEN")), "message": "Tushare Token 已配置" if cfg.get("TUSHARE_TOKEN") else "未配置 Tushare Token (可选，已由 AkShare 替代)"}
    if source_id == "custom":
        url = str(cfg.get("CUSTOM_SOURCE_URL") or "").strip()
        if not url:
            return {"id": source_id, "ok": False, "message": "未填写自定义数据源 URL"}
        ok, code, msg = _http_probe(url)
        return {"id": source_id, "ok": ok, "status": code, "message": msg}
    return {"id": source_id, "ok": False, "message": f"Unknown data source: {source_id}"}


def test_all_data_sources() -> list[dict[str, Any]]:
    return [test_data_source(item["id"]) for item in list_data_sources()]


CENTRAL_BANK_REGISTRY_ROWS: list[dict[str, str]] = [
    {"id": "HKMA_HIBOR_ON", "name": "香港隔夜 HIBOR 定盘利率", "region": "HK", "primary": "HKMA 香港金管局 API", "fallback": "港元利率 (er-ir/hk-interbank-ir-daily)", "status": "active"},
    {"id": "HKMA_HIBOR_1M", "name": "香港 1 个月 HIBOR 定盘利率", "region": "HK", "primary": "HKMA 香港金管局 API", "fallback": "港元利率 (er-ir/hk-interbank-ir-daily)", "status": "active"},
    {"id": "HKMA_USDHKD", "name": "美元兑港元汇率 (USD/HKD)", "region": "HK", "primary": "HKMA 香港金管局 API", "fallback": "港元汇率 (er-ir/er-eeri-daily)", "status": "active"},
    {"id": "HKMA_AGGR_BAL", "name": "香港银行体系总结余", "region": "HK", "primary": "HKMA 香港金管局 API", "fallback": "银行流动性 (daily-figures-monetary-base)", "status": "active"},
    {"id": "HKMA_MONETARY_BASE", "name": "香港港元货币基础总额", "region": "HK", "primary": "HKMA 香港金管局 API", "fallback": "银行流动性 (daily-figures-monetary-base)", "status": "active"},
    {"id": "BOJ_CALL_RATE", "name": "日本央行无担保隔夜拆借利率 (TONA)", "region": "JP", "primary": "BOJ 日本央行 / FRED", "fallback": "日元利率 (IRSTCI01JPM156N)", "status": "active"},
    {"id": "BOJ_JGB_10Y", "name": "日本 10 年期国债收益率", "region": "JP", "primary": "BOJ 日本央行 / MOF", "fallback": "日元利率 (IRLTLT01JPM156N)", "status": "active"},
    {"id": "BOJ_TOTAL_ASSETS", "name": "日本央行总资产 / 货币基础规模", "region": "JP", "primary": "BOJ 日本央行 API", "fallback": "货币基础 (JPNASSETS)", "status": "active"},
    {"id": "BOJ_TANKAN_BCI", "name": "日本企业景气信心指数 (TANKAN/BCI)", "region": "JP", "primary": "BOJ 日本央行 / OECD", "fallback": "TANKAN 景气 (CSCICP03JPM665S)", "status": "active"},
    {"id": "BOJ_USDJPY", "name": "美元兑日元即期汇率 (USD/JPY)", "region": "JP", "primary": "BOJ 日本央行 / FRED", "fallback": "日元汇率 (DEXJPUS)", "status": "active"},
    {"id": "FED_EFFR", "name": "美联储有效联邦基金利率 (EFFR)", "region": "US", "primary": "Federal Reserve 美联储", "fallback": "美元利率 (DFF)", "status": "active"},
    {"id": "FED_SOFR", "name": "美国担保隔夜融资利率 (SOFR)", "region": "US", "primary": "Federal Reserve 美联储", "fallback": "美元利率 (SOFR)", "status": "active"},
    {"id": "FED_M2_SL", "name": "美国 M2 广义货币供应量", "region": "US", "primary": "Federal Reserve 美联储", "fallback": "货币供应量 (M2SL)", "status": "active"},
    {"id": "FED_MONETARY_BASE", "name": "美联储货币基础总额 (Monetary Base)", "region": "US", "primary": "Federal Reserve 美联储", "fallback": "货币供应量 (BOGMBASE)", "status": "active"},
    {"id": "FED_WALCL", "name": "美联储资产负债表总资产 (H.4.1 WALCL)", "region": "US", "primary": "Federal Reserve 美联储", "fallback": "资产负债表 (WALCL)", "status": "active"},
    {"id": "FED_RRP", "name": "美联储隔夜逆回购规模 (ON RRP)", "region": "US", "primary": "Federal Reserve 美联储", "fallback": "资产负债表 (RRPONTSYD)", "status": "active"},
    {"id": "ECB_DFR_RATE", "name": "欧洲央行存款便利利率 (DFR)", "region": "EA", "primary": "ECB 欧洲央行 API", "fallback": "欧元利率 (ECBDFR)", "status": "active"},
    {"id": "ECB_LONG_YIELD", "name": "欧元区 10 年期公债基准收益率", "region": "EA", "primary": "ECB 欧洲央行 API", "fallback": "金融市场 (IRLTLT01EZM156N)", "status": "active"},
    {"id": "ECB_M3_SUPPLY", "name": "欧元区 M3 广义货币供应量", "region": "EA", "primary": "ECB 欧洲央行 API", "fallback": "货币统计 (MABMM301EZM189S)", "status": "active"},
    {"id": "ECB_TOTAL_ASSETS", "name": "欧元体系合并资产负债表总额", "region": "EA", "primary": "ECB 欧洲央行 API", "fallback": "货币统计 (ECBASSETSW)", "status": "active"},
    {"id": "ECB_EURUSD", "name": "欧元兑美元汇率 (EUR/USD)", "region": "EA", "primary": "ECB 欧洲央行 API", "fallback": "金融市场 (DEXUSEU)", "status": "active"},
    {"id": "BIS_REER_US", "name": "BIS 美元实际有效汇率指数 (REER)", "region": "US", "primary": "BIS 国际清算银行 SDMX", "fallback": "WS_EER (M.R.B.US)", "status": "active"},
    {"id": "BIS_REER_XM", "name": "BIS 欧元实际有效汇率指数 (REER)", "region": "EA", "primary": "BIS 国际清算银行 SDMX", "fallback": "WS_EER (M.R.B.XM)", "status": "active"},
    {"id": "BIS_REER_JP", "name": "BIS 日元实际有效汇率指数 (REER)", "region": "JP", "primary": "BIS 国际清算银行 SDMX", "fallback": "WS_EER (M.R.B.JP)", "status": "active"},
    {"id": "BIS_REER_CN", "name": "BIS 人民币实际有效汇率指数 (REER)", "region": "CN", "primary": "BIS 国际清算银行 SDMX", "fallback": "WS_EER (M.R.B.CN)", "status": "active"},
    {"id": "BIS_REER_HK", "name": "BIS 港元实际有效汇率指数 (REER)", "region": "HK", "primary": "BIS 国际清算银行 SDMX", "fallback": "WS_EER (M.R.B.HK)", "status": "active"},
    {"id": "BIS_CREDIT_GDP_US", "name": "BIS 美国私营部门信贷/GDP 比率", "region": "US", "primary": "BIS 国际清算银行 SDMX", "fallback": "WS_TC (Q.US.P.A.M.770.A)", "status": "active"},
    {"id": "BIS_CREDIT_GDP_CN", "name": "BIS 中国私营部门信贷/GDP 比率", "region": "CN", "primary": "BIS 国际清算银行 SDMX", "fallback": "WS_TC (Q.CN.P.A.M.770.A)", "status": "active"},
]


def get_registry_source_mapping() -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = list(CENTRAL_BANK_REGISTRY_ROWS)
    reg_path = Path(env_config.CONFIG_DIR) / "metric_registry.json"
    if not reg_path.exists():
        return rows
    try:
        data = json.loads(reg_path.read_text(encoding="utf-8"))
        metrics = data.get("metrics", data) if isinstance(data, dict) else data
        items = list(metrics.values()) if isinstance(metrics, dict) else (metrics if isinstance(metrics, list) else [])
        for info in items:
            if not isinstance(info, dict):
                continue
            mid = str(info.get("metric_id") or info.get("id") or "")
            name = str(info.get("display_name") or info.get("name") or mid)
            econ = str(info.get("economy") or "")
            src = str(info.get("source") or info.get("provider") or "unknown")
            fb = str(info.get("fallback_source") or info.get("frequency") or "本地快照回退")
            st = str(info.get("status") or "active")
            rows.append({
                "id": mid,
                "metric_id": mid,
                "name": name,
                "region": econ,
                "economy": econ,
                "primary": src,
                "source": src,
                "fallback": fb,
                "frequency": str(info.get("frequency") or ""),
                "status": st,
            })
        return rows
    except Exception:
        return rows


get_indicator_source_map = get_registry_source_mapping

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0


def _build_sub_cmd(script_rel: str, *args: str) -> list[str]:
    if getattr(sys, "frozen", False):
        if Path(script_rel).name == "ia_cli.py":
            return [sys.executable, "--mode", "cli", *args]
        return [sys.executable, "--mode", "script", script_rel, *args]
    base = Path(getattr(sys, "_MEIPASS", env_config.PROJECT_ROOT))
    cand = base / script_rel
    if not cand.exists():
        cand = Path(env_config.PROJECT_ROOT) / script_rel
    return [sys.executable, str(cand), *args]


def run_ia_cli_command(args: list[str], timeout: int = 120) -> dict[str, Any]:
    cmd = _build_sub_cmd("ia_cli.py", *args)
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            cwd=str(env_config.PROJECT_ROOT),
            creationflags=_NO_WINDOW,
        )
        return {"ok": proc.returncode == 0, "returncode": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr}
    except Exception as exc:
        return {"ok": False, "returncode": -1, "stdout": "", "stderr": str(exc)}


def run_macro_update() -> dict[str, Any]:
    fetch_and_cache_central_banks()
    return run_ia_cli_command(["update", "--yes", "--allow-revision", "--revision-reason", "desktop_ui_update"], timeout=600)


def run_system_doctor() -> dict[str, Any]:
    return run_ia_cli_command(["doctor"], timeout=120)


COLLECTOR_GROUPS: dict[str, dict[str, Any]] = {
    "all": {
        "label": "全部采集管线 + 五大央行 + 快照构建",
        "scripts": [
            "__CENTRAL_BANKS__",
            "global_market_collector.py",
            "china_market_collector.py",
            "macro_collector.py",
            "rate_expectations.py",
            "japan_rate_collector.py",
            "jp_market_collector.py",
            "ea_market_collector.py",
            "shiller_collector.py",
            "snapshot_builder.py",
        ],
    },
    "central_banks": {
        "label": "五大央行实时接口 (HKMA / BOJ / Fed / ECB / BIS)",
        "scripts": ["__CENTRAL_BANKS__"],
    },
    "global": {"label": "全球市场 (Yahoo 免密钥)", "scripts": ["global_market_collector.py", "snapshot_builder.py"]},
    "macro": {"label": "美欧宏观 (FRED/ECB)", "scripts": ["__CENTRAL_BANKS__", "macro_collector.py", "ea_market_collector.py", "snapshot_builder.py"]},
    "china": {"label": "中国与港股 (AkShare/Tushare/HKMA)", "scripts": ["__CENTRAL_BANKS__", "china_market_collector.py", "snapshot_builder.py"]},
    "japan": {"label": "日本利率与市场 (BOJ/MOF)", "scripts": ["__CENTRAL_BANKS__", "japan_rate_collector.py", "jp_market_collector.py", "snapshot_builder.py"]},
    "valuation": {"label": "Shiller 估值与利率预期", "scripts": ["shiller_collector.py", "rate_expectations.py", "snapshot_builder.py"]},
}


def run_macro_update_with_progress(group: str = "all", progress_cb: Any = None) -> dict[str, Any]:
    cfg = COLLECTOR_GROUPS.get(group, COLLECTOR_GROUPS["all"])
    scripts_dir = Path(getattr(sys, "_MEIPASS", env_config.PROJECT_ROOT)) / "scripts"
    if not scripts_dir.exists():
        scripts_dir = Path(env_config.PROJECT_ROOT) / "scripts"

    raw_steps = cfg["scripts"]
    total = max(1, len(raw_steps))
    logs: list[str] = []
    all_ok = True

    for idx, name in enumerate(raw_steps, start=1):
        pct_start = int(((idx - 1) / total) * 90) + 5
        if name == "__CENTRAL_BANKS__":
            if progress_cb:
                progress_cb(pct_start, f"[{idx}/{total}] 正在拉取五大央行 (HKMA / BOJ / Fed / ECB / BIS) 实时数据...")
            cb_data = fetch_and_cache_central_banks()
            cb_cnt = len(cb_data.get("metrics") or [])
            logs.append(f"=== 五大央行实时接口 (HKMA/BOJ/Fed/ECB/BIS) ===\n成功获取 {cb_cnt} 项央行核心指标 (已写入 central_banks_live.json)")
            if progress_cb:
                progress_cb(int((idx / total) * 95), f"[{idx}/{total}] 五大央行拉取完成 ({cb_cnt} 项指标)")
            continue

        script_path = scripts_dir / name
        if not script_path.exists():
            continue
        if progress_cb:
            progress_cb(pct_start, f"[{idx}/{total}] 正在运行 {script_path.name} ...")
        try:
            proc = subprocess.run(
                _build_sub_cmd(f"scripts/{script_path.name}", *(["--allow-revision", "--revision-reason", "incremental_ui_update"] if script_path.name == "snapshot_builder.py" else [])),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=180,
                cwd=str(env_config.PROJECT_ROOT),
                creationflags=_NO_WINDOW,
            )
            if proc.returncode != 0:
                all_ok = False
            logs.append(f"=== {script_path.name} (rc={proc.returncode}) ===\n{proc.stdout}\n{proc.stderr}".strip())
        except Exception as exc:
            all_ok = False
            logs.append(f"=== {script_path.name} (error) ===\n{exc}")
        pct_done = int((idx / total) * 95)
        if progress_cb:
            progress_cb(pct_done, f"[{idx}/{total}] {script_path.name} 完成")

    if progress_cb:
        progress_cb(100, f"{cfg['label']} 采集完成")
    return {"ok": all_ok, "returncode": 0 if all_ok else 1, "stdout": "\n\n".join(logs), "stderr": "", "group": group}
