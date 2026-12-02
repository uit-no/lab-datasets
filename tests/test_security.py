from conftest import minimal

from labcat.store import checked_sha


def test_posts_from_other_sites_are_refused(client):
    form = {"_mode": "quick", **minimal()}
    r = client.post("/new", data=form, headers={"Origin": "https://evil.example"})
    assert r.status_code == 403 and not client.app.state.cat.datasets
    r = client.post("/new", data=form, headers={"Origin": "null"})
    assert r.status_code == 403
    r = client.post("/new", data=form, headers={"Origin": "http://testserver"})  # the app itself
    assert r.status_code == 303 and "2020-test-study" in client.app.state.cat.datasets
    assert client.get("/", headers={"Origin": "https://evil.example"}).status_code == 200  # reading is fine


def test_security_headers(client):
    r = client.get("/")
    assert r.headers["x-frame-options"] == "DENY" and r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["referrer-policy"] == "same-origin" and "frame-ancestors 'none'" in r.headers["content-security-policy"]


def test_hidden_fields_are_checked(client):
    assert checked_sha("a" * 40) == "a" * 40
    assert checked_sha("HEAD:people.yaml") is None and checked_sha("--help") is None and checked_sha(None) is None
    client.post("/new", data={"_mode": "quick", **minimal()})
    r = client.post("/d/2020-test-study/edit", data={"_base_sha": "HEAD:people.yaml", "title": "Renamed", "contact": "matthias"})
    assert r.status_code == 303
    client.post("/projects/new", data={"title": "Pupil and TMS", "id": "2027-pupil-tms", "leader": "matthias"})
    r = client.post("/p/2027-pupil-tms/items/protocol", data={"_view": "item", "state": "done", "_go": "next", "_next": "../../evil"})
    assert r.headers["location"] == "/p/2027-pupil-tms/item/protocol"


def test_import_size_limit(client):
    r = client.post("/new/import/check", data={"yaml": "x" * 1_000_001})
    assert r.status_code == 413
    r = client.post("/new/import", files={"file": ("big.yaml", b"x" * 1_000_001)})
    assert r.status_code == 413
