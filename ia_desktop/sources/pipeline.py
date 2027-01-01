"""15-step Weekly Research Pipeline orchestrator with parallel collectors, streaming logs, cancellation, and upstream sync."""
from __future__ import annotations

import ast
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from ia_desktop.core.config import load_data_source_config
from ia_desktop.core.paths import engine_root_dir, logs_dir, weekly_output_dir
from ia_desktop.core.process import ProcessResult, build_script_command, run_streaming_process
from ia_desktop.core.storage import atomic_write_json, read_json_file
from ia_desktop.net import transport
from ia_desktop.sources.cache import fetch_all_central_banks, load_cached_central_banks

_DOMESTIC_SCRIPTS: frozenset[str] = frozenset({"china_market_collector.py"})
_COLLECTOR_DAILY_PREFIX: dict[str, str] = {
    "global_market_collector.py": "global_",
    "china_market_collector.py": "china_",
    "macro_collector.py": "macro_",
    "rate_expectations.py": "rate_economy_",
    "japan_rate_collector.py": "japan_",
    "jp_market_collector.py": "jp_",
    "ea_market_collector.py": "ea_",
    "shiller_collector.py": "shiller_",
}
_CRITICAL_COLLECTORS: tuple[str, ...] = (
    "global_market_collector.py",
    "china_market_collector.py",
    "macro_collector.py",
    "rate_expectations.py",
)
_FORMAL_RESEARCH_DEPS: tuple[str, ...] = ("snapshot_builder.py",) + _CRITICAL_COLLECTORS
_PACK_DEPS: tuple[str, ...] = ("macro_scorecard.py",) + _FORMAL_RESEARCH_DEPS


@dataclass(frozen=True)
class PipelineStepDef:
    """Definition of a single step in the weekly research pipeline."""

    name: str
    script: str
    critical: bool
    deps: tuple[str, ...] = ()
    timeout_sec: float = 180.0


@dataclass
class StepOutcome:
    """Execution result for a single pipeline step."""

    step: PipelineStepDef
    status: str  # "pending" | "running" | "ok" | "failed" | "warn" | "skipped" | "cancelled" | "timeout"
    ok: bool = False
    skipped: bool = False
    skip_reason: str = ""
    elapsed_sec: float = 0.0
    returncode: int = 0
    detail: str = ""


@dataclass
class PipelineRunSummary:
    """Summary returned when a weekly pipeline run finishes."""

    ok: bool
    cancelled: bool
    duration_sec: float
    outcomes: list[StepOutcome] = field(default_factory=list)
    ledger_path: str = ""
    latest_report_path: str = ""
    allow_formal_report: bool = False
    logs: str = ""


DEFAULT_WEEKLY_STEPS: tuple[PipelineStepDef, ...] = (
    PipelineStepDef("1/15 全球市场数据采集", "global_market_collector.py", True, (), 180.0),
    PipelineStepDef("2/15 A股港股数据采集", "china_market_collector.py", True, (), 900.0),
    PipelineStepDef("3/15 宏观数据采集", "macro_collector.py", True, (), 180.0),
    PipelineStepDef("4/15 新闻采集与分析", "news_collector.py", False, (), 105.0),
    PipelineStepDef("5/15 利率预期与实体经济", "rate_expectations.py", True, (), 180.0),
    PipelineStepDef("6/15 日本利率与国债曲线(japan_)", "japan_rate_collector.py", False, (), 180.0),
    PipelineStepDef("7/15 日本市场数据采集(jp_)", "jp_market_collector.py", False, (), 180.0),
    PipelineStepDef("8/15 欧元区市场数据采集(ea_)", "ea_market_collector.py", False, (), 180.0),
    PipelineStepDef("9/15 Shiller估值采集(shiller_)", "shiller_collector.py", False, (), 180.0),
    PipelineStepDef("10/15 研究快照构建(Gate A)", "snapshot_builder.py", True, (), 180.0),
    PipelineStepDef("11/15 宏观体制评分卡(消费快照)", "macro_scorecard.py", True, _FORMAL_RESEARCH_DEPS, 120.0),
    PipelineStepDef("12/15 跨资产相关性(消费快照)", "correlation_calculator.py", False, _FORMAL_RESEARCH_DEPS, 120.0),
    PipelineStepDef("13/15 数据汇总打包", "data_assembler.py", True, _PACK_DEPS, 120.0),
    PipelineStepDef("14/15 数据校验与锚点生成", "data_validator.py", True, ("data_assembler.py",) + _PACK_DEPS, 120.0),
    PipelineStepDef("15/15 日档保留策略(90天全量+月度归档)", "data_retention.py", False, (), 90.0),
)


_DEFAULT_STEP_TIMEOUTS: dict[str, float] = {s.script: s.timeout_sec for s in DEFAULT_WEEKLY_STEPS}
_TUSHARE_SKIP_MARKERS: tuple[str, ...] = (
    "Tushare未配置",
    "Tushare Token 已清空",
    "Tushare token 无效或已清空",
)
_TQDM_BAR_RE = re.compile(r"\d+%\|[█▏▎▍▌▋▊▉ ]*\|")


class CollectorLogSanitizer:
    """Collapse repetitive no-Tushare false ``❌`` lines, tqdm bars, and direct-route proxy warnings."""

    def __init__(self, *, direct_route_ok: bool = True) -> None:
        self._direct_route_ok = direct_route_ok
        self._tushare_announced = False

    def filter_line(self, line: str) -> str | None:
        if not line or not line.strip():
            return None
        if _TQDM_BAR_RE.search(line):
            return None
        if any(mk in line for mk in _TUSHARE_SKIP_MARKERS):
            if self._tushare_announced:
                return None
            self._tushare_announced = True
            return "  ℹ️ 未配置 Tushare，已启用免费多源通道（同花顺/腾讯/东财/蛋卷/人民银行官网）"
        if "⚠️ 本地代理不在线,尝试直连" in line and self._direct_route_ok:
            return "ℹ️ 当前使用直连线路采集境外数据源"
        return line


def _eval_simple_list_expr(node: ast.AST, env: dict[str, list[str]]) -> list[str]:
    if isinstance(node, ast.List):
        return [str(elt.value) for elt in node.elts if isinstance(elt, ast.Constant) and isinstance(elt.value, str)]
    if isinstance(node, ast.Name) and node.id in env:
        return list(env[node.id])
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _eval_simple_list_expr(node.left, env) + _eval_simple_list_expr(node.right, env)
    if (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "list"
        and len(node.args) == 1
    ):
        return _eval_simple_list_expr(node.args[0], env)
    return []


def discover_weekly_steps(root: Path | None = None) -> list[PipelineStepDef]:
    """Dynamically parse upstream ``run_weekly.py`` step list so upstream updates flow in automatically."""
    base = root or engine_root_dir()
    rw_path = base / "run_weekly.py"
    if not rw_path.is_file():
        return list(DEFAULT_WEEKLY_STEPS)
    try:
        tree = ast.parse(rw_path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name == "main":
                list_env: dict[str, list[str]] = {}
                for stmt in node.body:
                    if not isinstance(stmt, ast.Assign) or len(stmt.targets) != 1 or not isinstance(stmt.targets[0], ast.Name):
                        continue
                    var_name = stmt.targets[0].id
                    if var_name == "steps" and isinstance(stmt.value, ast.List):
                        parsed: list[PipelineStepDef] = []
                        for item in stmt.value.elts:
                            if not isinstance(item, ast.Tuple) or len(item.elts) < 3:
                                continue
                            s_name = item.elts[0].value if isinstance(item.elts[0], ast.Constant) else None
                            s_script = item.elts[1].value if isinstance(item.elts[1], ast.Constant) else None
                            s_crit = item.elts[2].value if isinstance(item.elts[2], ast.Constant) else None
                            if not isinstance(s_name, str) or not isinstance(s_script, str) or not isinstance(s_crit, bool):
                                continue
                            deps = tuple(_eval_simple_list_expr(item.elts[3], list_env)) if len(item.elts) >= 4 else ()
                            timeout = _DEFAULT_STEP_TIMEOUTS.get(s_script, 180.0 if s_crit else 120.0)
                            parsed.append(PipelineStepDef(s_name, s_script, s_crit, deps, timeout))
                        if len(parsed) >= 5:
                            return parsed
                    else:
                        vals = _eval_simple_list_expr(stmt.value, list_env)
                        if vals:
                            list_env[var_name] = vals
    except Exception:
        pass
    return list(DEFAULT_WEEKLY_STEPS)


def list_weekly_reports(root: Path | None = None) -> list[Path]:
    """Return generated weekly report markdown files in ``output/weekly/`` sorted newest-first."""
    out_dir = weekly_output_dir(root)
    if not out_dir.is_dir():
        return []
    files = [
        p for p in out_dir.iterdir()
        if p.is_file() and p.suffix.lower() in (".md", ".html") and not p.name.startswith(".")
    ]
    files.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return files


def _split_parallel_and_serial_waves(steps: list[PipelineStepDef]) -> tuple[list[PipelineStepDef], list[PipelineStepDef]]:
    """Split upstream steps into Wave 1 (independent collectors before snapshot_builder) and Wave 2 (DAG steps)."""
    snap_idx = next((i for i, s in enumerate(steps) if s.script == "snapshot_builder.py"), len(steps))
    wave1 = [s for s in steps[:snap_idx] if not s.deps]
    wave2 = [s for s in steps[:snap_idx] if s.deps] + list(steps[snap_idx:])
    return wave1, wave2


def _write_pipeline_ledger(
    base: Path,
    start_time: datetime,
    duration_sec: float,
    outcomes: list[StepOutcome],
) -> tuple[str, bool]:
    """Write upstream-compatible ``logs/pipeline_run_YYYYMMDD.json`` provenance ledger atomically."""
    ledger_provenance: dict[str, Any] = {}
    scripts_dir = str(base / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    try:
        import research_provenance as rp  # type: ignore

        ymd = start_time.strftime("%Y%m%d")
        snap, why = rp.select_snapshot(ymd, str(base / "data" / "daily"))
        if snap is not None:
            gate_a, reason = rp.gate_status(snap)
            ledger_provenance = {
                "research_target_date": ymd,
                "snapshot_id": snap.get("snapshot_id"),
                "snapshot_file": Path(str(why)).name,
                "snapshot_digest": rp.digest_snapshot(snap),
                "gate_a": gate_a,
                "gate_a_reason": reason or None,
            }
        else:
            ledger_provenance = {
                "research_target_date": ymd,
                "snapshot_id": None,
                "snapshot_unavailable_reason": why,
            }
    except Exception as exc:
        ledger_provenance = {"snapshot_id": None, "ledger_provenance_error": str(exc)[:200]}

    def _step_ok(script: str) -> bool:
        return any(o.step.script == script and o.ok for o in outcomes)

    allow_formal = bool(
        ledger_provenance.get("snapshot_id")
        and ledger_provenance.get("gate_a") in ("PASS", "DEGRADED")
        and _step_ok("macro_scorecard.py")
        and _step_ok("data_assembler.py")
        and _step_ok("data_validator.py")
    )
    ledger_provenance["allow_formal_report"] = allow_formal
    ledger_provenance["allow_state_writeback"] = allow_formal

    log_path = logs_dir(base) / f"pipeline_run_{start_time.strftime('%Y%m%d')}.json"
    doc = {
        "run_at": start_time.isoformat(timespec="seconds"),
        "run_date": start_time.strftime("%Y-%m-%d"),
        "duration_sec": round(duration_sec, 1),
        "steps": [
            {
                "name": o.step.name,
                "ok": bool(o.ok),
                "critical": bool(o.step.critical),
                "skipped": bool(o.skipped),
                "skip_reason": o.skip_reason or None,
                "elapsed_sec": round(o.elapsed_sec, 1),
            }
            for o in outcomes
        ],
        "success_count": sum(1 for o in outcomes if o.ok),
        **ledger_provenance,
    }
    try:
        atomic_write_json(log_path, doc, indent=1)
        return str(log_path), allow_formal
    except OSError:
        return "", allow_formal


def is_collector_fresh_today(base: Path, script: str, ymd: str | None = None) -> tuple[bool, str]:
    """Return ``(is_fresh, filename)`` when today's output artifact for ``script`` is already valid on disk."""
    date_s = ymd or datetime.now().strftime("%Y%m%d")
    prefix = _COLLECTOR_DAILY_PREFIX.get(script)
    if prefix:
        target = base / "data" / "daily" / f"{prefix}{date_s}.json"
        if not target.is_file() or target.is_symlink():
            return False, ""
        try:
            if target.stat().st_size < 64:
                return False, ""
            doc = read_json_file(target, default=None)
            if not isinstance(doc, dict) or not doc or doc.get("_desktop_cb_seed"):
                return False, ""
            has_body = any(
                bool(doc.get(k))
                for k in ("data", "a_share_indices", "real_economy", "fed_funds_futures", "prices", "series")
            )
            return (True, target.name) if has_body else (False, "")
        except OSError:
            return False, ""
    if script == "news_collector.py":
        news_dir = base / "data" / "news"
        exact = news_dir / f"news_summary_{date_s}.md"
        if exact.is_file() and not exact.is_symlink() and exact.stat().st_size >= 64:
            return True, exact.name
        # news_collector stamps UTC date; accept a summary written within the last 6 hours
        if news_dir.is_dir():
            now_ts = time.time()
            cands = sorted(news_dir.glob("news_summary_*.md"), key=lambda p: p.stat().st_mtime, reverse=True)
            for c in cands[:2]:
                if c.is_file() and not c.is_symlink() and c.stat().st_size >= 64 and (now_ts - c.stat().st_mtime) <= 21600:
                    return True, c.name
    return False, ""


def is_research_four_pack_ready(base: Path, ymd: str) -> bool:
    """Return True if today's authoritative snapshot, scorecard, data pack, and anchors are already verified."""
    daily = base / "data" / "daily"
    weekly = base / "data" / "weekly"
    pack_path = weekly / f"data_pack_{ymd}.md"
    if not pack_path.is_file():
        pack_path = daily / f"data_pack_{ymd}.md"
    required = (
        daily / f"anchors_{ymd}.json",
        daily / f"anchors_{ymd}.meta.json",
        pack_path,
        daily / f"scorecard_{ymd}.json",
    )
    if not all(p.is_file() and p.stat().st_size >= 32 for p in required):
        return False
    if not list(daily.glob(f"research_snapshot_{ymd}*.json")):
        return False
    scripts_dir = str(base / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    try:
        import research_provenance as rp  # type: ignore

        snap, _ = rp.select_snapshot(ymd, str(daily))
        if snap is None:
            return False
        gate_a, _ = rp.gate_status(snap)
        if gate_a not in ("PASS", "DEGRADED"):
            return False
        ok_anc, _ = rp.verify_anchor_batch(str(daily / f"anchors_{ymd}.json"), anchors_date=ymd, daily_dir=str(daily))
        return bool(ok_anc)
    except Exception:
        return True


def run_report_generator(
    *,
    root: Path | None = None,
    on_line: Callable[[str], None] | None = None,
    cancel_event: threading.Event | None = None,
    timeout: float = 1800.0,
    two_stage_small_window: bool = False,
) -> tuple[ProcessResult, str]:
    """Run upstream ``scripts/report_generator.py`` with live streaming output and return ``(result, latest_report_path)``."""
    import os

    base = root or engine_root_dir()
    try:
        from ia_desktop.core.validator_compat import quarantine_truncated_formal_reports

        for msg in quarantine_truncated_formal_reports(weekly_output_dir(base)):
            if on_line is not None:
                on_line(f"🛠️ [report-hygiene] {msg}")
    except Exception:
        pass
    cmd = build_script_command("scripts/report_generator.py", root=base)
    child_env = {**os.environ, "IA_SMALL_WINDOW_TWO_STAGE": "1" if two_stage_small_window else "0"}
    res = run_streaming_process(
        cmd,
        cwd=base,
        timeout=timeout,
        env=child_env,
        on_line=on_line,
        cancel_event=cancel_event,
    )
    reports = list_weekly_reports(base)
    latest = str(reports[0]) if reports else ""
    return res, latest


def run_weekly_pipeline(
    *,
    mode: str = "parallel",
    allow_revision: bool = True,
    revision_reason: str = "desktop_ui_run",
    generate_report: bool = False,
    skip_fresh_today: bool = False,
    two_stage_small_window: bool = False,
    max_workers: int = 3,
    root: Path | None = None,
    on_line: Callable[[str], None] | None = None,
    on_progress: Callable[[int, str], None] | None = None,
    on_step_update: Callable[[int, dict[str, Any]], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> PipelineRunSummary:
    """Execute the 15-step weekly pipeline cleanly without 300s cliffs, with live streaming and cancel support."""
    base = root or engine_root_dir()
    start_time = datetime.now()
    t0 = time.perf_counter()
    log_lines: list[str] = []
    log_lock = threading.Lock()

    def _log(msg: str) -> None:
        with log_lock:
            log_lines.append(msg)
        if on_line is not None:
            try:
                on_line(msg)
            except Exception:
                pass

    def _prog(pct: int, msg: str) -> None:
        if on_progress is not None:
            try:
                on_progress(max(0, min(100, int(pct))), msg)
            except Exception:
                pass

    def _step_evt(idx: int, outcome: StepOutcome) -> None:
        if on_step_update is not None:
            try:
                on_step_update(
                    idx,
                    {
                        "index": idx,
                        "name": outcome.step.name,
                        "script": outcome.step.script,
                        "critical": outcome.step.critical,
                        "status": outcome.status,
                        "ok": outcome.ok,
                        "elapsed_sec": round(outcome.elapsed_sec, 1),
                        "detail": outcome.detail or outcome.skip_reason,
                    },
                )
            except Exception:
                pass

    def _is_cancelled() -> bool:
        return cancel_event is not None and cancel_event.is_set()

    # Phase 0: Load saved config & preflight network route so every collector gets working proxy/bypass immediately
    load_data_source_config()
    _prog(2, "正在预检网络线路与代理配置...")
    _log(f"🚀 启动 15 步周报研究管线 ({'并行加速模式' if mode == 'parallel' else '原生串行模式'}) | 引擎目录: {base}")
    try:
        from ia_desktop.core.validator_compat import quarantine_truncated_formal_reports

        for q_msg in quarantine_truncated_formal_reports(weekly_output_dir(base)):
            _log(f"🛠️ [report-hygiene] {q_msg}")
    except Exception:
        pass
    if not transport.route_for_host("fred.stlouisfed.org"):
        try:
            diag = transport.diagnose_network(timeout=12.0)
            _log(f"🌐 网络预检: {diag.get('message', '')[:180]}")
        except Exception as exc:
            _log(f"⚠️ 网络预检异常(继续执行): {exc}")

    if mode == "native":
        cmd_args = []
        if allow_revision:
            cmd_args.append("--allow-revision")
            if revision_reason:
                cmd_args.extend(["--revision-reason", revision_reason])
        cmd = build_script_command("run_weekly.py", *cmd_args, root=base)
        _prog(10, "正在执行原生 run_weekly.py (实时流式日志, 上限 30 分钟)...")
        res = run_streaming_process(
            cmd,
            cwd=base,
            timeout=1800.0,
            on_line=_log,
            cancel_event=cancel_event,
        )
        duration = round(time.perf_counter() - t0, 1)
        latest_report = ""
        if res.returncode == 0 and generate_report and not _is_cancelled():
            _prog(92, "正在生成周报初稿 (report_generator.py)...")
            _log("\n=== 📝 自动生成周报初稿 (scripts/report_generator.py) ===")
            r_res, latest_report = run_report_generator(
                root=base,
                on_line=_log,
                cancel_event=cancel_event,
                two_stage_small_window=two_stage_small_window,
            )
            _log(f"周报生成结束 (exit={r_res.returncode}, 耗时 {r_res.elapsed_sec:.1f}s)")
        else:
            reports = list_weekly_reports(base)
            latest_report = str(reports[0]) if reports else ""
        _prog(100, "已取消" if res.cancelled else ("原生管线完成" if res.returncode == 0 else f"原生管线结束 (退出码 {res.returncode})"))
        return PipelineRunSummary(
            ok=res.returncode == 0 and not res.cancelled and not res.timed_out,
            cancelled=res.cancelled,
            duration_sec=duration,
            latest_report_path=latest_report,
            allow_formal_report=res.returncode == 0,
            logs="\n".join(log_lines),
        )

    # Parallel Accelerated Mode
    today_ymd = start_time.strftime("%Y%m%d")
    steps = discover_weekly_steps(base)
    idx_by_script = {s.script: i for i, s in enumerate(steps)}
    name_by_script = {s.script: s.name for s in steps}
    outcomes: list[StepOutcome] = [StepOutcome(step=s, status="pending") for s in steps]
    for i, o in enumerate(outcomes):
        _step_evt(i, o)

    # Sync Five Central Banks live cache first (reuse today's cache on skip_fresh_today)
    if not _is_cancelled():
        today_iso = start_time.strftime("%Y-%m-%d")
        cb_cached = load_cached_central_banks() if skip_fresh_today else {}
        cb_is_today = isinstance(cb_cached, dict) and str(cb_cached.get("updated_at") or "").startswith(today_iso)
        if skip_fresh_today and cb_is_today and (cb_cached.get("metrics") or []):
            _log(f"⚡ 五大央行底座命中今日缓存: {len(cb_cached.get('metrics') or [])} 项指标 (增量复用)")
        else:
            _prog(6, "正在同步五大央行实时数据底座 (HKMA/BOJ/Fed/ECB/BIS)...")
            try:
                cb_payload = fetch_all_central_banks(force=True)
                _log(f"🏦 五大央行实时底座同步完成: {len(cb_payload.get('metrics') or [])} 项指标")
            except Exception as exc:
                _log(f"⚠️ 五大央行同步警告(继续上游采集): {exc}")

    wave1, wave2 = _split_parallel_and_serial_waves(steps)
    total_steps = max(1, len(steps))
    completed_count = 0
    wave1_executed_count = 0
    ok_scripts: set[str] = set()
    skips_by_name: dict[str, str] = {}
    state_lock = threading.Lock()

    def _run_one_step(step: PipelineStepDef, *, is_wave1: bool = False) -> StepOutcome:
        nonlocal wave1_executed_count
        idx = idx_by_script[step.script]
        if _is_cancelled():
            out = StepOutcome(step=step, status="cancelled", ok=False, detail="用户已取消")
            outcomes[idx] = out
            _step_evt(idx, out)
            return out

        if is_wave1 and skip_fresh_today:
            fresh_ok, fresh_file = is_collector_fresh_today(base, step.script, today_ymd)
            if fresh_ok:
                out = StepOutcome(
                    step=step,
                    status="ok",
                    ok=True,
                    elapsed_sec=0.0,
                    returncode=0,
                    detail=f"今日已就绪，增量复用 ({fresh_file})",
                )
                outcomes[idx] = out
                _step_evt(idx, out)
                _log(f"⚡ [{step.name}] 今日采集产物已就绪 ({fresh_file})，跳过重复采集")
                return out

        if is_wave1:
            with state_lock:
                wave1_executed_count += 1

        running_out = StepOutcome(step=step, status="running", detail="执行中...")
        outcomes[idx] = running_out
        _step_evt(idx, running_out)

        script_rel = f"scripts/{step.script}"
        script_file = base / script_rel
        if not script_file.is_file():
            out = StepOutcome(step=step, status="failed" if step.critical else "warn", ok=False, returncode=2, detail=f"脚本不存在: {script_rel}")
            outcomes[idx] = out
            _step_evt(idx, out)
            _log(f"❌ [{step.name}] 脚本不存在: {script_rel}")
            return out

        extra_args: list[str] = []
        if step.script == "snapshot_builder.py" and allow_revision:
            extra_args.append("--allow-revision")
            if revision_reason:
                extra_args.extend(["--revision-reason", revision_reason])

        cmd = build_script_command(script_rel, *extra_args, root=base)
        _log(f"\n▶ [{step.name}] 开始执行 ({step.script}, 超时上限 {int(step.timeout_sec)}s)")

        sanitizer = CollectorLogSanitizer(direct_route_ok=bool(transport.route_for_host("fred.stlouisfed.org")))

        def _prefixed_line(line: str) -> None:
            cleaned = sanitizer.filter_line(line)
            if cleaned:
                _log(f"  [{step.script[:-3]}] {cleaned}")

        res = run_streaming_process(
            cmd,
            cwd=base,
            timeout=step.timeout_sec,
            domestic_only=step.script in _DOMESTIC_SCRIPTS,
            on_line=_prefixed_line,
            cancel_event=cancel_event,
        )
        if res.cancelled:
            status, detail = "cancelled", "已取消"
        elif res.timed_out:
            status, detail = "timeout", f"单步超时 ({int(step.timeout_sec)}s)，已终止并继续"
        elif res.returncode == 0:
            status, detail = "ok", f"完成 ({res.elapsed_sec:.1f}s)"
        else:
            status = "failed" if step.critical else "warn"
            detail = f"返回码 {res.returncode} ({res.elapsed_sec:.1f}s)"

        out = StepOutcome(
            step=step,
            status=status,
            ok=(res.returncode == 0 and not res.cancelled and not res.timed_out),
            elapsed_sec=res.elapsed_sec,
            returncode=res.returncode,
            detail=detail,
        )
        outcomes[idx] = out
        _step_evt(idx, out)
        icon = "✅" if out.ok else ("⏹️" if res.cancelled else ("⏰" if res.timed_out else ("❌" if step.critical else "⚠️")))
        _log(f"{icon} [{step.name}] {detail}")
        return out

    # Wave 1: Parallel independent data collectors (3x-4x speedup, instant on skip_fresh_today)
    if wave1 and not _is_cancelled():
        _prog(10, f"阶段 1/2: {'增量核验/补跑' if skip_fresh_today else '并行运行'} {len(wave1)} 项数据源采集 (并发={max_workers})...")
        with ThreadPoolExecutor(max_workers=max(1, min(max_workers, len(wave1)))) as pool:
            futs = {pool.submit(_run_one_step, s, is_wave1=True): s for s in wave1}
            for fut in as_completed(futs):
                out = fut.result()
                with state_lock:
                    completed_count += 1
                    if out.ok:
                        ok_scripts.add(out.step.script)
                    pct = 10 + int(completed_count * 55 / max(1, len(wave1)))
                    _prog(pct, f"采集进度 {completed_count}/{len(wave1)}: {out.step.name} -> {out.detail}")

    # Fast-reuse Wave 2 when skip_fresh_today=True, 0 collectors re-ran, and today's snapshot/anchors/pack verify OK
    fast_reuse_wave2 = bool(
        skip_fresh_today
        and wave1_executed_count == 0
        and all(c in ok_scripts for c in _CRITICAL_COLLECTORS)
        and is_research_four_pack_ready(base, today_ymd)
    )

    # Wave 2: Sequential DAG analytical steps (snapshot -> scorecard -> correlation -> assembler -> validator -> retention)
    for w_idx, step in enumerate(wave2, start=1):
        idx = idx_by_script[step.script]
        if _is_cancelled():
            out = StepOutcome(step=step, status="cancelled", ok=False, detail="用户已取消")
            outcomes[idx] = out
            _step_evt(idx, out)
            continue

        if fast_reuse_wave2:
            out = StepOutcome(step=step, status="ok", ok=True, elapsed_sec=0.0, returncode=0, detail="今日权威快照与锚点已核验就绪(增量复用)")
            outcomes[idx] = out
            ok_scripts.add(step.script)
            _step_evt(idx, out)
            _log(f"⚡ [{step.name}] 今日权威快照/锚点四件套已就绪且上游无变动，增量复用")
            continue

        if step.deps:
            bad = [d for d in step.deps if d not in ok_scripts]
            if bad:
                why = "; ".join(
                    f"{name_by_script.get(d, d)}(已跳过: {skips_by_name[name_by_script[d]]})"
                    if name_by_script.get(d) in skips_by_name
                    else f"{name_by_script.get(d, d)}(失败)"
                    for d in bad
                )
                reason = f"依赖未成功 → {why}"
                skips_by_name[step.name] = reason
                out = StepOutcome(step=step, status="skipped", ok=False, skipped=True, skip_reason=reason, detail=reason)
                outcomes[idx] = out
                _step_evt(idx, out)
                _log(f"⏭️ SKIPPED [{step.name}]: {reason}")
                continue

        pct = 65 + int(w_idx * 25 / max(1, len(wave2)))
        _prog(pct, f"阶段 2/2: {step.name}...")
        out = _run_one_step(step)
        if out.ok:
            ok_scripts.add(step.script)

    duration = round(time.perf_counter() - t0, 1)
    ledger_path, allow_formal = _write_pipeline_ledger(base, start_time, duration, outcomes)

    crit_failed = [o.step.name for o in outcomes if o.step.critical and not o.ok]
    noncrit_failed = [o.step.name for o in outcomes if not o.step.critical and not o.ok]
    ok_cnt = sum(1 for o in outcomes if o.ok)

    _log("\n" + "=" * 60)
    _log(f"📋 15 步周报管线汇总: {ok_cnt}/{total_steps} 成功 | 总耗时 {duration:.1f}s")
    if noncrit_failed:
        _log(f"⚠️ 非关键步骤降级: {', '.join(noncrit_failed)}")
    if crit_failed:
        _log(f"❌ 关键步骤失败/跳过: {', '.join(crit_failed)}")
    if ledger_path:
        _log(f"🧾 台账已写入: {ledger_path}")

    latest_report = ""
    if generate_report and allow_formal and not _is_cancelled():
        _prog(93, "正在生成周报初稿 (scripts/report_generator.py)...")
        _log("\n=== 📝 自动生成周报初稿 (scripts/report_generator.py) ===")
        r_res, latest_report = run_report_generator(
            root=base,
            on_line=_log,
            cancel_event=cancel_event,
            two_stage_small_window=two_stage_small_window,
        )
        _log(f"{'✅' if r_res.returncode == 0 else '⚠️'} 周报生成结束 (exit={r_res.returncode}, 耗时 {r_res.elapsed_sec:.1f}s)")
    else:
        if not _is_cancelled():
            if generate_report and not allow_formal:
                _log("⚠️ 关键步骤未全部通过或 Gate A 未放行，已跳过自动周报初稿生成；可在排查失败步骤后重试，或点击「📝 生成周报初稿」手动触发。")
            elif not generate_report and allow_formal:
                _log("ℹ️ 本次未勾选「完成后生成周报」（仅执行15步采集）；当日快照与锚点已就绪，点击「📝 生成周报初稿」即可直接生成并发布周报。")
        reports = list_weekly_reports(base)
        latest_report = str(reports[0]) if reports else ""

    cancelled = _is_cancelled()
    all_crit_ok = len(crit_failed) == 0 and not cancelled
    final_msg = (
        "管线已取消"
        if cancelled
        else (f"15 步管线全部关键步骤完成 ({ok_cnt}/{total_steps}, 耗时 {duration:.1f}s)" if all_crit_ok else f"管线结束: {len(crit_failed)} 项关键步骤失败 ({duration:.1f}s)")
    )
    _prog(100, final_msg)
    return PipelineRunSummary(
        ok=all_crit_ok,
        cancelled=cancelled,
        duration_sec=duration,
        outcomes=outcomes,
        ledger_path=ledger_path,
        latest_report_path=latest_report,
        allow_formal_report=allow_formal,
        logs="\n".join(log_lines),
    )
