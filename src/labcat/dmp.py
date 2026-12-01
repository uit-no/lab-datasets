"""The data management plan (DMP): UiT's template from dmp.yaml, filled in per project.

A project stores its answers in `dmp` (question id -> text, or a list for check boxes), plus
`language` (en | no: the language the plan is written in, used for the suggested answers).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from . import yamlio

PATH = Path(__file__).with_name("dmp.yaml")
LANGS = ("en", "no")
RESERVED = {"language"}


@dataclass
class Question:
    id: str
    short: str
    label: dict[str, str]
    kind: str = "text"  # text | line | choice | checks
    help: dict[str, str] = field(default_factory=dict)
    default: dict[str, str] = field(default_factory=dict)
    options: dict[str, dict[str, str]] = field(default_factory=dict)

    @property
    def is_list(self) -> bool:
        return self.kind == "checks"


@dataclass
class Section:
    id: str
    label: dict[str, str]
    questions: list[Question]
    help: dict[str, str] = field(default_factory=dict)


@dataclass
class Template:
    version: str
    title: dict[str, str]
    intro: dict[str, str]
    links: list[dict[str, str]]
    sections: list[Section]

    @property
    def questions(self) -> list[Question]:
        return [q for s in self.sections for q in s.questions]

    def question(self, qid: str) -> Question | None:
        return next((q for q in self.questions if q.id == qid), None)


def parse(data: dict) -> Template:
    sections = []
    for s in data["sections"]:
        qs = [Question(**q) for q in s["questions"]]
        sections.append(Section(s["id"], s["label"], qs, s.get("help") or {}))
    return Template(str(data["version"]), data["title"], data["intro"], data.get("links", []), sections)


@lru_cache(maxsize=4)
def _load(path: str, mtime: float) -> Template:
    return parse(yamlio.plain(yamlio.load(Path(path).read_text(encoding="utf-8"))))


def load(path: Path = PATH) -> Template:
    return _load(str(path), path.stat().st_mtime)


def problems(t: Template) -> list[str]:
    out = []
    ids = [q.id for q in t.questions]
    out += [f"question id '{x}' appears more than once" for x in {x for x in ids if ids.count(x) > 1}]
    out += [f"question id '{x}' is reserved" for x in ids if x in RESERVED]
    for q in t.questions:
        if set(q.label) != set(LANGS):
            out.append(f"{q.id}: label needs 'en' and 'no'")
        if q.default and set(q.default) != set(LANGS):
            out.append(f"{q.id}: default needs 'en' and 'no'")
        if q.kind not in ("text", "line", "choice", "checks"):
            out.append(f"{q.id}: unknown kind '{q.kind}'")
        if q.kind in ("choice", "checks") and not q.options:
            out.append(f"{q.id}: needs options")
    return out


def check_answers(answers: dict, t: Template) -> dict[str, str]:
    """Errors for answers that don't fit the template (unknown questions or options)."""
    errors = {}
    for qid, value in answers.items():
        if qid == "language":
            if value not in LANGS:
                errors["dmp.language"] = "must be en or no"
            continue
        q = t.question(qid)
        if q is None:
            errors[f"dmp.{qid}"] = f"unknown DMP question '{qid}'"
        elif q.is_list != isinstance(value, list):
            errors[f"dmp.{qid}"] = "wrong kind of answer"
        elif q.options and any(v not in q.options for v in (value if isinstance(value, list) else [value])):
            errors[f"dmp.{qid}"] = "not one of the offered answers"
    return errors


def values_for(project, cat) -> dict[str, str]:
    """Placeholders for suggested answers."""
    names = [cat.person_name(m) for m in project.members] or [cat.person_name(project.leader)]
    return {
        "leader": cat.person_name(project.leader),
        "members": ", ".join(names),
        "institution": cat.site.institution or "UiT The Arctic University of Norway",
        "department": cat.site.department or "",
    }


def suggestion(q: Question, lang: str, values: dict[str, str]) -> str | None:
    text = q.default.get(lang)
    if not text:
        return None
    return re.sub(r"\{([a-z_]+)\}", lambda m: values.get(m.group(1), m.group(0)), text).strip()


@dataclass
class Progress:
    answered: int
    total: int

    @property
    def percent(self) -> int:
        return round(100 * self.answered / self.total) if self.total else 0

    @property
    def started(self) -> bool:
        return self.answered > 0


def answered(q: Question, answers: dict) -> bool:
    v = answers.get(q.id)
    return bool(v) if isinstance(v, list) else bool(v and str(v).strip())


def optional(q: Question, answers: dict) -> bool:
    """Questions that may stay empty (funder without external funding; consent etc. without sensitive data)."""
    if q.id == "funder":
        return "external" not in (answers.get("funding") or [])
    if q.id == "not_shared":
        return True
    return False


def progress(project, t: Template | None = None) -> Progress:
    t = t or load()
    qs = [q for q in t.questions if not optional(q, project.dmp)]
    return Progress(sum(answered(q, project.dmp) for q in qs), len(qs))
