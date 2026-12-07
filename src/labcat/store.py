"""The catalog: data repo parsed into memory, plus all write operations (= git commits)."""

from __future__ import annotations

import datetime as dt
import json
import re
import logging
import threading
from dataclasses import dataclass, field
from pathlib import Path

from pydantic import ValidationError

from . import checklist, diffing, dmp, yamlio
from .gitrepo import Commit, GitRepo, blob_sha
from .models import Dataset, Modality, Person, Project, Site

log = logging.getLogger(__name__)

DATASETS = "datasets"
PROJECTS = "projects"
PEOPLE = "people.yaml"
TAGS = "vocab/tags.yaml"
MODALITIES = "vocab/modalities.yaml"
SCHEMA = "schema/dataset.schema.json"
SITE = "site.yaml"

DEFAULT_MODALITIES = [
    ("eeg", "EEG"),
    ("meg", "MEG"),
    ("fmri", "fMRI"),
    ("mri", "Structural MRI"),
    ("tms", "TMS"),
    ("eye-tracking", "Eye-tracking / pupillometry"),
    ("behaviour", "Behaviour"),
    ("questionnaire", "Questionnaire"),
    ("physiology", "Physiology (ECG, EDA, …)"),
    ("other", "Other"),
]


def person_id_from_name(name: str) -> str:
    """'Nya Mehnwolo Boayue' -> 'nya-boayue' (first and last name, like the ids in people.yaml)."""
    name = name.lower()
    for a, b in (("æ", "ae"), ("ø", "o"), ("å", "a"), ("ä", "a"), ("ö", "o"), ("ü", "u"), ("é", "e"), ("á", "a")):
        name = name.replace(a, b)
    words = re.findall(r"[a-z0-9]+", name)
    words = words[:1] + words[-1:] if len(words) > 1 else words
    pid = "-".join(words)
    return pid if re.match(r"^[a-z]", pid) else f"user-{pid}".rstrip("-")


class StoreError(Exception):
    """A user-facing problem with a write (validation, unknown references, …)."""

    def __init__(self, message: str, errors: dict[str, str] | None = None):
        super().__init__(message)
        self.errors = errors or {}


@dataclass
class Conflict(Exception):
    """Someone changed the same fields since the form was loaded."""

    dataset_id: str  # or project id
    changes_theirs: list[diffing.Change]
    paths: list[str]
    theirs: dict
    mine: dict
    current_sha: str
    last_commit: Commit | None


@dataclass
class HistoryEntry:
    commit: Commit
    changes: list[diffing.Change]
    created: bool = False


@dataclass
class SaveResultProject:
    project: Project
    commit: str | None
    merged: bool = False


@dataclass
class SaveResult:
    dataset: Dataset
    commit: str | None
    merged: bool = False  # True if changes by others were merged in
    new_tags: list[str] = field(default_factory=list)


def checked_sha(sha: str | None) -> str | None:
    """A blob SHA from a form, or None if it isn't one (it is passed to git)."""
    return sha if sha and re.fullmatch(r"[0-9a-f]{40}", sha) else None


def validation_errors(e: ValidationError) -> dict[str, str]:
    out = {}
    for err in e.errors():
        loc = ".".join(str(x) for x in err["loc"])
        msg = err["msg"].removeprefix("Value error, ")
        if err["type"] == "string_pattern_mismatch" and loc == "id":
            msg = "use the form YYYY-short-name (lowercase letters, digits and dashes)"
        elif err["type"] == "missing":
            msg = "this field is required"
        out[loc] = msg
    return out


class Catalog:
    push_in_background = True  # tests switch this off to see pushes happen right away

    def __init__(self, root: Path, git: GitRepo, sandbox: bool = False):
        self.root = Path(root)
        self.git = git
        self.sandbox = sandbox  # changes stay local and are discarded at the next sync
        self.lock = threading.RLock()
        self.sync_error: str | None = None  # last problem talking to the remote, shown in the UI
        self.last_sync: str | None = None  # ISO time of the last successful pull
        self.datasets: dict[str, Dataset] = {}
        self.shas: dict[str, str] = {}
        self.projects: dict[str, Project] = {}
        self.project_shas: dict[str, str] = {}
        self.broken: dict[str, str] = {}  # file name -> problem
        self.people: list[Person] = []
        self.tags: list[str] = []
        self.modalities: list[Modality] = []
        self.site = Site()
        self._signature = None
        self._parsed: dict = {}  # blob sha -> plain data, so a reload only parses changed files
        self._push_pending = False

    # --- loading ---------------------------------------------------------
    def _read(self, rel: str) -> str | None:
        p = self.root / rel
        return p.read_text(encoding="utf-8") if p.exists() else None

    def _signature_now(self):
        files = sorted(self.root.glob(f"{DATASETS}/*.yaml")) + sorted(self.root.glob(f"{PROJECTS}/*.yaml")) + [
            self.root / PEOPLE,
            self.root / TAGS,
            self.root / MODALITIES,
            self.root / SITE,
        ]
        return (self.git.head(), tuple((f.name, f.stat().st_mtime_ns) for f in files if f.exists()))

    def refresh(self) -> None:
        """Reload if anything changed on disk (commits or hand edits)."""
        with self.lock:
            sig = self._signature_now()
            if sig != self._signature:
                self.reload()
                self._signature = sig

    def reload(self) -> None:
        with self.lock:
            parsed, cache = {}, self._parsed

            def load(raw: bytes):
                """File content as plain data; unchanged files are not parsed again."""
                sha = blob_sha(raw)
                if sha not in cache:
                    cache[sha] = yamlio.plain(yamlio.load(raw.decode("utf-8")))
                parsed[sha] = cache[sha]
                return parsed[sha]

            def read(rel: str, default: str):
                p = self.root / rel
                return load(p.read_bytes() if p.exists() else default.encode()) or yamlio.plain(yamlio.load(default))

            def parse(cls, raw: bytes):
                return cls.model_validate(load(raw))

            self.people = [Person.model_validate(p) for p in read(PEOPLE, "[]")]
            self.tags = sorted(set(read(TAGS, "[]")))
            self.modalities = [Modality.model_validate(m) for m in read(MODALITIES, "[]")]
            try:
                self.site = Site.model_validate(read(SITE, "{}"))
            except Exception as e:  # noqa: BLE001
                log.warning("could not read %s: %s", SITE, e)
                self.site = Site()

            datasets, shas, broken = {}, {}, {}
            for f in sorted((self.root / DATASETS).glob("*.yaml")):
                raw = f.read_bytes()
                try:
                    ds = parse(Dataset, raw)
                    if ds.id != f.stem:
                        raise ValueError(f"id '{ds.id}' does not match the file name")
                except (ValidationError, ValueError, Exception) as e:  # noqa: BLE001
                    broken[f.name] = str(e)
                    log.warning("could not load %s: %s", f.name, e)
                    continue
                datasets[ds.id] = ds
                shas[ds.id] = blob_sha(raw)
            projects, pshas = {}, {}
            for f in sorted((self.root / PROJECTS).glob("*.yaml")):
                raw = f.read_bytes()
                try:
                    pr = parse(Project, raw)
                    if pr.id != f.stem:
                        raise ValueError(f"id '{pr.id}' does not match the file name")
                except Exception as e:  # noqa: BLE001
                    broken[f"{PROJECTS}/{f.name}"] = str(e)
                    log.warning("could not load %s/%s: %s", PROJECTS, f.name, e)
                    continue
                projects[pr.id] = pr
                pshas[pr.id] = blob_sha(raw)
            self.datasets, self.shas, self.broken = datasets, shas, broken
            self.projects, self.project_shas = projects, pshas
            self._parsed = parsed

    # --- lookups ---------------------------------------------------------
    def person(self, pid: str | None) -> Person | None:
        return next((p for p in self.people if p.id == pid), None)

    def author_of(self, commit: Commit) -> Person | None:
        """The person who made a commit (by email, the app's no-reply address, or name)."""
        email = commit.author_email.lower()
        for p in self.people:
            if (p.email and p.email.lower() == email) or email == f"{p.id}@users.noreply.lab":
                return p
        return next((p for p in self.people if p.name == commit.author_name), None)

    def person_name(self, pid: str | None) -> str:
        p = self.person(pid)
        return p.name if p else (pid or "")

    def modality_label(self, mid: str) -> str:
        m = next((m for m in self.modalities if m.id == mid), None)
        return m.label if m else mid

    def path_of(self, dataset_id: str) -> str:
        return f"{DATASETS}/{dataset_id}.yaml"

    def file_text(self, dataset_id: str) -> str | None:
        return self._read(self.path_of(dataset_id))

    # --- validation ------------------------------------------------------
    def check_refs(self, ds: Dataset) -> dict[str, str]:
        errors = {}
        ids = {p.id for p in self.people}
        if ds.contact not in ids:
            errors["contact"] = f"unknown person '{ds.contact}'"
        unknown = [c for c in ds.contributors if c not in ids]
        if unknown:
            errors["contributors"] = "unknown people: " + ", ".join(unknown)
        for i, t in enumerate(ds.todos):
            if t.assignee and t.assignee not in ids:
                errors[f"todos.{i}.assignee"] = f"unknown person '{t.assignee}'"
        mods = {m.id for m in self.modalities}
        bad = [m for m in ds.content.modalities if m not in mods]
        if bad:
            errors["content.modalities"] = "unknown modalities: " + ", ".join(bad)
        rel = [r for r in ds.outputs.related_datasets if r not in self.datasets or r == ds.id]
        if rel:
            errors["outputs.related_datasets"] = "unknown datasets: " + ", ".join(rel)
        if ds.project and ds.project not in self.projects:
            errors["project"] = f"unknown project '{ds.project}'"
        return errors

    def parse(self, data: dict) -> Dataset:
        try:
            ds = Dataset.model_validate(data)
        except ValidationError as e:
            errors = validation_errors(e)
            contact = data.get("contact")
            if contact and not self.person(contact):
                errors.setdefault("contact", f"unknown person '{contact}'")
            raise StoreError("Some fields need attention.", errors) from e
        errors = self.check_refs(ds)
        if errors:
            raise StoreError("Some fields need attention.", errors)
        return ds

    # --- writing ---------------------------------------------------------
    def _write(self, rel: str, text: str) -> None:
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")

    def _commit(self, paths: list[str], message: str, author: Person) -> str:
        email = author.email or f"{author.id}@users.noreply.lab"
        sha = self.git.commit(paths, message, author.name, email)
        if not self.sandbox:
            self._push_soon()
        return sha

    def _push_soon(self) -> None:
        """Push in a background thread, so a save does not wait for GitHub. Commits made meanwhile go
        along in the same push; anything that fails is retried by the regular sync."""
        if not self.push_in_background:
            self._sync_step(self.git.push)
            return
        with self.lock:
            if self._push_pending:
                return
            self._push_pending = True

        def run():
            with self.lock:
                self._push_pending = False
                self._sync_step(self.git.push)

        threading.Thread(target=run, name="labcat-push", daemon=True).start()

    def sync(self) -> None:
        """Pull changes from the remote and push anything still waiting (runs every minute)."""
        with self.lock:
            if self.sandbox:
                if self._sync_step(self._sandbox_reset):
                    self.last_sync = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
            elif self._sync_step(self.git.pull):
                self.last_sync = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
                if self.git.unpushed():
                    self._sync_step(self.git.push)
            self.refresh()

    def _sandbox_reset(self) -> None:
        """Upload real commits that came along with a slot swap, then match the remote."""
        self.git.drop_sandbox_commits()
        if self.git.unpushed():
            self.git.push()
        self.git.reset_to_remote()

    def _sync_step(self, step) -> bool:
        try:
            step()
        except Exception as e:  # noqa: BLE001
            msg = str(e).removeprefix("git ").strip()
            if msg != self.sync_error:
                log.error("sync with GitHub failed: %s", msg)
            self.sync_error = msg
            return False
        if self.sync_error:
            log.info("sync with GitHub works again")
        self.sync_error = None
        return True

    def _add_tags(self, tags: list[str]) -> list[str]:
        new = sorted({t for t in tags if t not in self.tags})
        if new:
            self._write(TAGS, yamlio.render(sorted(set(self.tags) | set(new)), self._read(TAGS)))
        return new

    def save_dataset(
        self,
        data: dict,
        author: Person,
        base_sha: str | None = None,
        create: bool = False,
        prefer_mine: bool = False,
        message: str | None = None,
    ) -> SaveResult:
        """Validate and commit a dataset. `base_sha` = blob SHA when the form was loaded."""
        with self.lock:
            self._sync_step(self.git.pull)
            self.refresh()
            base_sha = checked_sha(base_sha)
            ds = self.parse(data)
            path = self.path_of(ds.id)
            old_text = self._read(path)
            if create and old_text is not None:
                raise StoreError("This ID is already taken.", {"id": "a dataset with this ID already exists"})
            if not create and old_text is None:
                raise StoreError("This dataset does not exist (any more).")

            new_data = ds.to_yaml_data()
            merged = False
            if old_text is not None:
                current_sha = blob_sha(old_text.encode("utf-8"))
                theirs = Dataset.model_validate(yamlio.plain(yamlio.load(old_text))).to_yaml_data()
                if base_sha and base_sha != current_sha:
                    base_text = self.git.cat_blob(base_sha)
                    base = (
                        Dataset.model_validate(yamlio.plain(yamlio.load(base_text))).to_yaml_data()
                        if base_text
                        else {}
                    )
                    try:
                        new_data = diffing.merge3(base, theirs, new_data, prefer_mine=prefer_mine)
                    except diffing.MergeConflict as mc:
                        commits = self.git.log(path, limit=1)
                        raise Conflict(
                            ds.id,
                            diffing.diff(base, theirs),
                            [".".join(p) for p in mc.paths],
                            theirs,
                            new_data,
                            current_sha,
                            commits[0] if commits else None,
                        ) from None
                    ds = self.parse(new_data)
                    new_data = ds.to_yaml_data()
                    merged = True
                changes = diffing.diff(theirs, new_data)
                if not changes:
                    return SaveResult(ds, None, merged)
                msg = message or f"Update {ds.id}: " + ", ".join(c.label.lower() for c in changes[:6])
            else:
                msg = message or f"Add {ds.id}: {ds.title}"

            new_tags = self._add_tags(ds.content.tags)
            if new_tags:
                msg += "\n\nNew tags: " + ", ".join(new_tags)
            self._write(path, yamlio.render(new_data, old_text))
            sha = self._commit([path] + ([TAGS] if new_tags else []), msg, author)
            self.refresh()
            return SaveResult(self.datasets[ds.id], sha, merged, new_tags)

    def set_status(self, dataset_id: str, status: str, author: Person) -> SaveResult:
        data = self.datasets[dataset_id].to_yaml_data()
        data["status"] = status
        verb = "Retire" if status == "retired" else "Reactivate"
        return self.save_dataset(data, author, self.shas.get(dataset_id), message=f"{verb} {dataset_id}")

    def set_todo_done(self, dataset_id: str, index: int, done: bool, author: Person) -> SaveResult:
        data = self.datasets[dataset_id].to_yaml_data()
        todos = data.get("todos", [])
        if not 0 <= index < len(todos):
            raise StoreError("That to-do no longer exists.")
        todos[index]["done"] = done
        verb = "Tick off" if done else "Reopen"
        return self.save_dataset(data, author, self.shas.get(dataset_id), message=f"{verb} to-do in {dataset_id}")

    def restore(self, dataset_id: str, rev: str, author: Person) -> SaveResult:
        text = self.git.show(rev, self.path_of(dataset_id))
        if text is None:
            raise StoreError("That version could not be found.")
        data = Dataset.model_validate(yamlio.plain(yamlio.load(text))).to_yaml_data()
        return self.save_dataset(
            data,
            author,
            self.shas.get(dataset_id),
            prefer_mine=True,
            message=f"Restore {dataset_id} to version {rev[:7]}",
        )

    def add_person(self, data: dict, author: Person) -> Person:
        with self.lock:
            try:
                person = Person.model_validate(data)
            except ValidationError as e:
                raise StoreError("Please check the fields.", validation_errors(e)) from e
            if self.person(person.id):
                raise StoreError("This ID is already taken.", {"id": "someone already has this ID"})
            self._save_people([*self.people, person])
            self._commit([PEOPLE], f"Add person {person.id}: {person.name}", author)
            self.refresh()
            return person

    def person_for_slack(self, slack_id: str, name: str, email: str | None) -> Person:
        """The person who signed in with Slack: matched by Slack ID, then by email, else added."""
        with self.lock:
            self.refresh()
            p = next((x for x in self.people if x.slack_id == slack_id), None)
            if p:
                return p
            if email:
                p = next((x for x in self.people if x.email and x.email.lower() == email.lower()), None)
            if p:
                linked = p.model_copy(update={"slack_id": slack_id})
                self._save_people([linked if x.id == p.id else x for x in self.people])
                self._commit([PEOPLE], f"Link {p.id} to their Slack account", linked)
                self.refresh()
                return linked
            base = person_id_from_name(name)
            pid, n = base, 2
            while self.person(pid):
                pid, n = f"{base}{n}", n + 1
            new = Person(id=pid, name=name, email=email, slack_id=slack_id)
            self._save_people([*self.people, new])
            self._commit([PEOPLE], f"Add person {pid}: {name} (first Slack sign-in)", new)
            self.refresh()
            return new

    def _save_people(self, people: list[Person]) -> None:
        data = [p.model_dump(exclude_defaults=True) | {"active": p.active} for p in people]
        self._write(PEOPLE, yamlio.render(data, self._read(PEOPLE)))

    # --- projects --------------------------------------------------------
    def project_path(self, project_id: str) -> str:
        return f"{PROJECTS}/{project_id}.yaml"

    def project_text(self, project_id: str) -> str | None:
        return self._read(self.project_path(project_id))

    def datasets_of(self, project_id: str) -> list[Dataset]:
        return sorted((d for d in self.datasets.values() if d.project == project_id), key=lambda d: d.id)

    def check_project_refs(self, pr: Project) -> dict[str, str]:
        errors = {}
        ids = {p.id for p in self.people}
        if pr.leader not in ids:
            errors["leader"] = f"unknown person '{pr.leader}'"
        unknown = [m for m in pr.members if m not in ids]
        if unknown:
            errors["members"] = "unknown people: " + ", ".join(unknown)
        cl = checklist.load()
        for qid, value in pr.answers.items():
            q = cl.question(qid)
            values = value if isinstance(value, list) else [value]
            if q is None:
                errors[f"answers.{qid}"] = f"unknown question '{qid}'"
            elif isinstance(value, list) != q.multi or any(v not in q.options for v in values):
                errors[f"answers.{qid}"] = "not one of the offered answers"
        errors |= dmp.check_answers(pr.dmp, dmp.load())
        bad = [i for i in pr.items if cl.item(i) is None]
        if bad:
            errors["items"] = "unknown checklist items: " + ", ".join(bad)
        if pr.template > cl.version:
            errors["template"] = f"checklist version {pr.template} is newer than this app knows ({cl.version})"
        return errors

    def parse_project(self, data: dict) -> Project:
        try:
            pr = Project.model_validate(data)
        except ValidationError as e:
            raise StoreError("Some fields need attention.", validation_errors(e)) from e
        errors = self.check_project_refs(pr)
        if errors:
            raise StoreError("Some fields need attention.", errors)
        return pr

    def project_labeler(self, path: str) -> str:
        if path.startswith("items."):
            item = checklist.load().item(path[6:])
            return item.title if item else path[6:]
        if path.startswith("dmp."):
            q = dmp.load().question(path[4:])
            return "DMP: " + (q.short if q else path[4:])
        if path.startswith("answers."):
            q = checklist.load().question(path[8:])
            return q.label if q else path[8:]
        return diffing.label(path)

    def save_project(
        self,
        data: dict,
        author: Person,
        base_sha: str | None = None,
        create: bool = False,
        prefer_mine: bool = False,
        message: str | None = None,
    ) -> SaveResultProject:
        """Validate and commit a project (same rules as datasets: merge others' changes field by field)."""
        groups = diffing.PROJECT_GROUPS
        with self.lock:
            self._sync_step(self.git.pull)
            self.refresh()
            base_sha = checked_sha(base_sha)
            pr = self.parse_project(data)
            path = self.project_path(pr.id)
            old_text = self._read(path)
            if create and (old_text is not None or pr.id in self.datasets):
                raise StoreError("This ID is already taken.", {"id": "a project or dataset with this ID already exists"})
            if not create and old_text is None:
                raise StoreError("This project does not exist (any more).")
            new_data = pr.to_yaml_data()
            merged = False
            if old_text is not None:
                current_sha = blob_sha(old_text.encode("utf-8"))
                theirs = Project.model_validate(yamlio.plain(yamlio.load(old_text))).to_yaml_data()
                if base_sha and base_sha != current_sha:
                    base_text = self.git.cat_blob(base_sha)
                    base = Project.model_validate(yamlio.plain(yamlio.load(base_text))).to_yaml_data() if base_text else {}
                    try:
                        new_data = diffing.merge3(base, theirs, new_data, prefer_mine=prefer_mine, groups=groups)
                    except diffing.MergeConflict as mc:
                        commits = self.git.log(path, limit=1)
                        raise Conflict(
                            pr.id, diffing.diff(base, theirs, groups, self.project_labeler),
                            [".".join(p) for p in mc.paths], theirs, new_data, current_sha,
                            commits[0] if commits else None,
                        ) from None
                    pr = self.parse_project(new_data)
                    new_data = pr.to_yaml_data()
                    merged = True
                changes = diffing.diff(theirs, new_data, groups, self.project_labeler)
                if not changes:
                    return SaveResultProject(pr, None, merged)
                msg = message or f"Update project {pr.id}: " + ", ".join(c.label.lower() for c in changes[:6])
            else:
                msg = message or f"Add project {pr.id}: {pr.title}"
            self._write(path, yamlio.render(new_data, old_text))
            sha = self._commit([path], msg, author)
            self.refresh()
            return SaveResultProject(self.projects[pr.id], sha, merged)

    def set_item(self, project_id: str, item_id: str, values: dict, author: Person) -> SaveResultProject:
        """Record the state (and date, reference, links, note) of one checklist item."""
        with self.lock:
            self.refresh()
            pr = self.projects.get(project_id)
            item = checklist.load().item(item_id)
            if pr is None or item is None:
                raise StoreError("This project or checklist item does not exist.")
            data = pr.to_yaml_data()
            # Fields not in `values` keep their value; empty ones are cleared.
            entry = dict(data.get("items", {}).get(item_id, {}))
            for k in ("state", "sent", "date", "reference", "links", "note"):
                if k in values:
                    entry[k] = values[k]
            if item.link_target == "teams":  # the link is the project's Teams
                if "link" in values:
                    data["teams"] = values["link"] or None
                entry.pop("links", None)
            elif "link" in values:  # one link (scripts, old forms): replaces the first one
                rest = entry.get("links") or []
                entry["links"] = ([{"url": values["link"]}] if values["link"] else []) + rest[1:]
            if entry.get("state") == "waiting" and not entry.get("sent"):
                entry["sent"] = dt.date.today().isoformat()  # "sent" button: today, unless a date was given
            entry = {k: v for k, v in entry.items() if v not in (None, "", [])}
            for link in entry.get("links", []):
                if not link.get("label"):
                    link.pop("label", None)
            if entry.get("state", "open") == "open" and not set(entry) - {"state"}:  # nothing recorded
                data.get("items", {}).pop(item_id, None)
            else:
                data.setdefault("items", {})[item_id] = entry
            state = checklist.STATES.get(entry.get("state", "open"), "")
            state = state[:1].lower() + state[1:]
            return self.save_project(
                data, author, self.project_shas.get(project_id),
                message=f"Project {project_id}: {item.title} – {state}",
            )

    def save_dmp(self, project_id: str, answers: dict, author: Person, base_sha: str | None) -> SaveResultProject:
        """Replace the project's DMP answers (merged field by field with changes made meanwhile)."""
        pr = self.projects.get(project_id)
        if pr is None:
            raise StoreError("This project does not exist (any more).")
        data = pr.to_yaml_data()
        data["dmp"] = {k: v for k, v in answers.items() if v not in ("", None, [])}
        return self.save_project(data, author, base_sha)

    def set_datasets_project(self, dataset_ids: list[str], project_id: str | None, author: Person) -> str | None:
        """Link datasets to a project (or unlink them with None), in one commit."""
        with self.lock:
            self._sync_step(self.git.pull)
            self.refresh()
            if project_id and project_id not in self.projects:
                raise StoreError("This project does not exist (any more).")
            paths, changed = [], []
            for did in dataset_ids:
                ds = self.datasets.get(did)
                if ds is None:
                    raise StoreError(f"The dataset '{did}' does not exist (any more).")
                if ds.project == project_id:
                    continue
                data = ds.to_yaml_data()
                if project_id:
                    data["project"] = project_id
                else:
                    data.pop("project", None)
                path = self.path_of(did)
                self._write(path, yamlio.render(self.parse(data).to_yaml_data(), self._read(path)))
                paths.append(path)
                changed.append(did)
            if not paths:
                return None
            pid = project_id or self.datasets[changed[0]].project
            verb = "Link" if project_id else "Unlink"
            msg = f"{verb} {', '.join(changed)} {'to' if project_id else 'from'} project {pid}"
            sha = self._commit(paths, msg, author)
            self.refresh()
            return sha

    def upgrade_project(self, project_id: str, author: Person) -> SaveResultProject:
        data = self.projects[project_id].to_yaml_data()
        version = checklist.load().version
        data["template"] = version
        return self.save_project(data, author, self.project_shas.get(project_id),
                                 message=f"Project {project_id}: upgrade checklist to version {version}")

    def project_history(self, project_id: str) -> list[HistoryEntry]:
        return self._history(self.project_path(project_id), diffing.PROJECT_GROUPS, self.project_labeler)

    # --- history ---------------------------------------------------------
    def history(self, dataset_id: str) -> list[HistoryEntry]:
        return self._history(self.path_of(dataset_id))

    def _history(self, path: str, groups=diffing.GROUPS, labeler=diffing.label) -> list[HistoryEntry]:
        commits = self.git.log(path)
        versions = []
        for c in commits:
            text = self.git.show(c.sha, path)
            try:
                versions.append(yamlio.plain(yamlio.load(text)) if text else None)
            except Exception:  # noqa: BLE001
                versions.append(None)
        entries = []
        for i, c in enumerate(commits):
            prev = versions[i + 1] if i + 1 < len(versions) else None
            entries.append(HistoryEntry(c, diffing.diff(prev, versions[i], groups, labeler), created=prev is None))
        return entries

    def recent(self, limit: int = 60) -> list[tuple[Commit, list[str]]]:
        out = []
        for c in self.git.log(limit=limit):
            ids = [Path(f).stem for f in c.files if f.startswith((DATASETS + "/", PROJECTS + "/"))]
            out.append((c, ids))
        return out

    def last_changes(self) -> dict[str, Commit]:
        """Most recent commit per dataset (for 'recently updated' sorting)."""
        out: dict[str, Commit] = {}
        for c in self.git.log(limit=2000):
            for f in c.files:
                if f.startswith(DATASETS + "/"):
                    out.setdefault(Path(f).stem, c)
        return out


def init_data_repo(root: Path, owner: Person) -> None:
    """Create a fresh catalog data repo with vocabularies, schema and one person."""
    root.mkdir(parents=True, exist_ok=True)
    (root / DATASETS).mkdir(exist_ok=True)
    (root / DATASETS / ".gitkeep").touch()
    git = GitRepo(root, "Lab catalog", "catalog@lab.local")
    if not git.is_repo():
        git.run("init", "-q", "-b", "main")
    files = {
        PEOPLE: yamlio.render([owner.model_dump(exclude_defaults=True) | {"active": True}]),
        TAGS: yamlio.render(["attention", "memory", "mind-wandering", "pilot", "resting-state"]),
        MODALITIES: yamlio.render([{"id": i, "label": label} for i, label in DEFAULT_MODALITIES]),
        SCHEMA: json.dumps(Dataset.model_json_schema(), indent=2) + "\n",
        "README.md": README,
        SITE: SITE_TEMPLATE,
    }
    for rel, text in files.items():
        p = root / rel
        if not p.exists():
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text, encoding="utf-8")
    if git.head() is None:
        email = owner.email or f"{owner.id}@users.noreply.lab"
        git.commit(["."], "Initialise lab dataset catalog", owner.name, email)


SITE_TEMPLATE = """\
# Who this catalog belongs to: shown in the header, footer, About page and AI skill.
name: Our research group
catalog_title: Lab datasets
# short_name: CogNeuro
# department: Department of …
# institution: …
# website: https://…
# contact: <person id>          # catalog maintainer
# logo: branding/logo.png       # relative to this repo
# favicon: branding/favicon.png
# about: |
#   A few sentences about the group.
# methods: [EEG, fMRI]
"""

README = """\
# Lab dataset catalog

One YAML file per dataset in `datasets/` (file name = dataset id). Most people edit
through the web app; if you edit by hand, check your file with `labcat validate`.

- `people.yaml`: lab members and alumni; datasets refer to people by `id`.
- `vocab/tags.yaml`, `vocab/modalities.yaml`: controlled vocabularies.
- `schema/dataset.schema.json`: generated from the app (`labcat schema`).
"""
