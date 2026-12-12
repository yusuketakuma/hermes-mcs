"""薬局の確定操作で使う「薬剤師か」の判定を1か所にまとめる。"""
from __future__ import annotations

from homecare_records import qualifications, require_actor

PHARMACIST = "pharmacy.pharmacist"


def require_pharmacist(db, actor, registry):
    """The actor must be active staff holding the qualification the module declares for a pharmacist's visit."""
    require_actor(db, actor)
    needed = registry.done_requires.get("pharmacy.home_visit") or (PHARMACIST,)
    if not set(qualifications(db, actor)) & set(needed):
        raise ValueError("pharmacist_required")
