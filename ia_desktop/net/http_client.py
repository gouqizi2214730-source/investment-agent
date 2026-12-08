"""Shared requests-based HTTP/streaming transport used by both LLM client and Auto-Updater."""
from __future__ import annotations

import re
from contextlib import contextmanager
from typing import Any, Iterator

import requests

from ia_desktop.net.proxy import ca_bundle_verify, is_local_url, requests_session_candidates

_RETRYABLE_REQUEST_ERRORS = (
    requests.exceptions.ProxyError,
    requests.exceptions.ConnectionError,
    requests.exceptions.InvalidSchema,
)


def extract_error_detail(resp: requests.Response) -> str:
    """Extract a human-readable error message from JSON or HTML/plain HTTP error bodies."""
    try:
        data = resp.json()
        if isinstance(data, dict):
            err = data.get("error")
            if isinstance(err, dict):
                msg = err.get("message") or err.get("detail") or err.get("msg") or err.get("code")
                if msg:
                    return str(msg).strip()[:320]
            elif err:
                return str(err).strip()[:320]
            for k in ("message", "detail", "msg"):
                if data.get(k):
                    return str(data[k]).strip()[:320]
    except Exception:
        pass
    text = re.sub(r"<[^>]+>", " ", (resp.text or "")).strip()
    text = re.sub(r"\s+", " ", text)
    return text[:320]


def raise_for_status_with_detail(resp: requests.Response) -> None:
    """Raise ``requests.HTTPError`` enriched with the server's parsed error message."""
    if resp.status_code < 400:
        return
    detail = extract_error_detail(resp)
    reason = resp.reason or "Error"
    kind = "Client Error" if resp.status_code < 500 else "Server Error"
    msg = f"{resp.status_code} {kind}: {reason} for url: {resp.url}"
    if detail and detail.lower() != reason.lower():
        msg = f"{msg} | 服务端返回: {detail}"
    raise requests.HTTPError(msg, response=resp)


def needs_https_retry(url: str, resp: requests.Response) -> bool:
    """Detect a plain HTTP request sent to a local TLS-only port (e.g. nginx/uvicorn 400)."""
    if not url.startswith("http://") or resp.status_code != 400:
        return False
    body = (resp.text or "").lower()
    return ("https" in body or "tls" in body or "ssl" in body) and (
        "plain http" in body or "http request" in body or "https port" in body or "scheme" in body
    )


def _build_session(trust_env: bool, proxies: dict[str, str] | None) -> requests.Session:
    sess = requests.Session()
    sess.trust_env = trust_env
    if not trust_env:
        sess.verify = ca_bundle_verify()
    if proxies is not None:
        sess.proxies.update(proxies)
    return sess


def http_request(
    method: str,
    url: str,
    *,
    headers: dict[str, str],
    json_body: Any = None,
    timeout: int | float = 60,
    retry_on_timeout_and_ssl: bool = False,
    reload_global_proxy: bool = False,
    default_accept: str = "application/json",
    error_prefix: str = "",
) -> requests.Response:
    """Execute a non-streaming HTTP request across unified proxy/direct fallback candidates."""
    req_headers = {"Accept": default_accept, "Connection": "close"}
    req_headers.update(headers)
    candidates = requests_session_candidates(url, reload_global_proxy=reload_global_proxy)
    retryable: tuple[type[Exception], ...] = (
        _RETRYABLE_REQUEST_ERRORS + (requests.exceptions.SSLError, requests.exceptions.Timeout)
        if retry_on_timeout_and_ssl
        else _RETRYABLE_REQUEST_ERRORS
    )
    last_exc: Exception | None = None
    route_errors: list[str] = []
    for idx, (label, trust_env, proxies) in enumerate(candidates):
        sess = _build_session(trust_env, proxies)
        try:
            resp = sess.request(method, url, headers=req_headers, json=json_body, timeout=timeout)
            if is_local_url(url) and needs_https_retry(url, resp):
                https_url = "https://" + url[len("http://"):]
                try:
                    return sess.request(
                        method, https_url, headers=req_headers, json=json_body, timeout=timeout, verify=False
                    )
                except Exception:
                    return resp
            return resp
        except retryable as exc:
            last_exc = exc
            route_errors.append(f"{label}: {type(exc).__name__}: {str(exc)[:160]}")
            if idx + 1 < len(candidates):
                continue
            if error_prefix:
                raise requests.exceptions.ConnectionError(
                    f"{error_prefix} (" + "; ".join(route_errors) + ")"
                ) from exc
            raise
        finally:
            sess.close()
    assert last_exc is not None
    raise last_exc


@contextmanager
def http_stream(
    method: str,
    url: str,
    *,
    headers: dict[str, str],
    json_body: Any = None,
    timeout: int | float = 90,
    retry_on_timeout_and_ssl: bool = False,
    reload_global_proxy: bool = False,
    default_accept: str = "text/event-stream, application/json",
    error_prefix: str = "",
) -> Iterator[requests.Response]:
    """Context manager yielding a streamed ``requests.Response`` with guaranteed session cleanup."""
    req_headers = {"Accept": default_accept, "Connection": "close"}
    req_headers.update(headers)
    candidates = requests_session_candidates(url, reload_global_proxy=reload_global_proxy)
    retryable: tuple[type[Exception], ...] = (
        _RETRYABLE_REQUEST_ERRORS + (requests.exceptions.SSLError, requests.exceptions.Timeout)
        if retry_on_timeout_and_ssl
        else _RETRYABLE_REQUEST_ERRORS
    )
    last_exc: Exception | None = None
    route_errors: list[str] = []
    chosen_sess: requests.Session | None = None
    chosen_resp: requests.Response | None = None
    for idx, (label, trust_env, proxies) in enumerate(candidates):
        sess = _build_session(trust_env, proxies)
        try:
            resp = sess.request(method, url, headers=req_headers, json=json_body, timeout=timeout, stream=True)
            chosen_sess = sess
            chosen_resp = resp
            break
        except retryable as exc:
            sess.close()
            last_exc = exc
            route_errors.append(f"{label}: {type(exc).__name__}: {str(exc)[:160]}")
            if idx + 1 < len(candidates):
                continue
            if error_prefix:
                raise requests.exceptions.ConnectionError(
                    f"{error_prefix} (" + "; ".join(route_errors) + ")"
                ) from exc
            raise
        except Exception:
            sess.close()
            raise
    if chosen_resp is None or chosen_sess is None:
        assert last_exc is not None
        raise last_exc
    try:
        yield chosen_resp
    finally:
        try:
            chosen_resp.close()
        finally:
            chosen_sess.close()
