"""Transparent facade-to-submodule attribute bridge for decomposed modules.

When a large module is split into cohesive sibling submodules behind a thin
facade module, callers and tests may import or monkeypatch attributes (such as
imported collaborators, constants, or helper functions) on the facade module.
``install_facade_bridge`` mirrors missing submodule globals onto the facade
module and upgrades the facade module's class in place so ``setattr`` updates
propagate to every sibling submodule that binds the same attribute name.
"""

from __future__ import annotations

import sys
import types


class _FacadeModule(types.ModuleType):
    """Module subclass that propagates attribute writes to bound submodules."""

    def __setattr__(self, name: str, value: object) -> None:
        super().__setattr__(name, value)
        if name in ("_FACADE_SUBMODULES", "__class__"):
            return
        for sub in self.__dict__.get("_FACADE_SUBMODULES", ()):
            if name in sub.__dict__:
                setattr(sub, name, value)


def install_facade_bridge(
    module_name: str,
    submodules: tuple[types.ModuleType, ...],
) -> None:
    """Bind ``submodules`` to ``sys.modules[module_name]`` for seamless facade access."""
    facade = sys.modules[module_name]
    subs = tuple(submodules)
    facade.__dict__["_FACADE_SUBMODULES"] = subs
    for sub in reversed(subs):
        for name, value in sub.__dict__.items():
            if name.startswith("__") and name.endswith("__"):
                continue
            if name == "_FACADE_SUBMODULES":
                continue
            if name not in facade.__dict__:
                facade.__dict__[name] = value
    if facade.__class__ is not _FacadeModule:
        facade.__class__ = _FacadeModule
