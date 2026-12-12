"""What a home-care module declares to the core: its migrations, qualifications and care-team roles."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import re

_NAME = re.compile(r"^[a-z][a-z0-9]{1,30}$")


@dataclass(frozen=True)
class Role:
    """A care-team role; ``requires`` lists the qualifications that may hold it."""
    label: str
    requires: tuple[str, ...]
    single: bool = True


@dataclass(frozen=True)
class SystemActor:
    """A non-human actor (a periodic job, an import); ``kinds`` are the audit kinds it may write, a code ending
    in ``.`` standing for every kind under it."""
    label: str
    kinds: tuple[str, ...]

    def writes(self, kind):
        return isinstance(kind, str) and any(kind == code or code.endswith(".") and kind.startswith(code)
                                             for code in self.kinds)


@dataclass(frozen=True)
class Module:
    """One occupation module (or the core); every code it declares starts with ``<name>.``.

    ``api`` is the module's own routes under api/hc/<name>/: an object with ``read(db, route, params)``,
    ``write(db, op, body, *, actor)`` and, when it has a part of the visit sheet, ``sheet(db, patient_id)``.
    """
    name: str
    label: str
    migrations: Path | None = None
    qualifications: dict[str, str] = field(default_factory=dict)
    roles: dict[str, Role] = field(default_factory=dict)
    visit_kinds: dict[str, str] = field(default_factory=dict)
    # Which visit kinds count toward the month/week tallies of the schedule checks (#646); labels for grouping only.
    visit_counting: dict[str, tuple[str, ...]] = field(default_factory=dict)
    # Outlook date kinds the module may return from api.outlook; the core only carries their namespaced codes and labels.
    outlook_kinds: dict[str, str] = field(default_factory=dict)
    # A kind listed here is a clinical record once done: only staff with one of these qualifications record it.
    done_requires: dict[str, tuple[str, ...]] = field(default_factory=dict)
    # Forward-compatible declaration slots of the module contract. The core owns their common handling;
    # a module supplies only namespaced codes and labels while the individual feature issues fill in behavior.
    notices: dict[str, str] = field(default_factory=dict)
    schedule_checks: dict[str, str] = field(default_factory=dict)
    importers: dict[str, str] = field(default_factory=dict)
    suggesters: dict[str, str] = field(default_factory=dict)
    drafters: dict[str, str] = field(default_factory=dict)
    outputs: dict[str, str] = field(default_factory=dict)
    event_kinds: dict[str, str] = field(default_factory=dict)
    # Kinds of meetings linked to a patient (#796); meetings are not visits and never count in visit tallies.
    meeting_kinds: dict[str, str] = field(default_factory=dict)
    # Words in room posts that count as this occupation's own visit reports (#706);
    # posts without them never become suggestions — wrong guesses are worse than none.
    report_words: tuple[str, ...] = ()
    # Event kinds during which the staff member cannot leave for a visit.
    unavailable_events: tuple[str, ...] = ()
    system_actors: dict[str, SystemActor] = field(default_factory=dict)
    api: object = None

    def __post_init__(self):
        if not _NAME.match(self.name):
            raise ValueError(f"bad module name: {self.name}")
        declared = (self.qualifications, self.roles, self.visit_kinds, self.outlook_kinds, self.done_requires,
                    self.notices, self.schedule_checks, self.importers, self.suggesters,
                    self.drafters, self.outputs, self.event_kinds, self.meeting_kinds, self.system_actors)
        for codes in declared:
            for code in codes:
                if not code.startswith(self.name + "."):
                    raise ValueError(f"{self.name} declares a code outside its namespace: {code}")
        for code in self.unavailable_events:
            if not code.startswith(self.name + "."):
                raise ValueError(f"{self.name} declares a code outside its namespace: {code}")
        if not set(self.unavailable_events) <= set(self.event_kinds):
            raise ValueError(f"{self.name} marks an event kind it does not declare as unavailable")
        if any(not actor.kinds for actor in self.system_actors.values()):
            raise ValueError(f"{self.name} declares a system actor that may write nothing")
        if not set(self.done_requires) <= set(self.visit_kinds):
            raise ValueError(f"{self.name} restricts a visit kind it does not declare")


CORE = Module("core", "共通", Path(__file__).resolve().parent / "migrations",
              qualifications={"core.clerk": "事務", "core.other": "その他"},
              visit_kinds={"core.other": "その他の訪問"},
              event_kinds={"core.leave": "休み", "core.meeting": "会議", "core.training": "研修", "core.other": "その他"},
              meeting_kinds={"core.discharge_conference": "退院前カンファレンス",
                             "core.care_team_meeting": "サービス担当者会議"},
              unavailable_events=("core.leave", "core.meeting", "core.training"),
              system_actors={"core.import": SystemActor("取込", ("import.",)),
                             "core.suggestions": SystemActor("候補の作成", ("suggestion.",))})


class Registry:
    """The core plus the modules enabled on this installation, core first."""

    def __init__(self, modules):
        names = [module.name for module in modules]
        if len(set(names)) != len(names) or CORE.name in names:
            raise ValueError("duplicate or reserved module")
        self.modules = (CORE, *modules)
        self.qualifications = {code: label for module in self.modules for code, label in module.qualifications.items()}
        self.roles = {code: role for module in self.modules for code, role in module.roles.items()}
        # Occupation kinds first so a new visit defaults to one; the core's catch-all comes last.
        self.visit_kinds = {code: label for module in (*modules, CORE) for code, label in module.visit_kinds.items()}
        self.done_requires = {kind: codes for module in self.modules for kind, codes in module.done_requires.items()}
        for slot in ("outlook_kinds", "notices", "schedule_checks", "importers", "suggesters", "drafters", "outputs",
                     "event_kinds", "meeting_kinds", "system_actors"):
            setattr(self, slot, {code: value for module in self.modules for code, value in getattr(module, slot).items()})
        self.report_words = tuple(word for module in self.modules for word in module.report_words)
        self.unavailable_events = {code for module in self.modules for code in module.unavailable_events}
        for codes in (*(role.requires for role in self.roles.values()), *self.done_requires.values()):
            if not set(codes) <= set(self.qualifications):
                raise ValueError("a role or visit kind requires an unknown qualification")

    def describe(self):
        """The browser's view of the enabled modules, their qualifications and roles."""
        return {"modules": [{"name": module.name, "label": module.label} for module in self.modules],
                "qualifications": self.qualifications,
                "roles": {code: {"label": role.label, "requires": list(role.requires), "single": role.single}
                          for code, role in self.roles.items()},
                "visit_kinds": self.visit_kinds,
                "done_requires": {kind: list(codes) for kind, codes in self.done_requires.items()},
                "outlook_kinds": self.outlook_kinds,
                "notices": self.notices,
                "schedule_checks": self.schedule_checks,
                "importers": self.importers,
                "suggesters": self.suggesters,
                "drafters": self.drafters,
                "outputs": self.outputs,
                "event_kinds": self.event_kinds,
                "meeting_kinds": self.meeting_kinds,
                "unavailable_events": sorted(self.unavailable_events)}

    def system_actor(self, code, kind):
        """The label of a declared non-human actor whose declaration covers ``kind``; nothing else may write it."""
        actor = self.system_actors.get(code) if isinstance(code, str) else None
        if actor is None or not actor.writes(kind):
            raise ValueError("unknown_system_actor")
        return actor.label

    def module(self, name):
        """An enabled module that has its own routes; anything else is refused."""
        found = next((module for module in self.modules if module.name == name and module.api is not None), None)
        if found is None:
            raise ValueError("bad_request")
        return found
