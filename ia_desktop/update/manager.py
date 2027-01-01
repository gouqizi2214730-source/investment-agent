"""GitHub Release update checker and streamed installer upgrader reusing ia_desktop.net.http_client."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import requests

from ia_desktop.core.paths import project_root_dir
from ia_desktop.net.http_client import http_request, http_stream
from ia_desktop.update import version as ver_mod

# Exported for facade syncing (updater.py stamps APP_VERSION during CI build)
APP_VERSION = ver_mod.APP_VERSION
UPSTREAM_REPO = ver_mod.UPSTREAM_REPO
DEFAULT_REPO = ver_mod.DEFAULT_REPO
DEFAULT_BRANCH = ver_mod.DEFAULT_BRANCH


def _gh_api(path: str) -> str:
    return f"https://{'api.github.com'}/{path.lstrip('/')}"


def _github_headers() -> dict[str, str]:
    headers = {"Accept": "application/vnd.github+json", "User-Agent": "investment-agent-updater"}
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _http_get(url: str, *, headers: dict[str, str], timeout: float, stream: bool = False) -> requests.Response:
    """Single-entry HTTP GET via unified ``ia_desktop.net.http_client`` (proxy → system → direct)."""
    if stream:
        # Caller using _http_get(..., stream=True) directly is deprecated in favor of http_stream;
        # kept for backward compatibility with existing tests.
        ctx = http_stream(
            "GET",
            url,
            headers=headers,
            timeout=timeout,
            retry_on_timeout_and_ssl=True,
            reload_global_proxy=True,
            default_accept="application/octet-stream",
            error_prefix="无法连接 GitHub",
        )
        resp = ctx.__enter__()
        setattr(resp, "_ia_stream_ctx", ctx)
        return resp
    return http_request(
        "GET",
        url,
        headers=headers,
        timeout=timeout,
        retry_on_timeout_and_ssl=True,
        reload_global_proxy=True,
        default_accept="application/vnd.github+json",
        error_prefix="无法连接 GitHub",
    )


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


def check_for_updates(
    repo: str = DEFAULT_REPO,
    branch: str = DEFAULT_BRANCH,
    include_prerelease: bool = True,
    timeout: int = 15,
) -> dict[str, Any]:
    """Query GitHub Releases for newer versions with unified proxy fallback and clear error reporting."""
    current_ver = APP_VERSION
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
                        if release_data is None or ver_mod.is_newer_version(item.get("tag_name", ""), release_data.get("tag_name", "")):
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
    has_update = bool(latest_tag and ver_mod.is_newer_version(latest_tag, current_ver))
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
        "current_version": current_ver,
        "latest_version": latest_tag,
        "has_update": has_update,
        "update_available": has_update,
        "error": "" if release_data else ("; ".join(dict.fromkeys(errors)) or "未获取到任何 Release"),
        "prerelease": bool((release_data or {}).get("prerelease", False)),
        "release_url": (release_data or {}).get("html_url", ""),
        "release_notes": ((release_data or {}).get("body") or "")[:1000],
        "assets": assets,
    }


def perform_upgrade(
    repo: str = DEFAULT_REPO,
    branch: str = DEFAULT_BRANCH,
    apply: bool = False,
    include_prerelease: bool = True,
) -> dict[str, Any]:
    """Download and apply a newer release installer (frozen EXE) or ``git pull`` (source checkout)."""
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
        asset_name = str(asset.get("name", ""))
        expected = int(asset.get("size") or 0)
        part_path = Path(tempfile.gettempdir()) / (asset_name + ".part")
        written = 0
        resp = _http_get(asset["download_url"], headers=dl_headers, timeout=60, stream=True)
        try:
            resp.raise_for_status()
            with open(part_path, "wb") as fh:
                for block in resp.iter_content(chunk_size=1024 * 256):
                    if block:
                        fh.write(block)
                        written += len(block)
        except Exception:
            part_path.unlink(missing_ok=True)
            raise
        finally:
            stream_ctx = getattr(resp, "_ia_stream_ctx", None)
            if stream_ctx is not None:
                stream_ctx.__exit__(None, None, None)
            else:
                resp.close()
        if expected and written != expected:
            part_path.unlink(missing_ok=True)
            return {"status": "download_incomplete", "downloaded": written, "expected": expected, **info}
        if "setup" in asset_name.lower() and asset_name.lower().endswith(".exe"):
            tmp_path = Path(tempfile.gettempdir()) / asset_name
            try:
                os.replace(part_path, tmp_path)
            except PermissionError:
                tag_safe = "".join(c for c in str(info.get("latest_version") or "new") if c.isalnum() or c in "._-")
                tmp_path = Path(tempfile.gettempdir()) / f"{Path(asset_name).stem}_{tag_safe}_{os.getpid()}.exe"
                os.replace(part_path, tmp_path)
            subprocess.Popen(
                [str(tmp_path), "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/CLOSEAPPLICATIONS"],
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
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

    repo_root = project_root_dir()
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
