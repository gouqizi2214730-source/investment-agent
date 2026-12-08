"""Incremental macro update orchestrator combining central banks, upstream collectors, and snapshot build."""
from __future__ import annotations

import os
import subprocess
import sys
from typing import Any

from ia_desktop.core import config as cfg_mod
from ia_desktop.net.transport import active_proxy_for_subprocesses
from ia_desktop.sources.cache import fetch_all_central_banks

_SCRIPT_GROUPS: dict[str, list[tuple[str, str]]] = {
    "all": [
        ("全球市场采集", "scripts/global_market_collector.py"),
        ("A股港股与国内宏观采集", "scripts/china_market_collector.py"),
        ("美国美联储宏观采集", "scripts/macro_collector.py"),
        ("利率预期与实体经济采集", "scripts/rate_expectations.py"),
        ("日本利率与国债收益率曲线采集", "scripts/japan_rate_collector.py"),
        ("日本市场采集", "scripts/jp_market_collector.py"),
        ("欧元区市场与欧洲央行采集", "scripts/ea_market_collector.py"),
    ],
    "us_macro": [
        ("美国美联储宏观采集", "scripts/macro_collector.py"),
        ("利率预期与实体经济采集", "scripts/rate_expectations.py"),
    ],
    "cn_hk": [
        ("A股港股与国内宏观采集", "scripts/china_market_collector.py"),
    ],
    "jp_ea": [
        ("日本利率与国债收益率曲线采集", "scripts/japan_rate_collector.py"),
        ("日本市场采集", "scripts/jp_market_collector.py"),
        ("欧元区市场与欧洲央行采集", "scripts/ea_market_collector.py"),
    ],
    "global": [
        ("全球市场采集", "scripts/global_market_collector.py"),
        ("Shiller 估值采集", "scripts/shiller_collector.py"),
    ],
}


def run_macro_update_with_progress(group: str = "all", progress_cb: Any = None) -> str:
    """Run central-bank refresh + selected upstream collector scripts + snapshot builder with progress callbacks."""
    logs: list[str] = []

    def _emit(pct: int, msg: str) -> None:
        logs.append(f"[{pct}%] {msg}")
        if callable(progress_cb):
            try:
                progress_cb(pct, msg)
            except Exception:
                pass

    _emit(10, "正在并发拉取五大央行 (HKMA / BOJ / Fed / ECB / BIS / IMF / Eurostat) 全维度实时数据...")
    cb_payload = fetch_all_central_banks(force=True)
    m_cnt = len(cb_payload.get("metrics") or [])
    _emit(35, f"五大央行与国际组织数据同步完成，共获取 {m_cnt} 项实时指标并写入本地缓存。")

    if group == "central_banks":
        _emit(100, f"五大央行全维度数据更新完成 ({m_cnt} 项指标)。")
        return "\n".join(logs)

    base_dir = cfg_mod.BASE_DIR
    selected = _SCRIPT_GROUPS.get(group, _SCRIPT_GROUPS["all"])
    no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
    active_proxy, bypass_sys_proxy = active_proxy_for_subprocesses()
    total_s = len(selected)
    for idx, (label, rel_script) in enumerate(selected, start=1):
        pct = 35 + int(idx * 50 / max(1, total_s))
        _emit(pct, f"正在执行 {label} ({rel_script})...")
        cmd = (
            [sys.executable, "--mode", "script", rel_script]
            if getattr(sys, "frozen", False)
            else [sys.executable, str(base_dir / rel_script)]
        )
        child_env = os.environ.copy()
        if "china_market_collector" not in rel_script:
            if active_proxy and active_proxy.startswith("http"):
                child_env["HTTP_PROXY"] = active_proxy
                child_env["HTTPS_PROXY"] = active_proxy
                child_env["YF_PROXY"] = active_proxy
                child_env.pop("NO_PROXY", None)
                child_env.pop("no_proxy", None)
            elif bypass_sys_proxy:
                for k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
                    child_env.pop(k, None)
                child_env["NO_PROXY"] = "*"
                child_env["no_proxy"] = "*"
        try:
            p = subprocess.run(
                cmd,
                cwd=str(base_dir),
                env=child_env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=180,
                creationflags=no_win,
            )
            status_tag = "成功" if p.returncode == 0 else f"返回码 {p.returncode}"
            logs.append(f"  ↳ {label}: {status_tag}")
        except Exception as exc:
            logs.append(f"  ↳ {label} 异常: {exc}")

    _emit(90, "正在构建/修订今日研究快照 (snapshot_builder.py)...")
    snap_cmd = (
        [sys.executable, "--mode", "script", "scripts/snapshot_builder.py", "--allow-revision", "--revision-reason", "desktop_incremental_update"]
        if getattr(sys, "frozen", False)
        else [sys.executable, str(base_dir / "scripts/snapshot_builder.py"), "--allow-revision", "--revision-reason", "desktop_incremental_update"]
    )
    try:
        subprocess.run(
            snap_cmd,
            cwd=str(base_dir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
            creationflags=no_win,
        )
    except Exception:
        pass
    _emit(100, f"全量更新完成（五大央行 {m_cnt} 项指标 + 日度通道与研究快照已同步）。")
    return "\n".join(logs)


def run_macro_update(group: str = "all", progress_cb: Any = None) -> str:
    """Compatibility alias used by local API callers (``POST /api/datasources``)."""
    return run_macro_update_with_progress(group=group, progress_cb=progress_cb)
