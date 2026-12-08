"""Page 1: Marginal Changes, Cross-Country Compare, Historical Analog, Central Bank Report & AI Streaming."""
from __future__ import annotations

import html as _html
from datetime import datetime
from pathlib import Path
from typing import Any

from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ia_desktop.ui.bridge import get_data_sources, get_llm_providers, py_cmd, run_subprocess
from ia_desktop.ui.pages.base import AppContext


def format_central_bank_report(payload: dict[str, Any]) -> str:
    """Format a structured central-bank detail ledger appending cross-country spread diagnostics."""
    lines = [
        "======================================================================",
        "🏦 全球五大央行 (HKMA / BOJ / Fed / ECB / BIS) 利率、汇率与流动性实时专题报告",
        f"生成时间: {payload.get('updated_at') or datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        "======================================================================",
    ]
    banks = payload.get("banks") or {}
    bank_order = [
        ("hkma", "🇭🇰 HKMA 香港金管局 — 港元利率 (HIBOR)、联系汇率 (USD/HKD)、银行体系总结余与货币基础"),
        ("boj", "🇯🇵 BOJ 日本央行 — 日元无担保隔夜利率、10Y JGB、央行总资产/货币基础、TANKAN 景气与日元汇率"),
        ("fed", "🇺🇸 Federal Reserve 美国美联储 — 美元利率 (EFFR/SOFR)、M2 货币供应量、H.4.1 资产负债表与 ON RRP"),
        ("ecb", "🇪🇺 European Central Bank 欧洲央行 — 欧元存款便利利率 (DFR)、欧元区 M3、欧元体系总资产与 EUR/USD"),
        ("bis", "🌐 BIS 国际清算银行 — 美/欧/日/中/港实际有效汇率指数 (REER) 与私营非金融部门信贷/GDP 比率"),
    ]
    by_id = {m.get("id"): m for m in (payload.get("metrics") or []) if isinstance(m, dict)}
    for bid, title in bank_order:
        b = banks.get(bid) or {}
        lines.append(f"\n### {title}")
        m_list = b.get("metrics") or []
        if not m_list:
            lines.append("  - [暂未拉取或网络超时]")
            continue
        for m in m_list:
            lines.append(f"  • {m.get('name')} ({m.get('id')}): {m.get('value')} {m.get('unit')}  [观测日: {m.get('date')}]")

    lines.append("\n### 📊 跨国央行政策利差与流动性传导衍生诊断")
    effr = (by_id.get("FED_EFFR") or {}).get("value")
    hibor_on = (by_id.get("HKMA_HIBOR_ON") or {}).get("value")
    hibor_1m = (by_id.get("HKMA_HIBOR_1M") or {}).get("value")
    usdhkd = (by_id.get("HKMA_USDHKD") or {}).get("value")
    aggr_bal = (by_id.get("HKMA_AGGR_BAL") or {}).get("value")
    boj_rate = (by_id.get("BOJ_CALL_RATE") or {}).get("value")
    ecb_dfr = (by_id.get("ECB_DFR_RATE") or {}).get("value")
    if effr is not None and hibor_1m is not None:
        spread_hk = round(float(effr) - float(hibor_1m), 2)
        lines.append(f"  • 美港利差 (Fed EFFR - 1M HIBOR): {spread_hk:+.2f} 个百分点 (EFFR={effr}%, 1M HIBOR={hibor_1m}%, 隔夜 HIBOR={hibor_on}%)")
    if usdhkd is not None and aggr_bal is not None:
        band_pos = round((float(usdhkd) - 7.75) / (7.85 - 7.75) * 100, 1)
        lines.append(f"  • 港元联系汇率区间位置 (7.75~7.85): 当前 USD/HKD={usdhkd} (处于弱方兑换保证区间 {band_pos}% 分位)，香港银行体系总结余={aggr_bal} 百万港元")
    if effr is not None and boj_rate is not None:
        lines.append(f"  • 美日政策利差 (Fed EFFR - BOJ Call Rate): {float(effr) - float(boj_rate):+.2f} 个百分点 (日元套息交易核心驱动锚)")
    if effr is not None and ecb_dfr is not None:
        lines.append(f"  • 美欧政策利差 (Fed EFFR - ECB DFR): {float(effr) - float(ecb_dfr):+.2f} 个百分点")
    return "\n".join(lines)


class AnalysisPage(QWidget):
    """边际变化・对比・类比与 AI 深度解读页面"""

    def __init__(self, ctx: AppContext, parent: QWidget | None = None):
        super().__init__(parent)
        self.ctx = ctx
        self._build_ui()

    def _build_ui(self) -> None:
        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(12)
        title = QLabel("📈 边际变化・对比・类比与周报管线")
        title.setStyleSheet("font-size: 18px; font-weight: bold; color: #F8FAFC;")
        lay.addWidget(title)

        btn_bar = QHBoxLayout()
        cmds = [
            ("边际变化 (changes)", py_cmd("ia_cli.py", "changes")),
            ("历史分位数 (history)", py_cmd("ia_cli.py", "history")),
            ("跨国横向对比 (compare)", py_cmd("ia_cli.py", "compare", "--economies", "US,CN,EA,JP,HK")),
            ("历史相似周期类比 (analog)", py_cmd("ia_cli.py", "analog")),
            ("运行 15 步周报管线 (run_weekly)", py_cmd("run_weekly.py", "--allow-revision", "--revision-reason", "desktop_ui_run")),
        ]
        for label, cmd in cmds:
            b = QPushButton(label)
            if "run_weekly" in label:
                b.setObjectName("SuccessBtn")
            b.clicked.connect(lambda _=False, lbl=label, c=cmd: self._run_cli_analysis(lbl, c))
            btn_bar.addWidget(b)

        btn_cb = QPushButton("🏦 五大央行全维度宏观分析")
        btn_cb.setObjectName("PrimaryBtn")
        btn_cb.clicked.connect(self._run_central_bank_analysis)
        btn_bar.addWidget(btn_cb)

        btn_ai = QPushButton("🤖 AI 流式深度解读")
        btn_ai.clicked.connect(self._run_ai_stream)
        btn_bar.addWidget(btn_ai)

        btn_exp = QPushButton("📄 导出报告")
        btn_exp.clicked.connect(self._export_analysis_report)
        btn_bar.addWidget(btn_exp)

        btn_copy = QPushButton("📋 复制文本")
        btn_copy.clicked.connect(self._copy_report)
        btn_bar.addWidget(btn_copy)

        btn_bar.addStretch()
        lay.addLayout(btn_bar)

        self.analysis_out = QPlainTextEdit()
        self.analysis_out.setReadOnly(True)
        self.analysis_out.setPlaceholderText("点击上方按钮，将在后台线程静默执行（CREATE_NO_WINDOW，无黑框弹出）并在此展示结构化结果...")
        lay.addWidget(self.analysis_out, 1)

    def append_ai_chunk(self, chunk: str) -> None:
        if chunk:
            cur = self.analysis_out.textCursor()
            cur.movePosition(cur.MoveOperation.End)
            cur.insertText(chunk)
            self.analysis_out.setTextCursor(cur)
            self.analysis_out.ensureCursorVisible()

    def _copy_report(self) -> None:
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(self.analysis_out.toPlainText())
        self.ctx.set_status("● 已复制报告", "#10B981")

    def _run_central_bank_analysis(self) -> None:
        self.analysis_out.setPlainText("正在实时拉取五大央行与国际组织 (HKMA / BOJ / Fed / ECB / BIS / IMF / Eurostat) 全维度宏观、利率、流动性、通胀、就业与地产数据...")
        data_sources = get_data_sources()

        def _job() -> str:
            if data_sources and hasattr(data_sources, "fetch_and_cache_central_banks"):
                payload = data_sources.fetch_and_cache_central_banks()
                if hasattr(data_sources, "build_central_bank_analysis_report"):
                    return data_sources.build_central_bank_analysis_report(payload) + "\n\n" + format_central_bank_report(payload)
                return format_central_bank_report(payload)
            return "data_sources.fetch_and_cache_central_banks 不可用"

        def _done(out: str, err: str | None) -> None:
            self.analysis_out.setPlainText(err if err else out)
            self.ctx.refresh_macro()

        self.ctx.run_bg("五大央行全维度分析", _job, _done)

    def _run_cli_analysis(self, label: str, cmd: list[str]) -> None:
        self.analysis_out.setPlainText(f"正在后台执行: {label} ...\n命令: {' '.join(cmd)}")
        data_sources = get_data_sources()

        def _job() -> str:
            p = run_subprocess(cmd, timeout=300)
            cli_out = f"[Exit Code: {p.returncode}]\n{p.stdout}\n{p.stderr}".strip()
            if data_sources and hasattr(data_sources, "build_central_bank_analysis_report") and "run_weekly" not in label:
                try:
                    cb_rep = data_sources.build_central_bank_analysis_report()
                    cli_out = f"{cli_out}\n\n{'=' * 72}\n{cb_rep}"
                except Exception:
                    pass
            return cli_out

        def _done(out: str, err: str | None) -> None:
            self.analysis_out.setPlainText(err if err else out)
            if "run_weekly" in label:
                self.ctx.refresh_macro()

        self.ctx.run_bg(label, _job, _done)

    def _run_ai_stream(self) -> None:
        # Capture all Qt widget state on the UI thread BEFORE starting the worker thread!
        base_text = self.analysis_out.toPlainText().strip()
        ui_cfg = self.ctx.collect_llm_cfg()
        self.analysis_out.appendPlainText("\n\n=== 🤖 AI 流式深度解读 ===\n")

        data_sources = get_data_sources()
        llm_providers = get_llm_providers()
        cb_summary = ""
        if data_sources and hasattr(data_sources, "load_cached_central_banks"):
            cb_cache = data_sources.load_cached_central_banks()
            if cb_cache.get("metrics"):
                cb_summary = "\n\n【五大央行 (HKMA/BOJ/Fed/ECB/BIS) 实时数据底座】:\n" + "\n".join(
                    f"- [{m.get('bank')}] {m.get('name')}: {m.get('value')} {m.get('unit')} ({m.get('date')})"
                    for m in (cb_cache.get("metrics") or [])[:30]
                )
        prompt = (
            f"请基于以下宏观、五大央行流动性与市场分析报告进行深度解读，给出跨国利差、汇率传导、流动性拐点与大类资产配置建议：\n\n{base_text[:5500]}{cb_summary}"
            if (base_text or cb_summary)
            else "请结合最新全球五大央行 (HKMA/BOJ/Fed/ECB/BIS) 宏观与大类资产数据生成一份结构化投研深度解读报告。"
        )
        sys_prompt = "你是专业的全球宏观与多资产配置投研分析师，请使用结构化中文 Markdown 输出深度解读与配置建议。"

        def _job() -> str:
            if llm_providers and hasattr(llm_providers, "stream_chat_completion"):
                cfg = (
                    llm_providers.resolve_llm_config(
                        provider=ui_cfg.get("provider") or None,
                        base_url=ui_cfg.get("base_url") or None,
                        model=ui_cfg.get("model") or None,
                        api_key=ui_cfg.get("api_key") or None,
                    )
                    if hasattr(llm_providers, "resolve_llm_config")
                    else ui_cfg
                )
                return str(
                    llm_providers.stream_chat_completion(
                        prompt=prompt,
                        system_prompt=sys_prompt,
                        config=cfg,
                        on_chunk=lambda c: self.ctx.signals.chunk_signal.emit(str(c)),
                    )
                    or ""
                )
            return "llm_providers.stream_chat_completion 不可用"

        def _done(_out: str, err: str | None) -> None:
            if err:
                self.analysis_out.appendPlainText(f"\n[错误] {err}")

        self.ctx.run_bg("AI 流式深度解读", _job, _done)

    def _export_analysis_report(self) -> None:
        content = self.analysis_out.toPlainText()
        if not content.strip():
            QMessageBox.information(self, "提示", "当前没有可导出的分析报告内容。")
            return
        path, sel = QFileDialog.getSaveFileName(
            self,
            "导出分析报告",
            f"investment_report_{datetime.now().strftime('%Y%m%d_%H%M%S')}.md",
            "Markdown 文件 (*.md);;HTML 文件 (*.html);;所有文件 (*.*)",
        )
        if not path:
            return
        try:
            is_html = path.lower().endswith(".html") or ("HTML" in sel and not path.lower().endswith(".md"))
            if is_html:
                path = path if path.lower().endswith(".html") else f"{path}.html"
                out_text = (
                    "<!DOCTYPE html><html lang='zh-CN'><head><meta charset='utf-8'>"
                    "<title>Investment Agent 分析报告</title>"
                    "<style>body{font-family:system-ui,sans-serif;max-width:900px;margin:40px auto;padding:0 20px;"
                    "background:#0f172a;color:#e2e8f0;line-height:1.7;}pre{white-space:pre-wrap;background:#1e293b;"
                    "padding:20px;border-radius:10px;}</style></head><body><h1>Investment Agent 分析报告</h1>"
                    f"<pre>{_html.escape(content)}</pre></body></html>"
                )
            else:
                path = path if path.lower().endswith(".md") else f"{path}.md"
                out_text = content
            Path(path).write_text(out_text, encoding="utf-8")
            QMessageBox.information(self, "导出成功", f"报告已成功导出至：\n{path}")
        except Exception as exc:
            QMessageBox.warning(self, "导出失败", f"导出报告时出错：{exc}")
