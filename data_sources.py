"""Data source interface manager for Investment Agent v0.29.0."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import env_config

CONFIG_JSON_PATH = Path(env_config.DATA_DIR) / "data_sources_config.json"
ENV_FILE_PATH = Path(env_config.PROJECT_ROOT) / ".env"

DEFAULT_SOURCES: dict[str, Any] = {
    "FRED_API_KEY": "",
    "FRED_BASE_URL": "https://api.stlouisfed.org/fred",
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
    "ECB_EUROSTAT_ENDPOINT": "https://data-api.ecb.europa.eu/service/data",
    "BOJ_ENDPOINT": "https://www.mof.go.jp/english/policy/jgbs/reference/interest_rate/jgbcme.csv",
    "HKMA_ENDPOINT": "https://api.hkma.gov.hk/public/market-data-and-statistics",
    "CUSTOM_SOURCE_URL": "",
    "EUROSTAT_BASE_URL": "https://ec.europa.eu/eurostat/api/dissemination/statistics/1.0/data",
    "ECB_BASE_URL": "https://data-api.ecb.europa.eu/service/data",
    "BOJ_ESTAT_BASE_URL": "https://api.e-stat.go.jp/rest/3.0/app/json",
    "HKMA_BASE_URL": "https://api.hkma.gov.hk/public/market-data-and-statistics",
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
                cfg.update(saved)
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
        lines = ENV_FILE_PATH.read_text(encoding="utf-8").splitlines()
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
    ENV_FILE_PATH.write_text("\n".join(new_lines) + "\n", encoding="utf-8")


def save_data_source_config(updates: dict[str, Any]) -> dict[str, Any]:
    cfg = load_data_source_config()
    for k, v in updates.items():
        cfg[k] = v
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


def list_data_sources() -> list[dict[str, Any]]:
    cfg = load_data_source_config()
    items = [
        {"id": "fred", "name": "FRED API (US/Global Macro)", "configured": bool(cfg.get("FRED_API_KEY")), "base_url": cfg.get("FRED_BASE_URL")},
        {"id": "akshare", "name": "AkShare (EastMoney/Sina/THS)", "configured": str(cfg.get("AKSHARE_ENABLED", "true")).lower() == "true", "base_url": "akshare://cn-hk-macro"},
        {"id": "tushare", "name": "Tushare Pro", "configured": bool(cfg.get("TUSHARE_TOKEN")), "base_url": "https://api.tushare.pro"},
        {"id": "yfinance", "name": "Yahoo Finance (yfinance)", "configured": str(cfg.get("YFINANCE_ENABLED", "true")).lower() == "true", "base_url": "https://query1.finance.yahoo.com"},
        {"id": "finnhub", "name": "Finnhub Market API", "configured": bool(cfg.get("FINNHUB_API_KEY")), "base_url": "https://finnhub.io/api/v1"},
        {"id": "alphavantage", "name": "Alpha Vantage API", "configured": bool(cfg.get("ALPHAVANTAGE_API_KEY")), "base_url": "https://www.alphavantage.co"},
        {"id": "eurostat", "name": "Eurostat API", "configured": bool(cfg.get("EUROSTAT_BASE_URL")), "base_url": cfg.get("EUROSTAT_BASE_URL")},
        {"id": "ecb", "name": "ECB Data API", "configured": bool(cfg.get("ECB_BASE_URL")), "base_url": cfg.get("ECB_BASE_URL")},
        {"id": "boj_estat", "name": "BOJ / Japan e-Stat API", "configured": bool(cfg.get("BOJ_ESTAT_BASE_URL")), "base_url": cfg.get("BOJ_ESTAT_BASE_URL")},
        {"id": "hkma", "name": "HKMA Public API", "configured": bool(cfg.get("HKMA_BASE_URL")), "base_url": cfg.get("HKMA_BASE_URL")},
        {"id": "worldbank", "name": "World Bank API", "configured": bool(cfg.get("WORLDBANK_BASE_URL")), "base_url": cfg.get("WORLDBANK_BASE_URL")},
        {"id": "imf", "name": "IMF SDMX API", "configured": bool(cfg.get("IMF_BASE_URL")), "base_url": cfg.get("IMF_BASE_URL")},
    ]
    for idx, c in enumerate(cfg.get("CUSTOM_SOURCES") or []):
        if isinstance(c, dict):
            items.append({
                "id": f"custom_{idx}",
                "name": c.get("name") or f"Custom Source #{idx + 1}",
                "configured": bool(c.get("url")),
                "base_url": c.get("url", ""),
                "format": c.get("format", "json"),
            })
    return items


def _http_probe(url: str, headers: dict[str, str] | None = None, timeout: int = 8) -> tuple[bool, int, str]:
    req = urllib.request.Request(url, headers=headers or {"User-Agent": "InvestmentAgent/0.29.0"})
    start = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            ms = int((time.time() - start) * 1000)
            return True, resp.status, f"OK ({resp.status}, {ms}ms)"
    except urllib.error.HTTPError as exc:
        return False, exc.code, f"HTTP {exc.code}: {exc.reason}"
    except Exception as exc:
        return False, 0, str(exc)


def test_data_source(source_id: str) -> dict[str, Any]:
    cfg = load_data_source_config()
    if source_id == "fred":
        key = cfg.get("FRED_API_KEY", "")
        base = str(cfg.get("FRED_BASE_URL", DEFAULT_SOURCES["FRED_BASE_URL"])).rstrip("/")
        if not key:
            return {"id": source_id, "ok": False, "message": "Missing FRED_API_KEY"}
        ok, code, msg = _http_probe(f"{base}/series?series_id=GDP&api_key={key}&file_type=json")
        return {"id": source_id, "ok": ok, "status": code, "message": msg}
    if source_id == "yfinance":
        ok, code, msg = _http_probe("https://query1.finance.yahoo.com/v8/finance/chart/%5EGSPC?range=5d&interval=1d")
        return {"id": source_id, "ok": ok, "status": code, "message": msg}
    if source_id == "finnhub":
        key = cfg.get("FINNHUB_API_KEY", "")
        if not key:
            return {"id": source_id, "ok": False, "message": "Missing FINNHUB_API_KEY"}
        ok, code, msg = _http_probe(f"https://finnhub.io/api/v1/quote?symbol=AAPL&token={key}")
        return {"id": source_id, "ok": ok, "status": code, "message": msg}
    if source_id == "alphavantage":
        key = cfg.get("ALPHAVANTAGE_API_KEY", "")
        if not key:
            return {"id": source_id, "ok": False, "message": "Missing ALPHAVANTAGE_API_KEY"}
        ok, code, msg = _http_probe(f"https://www.alphavantage.co/query?function=TIME_SERIES_DAILY&symbol=IBM&apikey={key}")
        return {"id": source_id, "ok": ok, "status": code, "message": msg}
    if source_id == "worldbank":
        base = str(cfg.get("WORLDBANK_BASE_URL", DEFAULT_SOURCES["WORLDBANK_BASE_URL"])).rstrip("/")
        ok, code, msg = _http_probe(f"{base}/country/USA/indicator/NY.GDP.MKTP.CD?format=json&per_page=1")
        return {"id": source_id, "ok": ok, "status": code, "message": msg}
    if source_id == "hkma":
        base = str(cfg.get("HKMA_BASE_URL", DEFAULT_SOURCES["HKMA_BASE_URL"])).rstrip("/")
        ok, code, msg = _http_probe(f"{base}/hk-interbank-ir-daily?pagesize=1")
        return {"id": source_id, "ok": ok, "status": code, "message": msg}
    if source_id in {"eurostat", "ecb", "boj_estat", "imf"}:
        key_map = {"eurostat": "EUROSTAT_BASE_URL", "ecb": "ECB_BASE_URL", "boj_estat": "BOJ_ESTAT_BASE_URL", "imf": "IMF_BASE_URL"}
        url = str(cfg.get(key_map[source_id], "")).strip()
        if not url:
            return {"id": source_id, "ok": False, "message": f"Missing {key_map[source_id]}"}
        ok, code, msg = _http_probe(url)
        return {"id": source_id, "ok": ok, "status": code, "message": msg}
    if source_id == "akshare":
        try:
            import akshare  # noqa: F401
            return {"id": source_id, "ok": True, "message": "akshare module available"}
        except Exception as exc:
            return {"id": source_id, "ok": False, "message": f"akshare unavailable: {exc}"}
    if source_id == "tushare":
        return {"id": source_id, "ok": bool(cfg.get("TUSHARE_TOKEN")), "message": "Token configured" if cfg.get("TUSHARE_TOKEN") else "Missing TUSHARE_TOKEN"}
    if source_id.startswith("custom_"):
        idx = int(source_id.split("_", 1)[1])
        customs = cfg.get("CUSTOM_SOURCES") or []
        if 0 <= idx < len(customs):
            c = customs[idx]
            ok, code, msg = _http_probe(c.get("url", ""), headers=c.get("headers") or None)
            return {"id": source_id, "ok": ok, "status": code, "message": msg}
    return {"id": source_id, "ok": False, "message": "Unknown data source"}


def test_all_data_sources() -> list[dict[str, Any]]:
    return [test_data_source(item["id"]) for item in list_data_sources()]


def get_registry_source_mapping() -> list[dict[str, Any]]:
    reg_path = Path(env_config.CONFIG_DIR) / "metric_registry.json"
    if not reg_path.exists():
        return []
    try:
        data = json.loads(reg_path.read_text(encoding="utf-8"))
        metrics = data.get("metrics", data) if isinstance(data, dict) else data
        rows: list[dict[str, Any]] = []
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
        return []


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
    return run_ia_cli_command(["update", "--yes", "--allow-revision", "--revision-reason", "desktop_ui_update"], timeout=600)


def run_system_doctor() -> dict[str, Any]:
    return run_ia_cli_command(["doctor"], timeout=120)


COLLECTOR_GROUPS: dict[str, dict[str, Any]] = {
    "all": {
        "label": "全部采集管线 + 快照构建",
        "scripts": [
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
    "global": {"label": "全球市场 (Yahoo 免密钥)", "scripts": ["global_market_collector.py", "snapshot_builder.py"]},
    "macro": {"label": "美欧宏观 (FRED/ECB)", "scripts": ["macro_collector.py", "ea_market_collector.py", "snapshot_builder.py"]},
    "china": {"label": "中国与港股 (AkShare/Tushare)", "scripts": ["china_market_collector.py", "snapshot_builder.py"]},
    "japan": {"label": "日本利率与市场 (免密钥)", "scripts": ["japan_rate_collector.py", "jp_market_collector.py", "snapshot_builder.py"]},
    "valuation": {"label": "Shiller 估值与利率预期", "scripts": ["shiller_collector.py", "rate_expectations.py", "snapshot_builder.py"]},
}


def run_macro_update_with_progress(group: str = "all", progress_cb: Any = None) -> dict[str, Any]:
    cfg = COLLECTOR_GROUPS.get(group, COLLECTOR_GROUPS["all"])
    scripts_dir = Path(getattr(sys, "_MEIPASS", env_config.PROJECT_ROOT)) / "scripts"
    if not scripts_dir.exists():
        scripts_dir = Path(env_config.PROJECT_ROOT) / "scripts"
    candidates = [scripts_dir / name for name in cfg["scripts"] if (scripts_dir / name).exists()]
    if group == "all" and not candidates and scripts_dir.exists():
        candidates = sorted(p for p in scripts_dir.glob("*collector*.py"))
        assembler = scripts_dir / "data_assembler.py"
        if assembler.exists():
            candidates.append(assembler)

    if not candidates:
        if progress_cb:
            progress_cb(15, f"正在执行全量更新 ({cfg['label']})...")
        res = run_macro_update()
        if progress_cb:
            progress_cb(100, "宏观快照更新完成" if res.get("ok") else "宏观快照更新结束")
        return res

    total = len(candidates)
    logs: list[str] = []
    all_ok = True
    for idx, script_path in enumerate(candidates, start=1):
        pct_start = int(((idx - 1) / total) * 90) + 5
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
