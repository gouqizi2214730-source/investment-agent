"""Page 6: LLM API Configuration, Local Gateway Status, Tray/Schedule Toggles & Auto-Updater."""
from __future__ import annotations

import json
import socket
import threading
from typing import Any

from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from ia_desktop.ui.bridge import get_llm_providers, get_updater, py_cmd, run_subprocess
from ia_desktop.ui.pages.base import AppContext

PROVIDER_UI_ITEMS: tuple[tuple[str, str, str, str], ...] = (
    ("Ollama (本地)", "ollama", "http://127.0.0.1:11434/v1", "qwen2.5:14b"),
    ("LM Studio (本地)", "lmstudio", "http://127.0.0.1:1234/v1", "local-model"),
    ("vLLM (本地)", "vllm", "http://127.0.0.1:8000/v1", "default"),
    ("OpenAI", "openai", "https://api.openai.com/v1", "gpt-4o-mini"),
    ("Anthropic Claude", "anthropic", "https://api.anthropic.com", "claude-3-5-sonnet-latest"),
    ("Google Gemini", "gemini", "https://generativelanguage.googleapis.com/v1beta/openai/", "gemini-2.5-flash"),
    ("DeepSeek", "deepseek", "https://api.deepseek.com/v1", "deepseek-chat"),
    ("Qwen / 通义千问", "dashscope", "https://dashscope.aliyuncs.com/compatible-mode/v1", "qwen-plus"),
    ("自定义 OpenAI 兼容", "custom", "http://127.0.0.1:8765/v1", "local-model"),
)

REASONING_UI_ITEMS: tuple[tuple[str, str], ...] = (
    ("自动 (推荐：本地小窗口 / 思考耗尽时自动关闭)", "auto"),
    ("关闭思考 (none，最快直出正文)", "none"),
    ("低档思考 (low，上游默认)", "low"),
    ("开启思考 (medium，完整思维链)", "medium"),
)


class SettingsPage(QWidget):
    """模型 API 与版本更新页面"""

    def __init__(self, ctx: AppContext, parent: QWidget | None = None):
        super().__init__(parent)
        self.ctx = ctx
        self._build_ui()

    def _build_ui(self) -> None:
        lay = QVBoxLayout(self)
        lay.setContentsMargins(18, 16, 18, 16)
        lay.setSpacing(12)
        title = QLabel("🤖 模型 API 与版本更新")
        title.setStyleSheet("font-size: 18px; font-weight: bold; color: #F8FAFC;")
        lay.addWidget(title)

        card_llm = QFrame()
        card_llm.setObjectName("Card")
        fl = QFormLayout(card_llm)
        self.cmb_provider = QComboBox()
        for label, key, _, _ in PROVIDER_UI_ITEMS:
            self.cmb_provider.addItem(label, key)
        self.ed_base_url = QLineEdit("http://127.0.0.1:11434/v1")
        self.ed_model_name = QLineEdit("qwen2.5:14b")
        self.ed_api_key = QLineEdit()
        self.ed_api_key.setEchoMode(QLineEdit.EchoMode.PasswordEchoOnEdit)
        self.cmb_reasoning = QComboBox()
        for label, key in REASONING_UI_ITEMS:
            self.cmb_reasoning.addItem(label, key)
        self.cmb_provider.currentIndexChanged.connect(self._on_provider_combo_changed)
        self._load_saved_llm_ui()

        fl.addRow("模型厂商 / 本地引擎", self.cmb_provider)
        fl.addRow("API Base URL", self.ed_base_url)
        fl.addRow("模型名称", self.ed_model_name)
        fl.addRow("API Key (本地可留空)", self.ed_api_key)
        fl.addRow("思考模式 (Reasoning)", self.cmb_reasoning)
        btn_row = QHBoxLayout()
        b_save_llm = QPushButton("保存模型配置")
        b_save_llm.setObjectName("PrimaryBtn")
        b_save_llm.clicked.connect(self._save_llm_config)
        b_test_llm = QPushButton("测试模型连接")
        b_test_llm.clicked.connect(self._test_llm_conn)
        b_list_models = QPushButton("📋 读取可用模型 (/models)")
        b_list_models.clicked.connect(self._discover_remote_models)
        btn_row.addWidget(b_save_llm)
        btn_row.addWidget(b_test_llm)
        btn_row.addWidget(b_list_models)
        btn_row.addStretch()
        fl.addRow(btn_row)
        lay.addWidget(card_llm)

        tray_row = QHBoxLayout()
        self.chk_min_to_tray = QCheckBox("关闭窗口时最小化到系统托盘")
        self.chk_min_to_tray.setChecked(True)
        self.chk_auto_update = QCheckBox("启用后台定时增量更新 (每 30 分钟)")
        self.chk_auto_update.toggled.connect(self.ctx.toggle_auto_update_timer)
        tray_row.addWidget(self.chk_min_to_tray)
        tray_row.addWidget(self.chk_auto_update)
        tray_row.addStretch()
        lay.addLayout(tray_row)

        card_api = QFrame()
        card_api.setObjectName("Card")
        al = QHBoxLayout(card_api)
        self.lbl_local_api = QLabel("本地 API (127.0.0.1:8787): 检测中...")
        b_check_api = QPushButton("刷新 8787 状态")
        b_check_api.clicked.connect(self.refresh_local_api_status)
        al.addWidget(self.lbl_local_api)
        al.addStretch()
        al.addWidget(b_check_api)
        lay.addWidget(card_api)

        card_upd = QFrame()
        card_upd.setObjectName("Card")
        ul = QHBoxLayout(card_upd)
        self.lbl_ver_info = QLabel(f"当前桌面端版本: v{self.ctx.app_version}")
        b_check_upd = QPushButton("一键检查更新并升级 Setup.exe")
        b_check_upd.setObjectName("SuccessBtn")
        b_check_upd.clicked.connect(self.check_and_upgrade)
        ul.addWidget(self.lbl_ver_info)
        ul.addStretch()
        ul.addWidget(b_check_upd)
        lay.addWidget(card_upd)

        self.model_upd_log = QPlainTextEdit()
        self.model_upd_log.setReadOnly(True)
        lay.addWidget(self.model_upd_log, 1)

    def _on_provider_combo_changed(self, idx: int) -> None:
        if 0 <= idx < len(PROVIDER_UI_ITEMS):
            _, _key, def_url, def_model = PROVIDER_UI_ITEMS[idx]
            if def_url:
                self.ed_base_url.setText(def_url)
            if def_model:
                self.ed_model_name.setText(def_model)

    def _load_saved_llm_ui(self) -> None:
        llm_providers = get_llm_providers()
        if not (llm_providers and hasattr(llm_providers, "load_llm_config")):
            return
        try:
            saved = llm_providers.load_llm_config() or {}
        except Exception:
            saved = {}
        if not saved:
            return
        prov = str(saved.get("provider") or "").strip().lower()
        if hasattr(llm_providers, "normalize_provider_key"):
            prov = llm_providers.normalize_provider_key(prov)
        for idx in range(self.cmb_provider.count()):
            if self.cmb_provider.itemData(idx) == prov or self.cmb_provider.itemText(idx).lower() == prov:
                self.cmb_provider.setCurrentIndex(idx)
                break
        if saved.get("base_url"):
            u = str(saved["base_url"]).strip()
            if u.endswith("/V1"):
                u = u[:-3] + "/v1"
            self.ed_base_url.setText(u)
        if saved.get("model"):
            self.ed_model_name.setText(str(saved["model"]).strip())
        if saved.get("api_key"):
            self.ed_api_key.setText(str(saved["api_key"]).strip())
        eff = str(saved.get("reasoning_effort") or "").strip().lower() or "auto"
        eff_ui = {"off": "none", "on": "medium"}.get(eff, eff)
        for idx in range(self.cmb_reasoning.count()):
            if self.cmb_reasoning.itemData(idx) == eff_ui:
                self.cmb_reasoning.setCurrentIndex(idx)
                break

    def collect_llm_cfg(self) -> dict[str, Any]:
        raw_url = self.ed_base_url.text().strip().rstrip("/")
        if raw_url.endswith("/V1"):
            raw_url = raw_url[:-3] + "/v1"
            self.ed_base_url.setText(raw_url)
        prov_key = self.cmb_provider.currentData() or self.cmb_provider.currentText()
        reasoning_key = str(self.cmb_reasoning.currentData() or "auto")
        raw_cfg: dict[str, Any] = {
            "provider": str(prov_key),
            "base_url": raw_url,
            "model": self.ed_model_name.text().strip(),
            "api_key": self.ed_api_key.text().strip(),
            "reasoning_effort": "" if reasoning_key == "auto" else reasoning_key,
        }
        llm_providers = get_llm_providers()
        if llm_providers and hasattr(llm_providers, "resolve_llm_config"):
            return llm_providers.resolve_llm_config(
                provider=raw_cfg["provider"],
                base_url=raw_cfg["base_url"],
                model=raw_cfg["model"],
                api_key=raw_cfg["api_key"],
                reasoning_effort=reasoning_key,
            )
        raw_cfg["complete"] = bool(raw_cfg["base_url"] and raw_cfg["model"])
        raw_cfg["missing"] = []
        return raw_cfg

    def _save_llm_config(self) -> None:
        cfg = self.collect_llm_cfg()
        llm_providers = get_llm_providers()
        if llm_providers and hasattr(llm_providers, "save_llm_config"):
            try:
                llm_providers.save_llm_config(cfg)
            except Exception as exc:
                self.model_upd_log.appendPlainText(f"保存配置失败: {exc}")
                return
        self.model_upd_log.appendPlainText(
            f"✅ 模型配置已保存并同步至 .env (供 AI 解读与周报生成器共享): {cfg['provider']} / {cfg['model']}"
        )

    def _discover_remote_models(self) -> None:
        cfg = self.collect_llm_cfg()
        llm_providers = get_llm_providers()
        self.model_upd_log.appendPlainText(f"正在请求 {cfg.get('base_url')}/models 获取可用模型列表...")

        def _job() -> str:
            if llm_providers and hasattr(llm_providers, "list_remote_models"):
                models = llm_providers.list_remote_models(cfg, timeout=12)
                return json.dumps(models, ensure_ascii=False)
            return "[]"

        def _done(out: str, err: str | None) -> None:
            if err:
                self.model_upd_log.appendPlainText(f"❌ 获取模型列表失败: {err}")
                return
            try:
                models = json.loads(out)
            except Exception:
                models = []
            if not models:
                self.model_upd_log.appendPlainText("⚠️ 未从 /models 返回模型列表（部分云端接口不公开 /models，可手动填写模型名）。")
                return
            self.model_upd_log.appendPlainText(f"✅ 发现 {len(models)} 个可用模型: {', '.join(models[:20])}")
            chosen, ok = QInputDialog.getItem(
                self,
                "选择服务端模型",
                "从 /models 接口发现以下模型，双击或确认以填入：",
                [str(m) for m in models],
                0,
                False,
            )
            if ok and chosen:
                self.ed_model_name.setText(chosen)
                self.model_upd_log.appendPlainText(f"已选择模型: {chosen}（点击「保存模型配置」即可持久化）")

        self.ctx.run_bg("读取可用模型", _job, _done)

    def _test_llm_conn(self) -> None:
        cfg = self.collect_llm_cfg()
        llm_providers = get_llm_providers()

        def _job() -> str:
            if llm_providers and hasattr(llm_providers, "test_connection"):
                res = llm_providers.test_connection(cfg)
                if isinstance(res, dict):
                    ok = res.get("ok", False)
                    detail = res.get("reply") or res.get("error") or res.get("message") or json.dumps(res, ensure_ascii=False)
                    return f"{'✅ 连接成功' if ok else '❌ 连接失败'}: {detail}"
                return str(res)
            return "已就绪（请确认本地或远端端点可达）"

        self.ctx.run_bg(
            "test_llm",
            _job,
            lambda out, err: self.model_upd_log.appendPlainText(err if err else f"模型连接测试: {out}"),
        )

    def refresh_local_api_status(self) -> None:
        ok = False
        try:
            with socket.create_connection(("127.0.0.1", 8787), timeout=0.6):
                ok = True
        except Exception:
            ok = False
        self.lbl_local_api.setText(f"本地 API (127.0.0.1:8787): {'● 运行中' if ok else '○ 未启动'}")
        self.lbl_local_api.setStyleSheet(
            f"color: {'#10B981' if ok else '#94A3B8'}; font-weight: bold; background: transparent;"
        )

    def check_updates_silently(self) -> None:
        updater = get_updater()
        if not (updater and hasattr(updater, "check_for_updates")):
            return

        def _worker() -> None:
            try:
                info = updater.check_for_updates(timeout=8)
                if info and (info.get("update_available") or info.get("has_update")):
                    self.ctx.signals.update_signal.emit(info)
            except Exception:
                pass

        threading.Thread(target=_worker, daemon=True).start()

    def on_startup_update_checked(self, info: dict[str, Any]) -> None:
        latest = info.get("latest_version") or info.get("tag_name") or ""
        if latest:
            self.ctx.set_status(f"● 发现新版本 {latest}", "#F59E0B")
            self.ctx.notify_tray(
                "Investment Agent 发现新版本",
                f"最新版本 {latest} 已发布，可在「模型 API 与版本更新」中一键升级。",
                4000,
            )

    def check_and_upgrade(self) -> None:
        updater = get_updater()
        app_ver = self.ctx.app_version

        def _job() -> str:
            if updater and hasattr(updater, "check_for_updates"):
                return json.dumps(updater.check_for_updates(timeout=12), ensure_ascii=False)
            p = run_subprocess(py_cmd("updater.py", "--check"), timeout=60.0)
            return p.output or f"当前版本已是 v{app_ver}"

        def _done(out: str, err: str | None) -> None:
            if err:
                self.model_upd_log.appendPlainText(f"[检查更新失败] {err}")
                return
            try:
                info = json.loads(out)
            except Exception:
                self.model_upd_log.appendPlainText(out)
                return
            if info.get("error") and not info.get("latest_version"):
                msg = f"检查更新失败（网络或代理异常，并非已是最新版本）：{str(info.get('error'))[:500]}"
                self.model_upd_log.appendPlainText(f"[检查更新失败] {msg}")
                QMessageBox.warning(self, "检查更新", msg)
                return
            latest = info.get("latest_version") or info.get("tag_name") or app_ver
            if not (info.get("update_available") or info.get("has_update")):
                msg = f"当前版本 v{app_ver} 已是最新版本。"
                self.model_upd_log.appendPlainText(msg)
                QMessageBox.information(self, "检查更新", msg)
                return
            notes = (info.get("release_notes") or "").strip()[:400]
            reply = QMessageBox.question(
                self,
                "发现新版本",
                f"检测到新版本 {latest}（当前 v{app_ver}）。\n\n{notes}\n\n是否立即在后台下载并自动安装？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if reply == QMessageBox.StandardButton.Yes and updater and hasattr(updater, "perform_upgrade"):
                self.model_upd_log.appendPlainText(f"正在后台下载 {latest} 安装包并准备静默覆盖升级...")
                self.ctx.run_bg(
                    "下载并安装更新",
                    lambda: json.dumps(updater.perform_upgrade(apply=True), ensure_ascii=False),
                    lambda uo, ue: self.model_upd_log.appendPlainText(f"[升级失败] {ue}" if ue else f"[升级状态] {uo}"),
                )

        self.ctx.run_bg("检查更新", _job, _done)
