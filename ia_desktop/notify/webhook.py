"""Threshold alert scanner, scheduled auto-run predicate, and Feishu/WeCom/Telegram/Custom webhook sender."""
from __future__ import annotations

import glob
import math
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from ia_desktop.core.paths import USER_DATA_DIR, engine_root_dir
from ia_desktop.core.storage import atomic_write_json, read_json_file

NOTIFY_CONFIG_FILE: Path = USER_DATA_DIR / "notification_config.json"

DEFAULT_NOTIFY_CONFIG: dict[str, Any] = {
    "enabled": False,
    "channel": "feishu",  # "feishu" | "wecom" | "telegram" | "custom"
    "webhook_url": "",
    "telegram_chat_id": "",
    "push_on_threshold": True,
    "push_on_report": True,
    "schedule_enabled": False,
    "schedule_weekday": 5,  # -1=每天, 0=周一 .. 5=周六, 6=周日
    "schedule_time": "08:30",
}


def load_notify_config(path: Path | None = None) -> dict[str, Any]:
    """Load persisted notification & schedule configuration merged with defaults."""
    cfg = dict(DEFAULT_NOTIFY_CONFIG)
    saved = read_json_file(path or NOTIFY_CONFIG_FILE, default=None)
    if isinstance(saved, dict):
        for k in DEFAULT_NOTIFY_CONFIG:
            if k in saved and saved[k] is not None:
                cfg[k] = saved[k]
    return cfg


def save_notify_config(updates: dict[str, Any], path: Path | None = None) -> dict[str, Any]:
    """Merge and persist notification & schedule configuration."""
    cfg = load_notify_config(path)
    for k in DEFAULT_NOTIFY_CONFIG:
        if k in updates and updates[k] is not None:
            cfg[k] = updates[k]
    atomic_write_json(path or NOTIFY_CONFIG_FILE, cfg, indent=2)
    return cfg


def _redact_url(url: str) -> str:
    s = (url or "").strip()
    s = re.sub(r"(bot[0-9]+:)[A-Za-z0-9_-]+", r"\1***", s)
    s = re.sub(r"(key=|hook/|v2/)[A-Za-z0-9_-]{8,}", r"\1***", s)
    return s


def _num(val: Any) -> float | None:
    if isinstance(val, bool) or val is None:
        return None
    try:
        fv = float(val)
        return fv if math.isfinite(fv) else None
    except (TypeError, ValueError):
        return None


def _extract_latest_metrics(root: Path) -> tuple[dict[str, tuple[float, str]], str]:
    """Return ``({metric_id: (value, obs_date)}, ymd)`` from latest snapshot or daily collector files."""
    daily = root / "data" / "daily"
    metrics: dict[str, tuple[float, str]] = {}
    ymd = ""

    snaps = sorted(glob.glob(str(daily / "research_snapshot_*.json")))
    if snaps:
        doc = read_json_file(Path(snaps[-1]), default={})
        if isinstance(doc, dict):
            ymd = str(doc.get("target_date") or "")
            for f in doc.get("facts") or []:
                if isinstance(f, dict):
                    mid = str(f.get("metric_id") or "")
                    v = _num(f.get("value"))
                    if mid and v is not None:
                        metrics[mid] = (v, str(f.get("observation_date") or "")[:10])

    for prefix, subkey in (("macro_", "data"), ("global_", "data")):
        files = sorted(glob.glob(str(daily / f"{prefix}*.json")))
        if not files:
            continue
        p = Path(files[-1])
        if not ymd:
            m = re.search(r"(\d{8})", p.name)
            ymd = m.group(1) if m else ""
        doc = read_json_file(p, default={})
        sec = doc.get(subkey) if isinstance(doc, dict) else None
        if isinstance(sec, dict):
            for k, item in sec.items():
                if k in metrics or not isinstance(item, dict):
                    continue
                v = _num(item.get("value") if "value" in item else item.get("close"))
                if v is not None:
                    metrics[k] = (v, str(item.get("date") or "")[:10])
    return metrics, ymd


def evaluate_threshold_alerts(
    root: Path | None = None,
    *,
    metrics_override: dict[str, tuple[float, str]] | None = None,
) -> list[dict[str, Any]]:
    """Scan latest macro & global market observations against institutional risk thresholds."""
    if metrics_override is not None:
        metrics = metrics_override
    else:
        metrics, _ = _extract_latest_metrics(root or engine_root_dir())

    alerts: list[dict[str, Any]] = []

    def _add(level: str, metric: str, value: float, obs: str, msg: str) -> None:
        alerts.append({"level": level, "metric": metric, "value": value, "obs_date": obs, "message": msg})

    if "CCC_OAS" in metrics:
        v, obs = metrics["CCC_OAS"]
        if v >= 10.0:
            _add("critical", "CCC_OAS", v, obs, f"🔴 CCC 信用利差 {v:.2f}% >= 10.0%（违约恐慌线，观测日 {obs or '?'}）")

    if "HY_OAS" in metrics:
        v, obs = metrics["HY_OAS"]
        if v >= 5.0:
            _add("critical", "HY_OAS", v, obs, f"🔴🔴 HY OAS 高收益利差 {v:.2f}% >= 5.0%（系统性去杠杆阈值，观测日 {obs or '?'}）")
        elif v >= 4.0:
            _add("critical", "HY_OAS", v, obs, f"🔴 HY OAS 高收益利差 {v:.2f}% >= 4.0%（被动卖出阈值，观测日 {obs or '?'}）")
        elif v >= 3.8:
            _add("watch", "HY_OAS", v, obs, f"🟡 HY OAS 高收益利差 {v:.2f}% 进入关注区间（距 400bp 仅 {4.0 - v:.2f}%，观测日 {obs or '?'}）")

    if "VIX" in metrics:
        v, obs = metrics["VIX"]
        if v >= 30.0:
            _add("critical", "VIX", v, obs, f"🔴 VIX 恐慌指数 {v:.2f} >= 30.0（高波动风险冲击区，观测日 {obs or '?'}）")
        elif v >= 23.0:
            _add("watch", "VIX", v, obs, f"🟡 VIX 波动率指数 {v:.2f} >= 23.0（风险溢价抬升，观测日 {obs or '?'}）")

    if "CURVE_2S10S" in metrics:
        v, obs = metrics["CURVE_2S10S"]
        if v < 0.0:
            _add("watch", "CURVE_2S10S", v, obs, f"🟡 美债 2s10s 期限利差 {v:+.2f}% 处于倒挂区间（观测日 {obs or '?'}）")

    if "BEI_10Y" in metrics:
        v, obs = metrics["BEI_10Y"]
        if v > 2.6:
            _add("watch", "BEI_10Y", v, obs, f"🟡 10Y 盈亏平衡通胀预期 {v:.2f}% > 2.60%（高通胀带缘，观测日 {obs or '?'}）")

    return alerts


def build_webhook_request(
    channel: str,
    webhook_url: str,
    title: str,
    body_md: str,
    *,
    telegram_chat_id: str = "",
) -> tuple[str, dict[str, Any]]:
    """Construct ``(url, json_payload)`` for Feishu, WeCom, Telegram Bot, or generic JSON Webhook."""
    ch = (channel or "feishu").strip().lower()
    raw_u = (webhook_url or "").strip()
    if not raw_u:
        raise ValueError("未填写 Webhook URL（或 Telegram Bot Token）")

    text_block = f"【{title}】\n{body_md}".strip()
    if ch == "feishu":
        return raw_u, {
            "msg_type": "interactive",
            "card": {
                "header": {
                    "title": {"tag": "plain_text", "content": title[:100]},
                    "template": "red" if "🔴" in text_block else "blue",
                },
                "elements": [{"tag": "markdown", "content": body_md[:3800]}],
            },
        }
    if ch == "wecom":
        return raw_u, {
            "msgtype": "markdown",
            "markdown": {"content": f"### {title}\n{body_md}"[:3900]},
        }
    if ch == "telegram":
        if raw_u.startswith(("http://", "https://")):
            tg_url = raw_u
        else:
            tok = raw_u[3:] if raw_u.lower().startswith("bot") else raw_u
            tg_url = f"https://api.telegram.org/bot{tok}/sendMessage"
        cid = (telegram_chat_id or "").strip()
        if not cid:
            raise ValueError("Telegram 推送需要填写 Chat ID")
        return tg_url, {
            "chat_id": cid,
            "text": text_block[:4000],
            "disable_web_page_preview": True,
        }
    return raw_u, {
        "title": title,
        "text": text_block[:4000],
        "markdown": body_md[:4000],
        "timestamp": datetime.now().isoformat(timespec="seconds"),
    }


def _default_post_json(url: str, payload: dict[str, Any], timeout: float = 12.0) -> tuple[int, str]:
    import requests

    from ia_desktop.net.proxy import ca_bundle_verify, requests_session_candidates

    last_err: Exception | None = None
    for _lbl, trust_env, proxies in requests_session_candidates(url, reload_global_proxy=True):
        sess = requests.Session()
        sess.trust_env = trust_env
        if not trust_env:
            sess.verify = ca_bundle_verify()
        if proxies:
            sess.proxies.update(proxies)
        try:
            resp = sess.post(url, json=payload, timeout=timeout)
            return resp.status_code, (resp.text or "")[:300]
        except Exception as exc:
            last_err = exc
        finally:
            sess.close()
    if last_err is not None:
        raise last_err
    raise RuntimeError("Webhook 请求未能建立连接")


def send_webhook_notification(
    title: str,
    body_md: str,
    cfg: dict[str, Any] | None = None,
    *,
    poster: Callable[[str, dict[str, Any]], tuple[int, str]] | None = None,
) -> dict[str, Any]:
    """Send notification to configured webhook and return ``{"ok": bool, "message": str}``."""
    import json as _json

    eff = cfg if isinstance(cfg, dict) else load_notify_config()
    ch = str(eff.get("channel") or "feishu")
    try:
        url, payload = build_webhook_request(
            ch,
            str(eff.get("webhook_url") or ""),
            title,
            body_md,
            telegram_chat_id=str(eff.get("telegram_chat_id") or ""),
        )
    except ValueError as exc:
        return {"ok": False, "channel": ch, "message": str(exc)}

    try:
        status, body = (poster or _default_post_json)(url, payload)
        if 200 <= status < 300:
            parsed: Any = None
            try:
                parsed = _json.loads(body)
            except Exception:
                parsed = None
            if isinstance(parsed, dict):
                if parsed.get("errcode") not in (None, 0):
                    return {"ok": False, "channel": ch, "message": f"服务端返回错误: {body[:160]}"}
                if ch == "feishu" and parsed.get("code") not in (None, 0):
                    return {"ok": False, "channel": ch, "message": f"飞书返回错误: {body[:160]}"}
                if ch == "telegram" and parsed.get("ok") is False:
                    return {"ok": False, "channel": ch, "message": f"Telegram 返回错误: {parsed.get('description') or body[:160]}"}
            else:
                compact = body.replace(" ", "")
                if '"errcode":' in compact and '"errcode":0' not in compact:
                    return {"ok": False, "channel": ch, "message": f"服务端返回错误: {body[:160]}"}
                if ch == "feishu" and '"code":' in compact and '"code":0' not in compact:
                    return {"ok": False, "channel": ch, "message": f"飞书返回错误: {body[:160]}"}
            return {"ok": True, "channel": ch, "message": f"推送成功 ({ch}, HTTP {status})"}
        return {"ok": False, "channel": ch, "message": f"HTTP {status}: {body[:160]} ({_redact_url(url)})"}
    except Exception as exc:
        return {"ok": False, "channel": ch, "message": f"{type(exc).__name__}: {_redact_url(str(exc))[:180]}"}


def should_fire_schedule(cfg: dict[str, Any], now: datetime, last_fired_key: str = "") -> tuple[bool, str]:
    """Return ``(should_fire, fire_key)`` when ``now`` falls inside the configured 2-minute trigger window."""
    if not isinstance(cfg, dict) or not bool(cfg.get("schedule_enabled")):
        return False, last_fired_key
    wday = int(cfg.get("schedule_weekday", 5))
    if wday >= 0 and now.weekday() != wday:
        return False, last_fired_key
    hhmm = str(cfg.get("schedule_time") or "08:30").strip()
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", hhmm)
    if not m:
        return False, last_fired_key
    th, tm = int(m.group(1)), int(m.group(2))
    if not (0 <= th <= 23 and 0 <= tm <= 59):
        return False, last_fired_key
    now_mins = now.hour * 60 + now.minute
    target_mins = th * 60 + tm
    if not (target_mins <= now_mins <= target_mins + 2):
        return False, last_fired_key
    fire_key = f"{now:%Y%m%d}_{th:02d}:{tm:02d}"
    if fire_key == last_fired_key:
        return False, last_fired_key
    return True, fire_key
