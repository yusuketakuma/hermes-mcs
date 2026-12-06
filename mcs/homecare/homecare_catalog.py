"""The fixed list of home-care modules this code ships; the only place the core meets the modules."""
from __future__ import annotations

from homecare_modules import Registry
import pharmacy_module

AVAILABLE = {module.name: module for module in (pharmacy_module.MODULE,)}


def configured(cfg):
    """The enabled module names from ``config.json``; absent means the historical pharmacy-only default."""
    block = (cfg or {}).get("homecare")
    names = ("pharmacy",) if not isinstance(block, dict) or "modules" not in block else block["modules"]
    if not isinstance(names, list) or not names or any(not isinstance(name, str) for name in names) \
            or len(set(names)) != len(names):
        raise ValueError("homecare_modules_invalid")
    unknown = [name for name in names if name not in AVAILABLE]
    if unknown:
        raise ValueError("unknown_module")
    return tuple(names)


def registry(names):
    """The core plus the named modules; an unknown name is refused rather than ignored."""
    unknown = [name for name in names if name not in AVAILABLE]
    if unknown or not names:
        raise ValueError("unknown_module")
    return Registry([AVAILABLE[name] for name in dict.fromkeys(names)])
