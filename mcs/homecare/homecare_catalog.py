"""The fixed list of home-care modules this code ships; the only place the core meets the modules."""
from __future__ import annotations

from homecare_modules import Registry
import mcs_config
import pharmacy_module

AVAILABLE = {module.name: module for module in (pharmacy_module.MODULE,)}


def listed(cfg):
    """The ``homecare.modules`` value of ``config.json`` as written; absent means the historical pharmacy-only default."""
    block = (cfg or {}).get("homecare")
    return ["pharmacy"] if not isinstance(block, dict) or "modules" not in block else block["modules"]


def _check(names):
    """(error code, Japanese message) when ``names`` cannot be the enabled module list, or None."""
    if not isinstance(names, list) or not names or any(not isinstance(name, str) or not name for name in names):
        return "homecare_modules_invalid", "modules: 有効にするモジュール名の文字列の並びを指定してください"
    if len(set(names)) != len(names):
        return "homecare_modules_invalid", "modules: 同じモジュールを重ねて指定しないでください"
    unknown = [name for name in names if name not in AVAILABLE]
    if unknown:
        return "unknown_module", f"modules: この版にないモジュールです: {'、'.join(unknown)}（使えるもの: {'、'.join(AVAILABLE)}）"
    return None


def problem(names):
    """Why ``names`` cannot be the enabled module list, in Japanese for the configuration check, or None."""
    found = _check(names)
    return found and found[1]


def refusal(cfg):
    """The Japanese message that stops a command whose ``config.json`` names a module list ``configured`` refuses."""
    return f"config.json の homecare.{problem(listed(cfg))}。"


def configured(cfg):
    """The enabled module names from ``config.json``; a list the configuration check refuses raises its code."""
    names = listed(cfg)
    found = _check(names)
    if found:
        raise ValueError(found[0])
    return tuple(names)


def registry(names):
    """The core plus the named modules; an unknown name is refused rather than ignored."""
    unknown = [name for name in names if name not in AVAILABLE]
    if unknown or not names:
        raise ValueError("unknown_module")
    return Registry([AVAILABLE[name] for name in dict.fromkeys(names)])


mcs_config.register_homecare_module_validator(problem)
