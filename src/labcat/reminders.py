"""Weekly reminders: what is due in each project, grouped by Slack channel.

A pure function of the catalog and the date (nothing remembers what was sent), so it can run
from anywhere (e.g. a scheduled GitHub Actions job) and be tested with fixed dates.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field

from . import checklist


@dataclass
class ProjectReminder:
    project_id: str
    title: str
    lines: list[str] = field(default_factory=list)


def project_lines(pr, st: checklist.ProjectStatus, today: dt.date) -> list[str]:
    lines = []
    if st.stage == "setup":
        lines.append("Answer the start questions, so the guide knows which approvals you need.")
    if not pr.teams:
        lines.append("No Teams linked yet: set one up for the project's documents.")
    for s in st.items:
        if s.state == "waiting" and s.waiting_days is not None and s.waiting_days >= max(7, s.item.wait_days):
            lines.append(f"{s.item.title}: sent {s.data.sent:%-d %b}, still waiting after {s.waiting_days} days. Time to ask?")
    for s in st.attention:
        when = f"overdue since {s.due:%-d %b %Y}" if s.overdue else f"due {s.due:%-d %b %Y}"
        lines.append(f"{s.item.title}: {when}.")
    start = checklist.to_date(pr.period.start)
    if start and start <= today:
        open_before = [s for s in st.items if s.applies and s.core and s.item.phase == "before"
                      and s.state in ("open", "not_done", "waiting") and s.id != "teams"]
        if open_before:
            names = ", ".join(s.item.title for s in open_before[:4]) + (" …" if len(open_before) > 4 else "")
            lines.append(f"The project has started, but these are still open: {names}.")
    return lines


def digest(cat, today: dt.date | None = None) -> dict[str, list[ProjectReminder]]:
    """{channel: [reminders]} for active projects with something to say; '' = no channel."""
    today = today or dt.date.today()
    cl = checklist.load()
    out: dict[str, list[ProjectReminder]] = {}
    for pr in sorted(cat.projects.values(), key=lambda p: p.id):
        if pr.retired:
            continue
        st = checklist.evaluate(cl, pr, today)
        if st.stage == "closed":
            continue
        lines = project_lines(pr, st, today)
        if not lines:
            continue
        for ch in pr.slack.channels or [""]:
            out.setdefault(ch, []).append(ProjectReminder(pr.id, pr.title, lines))
    return out


def message(reminders: list[ProjectReminder], base_url: str) -> str:
    """Slack mrkdwn text for one channel."""
    parts = []
    for r in reminders:
        parts.append(f"*<{base_url.rstrip('/')}/p/{r.project_id}|{r.title}>*\n" + "\n".join(f"• {x}" for x in r.lines))
    return "Weekly project check :clipboard:\n\n" + "\n\n".join(parts)
