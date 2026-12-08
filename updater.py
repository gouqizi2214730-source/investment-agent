"""Compatibility facade for auto-update checker & upgrader (implementation lives in ``ia_desktop.update``)."""
from __future__ import annotations

import subprocess

from ia_desktop.core.facade import install_facade
from ia_desktop.net.proxy import ca_bundle_verify as _ca_bundle_verify
from ia_desktop.update import manager as _manager
from ia_desktop.update import version as _version
from ia_desktop.update.manager import (
    _gh_api,
    _github_headers,
    _http_get,
    _select_exe_asset,
    check_for_updates,
    perform_upgrade,
)
from ia_desktop.update.version import (
    DEFAULT_BRANCH,
    DEFAULT_REPO,
    UPSTREAM_REPO,
    is_newer_version,
    parse_version,
)

# Stamped dynamically during CI Windows build (release-exe.yml: sed -i "s/^APP_VERSION = .../...")
APP_VERSION = "0.31.0"

__all__ = [
    "APP_VERSION",
    "DEFAULT_BRANCH",
    "DEFAULT_REPO",
    "UPSTREAM_REPO",
    "check_for_updates",
    "is_newer_version",
    "parse_version",
    "perform_upgrade",
]

install_facade(
    __name__,
    {
        "APP_VERSION": (_version, _manager),
        "_gh_api": _manager,
        "_http_get": _manager,
        "subprocess": _manager,
    },
    sync_initial=("APP_VERSION",),
)
