"""The web app: catalog, dataset pages, wizard / editor, history, people."""

from __future__ import annotations

import base64
import csv
import datetime as dt
import io
import json
import logging
import re
import secrets
import threading
import time
from pathlib import Path
from urllib.parse import quote, unquote, urlsplit

from fastapi import FastAPI, Form, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.datastructures import FormData
from starlette.middleware.sessions import SessionMiddleware
from markdown_it import MarkdownIt
from markupsafe import Markup

from . import auth, checklist, completeness, dmp, doi, forms, skill, yamlio
from .config import Settings, load_settings
from .gitrepo import SANDBOX_EMAIL, GitError, GitRepo, same_remote
from .models import ID_PATTERN, LOCATION_KINDS, SHARING, STATUSES, Dataset, Person, Project, slack_channel_url
from .store import Catalog, Conflict, StoreError

log = logging.getLogger(__name__)
HERE = Path(__file__).parent
STOPWORDS = set("a an and the of in on for with to from by at as is are during study data dataset".split())

md = MarkdownIt("commonmark", {"html": False, "linkify": False, "breaks": True})


def slugify(text: str, max_words: int = 4) -> str:
    words = re.findall(r"[a-z0-9]+", text.lower().replace("æ", "ae").replace("ø", "o").replace("å", "a"))
    keep = [w for w in words if w not in STOPWORDS] or words
    return "-".join(keep[:max_words])


def fill_id(data: dict, year: str | None) -> None:
    """New datasets without an ID get one from the year and title."""
    if not data.get("id") and data.get("title"):
        data["id"] = f"{year or dt.date.today().year}-{slugify(data['title'])}"


def time_ago(iso: str) -> str:
    then = dt.datetime.fromisoformat(iso)
    secs = (dt.datetime.now(then.tzinfo) - then).total_seconds()
    for unit, n in (("year", 31536000), ("month", 2592000), ("day", 86400), ("hour", 3600), ("minute", 60)):
        if secs >= n:
            k = int(secs // n)
            return f"{k} {unit}{'s' if k > 1 else ''} ago"
    return "just now"


async def read_form(request: Request) -> FormData:
    """The submitted form fields.

    The browser packs them into one `_enc` field (base64url of a JSON list of
    [name, value] pairs), so that the firewall in front of the app doesn't block
    free text that happens to look like SQL, shell commands or HTML. Plain forms
    (tests, scripts, browsers without JavaScript) still work.
    """
    form = await request.form()
    packed = form.get("_enc")
    return FormData(unpack(packed)) if isinstance(packed, str) else form


def web_url(text: str) -> str:
    """A typed address, with https:// added to www.…"""
    text = text.strip()
    return "https://" + text if text.lower().startswith("www.") else text


def item_error(path: str, problem: str) -> str:
    """A problem with a checklist item field, in words (path e.g. items.protocol.links.0.url)."""
    parts = path.split(".")
    if "links" in parts:
        if parts[-1] == "links":
            return "at most 20 links per item"
        if parts[-1] == "url":
            return "a link must be a web address starting with https:// (copy it from the browser's address bar)"
    if parts[-1] in ("date", "sent"):
        return "dates must be given as day, month and year"
    return f"{parts[-1]}: {problem}"


def read_query(request: Request) -> dict[str, str]:
    """Query parameters of the lookups, packed like forms (see `read_form`)."""
    packed = request.query_params.get("_enc")
    return dict(unpack(packed)) if packed is not None else dict(request.query_params)


def unpack(packed: str) -> list[tuple[str, str]]:
    try:
        pairs = json.loads(base64.urlsafe_b64decode(packed + "=" * (-len(packed) % 4)))
        return [(str(k), str(v)) for k, v in pairs]
    except (ValueError, TypeError) as e:
        raise HTTPException(400, "The form data could not be read.") from e


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or load_settings()
    log.info("settings: %s", ", ".join(f"{k}={v if v is not None else '(not set)'}" for k, v in settings.env_report))
    committer_email = SANDBOX_EMAIL if settings.sandbox else settings.committer_email
    git = GitRepo(settings.data_dir, settings.committer_name, committer_email, settings.git_token)
    if settings.data_remote and git.is_repo() and not same_remote(git.remote_url(), settings.data_remote):
        # e.g. an empty catalog from `labcat init`, or a checkout swapped in from another slot
        old = git.move_aside()
        log.warning("%s is not a checkout of LABCAT_DATA_REMOTE; moved it to %s", settings.data_dir, old)
    if not git.is_repo():
        if not settings.data_remote:
            raise SystemExit(
                f"No catalog data repo at {settings.data_dir}. Create one with: labcat init, "
                "or set LABCAT_DATA_REMOTE to clone it"
            )
        log.info("cloning the catalog data repo into %s", settings.data_dir)
        try:
            git.clone(settings.data_remote)
        except GitError as e:
            raise SystemExit(f"Could not clone the catalog data repo: {e}") from None
    cat = Catalog(settings.data_dir, git, sandbox=settings.sandbox)
    # A slot swap moves the checkout along: staging may bring test edits, production unpushed real ones.
    if git.has_remote():
        if settings.sandbox:
            cat.sync()
        else:
            try:
                if n := git.drop_sandbox_commits():
                    log.warning("dropped %d unpushed sandbox commit(s) from the data repo", n)
            except GitError as e:
                log.error("could not check the data repo for sandbox commits: %s", e)
    cat.refresh()

    app = FastAPI(title="labcat", docs_url=None, redoc_url=None)
    app.state.cat = cat
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    templates = Jinja2Templates(directory=HERE / "templates")
    env = templates.env

    def static_url(name: str) -> str:
        """Link to a static file with its modification time, so browsers fetch new versions."""
        return f"/static/{name}?v={int((HERE / 'static' / name).stat().st_mtime)}"

    env.globals.update(
        static_url=static_url,
        STATUSES=STATUSES,
        SHARING=SHARING,
        LOCATION_KINDS=LOCATION_KINDS,
        get=forms.get,
        slack_channel_url=slack_channel_url,
        cat=cat,
        checklist=checklist,
        today=dt.date.today,
    )
    env.filters["markdown"] = lambda s: Markup(md.render(s or ""))
    env.filters["ago"] = time_ago
    env.filters["date"] = lambda iso: dt.datetime.fromisoformat(iso).strftime("%-d %b %Y, %H:%M")
    env.filters["tojson_attr"] = lambda v: json.dumps(v, ensure_ascii=False)
    env.filters["help"] = lambda text: checklist.help_html(text, lambda name: static_url(f"help/{name}"))
    env.filters["day"] = lambda d: d.strftime("%-d %b %Y") if d else ""

    def current_user(request: Request) -> Person | None:
        """The signed-in person (or LABCAT_USER when Slack login is off)."""
        if settings.auth_enabled:
            return cat.person(request.session.get("user"))
        p = cat.person(settings.user)
        if p is None:
            raise HTTPException(500, f"User '{settings.user}' is not in people.yaml")
        return p

    def is_admin(request: Request) -> bool:
        user = current_user(request)
        return bool(user and user.id in settings.admins)

    def require_admin(request: Request) -> None:
        if not is_admin(request):
            raise HTTPException(403, "Only admins can open this page.")

    def render(request: Request, name: str, status_code: int = 200, **ctx) -> HTMLResponse:
        flash = request.cookies.get("flash")
        resp = templates.TemplateResponse(
            request,
            name,
            {
                "user": current_user(request),
                "auth_enabled": settings.auth_enabled,
                "sync_error": cat.sync_error,
                "sandbox": settings.sandbox,
                "is_admin": is_admin(request),
                "user_picture": request.session.get("picture") if settings.auth_enabled else None,
                "flash": unquote(flash) if flash else None,
                "open_todo_count": sum(len(d.open_todos) for d in cat.datasets.values() if d.status != "retired")
                + sum(len(st.todo_now) for _, st in active_projects()),
                **ctx,
            },
            status_code=status_code,
        )
        if flash:
            resp.delete_cookie("flash")
        return resp

    def redirect(url: str, flash: str | None = None) -> RedirectResponse:
        resp = RedirectResponse(url, status_code=303)
        if flash:
            resp.set_cookie("flash", quote(flash), max_age=30)
        return resp

    def project_status(pr: Project) -> checklist.ProjectStatus:
        return checklist.evaluate(checklist.load(), pr)

    env.globals["project_status"] = project_status
    env.globals["dmp_progress"] = lambda pr: dmp.progress(pr)
    env.globals["dmp_suggestion"] = dmp.suggestion

    def get_ds(dataset_id: str) -> Dataset:
        ds = cat.datasets.get(dataset_id)
        if ds is None:
            raise HTTPException(404, "No such dataset")
        return ds

    @app.get("/brand/{kind}")
    def brand(kind: str):
        rel = {"logo": cat.site.logo, "favicon": cat.site.favicon or cat.site.logo}.get(kind)
        if not rel:
            raise HTTPException(404)
        path = (settings.data_dir / rel).resolve()
        if not path.is_file() or settings.data_dir not in path.parents:
            raise HTTPException(404)
        return FileResponse(path, headers={"Cache-Control": "max-age=3600"})

    @app.get("/about", response_class=HTMLResponse)
    def about(request: Request):
        statuses = sorted({d.status for d in cat.datasets.values()})
        remote = cat.git.remote_url()
        data_repo = remote.removesuffix(".git") if remote and remote.startswith("https://") else None
        return render(request, "about.html", n_datasets=len(cat.datasets), statuses=statuses, data_repo=data_repo)

    @app.middleware("http")
    async def refresh_catalog(request: Request, call_next):
        if not request.url.path.startswith("/static"):
            cat.refresh()
        return await call_next(request)

    allowed_origin = urlsplit(settings.base_url).netloc.lower() if settings.base_url else None

    @app.middleware("http")
    async def same_origin_posts(request: Request, call_next):
        """Refuse changes sent from other sites (cross-site request forgery).

        Browsers send an Origin header with every POST; it must name this app. Requests without
        one (scripts, tests) are let through: the session cookie is SameSite=Lax anyway.
        """
        if request.method not in ("GET", "HEAD", "OPTIONS"):
            origin = request.headers.get("origin")
            if origin is not None:
                host = urlsplit(origin).netloc.lower() if origin != "null" else ""
                own = allowed_origin or request.headers.get("host", "").lower()
                if host != own:
                    log.warning("refused %s %s from origin %s", request.method, request.url.path, origin)
                    return PlainTextResponse("This request came from another website and was refused.", status_code=403)
        return await call_next(request)

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        resp = await call_next(request)
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        resp.headers.setdefault("Content-Security-Policy", "frame-ancestors 'none'; object-src 'none'; base-uri 'self'; form-action 'self'")
        return resp

    if settings.auth_enabled:

        @app.middleware("http")
        async def require_login(request: Request, call_next):
            if not auth.is_public(request.url.path) and not cat.person(request.session.get("user")):
                return auth.login_required_response(request)
            return await call_next(request)

    # Added last, so it runs first: the login check above needs the session.
    secret_key = settings.secret_key or secrets.token_urlsafe(32)
    if settings.auth_enabled and not settings.secret_key:
        log.warning("LABCAT_SECRET_KEY is not set; everyone has to sign in again after a restart.")
    app.add_middleware(
        SessionMiddleware,
        secret_key=secret_key,
        session_cookie="labcat_session",
        max_age=30 * 24 * 3600,
        same_site="lax",
        https_only=bool(settings.base_url and settings.base_url.startswith("https")),
    )
    app.include_router(auth.make_router(settings, cat, render, redirect))

    if git.has_remote() and settings.pull_interval > 0:

        def pull_loop():
            while True:
                time.sleep(settings.pull_interval)
                try:
                    cat.sync()
                except Exception as e:  # noqa: BLE001
                    log.error("background sync failed: %s", e)

        threading.Thread(target=pull_loop, daemon=True).start()

    # --- catalog ---------------------------------------------------------
    def index_entry(ds: Dataset, last) -> dict:
        return {
            "id": ds.id,
            "title": ds.title,
            "summary": ds.summary or "",
            "status": ds.status,
            "year": ds.year,
            "contact": ds.contact,
            "contactName": cat.person_name(ds.contact),
            "people": " ".join(cat.person_name(p) for p in [ds.contact, *ds.contributors]),
            "peopleIds": list(dict.fromkeys([ds.contact, *ds.contributors])),
            "modalities": ds.content.modalities,
            "modalityLabels": " ".join(cat.modality_label(m) for m in ds.content.modalities),
            "tags": ds.content.tags,
            "n": ds.content.n_participants,
            "paradigm": ds.content.paradigm or "",
            "population": ds.content.population or "",
            "sharing": ds.legal.sharing,
            "channel": ds.slack.channel or "",
            "locations": sorted({loc.kind for loc in ds.locations}),
            "hasBackup": any(loc.is_backup for loc in ds.locations),
            "outputs": len(ds.outputs.publications) + len(ds.outputs.preprints),
            "score": completeness.score(ds),
            "todos": len(ds.open_todos),
            "updated": last.date if last else None,
        }

    def active_projects() -> list[tuple[Project, checklist.ProjectStatus]]:
        out = []
        for pr in sorted(cat.projects.values(), key=lambda p: p.id, reverse=True):
            if not pr.retired:
                out.append((pr, project_status(pr)))
        return out

    def is_member(pr: Project, pid: str) -> bool:
        return pid == pr.leader or pid in pr.members

    @app.get("/", response_class=HTMLResponse)
    def home(request: Request):
        if request.query_params:  # old links to the dataset catalog, e.g. /?tag=pilot
            return RedirectResponse(f"/datasets?{request.url.query}", status_code=301)
        user = current_user(request)
        projects_all = active_projects()
        mine = [(pr, st) for pr, st in projects_all if user and is_member(pr, user.id)]
        my_ds = [d for d in cat.datasets.values() if d.status != "retired" and user and user.id in (d.contact, *d.contributors)]
        my_ds.sort(key=lambda d: d.id, reverse=True)
        # to-dos: next steps in my projects, and dataset to-dos assigned to me
        project_todos = sorted(((pr, s) for pr, st in mine for s in st.todo_now), key=lambda x: checklist.todo_key(x[1]))
        ds_todos = [(d, i, t) for d in cat.datasets.values() if d.status != "retired"
                    for i, t in enumerate(d.todos) if not t.done and user and t.assignee == user.id]
        ids = {pr.id for pr, _ in mine} | {d.id for d in my_ds}
        recent = cat.recent(150)
        mine_recent = [(c, x) for c, x in recent if set(x) & ids][:8] or recent[:8]
        return render(request, "home.html", mine=mine, projects_all=projects_all, my_ds=my_ds,
                      project_todos=project_todos, ds_todos=ds_todos, recent=mine_recent,
                      own_recent=bool([1 for c, x in recent if set(x) & ids]))

    @app.get("/datasets", response_class=HTMLResponse)
    def datasets_page(request: Request):
        last = cat.last_changes()
        index = [index_entry(ds, last.get(ds.id)) for ds in cat.datasets.values()]
        meta = {
            "statuses": STATUSES,
            "sharing": SHARING,
            "modalities": {m.id: m.label for m in cat.modalities},
            "people": {p.id: p.name for p in cat.people},
            "locationKinds": LOCATION_KINDS,
        }
        return render(request, "catalog.html", index=index, meta=meta)

    @app.get("/search", response_class=HTMLResponse)
    def search(request: Request, q: str = ""):
        words = [w for w in re.findall(r"\w+", q.lower()) if w]

        def hit(text: str) -> bool:
            text = text.lower()
            return bool(words) and all(w in text for w in words)

        projects = [pr for pr in cat.projects.values() if hit(" ".join([
            pr.id, pr.title, pr.summary or "", pr.notes or "", *[cat.person_name(m) for m in [pr.leader, *pr.members]]]))]
        datasets = [d for d in cat.datasets.values() if hit(" ".join([
            d.id, d.title, d.summary or "", d.content.paradigm or "", d.content.population or "", " ".join(d.content.tags),
            " ".join(cat.modality_label(m) for m in d.content.modalities),
            *[cat.person_name(x) for x in [d.contact, *d.contributors]]]))]
        projects.sort(key=lambda p: p.id, reverse=True)
        datasets.sort(key=lambda d: d.id, reverse=True)
        return render(request, "search.html", q=q, projects=projects, datasets=datasets)

    # --- dataset pages ---------------------------------------------------
    @app.get("/d/{dataset_id}.yaml")
    def dataset_yaml(dataset_id: str):
        get_ds(dataset_id)
        return PlainTextResponse(
            cat.file_text(dataset_id) or "",
            media_type="text/yaml",
            headers={"Content-Disposition": f'attachment; filename="{dataset_id}.yaml"'},
        )

    @app.get("/d/{dataset_id}", response_class=HTMLResponse)
    def dataset_page(request: Request, dataset_id: str):
        ds = get_ds(dataset_id)
        hist = cat.git.log(cat.path_of(ds.id), limit=1)
        related_back = [d for d in cat.datasets.values() if ds.id in d.outputs.related_datasets]
        pr = cat.projects.get(ds.project or "")
        return render(
            request,
            "dataset.html",
            ds=ds,
            checks=completeness.checks(ds),
            score=completeness.score(ds),
            last=hist[0] if hist else None,
            related_back=related_back,
            dmp_mismatch=dmp.mismatches(pr, ds) if pr else {},
            dmp_ctx=dmp.dataset_context(pr, project_status(pr)) if pr else {},
            ctx_project=pr,
        )

    @app.get("/d/{dataset_id}/history", response_class=HTMLResponse)
    def history(request: Request, dataset_id: str):
        ds = get_ds(dataset_id)
        return render(request, "history.html", ds=ds, entries=cat.history(dataset_id))

    @app.post("/d/{dataset_id}/restore/{rev}")
    def restore(request: Request, dataset_id: str, rev: str):
        get_ds(dataset_id)
        if not re.fullmatch(r"[0-9a-f]{7,40}", rev):
            raise HTTPException(400)
        cat.restore(dataset_id, rev, current_user(request))
        return redirect(f"/d/{dataset_id}", f"Restored the version from {rev[:7]}. The old state is kept in the history.")

    @app.post("/d/{dataset_id}/status")
    def change_status(request: Request, dataset_id: str, status: str = Form(...)):
        get_ds(dataset_id)
        if status not in STATUSES:
            raise HTTPException(400)
        cat.set_status(dataset_id, status, current_user(request))
        msg = "Dataset retired. It is hidden from the catalog but kept, with its history." if status == "retired" else "Dataset is active again."
        return redirect(f"/d/{dataset_id}", msg)

    @app.post("/d/{dataset_id}/todos/{index}")
    def toggle_todo(request: Request, dataset_id: str, index: int, done: bool = Form(False)):
        if not 0 <= index < len(get_ds(dataset_id).todos):
            raise HTTPException(404)
        cat.set_todo_done(dataset_id, index, done, current_user(request))
        if request.headers.get("x-requested-with") == "fetch":
            return JSONResponse({"done": done})
        return redirect(f"/d/{dataset_id}#todos", "To-do ticked off." if done else "To-do reopened.")

    @app.get("/todos", response_class=HTMLResponse)
    def todos(request: Request, person: str = "", done: bool = False):
        groups = []
        for ds in sorted(cat.datasets.values(), key=lambda d: d.id, reverse=True):
            if ds.status == "retired":
                continue
            items = [
                (i, t)
                for i, t in enumerate(ds.todos)
                if (done or not t.done)
                and (not person or (t.assignee or "") == (person if person != "nobody" else ""))
            ]
            if items:
                groups.append((ds, items))
        # projects: what is to do now in every project (for a person: the projects they are in)
        project_groups = [(pr, st) for pr, st in active_projects() if st.todo_now
                          and (not person or (person != "nobody" and is_member(pr, person)))]
        counts: dict[str, int] = {}
        for ds in cat.datasets.values():
            if ds.status != "retired":
                for t in ds.open_todos:
                    key = t.assignee or "nobody"
                    counts[key] = counts.get(key, 0) + 1
        for pr, st in active_projects():
            for pid in {pr.leader, *pr.members}:
                counts[pid] = counts.get(pid, 0) + len(st.todo_now)
        counts = {k: v for k, v in counts.items() if v}
        return render(request, "todos.html", groups=groups, project_groups=project_groups, person=person,
                      show_done=done, assignees=counts,
                      total=sum(len(d.open_todos) for d in cat.datasets.values() if d.status != "retired")
                      + sum(len(st.todo_now) for _, st in active_projects()))

    # --- editing ---------------------------------------------------------
    def form_page(request, mode, values, errors=None, message=None, base_sha=None, status_code=200, ds=None):
        pr = cat.projects.get(values.get("project") or "")
        return render(
            request,
            "edit.html",
            status_code=status_code,
            mode=mode,
            v=values,
            errors=errors or {},
            message=message,
            base_sha=base_sha,
            ds=ds,
            this_year=dt.date.today().year,
            id_pattern=ID_PATTERN,
            pctx=dmp.dataset_context(pr, project_status(pr)) if pr else {},
            ctx_project=pr,
        )

    @app.get("/d/{dataset_id}/edit", response_class=HTMLResponse)
    def edit_page(request: Request, dataset_id: str):
        ds = get_ds(dataset_id)
        return form_page(request, "edit", ds.model_dump(mode="json"), base_sha=cat.shas.get(dataset_id), ds=ds)

    @app.post("/d/{dataset_id}/edit", response_class=HTMLResponse)
    async def edit_save(request: Request, dataset_id: str):
        ds = get_ds(dataset_id)
        form = await read_form(request)
        return save_edit(request, ds, list(form.multi_items()))

    def save_edit(request: Request, ds: Dataset, items: list[tuple[str, str]]):
        """Save the edit form's fields (also used for drafts loaded on the import page)."""
        dataset_id = ds.id
        data = forms.parse_dataset_form(items)
        data["id"] = dataset_id
        fields = dict(items)
        base_sha = fields.get("_base_sha") or None
        prefer_mine = fields.get("_resolve") == "mine"
        try:
            res = cat.save_dataset(data, current_user(request), base_sha=base_sha, prefer_mine=prefer_mine)
        except StoreError as e:
            return form_page(request, "edit", data, e.errors, str(e), base_sha, 422, ds=ds)
        except Conflict as c:
            return render(request, "conflict.html", status_code=409, c=c, ds=ds, items=items)
        if res.commit is None:
            return redirect(f"/d/{dataset_id}", "Nothing changed.")
        msg = "Saved."
        if res.merged:
            msg = "Saved. Someone else edited this dataset meanwhile; their changes were kept."
        if res.new_tags:
            msg += " New tags added to the list: " + ", ".join(res.new_tags) + "."
        return redirect(f"/d/{dataset_id}", msg)

    # --- creating --------------------------------------------------------
    @app.get("/new", response_class=HTMLResponse)
    def new_chooser(request: Request):
        return render(request, "new.html")

    @app.get("/new/wizard", response_class=HTMLResponse)
    def new_wizard(request: Request, project: str = ""):
        values = {"contact": settings.user, "status": "planned"}
        pr = cat.projects.get(project)
        if pr:  # a new dataset for this project: who and when come from the project
            values |= {"project": pr.id, "contact": pr.leader, "contributors": [m for m in pr.members if m != pr.leader],
                       "slack": {"channel": pr.slack.channels[0] if pr.slack.channels else None},
                       "collected": {"start": pr.period.start, "end": pr.period.end}}
            if pr.teams:  # proposed: the project's Teams as storage location (can be edited or removed)
                values["locations"] = [{"kind": "teams", "url": pr.teams, "note": "Project Teams"}]
        return form_page(request, "wizard", values)

    @app.get("/new/quick", response_class=HTMLResponse)
    def new_quick(request: Request):
        return form_page(request, "quick", {"contact": settings.user, "status": "planned"})

    @app.post("/new", response_class=HTMLResponse)
    async def create(request: Request):
        form = await read_form(request)
        mode = form.get("_mode") if form.get("_mode") in ("wizard", "quick") else "wizard"
        data = forms.parse_dataset_form(list(form.multi_items()))
        fill_id(data, form.get("_year"))
        try:
            res = cat.save_dataset(data, current_user(request), create=True)
        except StoreError as e:
            return form_page(request, mode, data, e.errors, str(e), status_code=422)
        msg = "Dataset created."
        if completeness.score(res.dataset) < 100:
            msg += " You can fill in the rest any time with “Edit”."
        return redirect(f"/d/{res.dataset.id}", msg)

    @app.get("/new/import", response_class=HTMLResponse)
    def new_import(request: Request):
        return render(request, "import.html", text="", result=None)

    def check_yaml(text: str) -> dict:
        """Parse and validate YAML text; returns a result dict for the template."""
        try:
            data = yamlio.plain(yamlio.load(text))
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "message": "This is not valid YAML.", "errors": {"yaml": str(e).splitlines()[0]}}
        if not isinstance(data, dict):
            return {"ok": False, "message": "The YAML should describe one dataset (a mapping with id, title, …).", "errors": {}}
        if "labcat_draft" in data:
            return check_draft(data)
        return check_data(data)

    def check_draft(draft: dict) -> dict:
        """A draft downloaded from the dataset form: its fields as they would have been submitted."""
        fields = draft.get("fields")
        if not (isinstance(fields, list) and all(isinstance(f, list) and len(f) == 2 for f in fields)):
            return {"ok": False, "message": "This draft file is damaged: its fields can't be read.", "errors": {}}
        items = [(str(k), "" if v is None else str(v)) for k, v in fields]
        data = forms.parse_dataset_form(items)
        edit_of = draft.get("dataset") or None
        if edit_of:
            if edit_of not in cat.datasets:
                return {"ok": False, "message": f"The dataset this draft was made for ({edit_of}) doesn't exist.", "errors": {}}
            data["id"] = edit_of
        else:
            fill_id(data, dict(items).get("_year"))
        return check_data(data, edit_of=edit_of, items=items)

    def check_data(data: dict, edit_of: str | None = None, items: list | None = None) -> dict:
        try:
            ds = cat.parse(data)
        except StoreError as e:
            return {"ok": False, "message": str(e), "errors": e.errors, "data": data}
        if ds.id in cat.datasets and not edit_of:
            return {"ok": False, "message": "A dataset with this ID already exists.", "errors": {"id": ds.id}, "data": data}
        new_tags = [t for t in ds.content.tags if t not in cat.tags]
        return {"ok": True, "ds": ds, "new_tags": new_tags, "score": completeness.score(ds), "edit_of": edit_of, "items": items}

    @app.post("/new/import/check", response_class=HTMLResponse)
    async def import_check(request: Request):
        form = await read_form(request)
        text = await _yaml_text(form)
        return templates.TemplateResponse(request, "_import_result.html", {"result": check_yaml(text), "text": text})

    @app.post("/new/import", response_class=HTMLResponse)
    async def import_create(request: Request):
        form = await read_form(request)
        text = await _yaml_text(form)
        result = check_yaml(text)
        if not result["ok"]:
            return render(request, "import.html", status_code=422, text=text, result=result)
        if result["edit_of"]:
            return save_edit(request, get_ds(result["edit_of"]), result["items"])
        res = cat.save_dataset(result["ds"].to_yaml_data(), current_user(request), create=True)
        return redirect(f"/d/{res.dataset.id}", "Dataset imported.")

    MAX_IMPORT = 1_000_000  # bytes; a dataset file is a few kB

    async def _yaml_text(form) -> str:
        upload = form.get("file")
        if upload is not None and hasattr(upload, "read"):
            content = await upload.read(MAX_IMPORT + 1)
            if len(content) > MAX_IMPORT:
                raise HTTPException(413, "This file is too large for a dataset description.")
            if content:
                return content.decode("utf-8", errors="replace")
        text = str(form.get("yaml") or "")
        if len(text) > MAX_IMPORT:
            raise HTTPException(413, "This text is too large for a dataset description.")
        return text

    # --- projects --------------------------------------------------------
    PROJECT_VIEWS = ("overview", "todo", "checklist", "documents", "datasets")

    def get_project(project_id: str) -> Project:
        pr = cat.projects.get(project_id)
        if pr is None:
            raise HTTPException(404, "No such project")
        return pr

    @app.get("/projects", response_class=HTMLResponse)
    def projects(request: Request, show: str = ""):
        rows = []
        for pr in sorted(cat.projects.values(), key=lambda p: p.id, reverse=True):
            if pr.retired and show != "all":
                continue
            rows.append((pr, project_status(pr)))
        return render(request, "projects.html", rows=rows, show=show,
                      n_retired=sum(p.retired for p in cat.projects.values()))

    def project_form(request, mode, values, errors=None, message=None, base_sha=None, status_code=200, pr=None):
        return render(request, "project_form.html", status_code=status_code, mode=mode, v=values,
                      errors=errors or {}, message=message, base_sha=base_sha, pr=pr,
                      cl=checklist.load(), this_year=dt.date.today().year)

    @app.get("/projects/new", response_class=HTMLResponse)
    def project_new(request: Request):
        user = current_user(request)
        return project_form(request, "new", {"leader": user.id, "members": [user.id]})

    @app.post("/projects/new", response_class=HTMLResponse)
    async def project_create(request: Request):
        form = await read_form(request)
        data = forms.parse_project_form(list(form.multi_items()))
        fill_id(data, form.get("_year"))
        data["template"] = checklist.load().version
        try:
            res = cat.save_project(data, current_user(request), create=True)
        except StoreError as e:
            return project_form(request, "new", data, e.errors, str(e), status_code=422)
        return redirect(f"/p/{res.project.id}", "Project created. The overview shows the next step.")

    def item_sequence(st: checklist.ProjectStatus, item_id: str, frm: str) -> tuple[str, list]:
        """The list an item page steps through (To do, or the whole checklist) and which one it is."""
        todo = st.todo_now
        if frm != "checklist" and any(s.id == item_id for s in todo):
            return "todo", todo
        return "checklist", st.checklist_order()

    @app.get("/p/{project_id}/item/{item_id}", response_class=HTMLResponse)
    def project_item_page(request: Request, project_id: str, item_id: str, frm: str = Query("todo", alias="from")):
        pr = get_project(project_id)
        st = project_status(pr)
        s = st.by_id(item_id)
        if s is None:
            raise HTTPException(404, "No such checklist item in this project")
        frm, seq = item_sequence(st, item_id, frm)
        ids = [x.id for x in seq]
        i = ids.index(item_id) if item_id in ids else None
        prev_id = ids[i - 1] if i else None
        next_id = ids[i + 1] if i is not None and i + 1 < len(ids) else None
        return render(request, "item.html", pr=pr, st=st, s=s, cl=checklist.load(), frm=frm, pos=i, total=len(ids),
                      prev=st.by_id(prev_id) if prev_id else None, nxt=st.by_id(next_id) if next_id else None,
                      emails=email_drafts(request, pr), datasets=cat.datasets_of(pr.id))

    @app.get("/p/{project_id}.yaml")
    def project_yaml(project_id: str):
        get_project(project_id)
        return PlainTextResponse(cat.project_text(project_id) or "", media_type="text/yaml",
                                 headers={"Content-Disposition": f'attachment; filename="{project_id}.yaml"'})

    @app.get("/p/{project_id}", response_class=HTMLResponse)
    def project_page(request: Request, project_id: str, view: str = "overview", phase: str | None = None):
        pr = get_project(project_id)
        view = {"guide": "todo"}.get(view, view)  # old links
        view = view if view in PROJECT_VIEWS else "overview"
        hist = cat.git.log(cat.project_path(pr.id), limit=1)
        st = project_status(pr)
        phase = phase if phase in (*checklist.PHASES, "all") else st.current_phase
        return render(request, "project.html", pr=pr, st=st, view=view, phase=phase, cl=checklist.load(),
                      datasets=cat.datasets_of(pr.id), last=hist[0] if hist else None,
                      emails=email_drafts(request, pr))

    def email_drafts(request: Request, pr: Project) -> dict:
        """Filled-in email drafts per item that has one: {item_id: {lang: draft}}."""
        cl = checklist.load()
        user = current_user(request)
        base = str(request.base_url).rstrip("/")
        out = {}
        for item in cl.items:
            if not item.email:
                continue
            out[item.id] = {}
            for lang in ("en", "no"):
                period = " – ".join(x for x in (pr.period.start, pr.period.end) if x) or "–"
                values = {
                    "title": pr.title,
                    "leader": cat.person_name(pr.leader),
                    "members": ", ".join(cat.person_name(m) for m in pr.members if m != pr.leader) or "–",
                    "period": period,
                    "route": cl.routes.get(checklist.route_of(pr.answers) or "", {}).get(lang, ""),
                    "summary": pr.summary or "",
                    "export_url": f"{base}/p/{pr.id}/export?lang={lang}",
                    "me": user.name if user else "",
                    "institute_leader": cat.site.institute_leader or ("instituttleder" if lang == "no" else "head of department"),
                    "to": cat.site.institute_leader_email or "",
                }
                out[item.id][lang] = checklist.render_email(cl, item.email, lang, values, pr)
        return out

    @app.get("/p/{project_id}/edit", response_class=HTMLResponse)
    def project_edit(request: Request, project_id: str):
        pr = get_project(project_id)
        return project_form(request, "edit", pr.model_dump(mode="json"), base_sha=cat.project_shas.get(pr.id), pr=pr)

    @app.post("/p/{project_id}/edit", response_class=HTMLResponse)
    async def project_edit_save(request: Request, project_id: str):
        pr = get_project(project_id)
        form = await read_form(request)
        items = list(form.multi_items())
        data = forms.parse_project_form(items)
        current = pr.to_yaml_data()
        for keep in ("items", "template", "retired"):
            if keep in current:
                data[keep] = current[keep]
        data["id"] = pr.id
        fields = dict(items)
        only_answers = fields.get("_part") == "answers"
        if only_answers:  # the start questions in the guide: keep everything else
            data = current | {"answers": data.get("answers", {})}
        try:
            res = cat.save_project(data, current_user(request), base_sha=fields.get("_base_sha") or None,
                                   prefer_mine=fields.get("_resolve") == "mine")
        except StoreError as e:
            if only_answers:
                return redirect(f"/p/{pr.id}", str(e) + " " + "; ".join(e.errors.values()))
            return project_form(request, "edit", data, e.errors, str(e), fields.get("_base_sha"), 422, pr=pr)
        except Conflict:
            return redirect(f"/p/{pr.id}", "Someone changed the same fields meanwhile. Please check and try again.")
        if res.commit is None:
            return redirect(f"/p/{pr.id}", "Nothing changed.")
        return redirect(f"/p/{pr.id}", "Saved." + (" Someone else edited this project meanwhile; their changes were kept." if res.merged else ""))

    @app.post("/p/{project_id}/items/{item_id}")
    async def project_item(request: Request, project_id: str, item_id: str):
        pr = get_project(project_id)
        form = await read_form(request)
        values: dict = {k: v.strip() for k, v in form.items() if k in ("state", "sent", "date", "reference", "link", "note")}
        if "link_url" in form:  # the item's links: pairs of link_url and link_label
            urls, labels = form.getlist("link_url"), form.getlist("link_label")
            values["links"] = [{"url": web_url(u), "label": (labels[i] if i < len(labels) else "").strip()}
                               for i, u in enumerate(urls) if u.strip()]
        if "link" in values:
            values["link"] = web_url(values["link"])
        if "state" in values and values["state"] not in checklist.STATES:
            raise HTTPException(400)
        if form.get("_accept"):  # confirm the suggested answer
            st = project_status(pr).by_id(item_id)
            if st is None or st.suggestion is None:
                raise HTTPException(400)
            values["state"] = st.suggestion.state
            if not values.get("note"):
                values["note"] = st.suggestion.reason
        view = form.get("_view") if form.get("_view") in ("todo", "checklist", "documents", "item") else "todo"
        if view == "item":  # on an item page: stay there, or go on to the next one
            frm = form.get("_from") if form.get("_from") in ("todo", "checklist") else "todo"
            nxt = form.get("_next") if form.get("_go") == "next" else None
            target = nxt if nxt and checklist.load().item(nxt) else item_id
            back = f"/p/{pr.id}/item/{target}" + ("?from=checklist" if frm == "checklist" else "")
        else:
            phase = form.get("_phase")
            phase = f"&phase={phase}" if view == "checklist" and phase in (*checklist.PHASES, "all") else ""
            back = f"/p/{pr.id}?view={view}{phase}#item-{item_id}"
        background = request.headers.get("x-requested-with") == "fetch"

        def answer(msg: str, ok: bool = True):
            # Saved in the background (app.js): the page then reloads its content itself.
            if background:
                return JSONResponse({"ok": ok, "message": msg, "url": back}, status_code=200 if ok else 422)
            return redirect(back, msg)

        try:
            cat.set_item(pr.id, item_id, values, current_user(request))
        except StoreError as e:
            msg = str(e)
            if e.errors:
                msg = "Could not save: " + "; ".join(item_error(k, v) for k, v in e.errors.items())
            return answer(msg, ok=False)
        item = checklist.load().item(item_id)
        state = values.get("state")
        msg = f"{item.title}: {checklist.STATES[state][0].lower() + checklist.STATES[state][1:]}." if state else f"{item.title}: saved."
        return answer(msg)

    @app.post("/p/{project_id}/datasets")
    async def project_link_datasets(request: Request, project_id: str):
        pr = get_project(project_id)
        form = await read_form(request)
        ids = [x for x in form.getlist("dataset") if x]
        if not ids:
            return redirect(f"/p/{pr.id}?view=datasets", "Pick at least one dataset.")
        try:
            cat.set_datasets_project(ids, pr.id, current_user(request))
        except StoreError as e:
            return redirect(f"/p/{pr.id}?view=datasets", str(e))
        return redirect(f"/p/{pr.id}?view=datasets", f"Linked {len(ids)} dataset{'s' if len(ids) > 1 else ''} to this project.")

    @app.post("/p/{project_id}/datasets/{dataset_id}/unlink")
    def project_unlink_dataset(request: Request, project_id: str, dataset_id: str):
        pr = get_project(project_id)
        if get_ds(dataset_id).project != pr.id:
            raise HTTPException(400)
        cat.set_datasets_project([dataset_id], None, current_user(request))
        return redirect(f"/p/{pr.id}?view=datasets", "Dataset unlinked. It is kept in the catalog.")

    @app.post("/d/{dataset_id}/use-project-teams")
    async def dataset_use_project_teams(request: Request, dataset_id: str):
        ds = get_ds(dataset_id)
        pr = cat.projects.get(ds.project or "")
        if pr is None or not pr.teams:
            raise HTTPException(400)
        form = await read_form(request)
        back = f"/p/{pr.id}?view=datasets" if form.get("_back") == "project" else f"/d/{ds.id}"
        if any(loc.url == pr.teams for loc in ds.locations):
            return redirect(back, "The project's Teams is already a storage location of this dataset.")
        data = ds.to_yaml_data()
        data["locations"] = [*data.get("locations", []), {"kind": "teams", "url": pr.teams, "note": "Project Teams"}]
        cat.save_dataset(data, current_user(request), cat.shas.get(ds.id),
                         message=f"Update {ds.id}: add the Teams of project {pr.id} as storage location")
        return redirect(back, f"Added the project's Teams as storage location of “{ds.title}”.")

    @app.post("/p/{project_id}/use-teams")
    async def project_use_teams(request: Request, project_id: str):
        pr = get_project(project_id)
        form = await read_form(request)
        url = form.get("url") or ""
        if url not in teams_of_datasets(pr):
            raise HTTPException(400)
        data = pr.to_yaml_data() | {"teams": url}
        cat.save_project(data, current_user(request), cat.project_shas.get(pr.id),
                         message=f"Project {pr.id}: use the Teams of a linked dataset")
        return redirect(f"/p/{pr.id}", "The project now links to this Teams. Tick off “Set up Teams” in the checklist when everyone has access.")

    def teams_of_datasets(pr: Project) -> dict[str, str]:
        """Teams links of the project's datasets: url -> dataset title."""
        out = {}
        for d in cat.datasets_of(pr.id):
            for loc in d.locations:
                if loc.kind == "teams" and loc.url:
                    out.setdefault(loc.url, d.title)
        return out

    env.globals["teams_of_datasets"] = teams_of_datasets

    @app.post("/p/{project_id}/upgrade")
    def project_upgrade(request: Request, project_id: str):
        get_project(project_id)
        cat.upgrade_project(project_id, current_user(request))
        return redirect(f"/p/{project_id}?view=checklist&phase=all", "Checklist upgraded. New items are marked as not assessed yet.")

    @app.post("/p/{project_id}/retire")
    def project_retire(request: Request, project_id: str, retired: bool = Form(False)):
        pr = get_project(project_id)
        data = pr.to_yaml_data() | {"retired": retired}
        cat.save_project(data, current_user(request), cat.project_shas.get(pr.id),
                         message=f"{'Retire' if retired else 'Reactivate'} project {pr.id}")
        return redirect(f"/p/{pr.id}", "Project retired. It is hidden from the list but kept." if retired else "Project is active again.")

    # --- data management plan --------------------------------------------
    @app.get("/p/{project_id}/dmp", response_class=HTMLResponse)
    def dmp_page(request: Request, project_id: str):
        pr = get_project(project_id)
        t = dmp.load()
        return render(request, "dmp.html", pr=pr, t=t, a=pr.dmp, values=dmp.values_for(pr, cat),
                      prog=dmp.progress(pr, t), base_sha=cat.project_shas.get(pr.id),
                      lang=pr.dmp.get("language", "en"), errors={})

    @app.post("/p/{project_id}/dmp", response_class=HTMLResponse)
    async def dmp_save(request: Request, project_id: str):
        pr = get_project(project_id)
        form = await read_form(request)
        t = dmp.load()
        answers: dict = {"language": form.get("language") or "en"}
        for q in t.questions:
            if q.is_list:
                answers[q.id] = [v for v in form.getlist(f"q.{q.id}") if v]
            else:
                answers[q.id] = (form.get(f"q.{q.id}") or "").strip()
        try:
            res = cat.save_dmp(pr.id, answers, current_user(request), form.get("_base_sha") or None)
        except StoreError as e:
            return render(request, "dmp.html", status_code=422, pr=pr, t=t, a=answers, values=dmp.values_for(pr, cat),
                          prog=dmp.progress(pr, t), base_sha=form.get("_base_sha"), lang=answers["language"],
                          errors=e.errors, message=str(e))
        except Conflict:
            return redirect(f"/p/{pr.id}/dmp", "Someone changed the same answers meanwhile; their version is shown. Please check and save again.")
        if res.commit is None:
            return redirect(f"/p/{pr.id}/dmp", "Nothing changed.")
        msg = "Saved." + (" Someone else edited the plan meanwhile; their changes were kept." if res.merged else "")
        return redirect(f"/p/{pr.id}/dmp", msg)

    @app.get("/p/{project_id}/dmp/export", response_class=HTMLResponse)
    def dmp_export(request: Request, project_id: str, lang: str = ""):
        pr = get_project(project_id)
        lang = lang if lang in dmp.LANGS else pr.dmp.get("language", "en")
        hist = cat.git.log(cat.project_path(pr.id), limit=1)
        return render(request, "dmp_export.html", pr=pr, t=dmp.load(), a=pr.dmp, lang=lang,
                      last=hist[0] if hist else None, exported=dt.date.today(), datasets=cat.datasets_of(pr.id))

    @app.get("/p/{project_id}/history", response_class=HTMLResponse)
    def project_history(request: Request, project_id: str):
        pr = get_project(project_id)
        return render(request, "project_history.html", pr=pr, entries=cat.project_history(project_id))

    @app.get("/p/{project_id}/export", response_class=HTMLResponse)
    def project_export(request: Request, project_id: str, lang: str = "no"):
        pr = get_project(project_id)
        lang = lang if lang in ("no", "en") else "no"
        return render(request, "project_export.html", pr=pr, st=project_status(pr), lang=lang,
                      cl=checklist.load(), datasets=cat.datasets_of(pr.id), exported=dt.date.today())

    # --- people ----------------------------------------------------------
    @app.get("/people", response_class=HTMLResponse)
    def people(request: Request):
        counts: dict[str, int] = {}
        for ds in cat.datasets.values():
            for pid in {ds.contact, *ds.contributors}:
                counts[pid] = counts.get(pid, 0) + 1
        return render(request, "people.html", counts=counts, errors={}, v={})

    @app.get("/people/{person_id}", response_class=HTMLResponse)
    def profile(request: Request, person_id: str):
        p = cat.person(person_id)
        if p is None:
            raise HTTPException(404)
        active = [d for d in cat.datasets.values() if d.status != "retired"]
        by_year = lambda d: (d.year or 0, d.id)  # noqa: E731
        contact = sorted((d for d in active if d.contact == p.id), key=by_year, reverse=True)
        contributor = sorted((d for d in active if d.contact != p.id and p.id in d.contributors), key=by_year, reverse=True)
        todo_groups = []
        for d in sorted(active, key=lambda d: d.id, reverse=True):
            items = [(i, t) for i, t in enumerate(d.todos) if t.assignee == p.id and not t.done]
            if items:
                todo_groups.append((d, items))
        # Open to-dos nobody has taken on yet, in datasets this person is contact for.
        unassigned = [
            (d, [(i, t) for i, t in enumerate(d.todos) if not t.assignee and not t.done]) for d in contact
        ]
        unassigned = [(d, items) for d, items in unassigned if items]
        edits = [(c, ids) for c, ids in cat.recent(400) if (a := cat.author_of(c)) and a.id == p.id][:12]
        collaborators: dict[str, int] = {}
        for d in [*contact, *contributor]:
            for q in {d.contact, *d.contributors} - {p.id}:
                collaborators[q] = collaborators.get(q, 0) + 1
        top = sorted(collaborators.items(), key=lambda kv: (-kv[1], cat.person_name(kv[0])))[:8]
        projects = [(pr, st) for pr, st in active_projects() if is_member(pr, p.id)]
        return render(
            request, "profile.html", p=p, contact=contact, contributor=contributor, todo_groups=todo_groups, projects=projects,
            unassigned=unassigned, edits=edits, collaborators=top,
            n_todos=sum(len(items) for _, items in todo_groups),
        )

    @app.post("/people")
    async def add_person(request: Request):
        form = await read_form(request)
        data = {k: v for k, v in form.items() if not k.startswith("_") and k != "alumni"}
        data["active"] = not form.get("alumni")
        if not data.get("id") and data.get("name"):
            data["id"] = slugify(data["name"], 2).replace("-", "")
        wants_json = "application/json" in request.headers.get("accept", "")
        try:
            p = cat.add_person(data, current_user(request))
        except StoreError as e:
            if wants_json:
                return JSONResponse({"error": str(e), "errors": e.errors}, status_code=422)
            return render(request, "people.html", status_code=422, counts={}, errors=e.errors, v=data)
        if wants_json:
            return {"id": p.id, "name": p.name}
        return redirect("/people", f"Added {p.name}.")

    # --- changes ---------------------------------------------------------
    @app.get("/changes", response_class=HTMLResponse)
    def changes(request: Request):
        return render(request, "changes.html", commits=cat.recent(100))

    # --- admin -----------------------------------------------------------
    @app.get("/admin", response_class=HTMLResponse)
    def admin(request: Request):
        require_admin(request)
        return render(
            request, "admin.html",
            remote=git.remote_url(), unpushed=git.unpushed() if git.has_remote() else 0,
            last_sync=cat.last_sync, interval=settings.pull_interval,
            admins=[cat.person(a) or a for a in settings.admins],
            env=settings.env_report, checkout=checkout_report(),
        )

    def checkout_report() -> list[tuple[str, str]]:
        """Facts about the data checkout, for finding out why a catalog is empty."""
        d = settings.data_dir
        old = sorted(p.name for p in d.parent.glob(f"{d.name}.old-*"))
        head = git.head()
        upstream = git.run("rev-parse", "--verify", "-q", "@{upstream}", check=False).strip()
        return [
            ("Folder", str(d)),
            ("Git checkout", "yes" if git.is_repo() else "no"),
            ("Remote", git.remote_url() or "none"),
            ("Matches LABCAT_DATA_REMOTE", "not set" if not settings.data_remote
                else "yes" if same_remote(git.remote_url(), settings.data_remote) else "no"),
            ("Local commit", head[:7] if head else "none (empty repo)"),
            ("GitHub commit (last fetched)", upstream[:7] or "unknown"),
            ("Datasets loaded", str(len(cat.datasets))),
            ("Earlier folders moved aside", ", ".join(old) or "none"),
        ]

    @app.post("/admin/sync")
    def admin_sync(request: Request):
        require_admin(request)
        if not git.has_remote():
            return redirect("/admin", "This catalog has no GitHub remote, so there is nothing to sync.")
        cat.sync()
        if cat.sync_error:
            return redirect("/admin", "Sync failed; see the details below.")
        return redirect("/admin", "In sync with GitHub.")

    # --- small APIs used by the forms ------------------------------------
    @app.get("/api/doi")
    def api_doi(request: Request):
        return doi.lookup(read_query(request).get("q", ""))

    @app.get("/api/suggest-id")
    def api_suggest_id(request: Request):
        params = read_query(request)
        title, year = params.get("title", ""), params.get("year", "")
        year = year if re.fullmatch(r"\d{4}", year or "") else str(dt.date.today().year)
        slug = slugify(title)
        if not slug:
            return {"id": "", "available": False}
        base = f"{year}-{slug}"
        cand, n = base, 2
        while cand in cat.datasets or cand in cat.projects:
            cand, n = f"{base}-{n}", n + 1
        return {"id": cand, "available": True}

    @app.get("/api/check-id")
    def api_check_id(request: Request):
        id = read_query(request).get("id", "")
        if not re.fullmatch(ID_PATTERN, id):
            return {"ok": False, "message": "Use YYYY-short-name: lowercase letters, digits and dashes."}
        if id in cat.datasets or id in cat.projects:
            return {"ok": False, "message": "This ID is already taken."}
        return {"ok": True, "message": "Available"}

    @app.get("/skill/lab-dataset-yaml.zip")
    def skill_zip(request: Request):
        return Response(
            skill.build_zip(cat, str(request.base_url)),
            media_type="application/zip",
            headers={"Content-Disposition": 'attachment; filename="lab-dataset-yaml.zip"'},
        )

    @app.get("/export.csv")
    def export_csv():
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["id", "title", "status", "year", "contact", "modalities", "n_participants", "tags", "sharing", "slack_channel", "locations"])
        for ds in sorted(cat.datasets.values(), key=lambda d: d.id):
            w.writerow([
                ds.id, ds.title, ds.status, ds.year, cat.person_name(ds.contact),
                "; ".join(ds.content.modalities), ds.content.n_participants or "",
                "; ".join(ds.content.tags), ds.legal.sharing or "", ds.slack.channel or "",
                "; ".join(f"{loc.kind}: {loc.target()}" for loc in ds.locations),
            ])
        return Response(buf.getvalue(), media_type="text/csv",
                        headers={"Content-Disposition": 'attachment; filename="lab-datasets.csv"'})

    @app.exception_handler(404)
    async def not_found(request: Request, exc):
        return render(request, "error.html", status_code=404, title="Not found",
                      message="This page or dataset does not exist. It may have been renamed.")

    @app.exception_handler(403)
    async def forbidden(request: Request, exc):
        return render(request, "error.html", status_code=403, title="Admins only",
                      message="This page is only for catalog admins.")

    return app


def app_factory() -> FastAPI:
    # uvicorn only sets up its own loggers; without this, labcat's info lines never reach the log
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    return create_app(load_settings(production=True))
