"""Application version metadata and SemVer comparison utilities."""
from __future__ import annotations

import os
import re

APP_VERSION: str = "0.31.0"
UPSTREAM_REPO: str = "bojing951-hash/investment-agent"
DEFAULT_REPO: str = os.environ.get("INVESTMENT_AGENT_UPDATE_REPO", "gouqizi2214730-source/investment-agent")
DEFAULT_BRANCH: str = os.environ.get("INVESTMENT_AGENT_UPDATE_BRANCH", "main")


def parse_version(version_str: str) -> tuple[int, int, int, int, str]:
    """Parse ``v0.31.89`` or prerelease strings into a comparable 5-tuple."""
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


def is_newer_version(remote_version: str, current_version: str | None = None) -> bool:
    """Return True if ``remote_version`` is strictly newer than ``current_version`` (or ``APP_VERSION``)."""
    cur = APP_VERSION if current_version is None else current_version
    r = parse_version(remote_version)
    c = parse_version(cur)
    if r[:4] != c[:4]:
        return r[:4] > c[:4]
    return r[4] > c[4]
