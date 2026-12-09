"""Incremental macro update orchestrator combining central banks, streaming upstream collectors, and snapshot build."""
from __future__ import annotations

import threading
from typing import Any, Callable

from ia_desktop.core import config as cfg_mod
from ia_desktop.core.paths import engine_root_dir
from ia_desktop.core.process import build_script_command, run_streaming_process
from ia_desktop.net import transport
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


def run_macro_update_with_progress(
    group: str = "all",
    progress_cb: Any = None,
    *,
    on_line: Callable[[str], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> str:
    """Run central-bank refresh + selected upstream collector scripts + snapshot builder with streaming & cancellation."""
    logs: list[str] = []

    def _emit(pct: int, msg: str) -> None:
        logs.append(f"[{pct}%] {msg}")
        if callable(progress_cb):
            try:
                progress_cb(pct, msg)
            except Exception:
                pass

    def _is_cancelled() -> bool:
        return cancel_event is not None and cancel_event.is_set()

    cfg_mod.load_data_source_config()
    if not transport.route_for_host("fred.stlouisfed.org"):
        try:
            transport.diagnose_network(timeout=6.0)
        except Exception:
            pass

    _emit(10, "正在并发拉取五大央行 (HKMA / BOJ / Fed / ECB / BIS / IMF / Eurostat) 全维度实时数据...")
    cb_payload = fetch_all_central_banks(force=True)
    m_cnt = len(cb_payload.get("metrics") or [])
    _emit(35, f"五大央行与国际组织数据同步完成，共获取 {m_cnt} 项实时指标并写入本地缓存。")

    if group == "central_banks" or _is_cancelled():
        _emit(100, "已取消" if _is_cancelled() else f"五大央行全维度数据更新完成 ({m_cnt} 项指标)。")
        return "\n".join(logs)

    root = engine_root_dir()
    selected = _SCRIPT_GROUPS.get(group, _SCRIPT_GROUPS["all"])
    total_s = len(selected)
    for idx, (label, rel_script) in enumerate(selected, start=1):
        if _is_cancelled():
            _emit(100, "增量更新已取消。")
            return "\n".join(logs)
        pct = 35 + int(idx * 50 / max(1, total_s))
        _emit(pct, f"正在执行 {label} ({rel_script})...")
        cmd = build_script_command(rel_script, root=root)
        res = run_streaming_process(
            cmd,
            cwd=root,
            timeout=180.0,
            domestic_only="china_market_collector" in rel_script,
            on_line=on_line,
            cancel_event=cancel_event,
        )
        if res.cancelled:
            logs.append(f"  ↳ {label}: 已取消")
            _emit(100, "增量更新已取消。")
            return "\n".join(logs)
        if res.timed_out:
            status_tag = f"超时 ({res.elapsed_sec:.0f}s)"
        elif res.returncode == 0:
            status_tag = f"成功 ({res.elapsed_sec:.1f}s)"
        else:
            status_tag = f"返回码 {res.returncode} ({res.elapsed_sec:.1f}s)"
        logs.append(f"  ↳ {label}: {status_tag}")

    _emit(90, "正在构建/修订今日研究快照 (snapshot_builder.py)...")
    snap_cmd = build_script_command(
        "scripts/snapshot_builder.py",
        "--allow-revision",
        "--revision-reason",
        "desktop_incremental_update",
        root=root,
    )
    snap_res = run_streaming_process(
        snap_cmd,
        cwd=root,
        timeout=150.0,
        on_line=on_line,
        cancel_event=cancel_event,
    )
    logs.append(f"  ↳ 研究快照构建: {'成功' if snap_res.returncode == 0 else f'返回码 {snap_res.returncode}'} ({snap_res.elapsed_sec:.1f}s)")
    _emit(100, f"全量更新完成（五大央行 {m_cnt} 项指标 + 日度通道与研究快照已同步）。")
    return "\n".join(logs)


def run_macro_update(group: str = "all", progress_cb: Any = None) -> str:
    """Compatibility alias used by local API callers (``POST /api/datasources``)."""
    return run_macro_update_with_progress(group=group, progress_cb=progress_cb)
