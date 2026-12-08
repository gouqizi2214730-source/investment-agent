"""Dynamic module facade helper so thin root compatibility modules forward monkeypatches cleanly."""
from __future__ import annotations

import sys
import types
from typing import Any


class SyncedFacadeModule(types.ModuleType):
    """Module subclass that keeps attribute reads/writes synchronized with owning submodules.

    When callers or unit tests read or ``mock.patch.object`` an attribute on a root
    compatibility facade (e.g. ``data_sources.CONFIG_FILE`` or ``updater.APP_VERSION``),
    updates propagate to every registered owning submodule in ``ia_desktop`` and are
    automatically restored when the patch exits.
    """

    def __getattr__(self, name: str) -> Any:
        owners_map: dict[str, tuple[types.ModuleType, ...]] = self.__dict__.get("_FACADE_OWNERS", {})
        owners = owners_map.get(name)
        if owners:
            return getattr(owners[0], name)
        raise AttributeError(f"module {self.__name__!r} has no attribute {name!r}")

    def __setattr__(self, name: str, value: Any) -> None:
        super().__setattr__(name, value)
        owners_map: dict[str, tuple[types.ModuleType, ...]] = self.__dict__.get("_FACADE_OWNERS", {})
        owners = owners_map.get(name)
        if owners:
            for mod in owners:
                setattr(mod, name, value)


def install_facade(
    module_name: str,
    owners: dict[str, types.ModuleType | tuple[types.ModuleType, ...]],
    *,
    sync_initial: tuple[str, ...] = (),
) -> None:
    """Upgrade ``sys.modules[module_name]`` in place to a ``SyncedFacadeModule``.

    ``sync_initial`` names attributes already defined on the facade module (such as
    CI-stamped ``APP_VERSION`` in ``updater.py``) that should be pushed into their
    owning submodules immediately upon installation.
    """
    mod = sys.modules[module_name]
    normalized: dict[str, tuple[types.ModuleType, ...]] = {
        k: (v if isinstance(v, tuple) else (v,))
        for k, v in owners.items()
    }
    mod.__dict__["_FACADE_OWNERS"] = normalized
    mod.__class__ = SyncedFacadeModule
    for attr in sync_initial:
        if attr in mod.__dict__ and attr in normalized:
            val = mod.__dict__[attr]
            for owner in normalized[attr]:
                setattr(owner, attr, val)
