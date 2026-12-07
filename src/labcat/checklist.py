"""The project checklist: items from checklist.yaml, evaluated for one project.

checklist.yaml holds the start questions, items, help texts, links and email drafts. This module
reads it, decides which items apply to a project (from its answers to the start questions),
what is suggested, what is due when, and what the next step is.
"""

from __future__ import annotations

import calendar
import datetime as dt
import re
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import quote

from markupsafe import Markup, escape

from . import yamlio

PATH = Path(__file__).with_name("checklist.yaml")
FIGURES = Path(__file__).parent / "static" / "help"

STATES = {"open": "Not assessed", "in_progress": "In progress", "waiting": "Sent, waiting for answer", "done": "Done",
          "not_relevant": "Not relevant"}
# STATE_LABELS keeps "not_done": the column of the faculty form (export) for everything not finished.
STATE_LABELS = {
    "en": {"open": "Not assessed", "in_progress": "In progress", "waiting": "Sent, waiting for answer", "done": "Done", "not_done": "Not done", "not_relevant": "Not relevant"},
    "no": {"open": "Ikke vurdert", "in_progress": "Pågår", "waiting": "Sendt, venter på svar", "done": "Utført", "not_done": "Ikke utført", "not_relevant": "Ikke relevant"},
}
EFFORTS = ("turnaround", "work", "tick")
# Groups of the To do list, in order.
GROUPS = {
    "start": "Start these first: they wait for others",
    "waiting": "Waiting for others",
    "work": "Takes some work",
    "tick": "Just tick off",
}
PHASES = {"before": "Before start", "running": "While the project runs", "closing": "Closing the project"}
PHASE_TITLES = {
    "en": {"before": "BEFORE START", "running": "DURING THE PROJECT", "closing": "CLOSING"},
    "no": {"before": "FØR OPPSTART", "running": "VED GJENNOMFØRING", "closing": "AVSLUTNING"},
}
STAGES = {
    "setup": "Getting started",
    "approvals": "Approvals",
    "running": "Running",
    "closing": "Closing",
    "closed": "Closed",
}
STAGE_PHASE = {"setup": "before", "approvals": "before", "running": "running", "closing": "closing", "closed": "closing"}
SETTLED = ("done", "not_relevant")  # states that unlock items which require this one
TO_START = ("open", "in_progress")  # still to be done by us
UNFINISHED = TO_START + ("waiting",)  # still to be done, by us or by others
REQUIRED_QUESTIONS = ("personal_data", "health_research", "registry_only")


# --- the checklist file ------------------------------------------------------
@dataclass
class Question:
    id: str
    label: str
    options: dict[str, str]
    multi: bool = False
    help: str | None = None
    links: list[str] = field(default_factory=list)


@dataclass
class Suggestion:
    state: str
    reason: str
    when: dict | None = None


@dataclass
class Item:
    id: str
    phase: str
    label: dict[str, str]
    added: str
    faculty: bool = False
    when: dict | None = None
    core: bool | dict = False
    suggest: list[Suggestion] = field(default_factory=list)
    fields: list[str] = field(default_factory=list)
    link_target: str | None = None
    link_label: str | None = None  # label of the link fields, if not "Links to the document in Teams"
    extras: list[str] = field(default_factory=list)
    requires: list[str] = field(default_factory=list)
    due: str | None = None
    repeat: str | None = None
    help: str | None = None
    links: list[str] = field(default_factory=list)
    email: str | None = None
    document: str | None = None  # name of the document this item links to (Documents tab)
    optional: bool = False  # an optional document: listed in the Documents tab, to link or mark not relevant
    effort: str = "tick"  # turnaround | work | tick
    wait: dict | None = None  # usual waiting time of a turnaround item: {days, text}
    retired: str | None = None

    @property
    def title(self) -> str:
        return self.label["en"]

    @property
    def turnaround(self) -> bool:
        return self.effort == "turnaround"

    @property
    def wait_days(self) -> int:
        return int((self.wait or {}).get("days", 0))

    def in_version(self, version: str) -> bool:
        return self.added <= version and (not self.retired or self.retired > version)


@dataclass
class Checklist:
    version: str
    routes: dict[str, dict[str, str]]
    questions: list[Question]
    links: dict[str, dict[str, str]]
    emails: dict[str, dict[str, dict[str, str]]]
    items: list[Item]

    def item(self, item_id: str) -> Item | None:
        return next((i for i in self.items if i.id == item_id), None)

    def question(self, qid: str) -> Question | None:
        return next((q for q in self.questions if q.id == qid), None)

    def items_for(self, version: str) -> list[Item]:
        return [i for i in self.items if i.in_version(version)]

    def new_since(self, version: str) -> list[Item]:
        """Items a project on `version` gets when it is upgraded to the current version."""
        return [i for i in self.items_for(self.version) if not i.in_version(version)]


def _str(v: Any) -> str:
    return "" if v is None else str(v)


def parse(data: dict) -> Checklist:
    items = []
    for raw in data["items"]:
        raw = dict(raw)
        raw["suggest"] = [Suggestion(**s) for s in raw.get("suggest") or []]
        raw["added"] = _str(raw["added"])
        raw["retired"] = _str(raw.get("retired")) or None
        items.append(Item(**raw))
    return Checklist(
        version=_str(data["version"]),
        routes=data.get("routes", {}),
        questions=[Question(**q) for q in data["questions"]],
        links=data.get("links", {}),
        emails=data.get("emails", {}),
        items=items,
    )


@lru_cache(maxsize=4)
def _load(path: str, mtime: float) -> Checklist:
    return parse(yamlio.plain(yamlio.load(Path(path).read_text(encoding="utf-8"))))


def load(path: Path = PATH) -> Checklist:
    """The checklist (re-read when the file changes)."""
    return _load(str(path), path.stat().st_mtime)


def problems(cl: Checklist) -> list[str]:
    """Things in checklist.yaml that would break pages (used by tests and `labcat validate`)."""
    out = []
    ids = [i.id for i in cl.items]
    for dup in {x for x in ids if ids.count(x) > 1}:
        out.append(f"item id '{dup}' appears more than once")
    qids = {q.id for q in cl.questions}
    for i in cl.items:
        if i.phase not in PHASES:
            out.append(f"{i.id}: unknown phase '{i.phase}'")
        if set(i.label) != {"en", "no"}:
            out.append(f"{i.id}: label needs 'en' and 'no'")
        for f in i.fields:
            if f not in ("date", "reference", "link"):
                out.append(f"{i.id}: unknown field '{f}'")
        for r in i.requires:
            if r not in ids:
                out.append(f"{i.id}: requires unknown item '{r}'")
        for link in i.links:
            if link not in cl.links:
                out.append(f"{i.id}: unknown link '{link}'")
        if i.effort not in EFFORTS:
            out.append(f"{i.id}: unknown effort '{i.effort}'")
        if i.wait and (not i.turnaround or "days" not in i.wait or "text" not in i.wait):
            out.append(f"{i.id}: wait needs effort: turnaround, days and text")
        if i.optional and not i.document:
            out.append(f"{i.id}: only a document item can be optional")
        if i.document and "link" not in i.fields:
            out.append(f"{i.id}: a document item needs the 'link' field")
        if i.email and i.email not in cl.emails:
            out.append(f"{i.id}: unknown email '{i.email}'")
        for s in i.suggest:
            if s.state not in STATES or s.state == "open":
                out.append(f"{i.id}: suggestion with state '{s.state}'")
        conds = [i.when, i.core if isinstance(i.core, dict) else None, *[s.when for s in i.suggest]]
        for c in conds:
            for k in c or {}:
                if k != "route" and k not in qids:
                    out.append(f"{i.id}: condition on unknown question '{k}'")
        if i.due:
            try:
                parse_due(i.due)
            except ValueError as e:
                out.append(f"{i.id}: {e}")
        if i.repeat and _offset(i.repeat) is None:
            out.append(f"{i.id}: cannot read repeat '{i.repeat}'")
        out += [f"{i.id}: {p}" for p in help_problems(i.help, cl)]
    for q in cl.questions:
        out += [f"question {q.id}: {p}" for p in help_problems(q.help, cl)]
        out += [f"question {q.id}: unknown link '{x}'" for x in q.links if x not in cl.links]
    for name, langs in cl.emails.items():
        if set(langs) != {"en", "no"}:
            out.append(f"email {name}: needs 'en' and 'no'")
    return out


def help_problems(text: str | None, cl: Checklist) -> list[str]:
    out = []
    for name in re.findall(r"^\[figure:\s*([^\]]+)\]\s*$", text or "", re.M):
        if not (FIGURES / name.strip()).is_file():
            out.append(f"figure '{name.strip()}' not found in static/help/")
    return out


# --- conditions and routes ---------------------------------------------------
def route_of(answers: dict) -> str | None:
    if any(not answers.get(q) for q in REQUIRED_QUESTIONS):
        return None
    if answers["registry_only"] == "yes":
        return "register"
    if answers["health_research"] == "yes":
        return "health"
    return "psych" if answers["personal_data"] == "yes" else "psych_anon"


def matches(cond: dict | None, ctx: dict) -> bool:
    for key, want in (cond or {}).items():
        have = ctx.get(key)
        wants = want if isinstance(want, list) else [want]
        if isinstance(have, list):
            if not set(have) & set(wants):
                return False
        elif have not in wants:
            return False
    return True


# --- dates -------------------------------------------------------------------
def to_date(v: Any, end: bool = False) -> dt.date | None:
    """A date from YYYY, YYYY-MM or YYYY-MM-DD; `end` picks the last day of a year or month."""
    if v is None or v == "":
        return None
    if isinstance(v, dt.date):
        return v
    s = str(v)
    if re.fullmatch(r"\d{4}", s):
        return dt.date(int(s), 12, 31) if end else dt.date(int(s), 1, 1)
    if re.fullmatch(r"\d{4}-\d{2}", s):
        y, m = int(s[:4]), int(s[5:])
        return dt.date(y, m, calendar.monthrange(y, m)[1] if end else 1)
    return dt.date.fromisoformat(s[:10])


def add(d: dt.date, n: int, unit: str) -> dt.date:
    if unit.startswith("day"):
        return d + dt.timedelta(days=n)
    if unit.startswith("week"):
        return d + dt.timedelta(weeks=n)
    months = n * 12 if unit.startswith("year") else n
    y, m = divmod(d.month - 1 + months, 12)
    y, m = d.year + y, m + 1
    return dt.date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def _offset(text: str) -> tuple[int, str] | None:
    m = re.fullmatch(r"\s*(\d+)\s*(days?|weeks?|months?|years?)\s*", text)
    return (int(m.group(1)), m.group(2)) if m else None


DUE_FIELDS = ("period.start", "period.end", "linking_key_delete_by")


def parse_due(expr: str) -> tuple[str, int, str]:
    m = re.fullmatch(r"\s*([a-z_.]+)\s*(?:([+-])\s*(.+))?", expr)
    if not m or m.group(1) not in DUE_FIELDS:
        raise ValueError(f"cannot read due date rule '{expr}'")
    sign, rest = m.group(2), m.group(3)
    if not rest:
        return m.group(1), 0, "days"
    off = _offset(rest)
    if off is None:
        raise ValueError(f"cannot read due date rule '{expr}'")
    return m.group(1), (-1 if sign == "-" else 1) * off[0], off[1]


def due_date(expr: str, project) -> dt.date | None:
    name, n, unit = parse_due(expr)
    base = {
        "period.start": to_date(project.period.start),
        "period.end": to_date(project.period.end, end=True),
        "linking_key_delete_by": project.linking_key_delete_by,
    }[name]
    return add(base, n, unit) if base else None


# --- one project -------------------------------------------------------------
@dataclass
class ItemStatus:
    item: Item
    state: str  # one of STATES
    data: Any  # the project's ItemState, or None
    applies: bool  # False: the answers changed and the item no longer applies (kept because it has a state)
    core: bool
    suggestion: Suggestion | None
    locked_by: list[Item]
    needed_for: list[Item] = field(default_factory=list)  # open applications that need this item first
    due: dt.date | None = None
    overdue: bool = False
    due_soon: bool = False

    @property
    def id(self) -> str:
        return self.item.id

    @property
    def assessed(self) -> bool:
        return self.state != "open"

    @property
    def todo(self) -> bool:
        """Still to be done (shown in the guide); includes applications waiting for an answer."""
        return self.state in UNFINISHED or self.overdue

    @property
    def group(self) -> str:
        """Which part of the To do list: start | waiting | work | tick."""
        if self.state == "waiting":
            return "waiting"
        if self.item.turnaround:
            return "start"
        return "work" if self.item.effort == "work" else "tick"

    @property
    def waiting_days(self) -> int | None:
        if self.state == "waiting" and self.data and self.data.sent:
            return (dt.date.today() - self.data.sent).days
        return None


@dataclass
class ProjectStatus:
    route: str | None
    items: list[ItemStatus]
    stage: str
    next: ItemStatus | None
    missing_answers: list[Question]
    new_items: list[Item]  # in the current checklist version but not in the project's

    def by_id(self, item_id: str) -> ItemStatus | None:
        return next((s for s in self.items if s.id == item_id), None)

    def phase(self, phase: str) -> list[ItemStatus]:
        return [s for s in self.items if s.item.phase == phase]

    @property
    def current_phase(self) -> str:
        """The checklist phase that matches the project's stage."""
        return STAGE_PHASE[self.stage]

    @property
    def not_assessed(self) -> list[ItemStatus]:
        return [s for s in self.items if s.applies and not s.assessed]

    @property
    def attention(self) -> list[ItemStatus]:
        """Overdue or due within 30 days."""
        return sorted((s for s in self.items if s.overdue or s.due_soon), key=lambda s: s.due)

    @property
    def progress(self) -> int:
        live = [s for s in self.items if s.applies]
        return round(100 * sum(s.assessed for s in live) / len(live)) if live else 0

    def documents(self) -> list[ItemStatus]:
        """Documents the project needs: applicable document items in the main list, optional ones and
        those already linked, except those marked not relevant."""
        return [s for s in self.items if s.applies and s.item.document
                and s.state != "not_relevant" and (s.core or s.item.optional or (s.data and s.data.link))]

    @property
    def todo_now(self) -> list[ItemStatus]:
        """Main-list items still to do in the current stage, plus anything overdue or due soon."""
        phase = {"approvals": "before", "running": "running", "closing": "closing"}.get(self.stage)
        out = [s for s in self.items if s.applies and s.core and s.item.phase == phase and s.todo]
        return sort_todo(out + [s for s in self.attention if s not in out])

    def todo_groups(self) -> list[tuple[str, list[ItemStatus]]]:
        """The To do list in groups: start first, waiting, work, tick (empty groups left out)."""
        items = self.todo_now
        return [(g, [s for s in items if s.group == g]) for g in GROUPS if any(s.group == g for s in items)]

    def checklist_order(self) -> list[ItemStatus]:
        """Items in the order of the Checklist tab: per phase the main list, then the folded faculty items."""
        out = []
        for ph in PHASES:
            items = [s for s in self.phase(ph) if s.applies]
            out += [s for s in items if s.core] + [s for s in items if not s.core]
        return out

    def refs(self) -> list[tuple[str, str]]:
        """Reference numbers of approvals (REK, IPS-REC, Sikt, …) for dataset pages."""
        names = {"rek_apply": "REK", "rek_assessment": "REK (assessment)", "ips_rec": "IPS-REC", "sikt": "Sikt", "dpu": "DPU"}
        out = []
        for s in self.items:
            ref = getattr(s.data, "reference", None) if s.data else None
            if ref and s.id in names:
                out.append((names[s.id], ref))
        return out


def sort_todo(items: list[ItemStatus]) -> list[ItemStatus]:
    """Overdue first; then applications to start (longest wait first, ready ones before blocked ones),
    waiting ones, work needed for applications, other work, and things to tick off."""
    return sorted(items, key=todo_key)


def todo_key(s: ItemStatus):
    return (not s.overdue, list(GROUPS).index(s.group), bool(s.locked_by), -s.item.wait_days, not s.needed_for)


def evaluate(cl: Checklist, project, today: dt.date | None = None) -> ProjectStatus:
    today = today or dt.date.today()
    answers = dict(project.answers)
    answers.setdefault("special", [])
    route = route_of(answers)
    ctx = answers | {"route": route}
    by_id = {i.id: i for i in cl.items}
    out: list[ItemStatus] = []
    for item in cl.items_for(project.template):
        data = project.items.get(item.id)
        applies = route is not None and matches(item.when, ctx) if item.when else True
        if not applies and data is None:
            continue
        core = bool(matches(item.core, ctx) if isinstance(item.core, dict) else item.core) and route is not None
        suggestion = next((s for s in item.suggest if matches(s.when, ctx)), None) if route else None
        st = ItemStatus(item, data.state if data else "open", data, applies, core, suggestion, [])
        out.append(st)
    states = {s.id: s for s in out}
    for st in out:
        for r in st.item.requires:
            dep = states.get(r)
            if dep and dep.applies and dep.state not in SETTLED and r in by_id:
                st.locked_by.append(by_id[r])
                if st.applies and st.core and st.state in TO_START:
                    dep.needed_for.append(st.item)
        if not st.applies or not st.item.due:
            continue
        due = None
        if st.state == "done" and st.item.repeat and st.data and st.data.date:
            n, unit = _offset(st.item.repeat)
            due = add(st.data.date, n, unit)
        elif st.state in UNFINISHED:
            due = due_date(st.item.due, project)
        if due:
            st.due = due
            st.overdue = due < today
            st.due_soon = not st.overdue and (due - today).days <= 30
    missing = [q for q in cl.questions if q.id in REQUIRED_QUESTIONS and not answers.get(q.id)]
    stage = _stage(out, project, route, today)
    return ProjectStatus(route, out, stage, _next(out, stage), missing, cl.new_since(project.template))


def _stage(items: list[ItemStatus], project, route: str | None, today: dt.date) -> str:
    if route is None:
        return "setup"
    live = [s for s in items if s.applies and s.core]
    if any(s.item.phase == "before" and s.state in UNFINISHED for s in live):
        return "approvals"
    end = to_date(project.period.end, end=True)
    if end is None or end >= today:
        return "running"
    if any(s.item.phase == "closing" and s.state in UNFINISHED for s in live):
        return "closing"
    return "closed"


def _next(items: list[ItemStatus], stage: str) -> ItemStatus | None:
    """The one thing to do next: something overdue; else the application that takes longest and is
    ready to send; else the first missing piece it needs; else the next work or tick-off item."""
    phase = {"approvals": "before", "running": "running", "closing": "closing"}.get(stage)
    if not phase:
        return None
    overdue = [s for s in items if s.applies and s.overdue]
    if overdue:
        return min(overdue, key=lambda s: s.due)
    cands = sort_todo([s for s in items if s.applies and s.core and s.item.phase == phase
                       and s.state in TO_START])
    if not cands:
        return None
    ready_start = [s for s in cands if s.group == "start" and not s.locked_by]
    if ready_start:
        return ready_start[0]
    # Applications are blocked: the next step is the missing piece that unblocks the most of them.
    by_id = {s.id: s for s in items}
    order = {s.id: i for i, s in enumerate(items)}
    counts: dict[str, int] = {}
    for s in cands:
        if s.group == "start":
            for x in s.locked_by:
                counts[x.id] = counts.get(x.id, 0) + 1
    pieces = [by_id[x] for x in counts if x in by_id and not by_id[x].locked_by and by_id[x].state in TO_START]
    if pieces:
        return min(pieces, key=lambda s: (-counts[s.id], order[s.id]))
    return cands[0]


# --- help texts and emails ---------------------------------------------------
URL_RE = re.compile(r"(https?://[^\s<>()]+[^\s<>().,;:!?'\"])|([\w.+-]+@[\w-]+(?:\.[\w-]+)+)")


def _autolink(line: str) -> str:
    out, pos = [], 0
    for m in URL_RE.finditer(line):
        out.append(str(escape(line[pos:m.start()])))
        url, mail = m.group(1), m.group(2)
        if url:
            out.append(f'<a href="{escape(url)}" target="_blank" rel="noopener">{escape(url)}</a>')
        else:
            out.append(f'<a href="mailto:{escape(mail)}">{escape(mail)}</a>')
        pos = m.end()
    out.append(str(escape(line[pos:])))
    return "".join(out)


def help_html(text: str | None, figure_url) -> Markup:
    """Plain help text -> HTML: paragraphs, links, and [figure: name] lines."""
    parts = []
    for para in re.split(r"\n\s*\n", (text or "").strip()):
        if not para.strip():
            continue
        fig = re.fullmatch(r"\s*\[figure:\s*([^\]]+)\]\s*", para)
        if fig:
            src = escape(figure_url(fig.group(1).strip()))
            parts.append(f'<a class="help-figure" href="{src}" target="_blank" rel="noopener"><img src="{src}" alt="" loading="lazy"></a>')
            continue
        lines = [_autolink(x.strip()) for x in para.strip().splitlines()]
        parts.append("<p>" + " ".join(lines) + "</p>")
    return Markup("".join(parts))


NOT_LINKED = {"en": "(not linked yet)", "no": "(ikke lenket ennå)"}


def render_email(cl: Checklist, name: str, lang: str, values: dict[str, str], project) -> dict[str, str]:
    """Subject, body and a mailto: link for an email draft, with placeholders filled in."""
    tpl = cl.emails[name][lang]

    def fill(text: str) -> str:
        def repl(m: re.Match) -> str:
            key = m.group(1)
            if key.startswith("link:"):
                st = project.items.get(key[5:])
                return st.link if st and st.link else NOT_LINKED[lang]
            return values.get(key, "")

        text = re.sub(r"\{([a-z_]+(?::[a-z_]+)?)\}", repl, text)
        return re.sub(r"\n{3,}", "\n\n", text).strip() + "\n"

    subject, body = fill(tpl["subject"]).strip(), fill(tpl["body"])
    return {"subject": subject, "body": body,
            "mailto": f"mailto:{quote(values.get('to', ''), safe='@,')}?subject={quote(subject)}&body={quote(body)}"}
