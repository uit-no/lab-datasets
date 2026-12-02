from pathlib import Path

from test_projects import create

from labcat import dmp


def test_template_is_consistent():
    assert dmp.problems(dmp.load()) == []


def test_question_ids_are_never_removed():
    known = [x.strip() for x in Path(__file__).with_name("dmp_ids.txt").read_text().splitlines() if x.strip() and not x.startswith("#")]
    ids = {q.id for q in dmp.load().questions}
    assert not [x for x in known if x not in ids], "DMP question ids must never be removed"
    assert not sorted(ids - set(known)), "add new DMP question ids to dmp_ids.txt"


def test_write_and_export(client):
    url = create(client)
    assert "Write the plan" in client.get(f"{url}?view=checklist").text
    page = client.get(f"{url}/dmp").text
    assert "Lab default" in page and "Matthias Mittner (project leader)." in page
    r = client.post(f"{url}/dmp", data={"language": "no", "q.resp_plan": "Matthias (prosjektleder).",
                                        "q.funding": ["uit_time", "external"], "q.funder": "NFR", "q.sensitive": "no"})
    assert r.status_code == 303
    pr = client.app.state.cat.projects["2027-pupil-tms"]
    assert pr.dmp == {"language": "no", "resp_plan": "Matthias (prosjektleder).", "funding": ["uit_time", "external"],
                      "funder": "NFR", "sensitive": "no"}
    assert dmp.progress(pr).answered == 4
    # suggestions follow the language of the plan
    ex = client.get(f"{url}/dmp/export").text
    assert "Datahandteringsplan for tilsette ved UiT" in ex and "Matthias (prosjektleder)." in ex and "☒ UiT-finansiert" in ex
    assert "Data Management Plan for employees at UiT" in client.get(f"{url}/dmp/export?lang=en").text
    assert "DMP: Responsible for the plan" in client.get(f"{url}/history").text


def test_rejects_unknown_answers(client):
    url = create(client)
    r = client.post(f"{url}/dmp", data={"q.sensitive": "maybe"})
    assert r.status_code == 422 and "not one of the offered answers" in r.text


def test_dmp_informs_datasets(client):
    url = create(client, teams="https://teams.microsoft.com/l/team/p")
    client.post(f"{url}/dmp", data={"q.open": "Yes, all anonymised data are made openly available.",
                                    "q.archive": "On OSF, with the code.", "q.consent": "Written consent to open sharing.",
                                    "q.storage": "In the project's Teams."})
    client.post(f"{url}/items/sikt", data={"state": "done", "reference": "123456"})
    wizard = client.get("/new/wizard?project=2027-pupil-tms").text
    assert "Project DMP" in wizard and "In the project&#39;s Teams." in wizard and "Set to “Open”" in wizard
    assert "Sikt 123456" in wizard and "Use the DMP text" in wizard
    # a published dataset that is internal and has no archive copy: quiet notes on its page
    client.post("/new", data={"_mode": "quick", "title": "Pupil data", "id": "2027-pupil-data", "contact": "matthias",
                              "status": "published", "legal.sharing": "internal", "project": "2027-pupil-tms"})
    page = client.get("/d/2027-pupil-data").text
    assert "the DMP says the data will be openly available" in page and "the DMP plans an archive (OSF)" in page
    assert "Project DMP" in client.get("/d/2027-pupil-data/edit").text
