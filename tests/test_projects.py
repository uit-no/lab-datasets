from conftest import minimal

from labcat import checklist

NEW = {
    "title": "Pupil and TMS", "id": "", "_year": "2027", "leader": "matthias", "members": "matthias",
    "slack.channels": "tms-pupil", "period.start": "2027-03", "period.end": "2028-06",
}


def create(client, **kw):
    r = client.post("/projects/new", data=NEW | kw)
    assert r.status_code == 303, r.text
    return r.headers["location"]


def test_create_answer_and_tick(client, repo):
    url = create(client)
    assert url == "/p/2027-pupil-tms"
    page = client.get(url).text
    assert "A few questions about the project" in page
    # answer the start questions from the guide
    r = client.post(f"{url}/edit", data={"_part": "answers", "answers.personal_data": "yes",
                                         "answers.health_research": "no", "answers.registry_only": "no"})
    assert r.status_code == 303
    page = client.get(url).text
    assert "Next step" in page and "Project description / protocol" in page
    # set up Teams: the link goes to the project's teams field
    r = client.post(f"{url}/items/teams", data={"state": "done", "link": "https://teams.microsoft.com/l/team/x"})
    assert r.status_code == 303
    text = (repo / "projects/2027-pupil-tms.yaml").read_text()
    assert "teams: https://teams.microsoft.com/l/team/x" in text and "teams:\n    state: done" in text
    # a state button keeps the fields already filled in
    client.post(f"{url}/items/ips_rec", data={"state": "in_progress", "reference": "2027/04"})
    client.post(f"{url}/items/ips_rec", data={"state": "done"})
    pr = client.app.state.cat.projects["2027-pupil-tms"]
    assert pr.items["ips_rec"].state == "done" and pr.items["ips_rec"].reference == "2027/04"
    # confirm a suggestion
    client.post(f"{url}/items/rek_apply", data={"_accept": "1"})
    pr = client.app.state.cat.projects["2027-pupil-tms"]
    assert pr.items["rek_apply"].state == "not_relevant" and "IPS-REC" in pr.items["rek_apply"].note
    # reset removes the entry
    client.post(f"{url}/items/rek_apply", data={"state": "open", "note": ""})
    assert "rek_apply" not in client.app.state.cat.projects["2027-pupil-tms"].items
    for view in ("", "?view=todo", "?view=checklist", "?view=documents", "?view=datasets", "?view=guide"):
        assert client.get(url + view).status_code == 200, view
    for sub in ("/history", "/export?lang=no", "/export?lang=en", "/edit", ".yaml"):
        assert client.get(url + sub).status_code == 200, sub
    export = client.get(f"{url}/export?lang=no").text
    assert "FØR OPPSTART" in export and "Godkjenning fra IPS-REC" in export and "2027/04" in export
    hist = client.get(f"{url}/history").text
    assert "IPS-REC approval" in hist
    assert "project" in client.get("/changes").text


def test_email_draft_on_page(client):
    url = create(client, **{"answers.personal_data": "yes", "answers.health_research": "no", "answers.registry_only": "no"})
    page = client.get(f"{url}/item/inst_leader_pre").text
    assert "Email draft" in page and "Forhåndsgodkjenning av forskningsprosjekt" in page and "Pre-approval of research project" in page


def test_invalid_link_and_unknown_answer(client):
    url = create(client)
    r = client.post(f"{url}/items/protocol", data={"state": "done", "link": "javascript:alert(1)"})
    assert r.status_code == 303 and "Could%20not%20save" in r.headers["set-cookie"]
    assert "protocol" not in client.app.state.cat.projects["2027-pupil-tms"].items
    r = client.post("/projects/new", data=NEW | {"title": "Other one", "answers.personal_data": "maybe"})
    assert r.status_code == 422 and "not one of the offered answers" in r.text


def test_dataset_links_to_project(client):
    create(client)
    r = client.post("/new", data={"_mode": "quick", "title": "Test study", "id": "2020-test-study", "contact": "matthias",
                                  "project": "2027-pupil-tms"})
    assert r.status_code == 303
    assert "Pupil and TMS" in client.get("/d/2020-test-study").text
    assert "Test study" in client.get("/p/2027-pupil-tms?view=datasets").text
    r = client.post("/new", data={"_mode": "quick", "title": "Other", "id": "2020-other", "contact": "matthias", "project": "2027-nope"})
    assert r.status_code == 422


def test_ids_shared_between_projects_and_datasets(client):
    client.post("/new", data={"_mode": "quick", **minimal(id="2027-pupil-tms")})
    r = client.post("/projects/new", data=NEW | {"id": "2027-pupil-tms"})
    assert r.status_code == 422


def test_upgrade(client, monkeypatch):
    url = create(client)
    cl = checklist.load()
    newer = checklist.Checklist(**{**cl.__dict__, "version": "2099-01",
                                   "items": cl.items + [checklist.Item("brand_new", "before", {"en": "Brand new", "no": "Ny"}, "2099-01")]})
    monkeypatch.setattr(checklist, "load", lambda path=checklist.PATH: newer)
    assert "The checklist has been updated" in client.get(url).text
    client.post(f"{url}/upgrade")
    assert client.app.state.cat.projects["2027-pupil-tms"].template == "2099-01"
    assert "Brand new" in client.get(f"{url}?view=checklist").text


def test_reminders(client):
    import datetime as dt

    from labcat import reminders

    create(client, **{"answers.personal_data": "yes", "answers.health_research": "no", "answers.registry_only": "no"})
    cat = client.app.state.cat
    d = reminders.digest(cat, dt.date(2027, 4, 1))
    assert list(d) == ["tms-pupil"]
    text = reminders.message(d["tms-pupil"], "https://x.org")
    assert "<https://x.org/p/2027-pupil-tms|Pupil and TMS>" in text and "No Teams linked yet" in text
    assert "The project has started, but these are still open" in text
    assert reminders.digest(cat, dt.date(2026, 12, 1))["tms-pupil"][0].lines == ["No Teams linked yet: set one up for the project's documents."]


def test_form_and_documents(client):
    page = client.get("/projects/new").text
    assert page.index("Start questions") < page.index("Delete linking key by") and "data-month-btn" in page
    url = create(client, **{"answers.personal_data": "no", "answers.health_research": "no", "answers.registry_only": "no"})
    assert 'data-linking-key disabled' in client.get(f"{url}/edit").text
    page = client.get(f"{url}?view=documents").text
    assert f'href="{url}/item/ips_rec?from=checklist"' in page and "0 of" in page
    client.post(f"{url}/items/ips_rec", data={"state": "done", "date": "2027-02-14", "link": "https://uitno.sharepoint.com/ips"})
    page = client.get(f"{url}?view=documents").text
    assert 'href="https://uitno.sharepoint.com/ips"' in page and "1 of" in page
    assert ">1/" in client.get(url).text  # count on the Documents tab
    client.post(f"{url}/items/protocol", data={"state": "not_relevant"})
    assert "#item-protocol" not in client.get(f"{url}?view=documents").text


def test_link_datasets_from_project(client):
    url = create(client)
    for i in (1, 2, 3):
        client.post("/new", data={"_mode": "quick", **minimal(id=f"2020-study-{i}", title=f"Study {i}")})
    page = client.get(f"{url}?view=datasets").text
    assert "Link existing datasets" in page and f"/new/wizard?project=2027-pupil-tms" in page
    r = client.post(f"{url}/datasets", data={"dataset": ["2020-study-1", "2020-study-2"]})
    assert r.status_code == 303
    cat = client.app.state.cat
    assert [d.id for d in cat.datasets_of("2027-pupil-tms")] == ["2020-study-1", "2020-study-2"]
    assert cat.git.log(limit=1)[0].subject == "Link 2020-study-1, 2020-study-2 to project 2027-pupil-tms"
    assert 'Project: <a href="/p/2027-pupil-tms"><strong>Pupil and TMS</strong></a>' in client.get("/d/2020-study-1").text
    client.post(f"{url}/datasets/2020-study-1/unlink")
    assert [d.id for d in cat.datasets_of("2027-pupil-tms")] == ["2020-study-2"]
    wizard = client.get("/new/wizard?project=2027-pupil-tms").text
    assert '<option value="2027-pupil-tms" selected' in wizard and 'value="tms-pupil"' in wizard


def test_home_search_and_todos(client):
    url = create(client, **{"answers.personal_data": "yes", "answers.health_research": "no", "answers.registry_only": "no"})
    client.post("/new", data={"_mode": "quick", **minimal(id="2020-pupil-old", title="Old pupil data",
                                                          **{"todos.0.text": "Back up", "todos.0.assignee": "matthias"})})
    home = client.get("/").text
    assert "My projects" in home and "Pupil and TMS" in home and "Set up Teams for the project" in home and "Back up" in home
    assert client.get("/?tag=pilot").headers["location"] == "/datasets?tag=pilot"
    found = client.get("/search", params={"q": "pupil"}).text
    assert "Pupil and TMS" in found and "Old pupil data" in found
    todos = client.get("/todos").text
    assert "Projects" in todos and "IPS-REC approval" in todos and "Back up" in todos
    assert "IPS-REC approval" in client.get("/todos?person=matthias").text
    assert "IPS-REC approval" not in client.get("/todos?person=nobody").text
    assert "Pupil and TMS" in client.get("/people/matthias").text


def test_sent_and_waiting(client, repo):
    url = create(client, **{"answers.personal_data": "yes", "answers.health_research": "no", "answers.registry_only": "no"})
    client.post(f"{url}/items/inst_leader_pre", data={"state": "waiting"})
    pr = client.app.state.cat.projects["2027-pupil-tms"]
    assert pr.items["inst_leader_pre"].state == "waiting" and pr.items["inst_leader_pre"].sent is not None
    page = client.get(f"{url}?view=todo").text
    assert "Waiting for others" in page and "Start these first" in page
    export = client.get(f"{url}/export?lang=no").text
    assert "venter på svar" in export
    client.post(f"{url}/items/inst_leader_pre", data={"state": "done", "date": "2027-01-10"})
    pr = client.app.state.cat.projects["2027-pupil-tms"]
    assert pr.items["inst_leader_pre"].sent is not None and str(pr.items["inst_leader_pre"].date) == "2027-01-10"


def test_teams_between_project_and_datasets(client):
    url = create(client, teams="https://teams.microsoft.com/l/team/project")
    wizard = client.get("/new/wizard?project=2027-pupil-tms").text
    assert 'value="https://teams.microsoft.com/l/team/project"' in wizard
    client.post("/new", data={"_mode": "quick", **minimal(id="2020-old-one", title="Old one")})
    client.post(f"{url}/datasets", data={"dataset": "2020-old-one"})
    assert "Project Teams as storage" in client.get(f"{url}?view=datasets").text
    assert "Add it as storage location" in client.get("/d/2020-old-one").text
    r = client.post("/d/2020-old-one/use-project-teams", data={"_back": "project"})
    assert r.headers["location"] == f"{url}?view=datasets"
    ds = client.app.state.cat.datasets["2020-old-one"]
    assert [(loc.kind, loc.url) for loc in ds.locations] == [("teams", "https://teams.microsoft.com/l/team/project")]
    assert "Project Teams as storage" not in client.get(f"{url}?view=datasets").text
    # the other way round: a project without Teams can take a linked dataset's Teams
    url2 = create(client, title="Second project", id="2027-second")
    client.post("/new", data={"_mode": "quick", **minimal(id="2020-with-teams", title="With Teams"),
                              "locations.0.kind": "teams", "locations.0.target": "https://teams.microsoft.com/l/team/ds"})
    client.post(f"{url2}/datasets", data={"dataset": "2020-with-teams"})
    assert "Use the Teams of “With Teams”" in client.get(url2).text
    assert client.post(f"{url2}/use-teams", data={"url": "https://evil.example"}).status_code == 400
    client.post(f"{url2}/use-teams", data={"url": "https://teams.microsoft.com/l/team/ds"})
    assert client.app.state.cat.projects["2027-second"].teams == "https://teams.microsoft.com/l/team/ds"


def test_item_page(client):
    url = create(client, **{"answers.personal_data": "yes", "answers.health_research": "no", "answers.registry_only": "no"})
    page = client.get(f"{url}/item/ips_rec").text
    assert "<h1 class=\"ck-label\">IPS-REC approval</h1>" in page and "Needs first" in page and "Fill in the IPS-REC template" in page
    assert "in To do" in page and "Previous" in page
    assert f'href="{url}?view=checklist"' in page and "Overview" in page  # the project tabs are there too
    todo = client.get(f"{url}?view=todo").text
    assert f'href="{url}/item/ips_rec"' in todo and "Fill in the IPS-REC template" not in todo.split("Start these first")[1]
    # save & next goes on to the next item; plain saving stays
    r = client.post(f"{url}/items/protocol", data={"_view": "item", "_from": "todo", "state": "done", "_go": "next", "_next": "dmp"})
    assert r.headers["location"] == f"{url}/item/dmp"
    r = client.post(f"{url}/items/dmp", data={"_view": "item", "_from": "checklist", "state": "done"})
    assert r.headers["location"] == f"{url}/item/dmp?from=checklist"
    page = client.get(f"{url}/item/quality_system?from=checklist").text
    assert "in the checklist" in page
    assert client.get(f"{url}/item/nope").status_code == 404


def test_item_saves_in_background(client):
    url = create(client)
    fetch = {"X-Requested-With": "fetch"}
    r = client.post(f"{url}/items/protocol", data={"state": "done", "_view": "checklist"}, headers=fetch)
    assert r.status_code == 200 and r.json() == {"ok": True, "message": "Project description / protocol: done.",
                                                 "url": f"{url}?view=checklist#item-protocol"}
    r = client.post(f"{url}/items/protocol", data={"link": "javascript:alert(1)"}, headers=fetch)
    assert r.status_code == 422 and not r.json()["ok"] and "starting with https://" in r.json()["message"]
    many = {"link_url": [f"https://x.org/{i}" for i in range(21)], "link_label": [""] * 21}
    r = client.post(f"{url}/items/protocol", data=many, headers=fetch)
    assert r.status_code == 422 and "at most 20 links" in r.json()["message"]


def test_checklist_shows_one_phase_and_folds_finished(client):
    url = create(client)
    client.post(f"{url}/edit", data={"_part": "answers", "answers.personal_data": "yes",
                                     "answers.health_research": "no", "answers.registry_only": "no"})
    page = client.get(f"{url}?view=checklist").text
    assert '<h2 class="card-title">Before start' in page and '<h2 class="card-title">Closing the project' not in page
    assert '<h2 class="card-title">Closing the project' in client.get(f"{url}?view=checklist&phase=closing").text
    r = client.post(f"{url}/items/protocol", data={"state": "done", "_view": "checklist", "_phase": "before"})
    assert r.headers["location"] == f"{url}?view=checklist&phase=before#item-protocol"
    page = client.get(f"{url}?view=checklist").text
    assert page.index('class="ck-more ck-finished"') < page.index('id="item-protocol"')


def test_item_with_several_links(client, repo):
    url = create(client)
    data = {"state": "done", "link_label": ["English", "Norsk", ""], "link_url": ["https://x.org/en", "www.x.org/no", ""]}
    assert client.post(f"{url}/items/consent_info", data=data).status_code == 303
    text = (repo / "projects/2027-pupil-tms.yaml").read_text()
    assert "label: English" in text and "url: https://www.x.org/no" in text and "link:" not in text
    assert "English</a>" in client.get(f"{url}?view=documents").text
    # a state button alone keeps the links; a single `link` replaces only the first one
    client.post(f"{url}/items/consent_info", data={"state": "in_progress"})
    client.post(f"{url}/items/consent_info", data={"link": "https://x.org/en2"})
    text = (repo / "projects/2027-pupil-tms.yaml").read_text()
    assert "https://x.org/en2" in text and "https://www.x.org/no" in text and "state: in_progress" in text


def test_links_without_state_are_kept(client, repo):
    url = create(client)
    client.post(f"{url}/items/protocol", data={"link_url": ["https://x.org/p"], "link_label": [""]})
    assert "https://x.org/p" in (repo / "projects/2027-pupil-tms.yaml").read_text()


def test_old_single_link_is_read():
    from labcat.models import ItemState

    assert ItemState.model_validate({"state": "not_done"}).state == "in_progress"  # state dropped in 2026-12
    st = ItemState.model_validate({"state": "done", "link": "https://x.org/a"})
    assert st.link == "https://x.org/a" and st.links[0].url == "https://x.org/a"


def test_optional_document_can_be_skipped_from_documents(client):
    url = create(client)
    page = client.get(f"{url}?view=documents").text
    assert "Pre-registration" in page and 'value="not_relevant"' in page
    r = client.post(f"{url}/items/preregistration", data={"state": "not_relevant", "_view": "documents"})
    assert r.headers["location"].startswith(f"{url}?view=documents")
    assert "Pre-registration" not in client.get(f"{url}?view=documents").text
