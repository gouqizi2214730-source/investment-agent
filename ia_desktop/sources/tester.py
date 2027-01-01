"""Single-source and concurrent all-source connectivity tester."""
from __future__ import annotations

import json
import urllib.parse
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any

from ia_desktop.core.compat import patch_pyarrow_compat
from ia_desktop.core.config import fred_csv_url, get_endpoint, load_data_source_config
from ia_desktop.net import transport
from ia_desktop.sources import cache, central_banks
from ia_desktop.sources.parsers import compact_errors, parse_fred_csv

ALL_TEST_SOURCE_IDS: tuple[str, ...] = (
    "hkma", "boj", "boj_estat", "fed", "fred", "ecb", "eurostat",
    "bis", "imf", "worldbank", "akshare", "fuyao", "ths_public",
    "tencent_cn", "sina_cn", "em_datacenter", "tushare", "yfinance", "finnhub", "alphavantage",
)


def test_data_source(source_id: str) -> dict[str, Any]:
    """Run connectivity & live payload verification for a single data source."""
    cfg = load_data_source_config()

    if source_id in ("network", "proxy"):
        return transport.diagnose_network()

    if source_id in ("hkma", "boj", "fed", "ecb", "bis"):
        fn_map = {
            "hkma": central_banks.fetch_hkma_all,
            "boj": central_banks.fetch_boj_all,
            "fed": central_banks.fetch_fed_all,
            "ecb": central_banks.fetch_ecb_all,
            "bis": central_banks.fetch_bis_all,
        }
        res = fn_map[source_id](timeout=20.0 if source_id == "bis" else 16.0)
        m_list = list((res.get("metrics") or {}).values())
        errs = res.get("errors") or []
        sample = " | ".join(f"{x['label']}: {x['value']}{x['unit']} ({x['date']})" for x in m_list[:4])
        msg = f"OK (200, {res.get('latency_ms', 0)}ms) — 已成功拉取 {len(m_list)} 项指标 [{sample}]"
        if res.get("ok") and errs:
            msg += f" (另有 {len(errs)} 项拉取失败: {compact_errors(errs)[:300]})"
        if not res.get("ok"):
            msg = compact_errors(errs) or "连接失败"
            try:
                cached = cache.load_cached_central_banks() or {}
                bank_cache = (cached.get("banks") or {}).get(source_id) or {}
                n_cached = len(bank_cache.get("metrics") or [])
                if n_cached:
                    msg += (
                        f" | 已回退本地缓存 {n_cached} 项指标 "
                        f"(缓存时间 {bank_cache.get('cached_at') or cached.get('updated_at', '未知')})"
                    )
            except Exception:
                pass
        return {
            "id": source_id,
            "ok": bool(res.get("ok")),
            "status": 200 if res.get("ok") else 500,
            "message": msg,
            "metrics": m_list,
        }

    if source_id == "boj_estat":
        mof_url = get_endpoint("BOJ_ESTAT_ENDPOINT")
        ok, code, body, ms = transport._http_get_text(mof_url, timeout=14.0)
        if ok and "Date" in body:
            return {"id": source_id, "ok": True, "status": 200, "message": f"OK (200, {ms}ms) — 日本财务省 JGB 实时国债收益率曲线正常"}
        return {"id": source_id, "ok": False, "status": code, "message": body}

    if source_id == "eurostat":
        eu_url = get_endpoint("EUROSTAT_BASE_URL")
        ok, code, body, ms = transport._http_get_text(eu_url, timeout=14.0)
        if ok:
            try:
                eu = json.loads(body)
                time_idx = eu["dimension"]["time"]["category"]["index"]
                vals = eu["value"]
                pts = [(p, float(vals[str(i)])) for p, i in sorted(time_idx.items(), key=lambda x: x[1]) if str(i) in vals]
                latest_s = f"{pts[-1][1]}% @ {pts[-1][0]}" if pts else "JSON-stat 2.0"
                return {"id": source_id, "ok": True, "status": 200, "message": f"OK (200, {ms}ms) — 欧元区 HICP 同比通胀率 = {latest_s}"}
            except Exception:
                return {"id": source_id, "ok": True, "status": 200, "message": f"OK (200, {ms}ms)"}
        return {"id": source_id, "ok": False, "status": code, "message": body}

    if source_id == "imf":
        from datetime import datetime as _dt

        imf_url = get_endpoint("IMF_BASE_URL")
        ok, code, body, ms = transport._http_get_text(imf_url, timeout=16.0)
        if ok:
            try:
                cur_yr = str(_dt.now().year)
                imf_vals = json.loads(body).get("values", {}).get("NGDP_RPCH", {})
                us_v = imf_vals.get("USA", {}).get(cur_yr, "—")
                cn_v = imf_vals.get("CHN", {}).get(cur_yr, "—")
                return {"id": source_id, "ok": True, "status": 200, "message": f"OK (200, {ms}ms) — IMF WEO {cur_yr} GDP 增速预测: 美国 {us_v}% / 中国 {cn_v}%"}
            except Exception:
                return {"id": source_id, "ok": True, "status": 200, "message": f"OK (200, {ms}ms)"}
        return {"id": source_id, "ok": False, "status": code, "message": body}

    if source_id == "worldbank":
        wb_url = get_endpoint("WORLDBANK_BASE_URL")
        ok, code, body, ms = transport._http_get_text(wb_url, timeout=16.0)
        if ok:
            return {"id": source_id, "ok": True, "status": 200, "message": f"OK (200, {ms}ms) — 世界银行宏观 GDP 数据库连接正常"}
        return {"id": source_id, "ok": False, "status": code, "message": body}

    if source_id == "fred":
        from datetime import datetime as _dt

        key = cfg.get("FRED_API_KEY", "").strip()
        if key:
            url = f"{cfg.get('FRED_BASE_URL', 'https://api.stlouisfed.org/fred').rstrip('/')}/series?series_id=DGS10&api_key={urllib.parse.quote(key)}&file_type=json"
            ok, code, msg = transport.probe_http(url)
            if ok:
                return {"id": source_id, "ok": True, "status": code, "message": f"{msg} — FRED API Key 验证通过"}
        ok, code, body, ms = transport._http_get_text(fred_csv_url("DFF", f"{_dt.now().year - 1}-01-01"), timeout=14.0)
        if ok:
            pts = parse_fred_csv(body, max_points=5)
            if pts:
                return {"id": source_id, "ok": True, "status": 200, "message": f"OK (200, {ms}ms) — 美联储免密钥公开 CSV 通道已激活 (最新 EFFR={pts[-1][1]}% @ {pts[-1][0]})"}
        return {"id": source_id, "ok": False, "status": code, "message": body}

    if source_id == "akshare":
        patch_pyarrow_compat()
        try:
            from ia_desktop.core.compat import apply_akshare_compat
            import akshare as ak  # type: ignore

            apply_akshare_compat(ak)
            ver = getattr(ak, "__version__", "installed")
            idx_ok = callable(getattr(ak, "stock_zh_index_daily_em", None))
            lpr_ok = callable(getattr(ak, "macro_china_lpr", None))
            return {
                "id": source_id,
                "ok": True,
                "status": 200,
                "message": f"OK (200) — AkShare ({ver}) 就绪（1.20.x 兼容路由: A股指数={'✓' if idx_ok else '✗'}, LPR={'✓' if lpr_ok else '✗'}）",
            }
        except Exception as exc:
            return {"id": source_id, "ok": False, "status": 500, "message": f"akshare error: {exc}"}

    if source_id == "yfinance":
        base = str(cfg.get("EP_YAHOO_BASE") or "https://query1.finance.yahoo.com").strip().rstrip("/")
        url = f"{base}/v8/finance/chart/%5EGSPC?interval=1d&range=5d"
        ok, code, msg = transport.probe_http(url, headers={"User-Agent": transport.APP_UA})
        return {"id": source_id, "ok": ok, "status": code, "message": msg}

    if source_id == "fuyao":
        from ia_desktop.sources.fuyao import test_fuyao

        return test_fuyao(cfg)

    if source_id == "ths_public":
        from ia_desktop.sources.cn_index_fallback import test_ths_public

        return test_ths_public(cfg)

    if source_id == "tencent_cn":
        from ia_desktop.sources.cn_index_fallback import test_tencent_cn_index

        return test_tencent_cn_index(cfg)

    if source_id == "sina_cn":
        from ia_desktop.sources.cn_index_fallback import test_sina_cn_index

        return test_sina_cn_index(cfg)

    if source_id == "em_datacenter":
        from ia_desktop.sources.cn_datacenter import test_em_datacenter

        return test_em_datacenter(cfg)

    if source_id == "cn_index_order":
        from ia_desktop.sources.cn_index_fallback import parse_source_order

        order = parse_source_order(cfg=cfg)
        has_fuyao = bool(cfg.get("FUYAO_API_KEY"))
        return {
            "id": source_id,
            "ok": True,
            "status": 200,
            "message": (
                f"OK — 当前 A股指数容灾顺序: {' → '.join(order)} "
                f"(扶摇 API Key: {'已配置' if has_fuyao else '未配置，自动跳过'})"
            ),
        }

    if source_id == "tushare":
        tok = cfg.get("TUSHARE_TOKEN", "").strip()
        if not tok:
            return {
                "id": source_id,
                "ok": True,
                "status": 200,
                "message": "OK (未配 Token，自动跳过 61s 限流空等并由同花顺扶摇/公开/腾讯/东财多源通道承接 A股数据)",
            }
        try:
            import requests

            sess = requests.Session()
            sess.trust_env = False
            try:
                resp = sess.post(
                    "https://api.tushare.pro",
                    json={"api_name": "trade_cal", "token": tok, "params": {"exchange": "SSE", "start_date": "20260101", "end_date": "20260105"}, "fields": "cal_date"},
                    timeout=12.0,
                )
                data = resp.json()
            finally:
                sess.close()
            if data.get("code") == 0:
                return {"id": source_id, "ok": True, "status": 200, "message": "OK (200) — Tushare Pro Token 校验通过"}
            err_msg = str(data.get("msg") or f"code={data.get('code')}")
            return {
                "id": source_id,
                "ok": False,
                "status": 401,
                "message": f"Tushare Token 校验失败: {err_msg}（建议清空 Token 以免触发限流并直接走免费 AkShare 通道）",
            }
        except Exception as exc:
            return {"id": source_id, "ok": False, "status": 500, "message": f"Tushare Token 校验异常: {exc}"}

    if source_id == "finnhub":
        key = cfg.get("FINNHUB_API_KEY", "").strip()
        if not key:
            return {"id": source_id, "ok": True, "status": 200, "message": "OK (可选增强源，未配置 Key 时使用 Yahoo Finance / 美联储官方主源)"}
        base = str(cfg.get("EP_FINNHUB_BASE") or "https://finnhub.io/api/v1").strip().rstrip("/")
        url = f"{base}/quote?symbol=SPY&token={urllib.parse.quote(key)}"
        ok, code, msg = transport.probe_http(url)
        return {"id": source_id, "ok": ok, "status": code, "message": msg}

    if source_id == "alphavantage":
        key = cfg.get("ALPHAVANTAGE_API_KEY", "").strip()
        if not key:
            return {"id": source_id, "ok": True, "status": 200, "message": "OK (可选增强源，未配置 Key 时使用五大央行与 Yahoo Finance 主源)"}
        url = f"https://www.alphavantage.co/query?function=GLOBAL_QUOTE&symbol=IBM&apikey={urllib.parse.quote(key)}"
        ok, code, msg = transport.probe_http(url)
        return {"id": source_id, "ok": ok, "status": code, "message": msg}

    if source_id == "custom":
        url = (cfg.get("CUSTOM_DATA_ENDPOINT") or cfg.get("CUSTOM_SOURCE_URL") or "").strip()
        if not url:
            return {"id": source_id, "ok": True, "status": 200, "message": "未配置自定义扩展 URL (可选)"}
        ok, code, msg = transport.probe_http(url)
        return {"id": source_id, "ok": ok, "status": code, "message": msg}

    return {"id": source_id, "ok": False, "message": f"Unknown data source: {source_id}"}


def test_all_data_sources() -> list[dict[str, Any]]:
    """Diagnose network routes first, then test all 15 data sources concurrently."""
    load_data_source_config()
    transport.reset_network_routes()
    try:
        net = transport.diagnose_network()
    except Exception as exc:
        net = {"id": "network", "ok": False, "message": f"网络诊断异常: {exc}"}
    results_map: dict[str, dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=6) as pool:
        fut_map = {pool.submit(test_data_source, sid): sid for sid in ALL_TEST_SOURCE_IDS}
        for fut in as_completed(fut_map):
            sid = fut_map[fut]
            try:
                results_map[sid] = fut.result()
            except Exception as exc:
                results_map[sid] = {"id": sid, "ok": False, "message": str(exc)}
    return [net] + [results_map[sid] for sid in ALL_TEST_SOURCE_IDS if sid in results_map]
