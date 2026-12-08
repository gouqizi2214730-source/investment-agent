"""Auto-update checker and upgrader against GitHub Releases and branches."""
from __future__ import annotations

import os
import shutil
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import requests

APP_VERSION = "0.31.0"
UPSTREAM_REPO = "bojing951-hash/investment-agent"
DEFAULT_REPO = os.environ.get("INVESTMENT_AGENT_UPDATE_REPO", "gouqizi2214730-source/investment-agent")
DEFAULT_BRANCH = os.environ.get("INVESTMENT_AGENT_UPDATE_BRANCH", "main")


def _gh_api(path: str) -> str:
    return f"https://{'api.github.com'}/{path.lstrip('/')}"


def parse_version(version_str: str) -> tuple[int, int, int, int, str]:
    clean = str(version_str or "").strip().lstrip("vV")
    m = re.match(r"^(\d+)(?:\.(\d+))?(?:\.(\d+))?(?:[-.]?(.+))?$", clean)
    if not m:
        return (0, 0, 0, 0, clean)
    major = int(m.group(1) or 0)
    minor = int(m.group(2) or 0)
    patch = int(m.group(3) or 0)
    pre = (m.group(4) or "").strip()
    is_stable = 1 if not pre else 0
    return (major, minor, patch, is_stable, pre)


def is_newer_version(remote_version: str, current_version: str = APP_VERSION) -> bool:
    r = parse_version(remote_version)
    c = parse_version(current_version)
    if r[:4] != c[:4]:
        return r[:4] > c[:4]
    return r[4] > c[4]


def _github_headers() -> dict[str, str]:
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "investment-agent-updater"}
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _ca_bundle_verify() -> "str | bool":
    """trust_env=False 时 requests 不再读取 REQUESTS_CA_BUNDLE/CURL_CA_BUNDLE, 这里显式沿用 (企业内网自签 CA 场景)。"""
    for k in ("REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE"):
        v = os.environ.get(k, "").strip()
        if v and os.path.exists(v):
            return v
    return True


def _proxy_candidates() -> list[tuple[str, bool, dict[str, str] | None]]:
    """更新请求线路: 用户配置的全局代理 → 系统代理 → 直连 (绕过失效的 Windows 系统代理 / SOCKS 注册表代理)。"""
    cands: list[tuple[str, bool, dict[str, str] | None]] = []
    gp = os.environ.get("GLOBAL_PROXY", "").strip()
    if not gp:
        try:
            import data_sources  # 延迟导入: 读取数据源页保存的 GLOBAL_PROXY

            gp = str(data_sources.load_data_source_config().get("GLOBAL_PROXY") or "").strip()
        except Exception:
            gp = ""
    if gp:
        if "://" not in gp:
            gp = "http://" + gp
        low = gp.lower()
        if low.startswith("https://") and any(h in low for h in ("127.0.0.1", "localhost")):
            gp = "http://" + gp[len("https://"):]
        elif low.startswith("socks5://"):
            gp = "socks5h://" + gp[len("socks5://"):]
        cands.append(("全局代理", False, {"http": gp, "https": gp}))
    cands.append(("系统代理", True, None))
    cands.append(("直连", False, None))
    return cands


def _http_get(url: str, *, headers: dict[str, str], timeout: float, stream: bool = False) -> requests.Response:
    errors: list[str] = []
    for label, trust_env, proxies in _proxy_candidates():
        sess = requests.Session()
        sess.trust_env = trust_env
        if not trust_env:
            sess.verify = _ca_bundle_verify()
        if proxies:
            sess.proxies.update(proxies)
        try:
            resp = sess.get(url, headers=headers, timeout=timeout, stream=stream)
            if not stream:
                sess.close()
            else:
                setattr(resp, "_ia_session", sess)
            return resp
        except (requests.exceptions.ProxyError, requests.exceptions.ConnectionError,
                requests.exceptions.InvalidSchema, requests.exceptions.SSLError,
                requests.exceptions.Timeout) as exc:
            sess.close()
            errors.append(f"{label}: {type(exc).__name__}: {str(exc)[:160]}")
    raise requests.exceptions.ConnectionError("无法连接 GitHub (" + "; ".join(errors) + ")")


def check_for_updates(
    repo: str = DEFAULT_REPO,
    branch: str = DEFAULT_BRANCH,
    include_prerelease: bool = True,
    timeout: int = 15,
) -> dict[str, Any]:
    headers = _github_headers()
    release_data: dict[str, Any] | None = None
    errors: list[str] = []
    try:
        resp = _http_get(_gh_api(f"repos/{repo}/releases/latest"), headers=headers, timeout=timeout)
        if resp.status_code == 200:
            release_data = resp.json()
        else:
            errors.append(f"releases/latest HTTP {resp.status_code}")
    except Exception as exc:
        errors.append(str(exc))
        release_data = None

    if release_data is None or include_prerelease:
        try:
            resp_list = _http_get(_gh_api(f"repos/{repo}/releases?per_page=5"), headers=headers, timeout=timeout)
            if resp_list.status_code == 200:
                items = resp_list.json() or []
                for item in items:
                    if not item.get("draft") and (include_prerelease or not item.get("prerelease")):
                        if release_data is None or is_newer_version(item.get("tag_name", ""), release_data.get("tag_name", "")):
                            release_data = item
                        break
            elif release_data is None:
                errors.append(f"releases HTTP {resp_list.status_code}")
        except Exception as exc:
            if release_data is None:
                errors.append(str(exc))

    branch_sha = ""
    try:
        b_resp = _http_get(_gh_api(f"repos/{repo}/branches/{branch}"), headers=headers, timeout=timeout)
        if b_resp.status_code == 200:
            branch_sha = ((b_resp.json().get("commit") or {}).get("sha") or "")[:12]
    except Exception:
        branch_sha = ""

    latest_tag = (release_data or {}).get("tag_name") or ""
    has_update = bool(latest_tag and is_newer_version(latest_tag, APP_VERSION))
    assets = [
        {
            "name": a.get("name"),
            "size": a.get("size"),
            "download_url": a.get("browser_download_url"),
        }
        for a in (release_data or {}).get("assets", [])
        if isinstance(a, dict)
    ]
    return {
        "repo": repo,
        "upstream_repo": UPSTREAM_REPO,
        "branch": branch,
        "branch_commit": branch_sha,
        "current_version": APP_VERSION,
        "latest_version": latest_tag,
        "has_update": has_update,
        # 兼容桌面端 gui_app 读取的字段名 (此前字段名不一致导致永远提示"已是最新")
        "update_available": has_update,
        "error": "" if release_data else ("; ".join(dict.fromkeys(errors)) or "未获取到任何 Release"),
        "prerelease": bool((release_data or {}).get("prerelease", False)),
        "release_url": (release_data or {}).get("html_url", ""),
        "release_notes": ((release_data or {}).get("body") or "")[:1000],
        "assets": assets,
    }


def _select_exe_asset(assets: list[dict[str, Any]], exe_name: str) -> dict[str, Any] | None:
    lower_target = exe_name.lower()
    for asset in assets:
        if str(asset.get("name", "")).lower() == lower_target:
            return asset
    for preferred in ("investmentagent-setup-win64.exe", "investmentagent-win64.exe"):
        for asset in assets:
            if str(asset.get("name", "")).lower() == preferred:
                return asset
    for asset in assets:
        if str(asset.get("name", "")).lower().endswith(".exe"):
            return asset
    return None


def perform_upgrade(
    repo: str = DEFAULT_REPO,
    branch: str = DEFAULT_BRANCH,
    apply: bool = False,
    include_prerelease: bool = True,
) -> dict[str, Any]:
    info = check_for_updates(repo=repo, branch=branch, include_prerelease=include_prerelease)
    if not apply:
        return {"status": "checked", **info}
    if info.get("error") and not info.get("latest_version"):
        return {"status": "check_failed", **info}
    if not info.get("has_update"):
        return {"status": "up_to_date", **info}

    if getattr(sys, "frozen", False):
        current_exe = Path(sys.executable).resolve()
        asset = _select_exe_asset(info.get("assets", []), current_exe.name)
        if not asset or not asset.get("download_url"):
            return {"status": "no_exe_asset", **info}
        dl_headers = {k: v for k, v in _github_headers().items() if k != "Accept"}
        dl_headers["Accept"] = "application/octet-stream"
        resp = _http_get(asset["download_url"], headers=dl_headers, timeout=60, stream=True)
        asset_name = str(asset.get("name", ""))
        expected = int(asset.get("size") or 0)
        part_path = Path(tempfile.gettempdir()) / (asset_name + ".part")
        written = 0
        try:
            resp.raise_for_status()
            with open(part_path, "wb") as fh:
                for block in resp.iter_content(chunk_size=1024 * 256):
                    if block:
                        fh.write(block)
                        written += len(block)
        finally:
            try:
                resp.close()
            finally:
                sess = getattr(resp, "_ia_session", None)
                if sess is not None:
                    sess.close()
        if expected and written != expected:
            part_path.unlink(missing_ok=True)
            return {"status": "download_incomplete", "downloaded": written, "expected": expected, **info}
        if "setup" in asset_name.lower() and asset_name.lower().endswith(".exe"):
            tmp_path = Path(tempfile.gettempdir()) / asset_name
            os.replace(part_path, tmp_path)
            subprocess.Popen([str(tmp_path), "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/CLOSEAPPLICATIONS"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            return {"status": "silent_installer_started", "installer_path": str(tmp_path), "asset": asset_name, **info}
        staged = current_exe.with_suffix(".new.exe")
        shutil.move(str(part_path), str(staged))
        bat_path = Path(tempfile.gettempdir()) / f"ia_upgrade_{os.getpid()}.bat"
        bat_path.write_text(
            f'@echo off\nping 127.0.0.1 -n 3 > nul\nmove /y "{staged}" "{current_exe}"\nstart "" "{current_exe}"\ndel "%~f0"\n',
            encoding="utf-8",
        )
        subprocess.Popen(["cmd", "/c", str(bat_path)], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return {"status": "staged_exe_upgrade", "staged_path": str(staged), "asset": asset["name"], **info}

    repo_root = Path(__file__).resolve().parent
    if (repo_root / ".git").exists():
        proc = subprocess.run(
            ["git", "pull", "origin", branch],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return {
            "status": "git_pulled" if proc.returncode == 0 else "git_pull_failed",
            "returncode": proc.returncode,
            "stdout": proc.stdout.strip(),
            "stderr": proc.stderr.strip(),
            **info,
        }
    return {"status": "manual_download_required", **info}
