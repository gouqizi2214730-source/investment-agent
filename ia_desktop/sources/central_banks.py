"""Five Central Banks & Global Institutions real-time collectors (HKMA, BOJ/MOF, Fed, ECB/Eurostat, BIS/IMF)."""
from __future__ import annotations

import csv
import io
import json
import math
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from typing import Any

from ia_desktop.core.config import DEFAULT_SOURCE_CONFIG, get_endpoint
from ia_desktop.net import transport
from ia_desktop.sources.parsers import fetch_fred_batch, make_metric_entry


def _extract_pts(records: list[dict[str, Any]], date_key: str, val_key: str) -> list[tuple[str, float]]:
    pts: list[tuple[str, float]] = []
    for r in records:
        d = r.get(date_key)
        raw_v = r.get(val_key)
        if not d or raw_v in (None, "", "*", "-", "N/A"):
            continue
        try:
            fv = float(raw_v)
            if math.isfinite(fv):
                pts.append((str(d), fv))
        except (TypeError, ValueError):
            continue
    return pts


def fetch_hkma_all(timeout: float = 16.0) -> dict[str, Any]:
    """HKMA 香港金管局全量数据: 港元利率、汇率、货币基础、银行同业流动性、外汇基金票据及债券、客户存款、按揭信贷"""
    t0 = time.perf_counter()
    base = get_endpoint("HKMA_ENDPOINT")
    metrics: dict[str, dict[str, Any]] = {}
    errors: list[str] = []

    hkma_tasks = [
        ("hibor", f"{base}/monthly-statistical-bulletin/er-ir/hk-interbank-ir-daily?segment=hibor.fixing&pagesize=35"),
        ("fx", f"{base}/monthly-statistical-bulletin/er-ir/er-eeri-daily?pagesize=35"),
        ("mb", f"{base}/daily-monetary-statistics/daily-figures-monetary-base?pagesize=35"),
        ("liq", f"{base}/daily-monetary-statistics/daily-figures-interbank-liquidity?pagesize=30"),
        ("dep", f"{base}/monthly-statistical-bulletin/banking/customer-deposits-by-type-hkd-fc?pagesize=24"),
        ("mtg", f"{base}/monthly-statistical-bulletin/banking/residential-mortgage-survey?pagesize=24"),
    ]
    fetched: dict[str, tuple[bool, str]] = {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        fmap = {pool.submit(transport._http_get_text, u, timeout): k for k, u in hkma_tasks}
        for f in as_completed(fmap):
            k = fmap[f]
            ok, _, body, _ = f.result()
            fetched[k] = (ok, body)

    # (A) 港元同业拆息 HIBOR 定盘 (隔夜 / 1周 / 1个月 / 3个月 / 6个月 / 12个月)
    ok1, body1 = fetched.get("hibor", (False, ""))
    if ok1:
        try:
            records = json.loads(body1).get("result", {}).get("records", [])
            records = sorted(records, key=lambda r: str(r.get("end_of_day", "")))
            for field, mid, label in [
                ("ir_overnight", "HKMA_HIBOR_ON", "香港隔夜 HIBOR 定盘利率"),
                ("ir_1w", "HKMA_HIBOR_1W", "香港 1 周 HIBOR 定盘利率"),
                ("ir_1m", "HKMA_HIBOR_1M", "香港 1 个月 HIBOR 定盘利率"),
                ("ir_3m", "HKMA_HIBOR_3M", "香港 3 个月 HIBOR 定盘利率"),
                ("ir_6m", "HKMA_HIBOR_6M", "香港 6 个月 HIBOR 定盘利率"),
                ("ir_12m", "HKMA_HIBOR_12M", "香港 12 个月 HIBOR 定盘利率"),
            ]:
                pts = _extract_pts(records, "end_of_day", field)
                if pts:
                    metrics[mid] = make_metric_entry(mid, "HK", "HKMA 香港金管局", "港元利率", label, "%", pts)
        except Exception as exc:
            errors.append(f"HIBOR parse: {exc}")
    else:
        errors.append(f"HIBOR HTTP: {body1}")

    # (B) 港元汇率 (USD/HKD, CNY/HKD) 与有效汇率指数 (EERI)
    ok2, body2 = fetched.get("fx", (False, ""))
    if ok2:
        try:
            records = json.loads(body2).get("result", {}).get("records", [])
            records = sorted(records, key=lambda r: str(r.get("end_of_day", "")))
            for field, mid, label, cat, unit in [
                ("usd", "HKMA_USDHKD", "美元兑港元汇率 (USD/HKD)", "港元汇率", "HKD"),
                ("cny", "HKMA_CNYHKD", "人民币兑港元汇率 (CNY/HKD)", "港元汇率", "HKD"),
                ("neeri_2020_trade_wgt", "HKMA_EERI", "香港港汇贸易加权名义有效汇率指数 (EERI)", "港元汇率", "指数"),
            ]:
                pts = _extract_pts(records, "end_of_day", field)
                if pts:
                    metrics[mid] = make_metric_entry(mid, "HK", "HKMA 香港金管局", cat, label, unit, pts)
        except Exception as exc:
            errors.append(f"HKD FX parse: {exc}")
    else:
        errors.append(f"HKD FX HTTP: {body2}")

    # (C) 货币基础每日统计 (总结余、货币基础总额、未偿还外汇基金票据及债券、负债证明书)
    ok3, body3 = fetched.get("mb", (False, ""))
    if ok3:
        try:
            records = json.loads(body3).get("result", {}).get("records", [])
            records = sorted(records, key=lambda r: str(r.get("end_of_date", "")))
            for field, mid, label in [
                ("aggr_balance_bf_disc_win", "HKMA_AGGR_BAL", "香港银行体系总结余 (Aggregate Balance)"),
                ("mb_bf_disc_win_total", "HKMA_MONETARY_BASE", "香港港元货币基础总额 (Monetary Base)"),
                ("outstanding_efbn", "HKMA_EFBN_OUTSTANDING", "香港未偿还外汇基金票据及债券总额"),
                ("cert_of_indebt", "HKMA_CERT_INDEBT", "香港银行负债证明书总额"),
            ]:
                pts = _extract_pts(records, "end_of_date", field)
                if pts:
                    metrics[mid] = make_metric_entry(mid, "HK", "HKMA 香港金管局", "银行流动性与货币基础", label, "百万港元", pts)
        except Exception as exc:
            errors.append(f"Monetary base parse: {exc}")
    else:
        errors.append(f"Monetary base HTTP: {body3}")

    # (D) 银行同业流动性每日指标 (贴现窗基本利率、日间总结余流动性峰值)
    ok4, body4 = fetched.get("liq", (False, ""))
    if ok4:
        try:
            records = json.loads(body4).get("result", {}).get("records", [])
            records = sorted(records, key=lambda r: str(r.get("end_of_date", "")))
            for field, mid, label, cat, unit in [
                ("disc_win_base_rate", "HKMA_BASE_RATE", "香港金管局贴现窗基本利率 (Base Rate)", "港元利率", "%"),
                ("intraday_movements_of_aggregate_balance_at_1600", "HKMA_INTRADAY_LIQ", "香港银行体系日间总结余头寸 (16:00)", "银行流动性与货币基础", "百万港元"),
            ]:
                pts = _extract_pts(records, "end_of_date", field)
                if pts:
                    metrics[mid] = make_metric_entry(mid, "HK", "HKMA 香港金管局", cat, label, unit, pts)
        except Exception as exc:
            errors.append(f"Interbank liq parse: {exc}")
    else:
        errors.append(f"Interbank liq HTTP: {body4}")

    # (E) 银行体系客户存款统计 (总存款、港元存款、外币存款)
    ok5, body5 = fetched.get("dep", (False, ""))
    if ok5:
        try:
            records = json.loads(body5).get("result", {}).get("records", [])
            records = sorted(records, key=lambda r: str(r.get("end_of_month", "")))
            for field, mid, label in [
                ("all_ais_total", "HKMA_DEPOSITS_TOTAL", "香港认可机构客户存款总额"),
                ("all_ais_hkd", "HKMA_DEPOSITS_HKD", "香港认可机构港元客户存款总额"),
                ("all_ais_fc", "HKMA_DEPOSITS_FC", "香港认可机构外币客户存款总额"),
            ]:
                pts = _extract_pts(records, "end_of_month", field)
                if pts:
                    metrics[mid] = make_metric_entry(mid, "HK", "HKMA 香港金管局", "银行存款与信贷", label, "百万港元", pts)
        except Exception as exc:
            errors.append(f"Deposits parse: {exc}")
    else:
        errors.append(f"Deposits HTTP: {body5}")

    # (F) 住宅按揭贷款每月统计 (未偿还按揭总额、新批出按揭额、按揭拖欠比率)
    ok6, body6 = fetched.get("mtg", (False, ""))
    if ok6:
        try:
            records = json.loads(body6).get("result", {}).get("records", [])
            records = sorted(records, key=lambda r: str(r.get("end_of_month", "")))
            for field, mid, label, unit in [
                ("outstanding_loans_amt", "HKMA_MORTGAGE_OUTSTANDING", "香港未偿还住宅按揭贷款总额", "百万港元"),
                ("new_loans_approved_amt", "HKMA_MORTGAGE_NEW_APPROVED", "香港当月新批出住宅按揭贷款额", "百万港元"),
                ("delinquency_ratio", "HKMA_MORTGAGE_DELINQUENCY", "香港住宅按揭贷款拖欠比率", "%"),
            ]:
                pts = _extract_pts(records, "end_of_month", field)
                if pts:
                    metrics[mid] = make_metric_entry(mid, "HK", "HKMA 香港金管局", "银行存款与信贷", label, unit, pts)
        except Exception as exc:
            errors.append(f"Mortgage parse: {exc}")
    else:
        errors.append(f"Mortgage HTTP: {body6}")

    ms = int((time.perf_counter() - t0) * 1000)
    return {"id": "hkma", "name": "HKMA 香港金管局", "ok": len(metrics) > 0, "latency_ms": ms, "metrics": metrics, "errors": errors}


def fetch_boj_all(timeout: float = 14.0) -> dict[str, Any]:
    """BOJ 日本央行 & 日本财务省全量数据: 日元利率、JGB收益率曲线、货币基础、TANKAN短观、汇率、GDP、CPI通胀、就业、工业生产、出口"""
    t0 = time.perf_counter()
    metrics: dict[str, dict[str, Any]] = {}
    errors: list[str] = []

    # (A) 日本财务省 MOF 实时国债收益率曲线 (JGB 2Y / 5Y / 10Y / 30Y)
    mof_url = get_endpoint("BOJ_ESTAT_ENDPOINT")
    ok_mof, _, body_mof, _ = transport._http_get_text(mof_url, timeout=timeout)
    if ok_mof:
        try:
            header = None
            rows_by_tenor: dict[str, list[tuple[str, float]]] = {"2Y": [], "5Y": [], "10Y": [], "30Y": []}
            for line in body_mof.splitlines():
                cells = [c.strip() for c in line.split(",")]
                if not cells or not cells[0]:
                    continue
                if cells[0] == "Date":
                    header = cells
                    continue
                if header and len(cells) == len(header) and "/" in cells[0]:
                    try:
                        y, m, d = cells[0].split("/")
                        obs_d = f"{int(y):04d}-{int(m):02d}-{int(d):02d}"
                        col_map = dict(zip(header, cells, strict=False))
                        for t_col in ("2Y", "5Y", "10Y", "30Y"):
                            raw_v = col_map.get(t_col, "")
                            if raw_v and raw_v != "-":
                                rows_by_tenor[t_col].append((obs_d, float(raw_v)))
                    except Exception:
                        pass
            for t_col, mid, label in [
                ("2Y", "BOJ_JGB_2Y", "日本 2 年期国债收益率 (JGB 2Y)"),
                ("5Y", "BOJ_JGB_5Y", "日本 5 年期国债收益率 (JGB 5Y)"),
                ("10Y", "BOJ_JGB_10Y", "日本 10 年期国债收益率 (JGB 10Y)"),
                ("30Y", "BOJ_JGB_30Y", "日本 30 年期国债收益率 (JGB 30Y)"),
            ]:
                pts = rows_by_tenor.get(t_col, [])
                if pts:
                    metrics[mid] = make_metric_entry(mid, "JP", "BOJ 日本央行 / MOF", "日元利率与国债曲线", label, "%", pts)
        except Exception as exc:
            errors.append(f"MOF JGB parse: {exc}")

    # (B) BOJ & 日本宏观全维度序列 (并行拉取)
    series_defs = [
        ("IRSTCI01JPM156N", "BOJ_CALL_RATE", "日本央行无担保隔夜拆借利率 (TONA)", "日元利率与国债曲线", "%"),
        ("IRLTLT01JPM156N", "BOJ_JGB_10Y_LONG", "日本 10 年期国债长期基准收益率", "日元利率与国债曲线", "%"),
        ("JPNASSETS", "BOJ_TOTAL_ASSETS", "日本央行资产负债表总资产 / 货币基础", "货币基础与央行资产", "亿日元"),
        ("CSCICP03JPM665S", "BOJ_TANKAN_BCI", "日本企业景气信心指数 (TANKAN / BCI)", "TANKAN 企业短观", "指数"),
        ("DEXJPUS", "BOJ_USDJPY", "美元兑日元即期汇率 (USD/JPY)", "日元汇率", "JPY"),
        ("JPNRGDPEXP", "BOJ_REAL_GDP", "日本实际国内生产总值 (Real GDP)", "日本经济增长与通胀", "十亿日元"),
        ("JPNCPIALLMINMEI", "BOJ_CPI_INDEX", "日本全国消费者物价指数 (CPI)", "日本经济增长与通胀", "指数(2015=100)"),
        ("LRUN64TTJPM156S", "BOJ_UNEMPLOYMENT", "日本全国失业率", "日本就业与实体经济", "%"),
        ("JPNPROINDMISMEI", "BOJ_IND_PROD", "日本工业生产总指数", "日本就业与实体经济", "指数(2015=100)"),
        ("XTEXVA01JPM667S", "BOJ_EXPORTS", "日本商品出口总额", "日本就业与实体经济", "美元口径"),
    ]
    batch_m, batch_err = fetch_fred_batch(series_defs, "JP", "BOJ 日本央行", timeout=timeout)
    if "BOJ_JGB_10Y" not in metrics and "BOJ_JGB_10Y_LONG" in batch_m:
        item = dict(batch_m["BOJ_JGB_10Y_LONG"], id="BOJ_JGB_10Y")
        metrics["BOJ_JGB_10Y"] = item
    metrics.update(batch_m)
    errors.extend(batch_err)

    # (C) 日本总务省统计局 2025基准东京都区部 CPI 同比 (stat.go.jp 官方公开 CSV)
    try:
        from ia_desktop.sources.jp_cpi import fetch_tokyo_cpi_yoy

        tokyo_pts, _ = fetch_tokyo_cpi_yoy(timeout=min(timeout, 10.0))
        if tokyo_pts:
            metrics["BOJ_TOKYO_CPI_YOY"] = make_metric_entry(
                "BOJ_TOKYO_CPI_YOY",
                "JP",
                "日本总务省统计局 (stat.go.jp)",
                "日本经济增长与通胀",
                "日本东京都区部 CPI 同比通胀率 (含生鲜食品综合)",
                "%",
                tokyo_pts,
            )
    except Exception:
        pass

    ms = int((time.perf_counter() - t0) * 1000)
    return {"id": "boj", "name": "BOJ 日本央行", "ok": len(metrics) > 0, "latency_ms": ms, "metrics": metrics, "errors": errors}


def fetch_fed_all(timeout: float = 14.0) -> dict[str, Any]:
    """Federal Reserve 美联储全量数据: 利率与收益率曲线、货币供应量、H.4.1资产负债表、信用利差与金融条件、CPI/PCE通胀、GDP与非农就业、房地产"""
    t0 = time.perf_counter()
    series_defs = [
        # 1. 美元政策利率与美债收益率曲线
        ("DFF", "FED_EFFR", "美联储有效联邦基金利率 (EFFR)", "美元利率与美债曲线", "%"),
        ("SOFR", "FED_SOFR", "美国担保隔夜融资利率 (SOFR)", "美元利率与美债曲线", "%"),
        ("DGS2", "FED_UST_2Y", "美国 2 年期国债收益率 (UST 2Y)", "美元利率与美债曲线", "%"),
        ("DGS5", "FED_UST_5Y", "美国 5 年期国债收益率 (UST 5Y)", "美元利率与美债曲线", "%"),
        ("DGS10", "FED_UST_10Y", "美国 10 年期国债收益率 (UST 10Y)", "美元利率与美债曲线", "%"),
        ("DGS30", "FED_UST_30Y", "美国 30 年期国债收益率 (UST 30Y)", "美元利率与美债曲线", "%"),
        ("T10Y2Y", "FED_CURVE_10Y2Y", "美债 10Y-2Y 期限利差斜率", "美元利率与美债曲线", "百分点"),
        ("DFII10", "FED_TIPS_10Y", "美国 10 年期实际利率 (10Y TIPS)", "美元利率与美债曲线", "%"),
        ("T10YIE", "FED_BEI_10Y", "美国 10 年期盈亏平衡通胀率 (10Y BEI)", "美元利率与美债曲线", "%"),
        # 2. 货币供应量与美联储 H.4.1 资产负债表
        ("M2SL", "FED_M2_SL", "美国 M2 广义货币供应量", "货币供应与资产负债表", "十亿美元"),
        ("BOGMBASE", "FED_MONETARY_BASE", "美联储货币基础总额 (Monetary Base)", "货币供应与资产负债表", "百万美元"),
        ("WALCL", "FED_WALCL", "美联储总资产规模 (H.4.1 WALCL)", "货币供应与资产负债表", "百万美元"),
        ("RRPONTSYD", "FED_RRP", "美联储隔夜逆回购规模 (ON RRP)", "货币供应与资产负债表", "十亿美元"),
        ("WTREGEN", "FED_TGA", "美国财政部一般账户余额 (TGA)", "货币供应与资产负债表", "百万美元"),
        ("WRESBAL", "FED_RESERVES", "美国银行体系准备金余额", "货币供应与资产负债表", "百万美元"),
        # 3. 信用利差与金融条件
        ("BAMLH0A0HYM2", "FED_HY_OAS", "美国高收益债信用利差 (ICE BofA HY OAS)", "信用利差与金融条件", "%"),
        ("BAMLC0A0CM", "FED_IG_OAS", "美国投资级企业债利差 (ICE BofA IG OAS)", "信用利差与金融条件", "%"),
        ("NFCI", "FED_NFCI", "芝加哥联储国家金融条件指数 (NFCI)", "信用利差与金融条件", "指数"),
        ("VIXCLS", "FED_VIX", "CBOE 标普500波动率恐慌指数 (VIX)", "信用利差与金融条件", "指数"),
        ("DTWEXBGS", "FED_USD_BROAD", "美联储广义贸易加权美元指数", "信用利差与金融条件", "指数"),
        # 4. 通胀与物价
        ("CPIAUCSL", "FED_CPI", "美国消费者物价指数 (CPI)", "美国通胀与物价", "指数(1982-84=100)"),
        ("CPILFESL", "FED_CORE_CPI", "美国核心消费者物价指数 (Core CPI)", "美国通胀与物价", "指数(1982-84=100)"),
        ("PCEPI", "FED_PCE", "美国个人消费支出物价指数 (PCE)", "美国通胀与物价", "指数(2017=100)"),
        ("PCEPILFE", "FED_CORE_PCE", "美国核心 PCE 物价指数 (美联储首选通胀锚)", "美国通胀与物价", "指数(2017=100)"),
        # 5. 实体经济、就业与房地产
        ("GDPC1", "FED_REAL_GDP", "美国实际国内生产总值 (Real GDP, 年化)", "美国增长、就业与地产", "十亿美元"),
        ("UNRATE", "FED_UNRATE", "美国全国失业率 (U-3)", "美国增长、就业与地产", "%"),
        ("PAYEMS", "FED_NFP", "美国非农就业总人数 (NFP)", "美国增长、就业与地产", "千人"),
        ("ICSA", "FED_ICSA", "美国当周初请失业金人数 (Initial Claims)", "美国增长、就业与地产", "人"),
        ("INDPRO", "FED_INDPRO", "美国工业生产总指数", "美国增长、就业与地产", "指数(2017=100)"),
        ("RSAFS", "FED_RSAFS", "美国零售与食品服务销售额", "美国增长、就业与地产", "百万美元"),
        ("HOUST", "FED_HOUST", "美国新屋开工年化总数", "美国增长、就业与地产", "千套"),
        ("CSUSHPINSA", "FED_CASE_SHILLER", "标普 Case-Shiller 全美房价指数", "美国增长、就业与地产", "指数(2000=100)"),
    ]
    metrics, errors = fetch_fred_batch(series_defs, "US", "Federal Reserve 美联储", timeout=timeout)
    ms = int((time.perf_counter() - t0) * 1000)
    return {"id": "fed", "name": "Federal Reserve 美国美联储", "ok": len(metrics) > 0, "latency_ms": ms, "metrics": metrics, "errors": errors}


def fetch_ecb_all(timeout: float = 14.0) -> dict[str, Any]:
    """European Central Bank 欧洲央行 & Eurostat 欧盟统计局全量数据: 欧元利率、M3货币供应、央行总资产、公债收益率、汇率、HICP通胀、GDP、失业率、工业生产"""
    t0 = time.perf_counter()
    metrics: dict[str, dict[str, Any]] = {}
    errors: list[str] = []

    # (A) Eurostat / ECB 官方欧元区 HICP 年度同比通胀率 (%) — 优先取最新月份，避免旧 CP00 口径停更于 2025-12
    eu_pts: list[tuple[str, float]] = []
    eu_url = get_endpoint("EUROSTAT_BASE_URL")
    if eu_url == DEFAULT_SOURCE_CONFIG["EUROSTAT_BASE_URL"]:
        eu_url = eu_url.replace("lastTimePeriod=12", "lastTimePeriod=24")
    ok_eu, _, body_eu, _ = transport._http_get_text(eu_url, timeout=timeout)
    if ok_eu:
        try:
            eu = json.loads(body_eu)
            time_idx = eu["dimension"]["time"]["category"]["index"]
            vals = eu["value"]
            for period, idx in sorted(time_idx.items(), key=lambda x: x[1]):
                v = vals.get(str(idx))
                if v is not None:
                    fv = float(v)
                    if math.isfinite(fv):
                        eu_pts.append((str(period), fv))
        except Exception as exc:
            errors.append(f"Eurostat HICP parse: {exc}")

    # 若 Eurostat 返回空或已滞后超过 3 个月，补拉 ECB 官方 HICP (4D0) CSV 序列取更新者
    now_dt = datetime.now()
    stale_cutoff = f"{now_dt.year - 1 if now_dt.month <= 3 else now_dt.year:04d}-{((now_dt.month - 4) % 12) + 1:02d}"
    if not eu_pts or eu_pts[-1][0][:7] < stale_cutoff:
        ecb_hicp_url = get_endpoint("EP_ECB_HICP_URL")
        if ecb_hicp_url:
            sep = "&" if "?" in ecb_hicp_url else "?"
            ok_eh, _, body_eh, _ = transport._http_get_text(
                f"{ecb_hicp_url}{sep}lastNObservations=24", timeout=timeout
            )
            if ok_eh and body_eh:
                try:
                    ecb_pts: list[tuple[str, float]] = []
                    for row in csv.DictReader(io.StringIO(body_eh)):
                        tp = (row.get("TIME_PERIOD") or "").strip()
                        ov = (row.get("OBS_VALUE") or "").strip()
                        if tp and ov not in ("", ".", "NaN"):
                            try:
                                fv = float(ov)
                                if math.isfinite(fv):
                                    ecb_pts.append((tp, fv))
                            except ValueError:
                                continue
                    ecb_pts.sort(key=lambda x: x[0])
                    if ecb_pts and (not eu_pts or ecb_pts[-1][0] > eu_pts[-1][0]):
                        eu_pts = ecb_pts
                except Exception as exc:
                    errors.append(f"ECB HICP parse: {exc}")

    if eu_pts:
        metrics["EUROSTAT_HICP_YOY"] = make_metric_entry(
            "EUROSTAT_HICP_YOY", "EA", "ECB 欧洲央行 / Eurostat",
            "欧元区通胀与实体经济", "欧元区 HICP 调和CPI同比通胀率 (ECB/Eurostat)", "%", eu_pts,
        )

    # (B) ECB Data Portal SDMX & 欧元区全维度序列 (并行拉取)
    series_defs = [
        ("ECBDFR", "ECB_DFR_RATE", "欧洲央行存款便利利率 (DFR)", "欧元利率与金融市场", "%"),
        ("ECBMRRFR", "ECB_MRO_RATE", "欧洲央行主要再融资利率 (MRO)", "欧元利率与金融市场", "%"),
        ("IRLTLT01EZM156N", "ECB_LONG_YIELD", "欧元区 10 年期公债基准收益率", "欧元利率与金融市场", "%"),
        ("DEXUSEU", "ECB_EURUSD", "欧元兑美元即期汇率 (EUR/USD)", "欧元利率与金融市场", "USD"),
        ("MABMM301EZM189S", "ECB_M3_SUPPLY", "欧元区 M3 广义货币供应量", "欧元货币统计与央行资产", "指数/十亿欧元"),
        ("ECBASSETSW", "ECB_TOTAL_ASSETS", "欧元体系合并资产负债表总资产", "欧元货币统计与央行资产", "百万欧元"),
        ("CP0000EZ19M086NEST", "ECB_HICP_INDEX", "欧元区调和消费者物价指数 (HICP 总指数)", "欧元区通胀与实体经济", "指数(2015=100)"),
        ("CLVMNACSCAB1GQEA19", "ECB_REAL_GDP", "欧元区实际国内生产总值 (Real GDP)", "欧元区通胀与实体经济", "百万欧元"),
        ("LRHUTTTTEZM156S", "ECB_UNRATE", "欧元区调和失业率", "欧元区通胀与实体经济", "%"),
        ("EA19PRINTO01GYSAM", "ECB_INDPRO", "欧元区工业生产指数同比增速", "欧元区通胀与实体经济", "%"),
    ]
    batch_m, batch_err = fetch_fred_batch(series_defs, "EA", "ECB 欧洲央行", timeout=timeout)
    metrics.update(batch_m)
    errors.extend(batch_err)

    ms = int((time.perf_counter() - t0) * 1000)
    return {"id": "ecb", "name": "European Central Bank 欧洲央行", "ok": len(metrics) > 0, "latency_ms": ms, "metrics": metrics, "errors": errors}


def fetch_bis_all(timeout: float = 16.0) -> dict[str, Any]:
    """BIS 国际清算银行 + IMF 全维度跨国对比数据: WS_CBPOL / WS_EER / WS_TC / WS_SPP / WS_DSR / IMF WEO"""
    t0 = time.perf_counter()
    metrics: dict[str, dict[str, Any]] = {}
    errors: list[str] = []

    area_map = {
        "US": ("US", "美国 (USD)"),
        "XM": ("EA", "欧元区 (EUR)"),
        "JP": ("JP", "日本 (JPY)"),
        "CN": ("CN", "中国 (CNY)"),
        "HK": ("HK", "中国香港 (HKD)"),
    }

    def _parse_bis_csv(csv_body: str) -> dict[str, list[tuple[str, float]]]:
        reader = csv.DictReader(io.StringIO(csv_body))
        by_area: dict[str, list[tuple[str, float]]] = {}
        for row in reader:
            area = row.get("REF_AREA") or row.get("BORROWERS_CTY", "")
            tp = row.get("TIME_PERIOD", "")
            val = row.get("OBS_VALUE", "")
            if area in area_map and tp and val not in ("", None, "NaN"):
                try:
                    by_area.setdefault(area, []).append((tp, float(val)))
                except ValueError:
                    pass
        for pts in by_area.values():
            pts.sort(key=lambda x: x[0])
        return by_area

    bis_base = get_endpoint("BIS_ENDPOINT")
    bis_tasks = [
        ("cbpol", f"{bis_base}/WS_CBPOL/M.US+XM+JP+CN+HK?format=csv&startPeriod=2022-01"),
        ("eer", f"{bis_base}/WS_EER/M.R.B.US+XM+JP+CN+HK?format=csv&startPeriod=2022-01"),
        ("tc", f"{bis_base}/WS_TC/Q.US+XM+JP+CN+HK.P.A.M.770.A?format=csv&startPeriod=2020-Q1"),
        ("spp", f"{bis_base}/WS_SPP/Q.US+XM+JP+CN+HK.R.628?format=csv&startPeriod=2020-Q1"),
        ("dsr", f"{bis_base}/WS_DSR/Q.US+JP+CN+HK.P?format=csv&startPeriod=2020-Q1"),
        ("imf", get_endpoint("IMF_BASE_URL")),
    ]
    fetched: dict[str, tuple[bool, str]] = {}
    with ThreadPoolExecutor(max_workers=6) as pool:
        fmap = {pool.submit(transport._http_get_text, u, timeout): k for k, u in bis_tasks}
        for f in as_completed(fmap):
            k = fmap[f]
            ok, _, body, _ = f.result()
            fetched[k] = (ok, body)

    bis_specs = [
        ("cbpol", "BIS WS_CBPOL", "BIS_CBPOL_", "全球央行政策利率 (WS_CBPOL)", "央行官方政策利率", "%", 48),
        ("eer", "BIS WS_EER", "BIS_REER_", "实际有效汇率 (WS_EER)", "实际有效汇率指数 (REER)", "指数(2020=100)", 48),
        ("tc", "BIS WS_TC", "BIS_CREDIT_GDP_", "宏观杠杆率与总信贷 (WS_TC)", "私营部门信贷/GDP 比率", "% GDP", 32),
        ("spp", "BIS WS_SPP", "BIS_PROP_", "全球房地产价格周期 (WS_SPP)", "实际住宅房地产价格指数", "指数(2010=100)", 32),
        ("dsr", "BIS WS_DSR", "BIS_DSR_", "私营部门偿债压力 (WS_DSR)", "私营非金融部门偿债率 (DSR)", "%", 32),
    ]
    for task_key, err_label, id_prefix, category, suffix_label, unit, max_pts in bis_specs:
        ok_k, body_k = fetched.get(task_key, (False, ""))
        if ok_k:
            for area_code, pts in _parse_bis_csv(body_k).items():
                reg_code, area_cn = area_map[area_code]
                mid = f"{id_prefix}{area_code}"
                metrics[mid] = make_metric_entry(
                    mid, reg_code, "BIS 国际清算银行", category,
                    f"BIS {area_cn} {suffix_label}", unit, pts[-max_pts:],
                )
        else:
            errors.append(f"{err_label}: {body_k}")

    # (F) IMF WEO DataMapper: 全球主要经济体实际 GDP 增长率展望
    ok_imf, body_imf = fetched.get("imf", (False, ""))
    if ok_imf:
        try:
            max_yr = str(datetime.now().year + 1)
            imf_vals = json.loads(body_imf).get("values", {}).get("NGDP_RPCH", {})
            imf_map = {
                "USA": ("US", "美国"),
                "CHN": ("CN", "中国"),
                "JPN": ("JP", "日本"),
                "DEU": ("EA", "德国/欧元区核心"),
                "HKG": ("HK", "中国香港"),
            }
            for iso3, (reg_code, cname) in imf_map.items():
                c_dict = imf_vals.get(iso3, {})
                pts = sorted([(str(yr), round(float(v), 2)) for yr, v in c_dict.items() if str(yr) <= max_yr and v is not None])
                if pts:
                    mid = f"IMF_GDP_GROWTH_{reg_code}"
                    metrics[mid] = make_metric_entry(
                        mid, reg_code, "IMF 国际货币基金组织", "IMF 全球经济增长展望 (WEO)",
                        f"IMF {cname} 实际 GDP 年度增长率", "%", pts[-15:],
                    )
        except Exception as exc:
            errors.append(f"IMF parse: {exc}")

    ms = int((time.perf_counter() - t0) * 1000)
    return {"id": "bis", "name": "BIS 国际清算银行 / IMF", "ok": len(metrics) > 0, "latency_ms": ms, "metrics": metrics, "errors": errors}
