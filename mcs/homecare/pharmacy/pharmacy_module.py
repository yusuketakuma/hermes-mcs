"""The pharmacy module's declaration: pharmacist qualification, roles, visit kinds, migrations and routes."""
from __future__ import annotations

from pathlib import Path

from homecare_modules import Module, Role
import pharmacy_api

MODULE = Module(
    "pharmacy", "薬局",
    migrations=Path(__file__).resolve().parent / "migrations",
    qualifications={"pharmacy.pharmacist": "薬剤師"},
    roles={"pharmacy.primary_pharmacist": Role("担当薬剤師", ("pharmacy.pharmacist",))},
    # The kinds of the fee schedule, insurance-neutral; points and units are read off the insurance tables, never coded.
    visit_kinds={"pharmacy.home_visit": "定期の訪問", "pharmacy.emergency_visit": "緊急の訪問",
                 "pharmacy.physician_joint": "医師と同時の訪問", "pharmacy.emergency_joint": "緊急時等の共同指導",
                 "pharmacy.multi_staff": "複数名での訪問", "pharmacy.transition_initial": "在宅移行の初期",
                 "pharmacy.online": "情報通信機器での指導", "pharmacy.leftover_check": "残薬の確認の訪問",
                 "pharmacy.delivery": "配薬のみ"},
    # 緊急の訪問は月・週の回数に入らない: 点数表で回数の決まりは定期の訪問にだけ掛かる（#790 の完了条件）。
    visit_counting={"pharmacy.monthly": ("pharmacy.home_visit", "pharmacy.physician_joint",
                                         "pharmacy.multi_staff", "pharmacy.transition_initial", "pharmacy.online",
                                         "pharmacy.leftover_check"),
                    "pharmacy.weekly": ("pharmacy.home_visit",)},
    event_kinds={"pharmacy.counter_shift": "店内の調剤当番"},
    unavailable_events=("pharmacy.counter_shift",),
    # 訪問薬剤管理 done is a pharmacist's clinical record; clerks plan it, enter prescriptions and deliver.
    # Every clinical kind is a pharmacist's record once done; delivery alone is not.
    done_requires={kind: ("pharmacy.pharmacist",) for kind in
                   ("pharmacy.home_visit", "pharmacy.emergency_visit", "pharmacy.emergency_joint", "pharmacy.physician_joint",
                    "pharmacy.multi_staff", "pharmacy.transition_initial", "pharmacy.online", "pharmacy.leftover_check")},
    report_words=("薬剤師", "薬", "配薬", "服薬"),
    api=pharmacy_api)
