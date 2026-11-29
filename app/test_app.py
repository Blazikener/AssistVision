"""Tests for the companion app.  python app/test_app.py"""
import os
import sys
import tempfile
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))
from app import create_app, seed
from test_glasses_client import JPEG, Fake, serve

TODAY = date(2026, 10, 14)


def make(glasses=None):
    d = tempfile.mkdtemp()
    app = create_app(os.path.join(d, "t.db"), today=TODAY, meals_root=os.path.join(d, "meals"), glasses=glasses)
    seed(app, TODAY)
    return app, app.test_client()


def test_pages_render():
    _app, c = make()
    for url in ["/", "/r/1", "/r/2", "/r/1/report", "/api/residents/1/summary"]:
        assert c.get(url).status_code == 200, url
    assert c.get("/r/99").status_code == 404


def test_seed_alerts_only_declining_resident():
    _app, c = make()
    by_name = {s["resident"]["name"]: s for s in (c.get(f"/api/residents/{i}/summary").get_json() for i in (1, 2))}
    assert by_name["Abdul Kareem"]["alert"] is not None
    assert by_name["Lakshmi Narayanan"]["alert"] is None


def test_api_posts_and_alerts_once():
    app, c = make()
    rid = next(i for i in (1, 2) if c.get(f"/api/residents/{i}/summary").get_json()["alert"] is None)
    for k in range(3):
        r = c.post("/api/meals", json={"resident_id": rid, "when": f"2026-10-14T2{k}:00", "served_g": 300, "left_g": 240})
        assert r.status_code == 201
    assert r.get_json()["alert"]["meals"] == 3
    with app.app_context():
        n = app.db().execute("SELECT COUNT(*) FROM alerts WHERE resident_id = ? AND message NOT LIKE '%protein%'", (rid,)).fetchone()[0]
    assert n == 1
    assert c.post("/api/meals", json={"resident_id": rid}).status_code == 400


def test_api_accepts_glasses_volumes():
    app, c = make()
    r = c.post("/api/meals", json={"resident_id": 1, "when": "2026-10-14T13:00", "served_ml": 400, "left_ml": 100})
    assert r.status_code == 201
    assert abs(r.get_json()["intake"]["eaten_pct"] - 75.0) < 1e-6
    with app.app_context():
        src = app.db().execute("SELECT source FROM meals ORDER BY id DESC LIMIT 1").fetchone()[0]
    assert src == "glasses"
    assert c.post("/api/meals", json={"resident_id": 1, "served_ml": 2, "left_ml": 0}).status_code == 422
    assert c.post("/api/meals", json={"resident_id": 1, "served_ml": 400}).status_code == 400


def test_protein_gap_alert_names_left_item():
    app, c = make()
    with app.app_context():
        rid = app.db().execute("INSERT INTO residents (name, age, weight_kg) VALUES ('T', 80, 50)").lastrowid
        app.db().commit()
    items = [{"name": "Rice", "protein_g": 5, "eaten_pct": 90}, {"name": "Dal", "protein_g": 9, "eaten_pct": 10}]
    for d in (1, 2, 3, 4):
        r = c.post("/api/meals", json={"resident_id": rid, "when": f"2026-10-0{d}T13:00",
                                       "served_ml": 300, "left_ml": 120, "items": items})
        assert r.status_code == 201
    p = c.get(f"/api/residents/{rid}/summary").get_json()["protein"]
    assert p["alert"]["most_left"]["name"] == "Dal" and p["target_g"] == 50
    with app.app_context():
        msgs = [m[0] for m in app.db().execute("SELECT message FROM alerts WHERE resident_id = ?", (rid,))]
    assert sum("protein" in m and "Dal" in m for m in msgs) == 1
    bad = {"resident_id": rid, "served_g": 300, "left_g": 10, "items": [{"name": "Dal"}]}
    assert c.post("/api/meals", json=bad).status_code == 400
    assert c.get(f"/r/{rid}").status_code == 200


def test_capture_page_and_glasses_proxy():
    srv, base = serve(Fake(frames=13))
    app, c = make(glasses=base)
    page = c.get("/capture")
    assert page.status_code == 200 and b"glassesFeed" in page.data and b"getUserMedia" in page.data
    assert c.get("/capture/glasses/status").get_json()["sensor"] == "OV3660"
    f = c.get("/capture/glasses/frame")
    assert f.status_code == 200 and f.mimetype == "image/jpeg" and f.data == JPEG
    r = c.post("/capture/glasses/burst", json={"meal_id": "2026-10-14-lunch", "phase": "served",
                                                "resident_id": 1, "label": "Rice, dal"})
    assert r.status_code == 201 and r.get_json()["meta"]["frames"] == 13 and len(r.get_json()["frames"]) == 13
    assert c.get(r.get_json()["frames"][0]).data == JPEG
    assert c.post("/capture/glasses/burst", json={"meal_id": "2026-10-14-lunch", "phase": "served"}).status_code == 409
    assert c.post("/capture/glasses/burst", json={"meal_id": "2026-10-14-lunch", "phase": "cleared",
                                                  "resident_id": 2}).status_code == 201
    [m] = c.get("/api/captures").get_json()
    assert m["resident_id"] == 1 and m["cleared"]["resident_id"] == 1 and m["label"] == "Rice, dal"
    assert m["served"]["frames"] == 13 and m["cleared"]["source"] == "glasses"
    assert b"2026-10-14-lunch" in c.get("/capture").data and b"2026-10-14-lunch" in c.get("/capture/table").data
    assert b"2026-10-14-lunch" in c.get("/r/1").data
    page = c.get("/capture/m/2026-10-14-lunch")
    assert page.status_code == 200 and page.data.count(b"/capture/meals/2026-10-14-lunch/") >= 26
    srv.shutdown()


def test_capture_glasses_offline():
    _app, c = make(glasses="127.0.0.1:9")
    assert c.get("/capture/glasses/frame").status_code == 502
    assert c.get("/capture/glasses/status").get_json()["ok"] is False
    assert c.post("/capture/settings", json={"glasses": "192.168.1.42"}).get_json()["glasses"] == "192.168.1.42"
    assert c.post("/capture/settings", json={"glasses": ""}).status_code == 400


def test_capture_webcam_upload():
    from io import BytesIO
    _app, c = make()

    def up(meal_id, phase, data=JPEG, n=3):
        return c.post("/capture/upload", content_type="multipart/form-data", data={
            "meal_id": meal_id, "phase": phase, "frames": [(BytesIO(data), f"f{i}.jpg") for i in range(n)]})
    assert up("m1", "cleared").status_code == 409            # cleared before served
    r = up("m1", "served")
    assert r.status_code == 201 and r.get_json()["meta"]["fw"] == "browser-webcam" and len(r.get_json()["frames"]) == 3
    assert up("m1", "served").status_code == 409             # duplicate
    assert up("m1", "cleared").status_code == 201
    assert up("../x", "served").status_code == 400
    assert up("m2", "lunch").status_code == 400
    assert up("m2", "served", data=b"png").status_code == 400
    assert up("m2", "served", n=0).status_code == 400
    assert up("m3", "served").status_code == 201
    assert {m["meal_id"] for m in c.get("/api/captures").get_json()} == {"m1", "m3"}
    assert c.get("/capture/m/nope").status_code == 404
    assert c.post("/capture/m/m3/delete").status_code == 302
    assert [m["meal_id"] for m in c.get("/api/captures").get_json()] == ["m1"]
    assert not os.path.exists(os.path.join(_app.config["MEALS"], "m3"))


def test_capture_index_picks_up_cli_bursts():
    """Bursts saved by glasses_client.py (outside the app) appear in the table; deleted folders disappear."""
    import shutil
    import glasses_client as gc
    app, c = make()
    gc.save_meal_phase(app.config["MEALS"], "cli-meal", "served", {"burst_id": 4, "frames": 2, "firmware": "glasses-1.1"},
                       [JPEG, JPEG])
    [m] = c.get("/api/captures").get_json()
    assert m["meal_id"] == "cli-meal" and m["served"]["frames"] == 2 and m["served"]["source"] == "glasses"
    shutil.rmtree(os.path.join(app.config["MEALS"], "cli-meal"))
    assert c.get("/api/captures").get_json() == []


if __name__ == "__main__":
    tests = [v for k, v in dict(globals()).items() if k.startswith("test_")]
    for t in tests:
        t()
    print(f"{len(tests)}/{len(tests)} passed")
