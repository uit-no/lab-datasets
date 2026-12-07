import datetime as dt
from pathlib import Path

from labcat import checklist
from labcat.models import Project

# Every item id that ever existed. Ids are permanent: projects refer to them. Add new ids here;
# never remove one (retire the item in checklist.yaml instead).
KNOWN_IDS = Path(__file__).with_name("checklist_ids.txt")


def project(**kw) -> Project:
    return Project.model_validate({"id": "2027-test", "title": "Test project", "leader": "matthias", "template": "2026-12"} | kw)


PSYCH = {"personal_data": "yes", "health_research": "no", "registry_only": "no"}


def test_checklist_file_is_consistent():
    cl = checklist.load()
    assert checklist.problems(cl) == []


def test_item_ids_are_never_removed():
    cl = checklist.load()
    known = [x.strip() for x in KNOWN_IDS.read_text().splitlines() if x.strip() and not x.startswith("#")]
    ids = {i.id for i in cl.items}
    missing = [x for x in known if x not in ids]
    assert not missing, f"item ids removed from checklist.yaml: {missing} (retire them instead)"
    new = sorted(ids - set(known))
    assert not new, f"add the new item ids to {KNOWN_IDS.name}: {new}"


def test_versions_are_not_newer_than_the_file():
    cl = checklist.load()
    for i in cl.items:
        assert i.added <= cl.version, i.id
        assert not i.retired or i.retired <= cl.version, i.id


def test_routes():
    assert checklist.route_of({}) is None
    assert checklist.route_of(PSYCH) == "psych"
    assert checklist.route_of(PSYCH | {"personal_data": "no"}) == "psych_anon"
    assert checklist.route_of(PSYCH | {"health_research": "unsure"}) == "psych"
    assert checklist.route_of(PSYCH | {"health_research": "yes"}) == "health"
    assert checklist.route_of(PSYCH | {"registry_only": "yes"}) == "register"


def test_psych_project_shows_few_items_and_folds_the_rest():
    st = checklist.evaluate(checklist.load(), project(answers=PSYCH))
    assert st.route == "psych" and st.stage == "approvals"
    core = [s.id for s in st.items if s.core and s.applies]
    assert "ips_rec" in core and "sikt" in core and "inst_leader_pre" in core
    assert "rek_apply" not in core and "rek_assessment" not in [s.id for s in st.items]
    assert len(core) <= 14
    rek = st.by_id("rek_apply")
    assert rek.suggestion.state == "not_relevant" and rek.state == "open"  # suggested, not answered
    assert st.next.id == "protocol"  # needed for the pre-approval, which every application waits for
    assert all(s.applies for s in st.items)  # faculty items are always part of the export


def test_unsure_needs_rek_assessment_before_ips_rec():
    cl = checklist.load()
    st = checklist.evaluate(cl, project(answers=PSYCH | {"health_research": "unsure"}))
    assert "rek_assessment" in [x.id for x in st.by_id("ips_rec").locked_by]
    assert st.next.id == "rek_assessment"  # REK takes longest and needs nothing first
    done = {x: {"state": "done"} for x in ("rek_assessment", "inst_leader_pre", "protocol", "consent_info", "dmp")}
    pr = project(answers=PSYCH | {"health_research": "unsure"}, items=done)
    assert checklist.evaluate(cl, pr).by_id("ips_rec").locked_by == []


def test_todo_order_and_waiting():
    cl = checklist.load()
    st = checklist.evaluate(cl, project(answers=PSYCH))
    groups = dict(st.todo_groups())
    assert list(groups) == ["start", "work", "tick"]
    assert {"inst_leader_pre", "ips_rec", "sikt"} <= {s.id for s in groups["start"]}
    assert [s.id for s in groups["work"]][:3] == ["protocol", "dmp", "consent_info"]  # needed for applications first
    assert {x.id for x in st.by_id("consent_info").needed_for} == {"ips_rec", "sikt"}
    pr = project(answers=PSYCH, items={"protocol": {"state": "done"}})
    assert checklist.evaluate(cl, pr).next.id == "inst_leader_pre"
    pr = project(answers=PSYCH, items={"protocol": {"state": "done"}, "inst_leader_pre": {"state": "waiting", "sent": "2026-11-01"}})
    st = checklist.evaluate(cl, pr)
    assert st.stage == "approvals" and st.by_id("inst_leader_pre").group == "waiting"
    assert "waiting" in dict(st.todo_groups()) and st.next.id in ("dmp", "consent_info")


def test_in_progress_counts_as_assessed_but_not_finished():
    cl = checklist.load()
    st = checklist.evaluate(cl, project(answers=PSYCH, items={"consent_info": {"state": "in_progress"}}))
    s = st.by_id("consent_info")
    assert s.assessed and s.todo and s.group == "work" and s in st.todo_now
    assert {x.id for x in s.needed_for} == {"ips_rec", "sikt"}  # applications still wait for it
    assert st.stage == "approvals"


def test_changed_answers_keep_recorded_items():
    pr = project(answers=PSYCH | {"health_research": "unsure"}, items={"rek_assessment": {"state": "done"}})
    pr = pr.model_copy(update={"answers": PSYCH})
    st = checklist.evaluate(checklist.load(), pr)
    s = st.by_id("rek_assessment")
    assert s is not None and not s.applies


def test_due_dates_and_stage():
    cl = checklist.load()
    items = {i.id: {"state": "done"} for i in cl.items if i.phase == "before"}
    pr = project(answers=PSYCH | {"health_research": "yes"}, items=items, period={"start": "2026-01", "end": "2026-06"},
                 linking_key_delete_by="2031-12-31")
    st = checklist.evaluate(cl, pr, today=dt.date(2026, 12, 1))
    assert st.stage == "closing"
    rek = st.by_id("rek_final_report")
    assert rek.due == dt.date(2026, 12, 30) and rek.due_soon and not rek.overdue
    assert st.by_id("linking_keys_deleted").due == dt.date(2031, 12, 31)
    assert st.by_id("sikt_closed").overdue and st.next.id == "sikt_closed"  # overdue comes first


def test_yearly_item_comes_back():
    cl = checklist.load()
    pr = project(answers=PSYCH, period={"start": "2026-01"}, items={"changes_reported": {"state": "done", "date": "2025-11-01"}})
    s = checklist.evaluate(cl, pr, today=dt.date(2026, 12, 1)).by_id("changes_reported")
    assert s.state == "done" and s.overdue and s.due == dt.date(2026, 11, 1)


def test_upgrade_shows_new_items(monkeypatch):
    cl = checklist.load()
    newer = checklist.Checklist(**{**cl.__dict__, "version": "2027-06",
                                   "items": cl.items + [checklist.Item("new_thing", "before", {"en": "New", "no": "Ny"}, "2027-06")]})
    st = checklist.evaluate(newer, project(answers=PSYCH))
    assert [i.id for i in st.new_items] == ["new_thing"] and st.by_id("new_thing") is None
    st = checklist.evaluate(newer, project(answers=PSYCH, template="2027-06"))
    assert st.by_id("new_thing") is not None


def test_help_html():
    html = checklist.help_html("Mail x@uit.no or see https://a.no/x.\n\n[figure: f.png]\n\n<b>bold</b>", lambda n: f"/s/{n}")
    assert '<a href="mailto:x@uit.no">' in html and '<a href="https://a.no/x"' in html
    assert '<img src="/s/f.png"' in html and "&lt;b&gt;" in html


def test_email_draft():
    cl = checklist.load()
    pr = project(items={"protocol": {"state": "done", "link": "https://teams.example/protocol"}})
    d = checklist.render_email(cl, "institute_leader", "no", {"title": "Test", "to": "leder@uit.no"}, pr)
    assert "«Test»" in d["body"] and "forhåndsgodkjenning" in d["body"] and "Protokollen ligger ved." in d["body"]
    assert "Teams" not in d["body"] and "https://teams.example/protocol" not in d["body"]
    assert d["mailto"].startswith("mailto:leder@uit.no?subject=")


def test_documents_are_only_document_items():
    pr = project(answers=PSYCH | {"personal_data": "no"}, items={"inst_leader_pre": {"state": "not_relevant"}})
    docs = [s.id for s in checklist.evaluate(checklist.load(), pr).documents()]
    assert docs == ["protocol", "preregistration", "dmp", "consent_info", "ips_rec"]
    pr.items["preregistration"] = pr.items["inst_leader_pre"]  # optional documents can be ticked off
    docs = [s.id for s in checklist.evaluate(checklist.load(), pr).documents()]
    assert "preregistration" not in docs
