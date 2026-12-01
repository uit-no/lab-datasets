from conftest import minimal

PAGES = ["/", "/datasets", "/search?q=x", "/todos", "/new", "/new/wizard", "/new/quick", "/new/import", "/people", "/changes", "/export.csv"]


def test_pages_render_empty(client):
    for p in PAGES:
        assert client.get(p).status_code == 200, p
    assert client.get("/d/2020-nope").status_code == 404


def test_wizard_create_and_view(client):
    form = {
        "_mode": "wizard", "_year": "2021", "title": "Pupil and memory", "id": "", "contact": "matthias",
        "status": "collecting", "content.modalities": "eye-tracking", "content.tags": "memory",
        "locations.0.kind": "server", "locations.0.target": "/data/pupil",
    }
    r = client.post("/new", data=form)
    assert r.status_code == 303 and r.headers["location"] == "/d/2021-pupil-memory"
    for p in ["/", "/d/2021-pupil-memory", "/d/2021-pupil-memory/edit", "/d/2021-pupil-memory/history", "/changes"]:
        assert client.get(p).status_code == 200, p
    assert "title: Pupil and memory" in client.get("/d/2021-pupil-memory.yaml").text
    page = client.get("/d/2021-pupil-memory").text
    assert "/data/pupil" in page and "Collecting data" in page


def test_validation_errors_rerender_form(client):
    r = client.post("/new", data={"_mode": "quick", "title": "x", "contact": "matthias", "id": "bad id"})
    assert r.status_code == 422
    assert "Some fields need attention" in r.text and 'value="x"' in r.text


def test_edit_and_retire(client):
    client.post("/new", data={"_mode": "quick", "title": "Test study", "id": "2020-test-study", "contact": "matthias"})
    edit = client.get("/d/2020-test-study/edit").text
    sha = edit.split('name="_base_sha" value="')[1].split('"')[0]
    r = client.post("/d/2020-test-study/edit", data={"_base_sha": sha, "title": "Renamed", "contact": "matthias", "status": "planned"})
    assert r.status_code == 303
    assert "Renamed" in client.get("/d/2020-test-study").text
    client.post("/d/2020-test-study/status", data={"status": "retired"})
    assert "This dataset is retired" in client.get("/d/2020-test-study").text


def test_import(client):
    yaml = "id: 2019-imported\ntitle: Imported one\ncontact: matthias\nstatus: published\n"
    r = client.post("/new/import/check", data={"yaml": yaml})
    assert "Looks good" in r.text
    r = client.post("/new/import/check", data={"yaml": "id: 2019-x\ntitle: T\ncontact: ghost\n"})
    assert "unknown person" in r.text
    r = client.post("/new/import", files={"file": ("x.yaml", yaml.encode())})
    assert r.status_code == 303 and r.headers["location"] == "/d/2019-imported"


def test_import_rejects_non_web_link(client, repo):
    yaml = (
        "id: 2019-invalid-link\ntitle: Imported one\ncontact: matthias\n"
        "outputs:\n  preprints:\n    - url: 'data:text/plain,example'\n"
    )
    r = client.post("/new/import", data={"yaml": yaml})
    assert r.status_code == 422
    assert "outputs.preprints.0.url" in r.text
    assert not (repo / "datasets/2019-invalid-link.yaml").exists()


def test_location_paths_render_as_text_not_links(client):
    target = "smb://storage.example.com/archive"
    r = client.post("/new", data={
        "title": "Storage test", "id": "2021-storage-test", "contact": "matthias",
        "locations.0.target": target,
    })
    assert r.status_code == 303
    page = client.get(r.headers["location"]).text
    assert f'data-copy="{target}"' in page
    assert f'href="{target}"' not in page


def test_people_json_and_suggest_id(client):
    r = client.post("/people", data={"name": "Jane Doe", "email": ""}, headers={"Accept": "application/json"})
    assert r.json() == {"id": "janedoe", "name": "Jane Doe"}
    client.post("/new", data={"_mode": "quick", "title": "Eye tracking", "id": "2024-eye-tracking", "contact": "janedoe"})
    assert client.get("/api/suggest-id", params={"title": "The eye tracking", "year": "2024"}).json()["id"] == "2024-eye-tracking-2"
    assert client.get("/api/check-id", params={"id": "2024-eye-tracking"}).json()["ok"] is False


def test_site_branding(client, repo):
    (repo / "branding").mkdir()
    (repo / "branding/logo.png").write_bytes(b"\x89PNG fake")
    (repo / "site.yaml").write_text("name: Test Group\ncatalog_title: Test datasets\nlogo: branding/logo.png\n")
    page = client.get("/about").text
    assert "<title>About · Test datasets</title>" in page and "Test Group" in page
    assert client.get("/brand/logo").content == b"\x89PNG fake"
    assert client.get("/brand/../people.yaml").status_code == 404


def test_slack_channel_and_canvases(client, repo):
    (repo / "site.yaml").write_text("name: G\nslack_workspace: https://lab.slack.com\n")
    form = {
        "_mode": "quick", "title": "Slack study", "id": "2024-slack-study", "contact": "matthias",
        "slack.channel": "#Slack-Study", "slack.canvases.0.url": "https://lab.slack.com/docs/T1/F1",
        "slack.canvases.0.title": "Plan", "slack.canvases.3.url": "", "slack.canvases.3.title": "",
    }
    assert client.post("/new", data=form).status_code == 303
    text = (repo / "datasets/2024-slack-study.yaml").read_text()
    assert "channel: slack-study" in text and "title: Plan" in text and text.count("url:") == 1
    page = client.get("/d/2024-slack-study").text
    assert "https://lab.slack.com/app_redirect?channel=slack-study" in page and "#slack-study" in page
    bad = client.post("/new", data=form | {"_mode": "wizard", "id": "2024-slack-two", "slack.channel": "not a channel"})
    assert bad.status_code == 422 and "use the channel name" in bad.text


def test_todos(client, repo):
    form = {
        "_mode": "quick", "title": "Todo study", "id": "2024-todo-study", "contact": "matthias",
        "todos.0.text": "Make a backup copy on Teams", "todos.0.assignee": "matthias",
    }
    assert client.post("/new", data=form).status_code == 303
    page = client.get("/d/2024-todo-study").text
    assert "Make a backup copy on Teams" in page and 'action="/d/2024-todo-study/todos/0"' in page
    assert '"todos": 1' in client.get("/datasets").text
    assert client.post("/d/2024-todo-study/todos/0", data={"done": "true"}).status_code == 303
    assert "done: true" in (repo / "datasets/2024-todo-study.yaml").read_text()
    assert '"todos": 0' in client.get("/datasets").text
    assert client.post("/d/2024-todo-study/todos/5", data={"done": "true"}).status_code == 404
    bad = client.post("/new", data=form | {"_mode": "wizard", "id": "2024-todo-two", "todos.0.assignee": "ghost"})
    assert bad.status_code == 422 and "unknown person &#39;ghost&#39;" in bad.text


def test_todos_page(client):
    form = {
        "_mode": "quick", "title": "Todo page", "id": "2024-todo-page", "contact": "matthias",
        "todos.0.text": "Mine", "todos.0.assignee": "matthias", "todos.1.text": "Nobody's",
    }
    assert client.post("/new", data=form).status_code == 303
    page = client.get("/todos").text
    assert "Mine" in page and "Nobody&#39;s" in page and 'class="nav-count"' in page
    mine = client.get("/todos?person=matthias").text
    assert "Mine" in mine and "Nobody&#39;s" not in mine
    r = client.post("/d/2024-todo-page/todos/0", data={"done": "true"}, headers={"X-Requested-With": "fetch"})
    assert r.json() == {"done": True}
    assert "Mine" not in client.get("/todos").text and "Mine" in client.get("/todos?done=1").text
    assert client.post("/d/2024-todo-page/todos/0", headers={"X-Requested-With": "fetch"}).json() == {"done": False}


def test_profile_page(client):
    client.post("/people", data={"name": "Ada Lovelace", "id": "ada"})
    form = {
        "_mode": "quick", "title": "Profile study", "id": "2024-profile", "contact": "matthias",
        "todos.0.text": "Ada's job", "todos.0.assignee": "ada", "todos.1.text": "Free for all",
    }
    assert client.post("/new", data=form).status_code == 303
    client.post("/d/2024-profile/edit", data=form | {"_mode": "edit", "contributors": "ada"})
    ada = client.get("/people/ada").text
    assert "Ada&#39;s job" in ada and "Free for all" not in ada and "Contributor to" in ada and "Profile study" in ada
    me = client.get("/people/matthias").text
    assert "Contact person for" in me and "1 unassigned" in me and 'href="/people/ada"' in me
    assert "Recent edits" in me and "Profile study" in me
    assert 'href="/people/matthias"' in client.get("/d/2024-profile").text
    assert client.get("/people/nobody").status_code == 404


def packed(pairs):
    """What the browser sends: all fields in one base64url JSON `_enc` field."""
    import base64
    import json

    return {"_enc": base64.urlsafe_b64encode(json.dumps(pairs).encode()).decode().rstrip("=")}


def test_encoded_form_create_and_edit(client):
    text = "SELECT * FROM t; rm -rf ../ <script>alert(1)</script> æøå"
    r = client.post("/new", data=packed([
        ["_mode", "quick"], ["title", "Packed study"], ["id", "2020-packed"],
        ["contact", "matthias"], ["summary", text], ["content.tags", "a"], ["content.tags", "b"],
    ]))
    assert r.status_code == 303 and r.headers["location"] == "/d/2020-packed"
    page = client.get("/d/2020-packed").text
    assert "æøå" in page and "&lt;script&gt;" in page
    edit = client.get("/d/2020-packed/edit").text
    sha = edit.split('name="_base_sha" value="')[1].split('"')[0]
    r = client.post("/d/2020-packed/edit", data=packed([
        ["_base_sha", sha], ["title", "Renamed"], ["contact", "matthias"], ["status", "planned"],
    ]))
    assert r.status_code == 303 and "Renamed" in client.get("/d/2020-packed").text


def test_encoded_import_and_bad_payload(client):
    yaml = "id: 2019-imported\ntitle: Imported one\ncontact: matthias\nstatus: published\n"
    assert "Looks good" in client.post("/new/import/check", data=packed([["yaml", yaml]])).text
    assert client.post("/new/import", data=packed([["yaml", yaml]])).status_code == 303
    assert client.post("/new", data={"_enc": "not base64!"}).status_code == 400
    assert client.post("/new", data=packed({"not": "pairs"})).status_code == 400


def draft(fields, dataset=None):
    import json

    return json.dumps({"labcat_draft": 1, "mode": "wizard", "dataset": dataset, "fields": fields})


def test_import_new_draft(client):
    text = draft([["_mode", "wizard"], ["_year", "2022"], ["title", "Drafted study"], ["id", ""],
                  ["contact", "matthias"], ["content.tags", "memory"], ["locations.0.target", "/data/x"]])
    assert "Looks good" in client.post("/new/import/check", data={"yaml": text}).text
    r = client.post("/new/import", data={"yaml": text})
    assert r.status_code == 303 and r.headers["location"] == "/d/2022-drafted"
    assert "/data/x" in client.get("/d/2022-drafted").text
    assert "already exists" in client.post("/new/import/check", data={"yaml": text}).text
    bad = '{"labcat_draft": 1, "fields": "nope"}'
    assert "damaged" in client.post("/new/import/check", data={"yaml": bad}).text


def test_import_edit_draft(client):
    client.post("/new", data={"_mode": "quick", "title": "Test study", "id": "2020-test-study", "contact": "matthias"})
    edit = client.get("/d/2020-test-study/edit").text
    sha = edit.split('name="_base_sha" value="')[1].split('"')[0]
    fields = [["_mode", "edit"], ["_base_sha", sha], ["title", "Renamed by draft"], ["contact", "matthias"], ["status", "planned"]]
    text = draft(fields, dataset="2020-test-study")
    assert "saves your changes to" in client.post("/new/import/check", data={"yaml": text}).text
    r = client.post("/new/import", data={"yaml": text})
    assert r.status_code == 303 and r.headers["location"] == "/d/2020-test-study"
    assert "Renamed by draft" in client.get("/d/2020-test-study").text
    gone = draft(fields, dataset="2020-gone")
    assert "doesn" in client.post("/new/import/check", data={"yaml": gone}).text


def test_encoded_lookups(client):
    def enc(params):
        return {"_enc": packed(list(params.items()))["_enc"]}

    r = client.get("/api/suggest-id", params=enc({"title": "<script>alert(1)</script> pupil", "year": "2024"}))
    assert r.json()["id"] == "2024-script-alert-1-script"
    assert client.get("/api/check-id", params=enc({"id": "2024-new-one"})).json()["ok"] is True
    assert client.get("/api/check-id", params={"_enc": "%%%"}).status_code == 400
