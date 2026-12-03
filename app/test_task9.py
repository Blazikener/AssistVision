"""Offline Task 9 regressions using temporary meal storage."""
from datetime import date
from io import BytesIO
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase, main
from unittest.mock import Mock, patch

import cv2
import numpy as np
from werkzeug.datastructures import MultiDict

from app import create_app
import food_id
import food_memory
from plate_items import review_pair


def picture(level):
    return cv2.imencode(".jpg", np.full((160, 160, 3), level, np.uint8))[1].tobytes()


def scores(images, names, *, on_embedding=None):
    assert len(images) == 1 and len(names) == 61
    level = np.asarray(images[0]).mean()
    if on_embedding:
        vector = [.95, .31, 0] if level < 100 else [0, 0, 1]
        on_embedding(np.array(vector, np.float32), "fixture-encoder")
    values = np.zeros((1, len(names)), np.float32)
    values[0, names.index("banana")] = .9
    return values


class CaptureTests(TestCase):
    def setUp(self):
        storage = TemporaryDirectory()
        self.addCleanup(storage.cleanup)
        self.root = Path(storage.name)
        dns = patch("socket.getaddrinfo", side_effect=AssertionError("external network"))
        dns.start()
        self.addCleanup(dns.stop)
        self.create()
        self.c.get("/")

    def create(self):
        self.app = create_app(self.root / "test.db", today=date(2026, 12, 3), meals_root=self.root / "photos")
        self.app.config.update(ANALYSE="sync", FOOD_RECOGNIZER="whole")
        self.c = self.app.test_client()

    def upload(self, mid, phase="served", level=40, rid=1, label=""):
        payload = {"meal_id": mid, "phase": phase, "resident_id": str(rid),
                   "label": label,
                   "frames": [(BytesIO(picture(level)), "food.jpg")]}
        with patch.object(food_id, "available", return_value=True), patch.object(food_id, "scores", side_effect=scores):
            self.assertEqual(self.c.post("/capture/upload", data=payload).status_code, 201)

    def test_dashboard_shows_pending_photo_and_keeps_it_after_confirmation(self):
        from json import loads
        import re

        self.upload("rice-sambar", label="Rice, Samber")
        entry = self.c.get("/api/captures").json[0]
        day = entry["served"]["created"][:10]
        thumb = entry["served"]["thumb"]
        dashboard_url = f"/r/1/data?day={day}"
        page = self.c.get(dashboard_url).text
        self.assertIn(thumb, page)
        self.assertIn("Review capture", page)
        self.assertEqual(self.c.get("/api/records").json["total"], 0)

        detail = self.c.get("/capture/m/rice-sambar").text
        rows = loads(re.search(r'id="initialFoods"[^>]*>(.*?)<', detail)[1])
        self.assertEqual(rows, [{"id": "legacy:rice"}, {"id": "legacy:sambar"}])
        form = MultiDict([("food_id", "legacy:rice"), ("food_id", "legacy:sambar"),
                          ("grams", "120"), ("grams", "80")])
        self.assertEqual(self.c.post("/capture/m/rice-sambar/manual", data=form).status_code, 200)
        page = self.c.get(dashboard_url).text
        self.assertEqual(page.count(thumb), 1)
        self.assertNotIn("Review capture", page)
        self.assertEqual(self.c.get("/api/records").json["total"], 1)

    def test_backup_before_task9_schema_change(self):
        with self.app.app_context():
            d = self.app.db()
            d.execute("DROP TABLE food_memory")
            d.execute("DROP TABLE capture_reviews")
            d.commit()
        self.create()
        self.assertEqual(self.c.get("/r/1").status_code, 200)
        backup, = self.root.glob("*.pre-task9-*.bak")
        d = sqlite3.connect(backup)
        try:
            self.assertEqual(d.execute("SELECT name FROM residents WHERE id=1").fetchone(), ("Me",))
            self.assertIsNone(d.execute("SELECT 1 FROM sqlite_master WHERE name = 'food_memory'").fetchone())
        finally:
            d.close()

    def test_portion_review_draft_empty_and_corrections(self):
        self.upload("meal")
        url = "/capture/m/meal/manual"
        self.assertIn(b"Add a leftovers photo", self.c.get("/capture/m/meal").data)
        self.assertEqual(self.c.post(url, data={"food_id": "legacy:banana", "served_weight": "100",
                                               "save_draft": "yes"}).status_code, 200)
        self.assertEqual(self.c.get("/api/records").json["total"], 0)
        self.upload("meal", "cleared")
        self.assertIn(b"Photo estimate uncertain", self.c.get("/capture/m/meal").data)
        self.assertEqual(self.c.post("/capture/m/meal/empty/cleared", data={"empty": "yes"}).status_code, 302)
        self.assertIn(b"accounting for discarded food", self.c.get("/capture/m/meal").data)
        self.assertEqual(self.c.get("/api/records").json["total"], 0)
        self.assertEqual(self.c.post("/capture/m/meal/empty/cleared", data={"empty": "no"}).status_code, 302)
        self.assertEqual(self.c.post(url, data={"food_id": "legacy:banana", "served_weight": "100",
                                               "remaining_weight": "101"}).status_code, 400)
        self.assertEqual(self.c.post(url, data={"food_id": "legacy:banana", "grams": "-3"}).status_code, 400)
        self.assertEqual(self.c.post(url, data={"food_id": "legacy:banana", "served_weight": "100",
                                               "remaining_weight": "100"}).status_code, 200)
        with self.app.app_context():
            db = self.app.db()
            mid = db.execute("SELECT id FROM meals").fetchone()[0]
            self.assertEqual(tuple(db.execute("SELECT grams,kcal FROM meal_items").fetchone()), (0, 0))
        values = MultiDict([("food_id", "legacy:banana"), ("food_id", "legacy:idli"),
                            ("served_weight", "100"), ("served_weight", "80"),
                            ("remaining_weight", "40"), ("remaining_weight", "0"),
                            ("grams", ""), ("grams", "50")])
        self.assertEqual(self.c.post(url, data=values).status_code, 200)
        with self.app.app_context():
            db = self.app.db()
            self.assertEqual([tuple(row) for row in db.execute("SELECT id,served_g,left_g FROM meals")],
                             [(mid, 180, 70)])
            self.assertEqual([tuple(row) for row in db.execute("SELECT grams,kcal FROM meal_items ORDER BY id")],
                             [(60, 53.4), (50, 72.5)])
        response = self.c.get("/capture/meals/meal/cleared/frame_00.jpg")
        try:
            self.assertEqual(response.data, picture(40))
        finally:
            response.close()
        self.upload("empty")
        self.assertEqual(self.c.post("/capture/m/empty/empty/served", data={"empty": "yes"}).status_code, 302)
        self.assertEqual(self.c.post("/capture/m/empty/manual", data={"food_id": "legacy:banana", "grams": "20"}).status_code, 400)

    def test_memory_opt_in_restart_duplicate_correction_and_resident_isolation(self):
        self.upload("reference", level=25)
        self.upload("duplicate", level=25)
        self.upload("query", level=60)
        self.assertNotIn(b"Personalized suggestions", self.c.get("/capture/m/query").data)
        tensor = Mock()
        tensor.__getitem__ = Mock(return_value=tensor)
        tensor.cpu.return_value = tensor
        tensor.numpy.return_value = np.array([1, 0, 0], np.float32)
        custom = self.c.post("/api/custom-foods", data={"name": "Test puttu", "serving_g": "100", "kcal": "80"}).json["id"]
        data = {"food_id": custom, "grams": "100", "remember_food": "yes"}
        with patch.object(food_id, "image_embeddings", return_value=tensor), patch.object(
            food_id, "embedding_key", return_value="fixture-encoder"
        ):
            for name in ("reference", "duplicate"):
                self.assertEqual(self.c.post(f"/capture/m/{name}/manual", data=data).status_code, 200)
            multi = MultiDict([("food_id", custom), ("food_id", "legacy:idli"), ("grams", "50"), ("grams", "50"),
                               ("remember_food", "yes")])
            self.assertEqual(self.c.post("/capture/m/query/manual", data=multi).status_code, 400)
        self.create()
        self.upload("different-image", level=60)
        self.upload("weak-match", level=130)
        self.assertTrue(b"Personalized suggestions from confirmed photos" in self.c.get("/capture/m/different-image").data)
        self.assertNotIn(b"Personalized suggestions from confirmed photos", self.c.get("/capture/m/weak-match").data)
        with self.app.app_context():
            db = self.app.db()
            self.assertEqual([row[0] for row in db.execute("SELECT capture_id FROM food_memory")], ["reference"])
            self.assertIsNone(db.execute("SELECT id FROM meals WHERE capture_id='different-image'").fetchone())
            db.execute("INSERT INTO residents (id,name) VALUES (2,'Other')")
            db.commit()
        self.upload("other-resident", level=61, rid=2)
        self.assertNotIn(b"Personalized suggestions from confirmed photos", self.c.get("/capture/m/other-resident").data)
        self.assertEqual(self.c.post("/r/2/food-memory", data={"capture_id": "reference"}).status_code, 302)
        self.assertIn(b"Test puttu", self.c.get("/r/1/food-memory").data)
        self.assertEqual(self.c.post("/capture/m/reference/manual", data={"food_id": "legacy:idli", "grams": "70"}).status_code, 200)
        self.assertNotIn(b"Test puttu", self.c.get("/r/1/food-memory").data)
        self.assertGreater(food_memory.MIN_SIMILARITY, .8)

    def test_image_review_quality_and_scale_normalization(self):
        def plate(radius, food_radius, centre=(200, 200)):
            image = np.full((400, 400, 3), 20, dtype=np.uint8)
            cv2.circle(image, centre, radius, (230, 230, 230), -1)
            if food_radius:
                cv2.circle(image, centre, food_radius, (33, 85, 190), -1)
            return image

        served = plate(155, 64)
        after = plate(120, 35, (190, 185))
        result = review_pair(served, after)
        self.assertEqual(result["status"], "estimated", result)
        self.assertLess(result["remaining_pct"], result["area_remaining_pct"])
        self.assertEqual(review_pair(served, plate(155, 90))["status"], "uncertain")
        self.assertEqual(review_pair(served, plate(155, 0))["status"], "uncertain")
        self.upload("estimated")
        with self.app.app_context():
            import json
            db = self.app.db()
            db.execute("UPDATE capture_reviews SET estimate = ? WHERE meal_id = ?",
                       (json.dumps({"status": "estimated", "remaining_pct": 40, "area_remaining_pct": 54}), "estimated"))
            db.commit()
        data = {"food_id": "legacy:banana", "served_weight": "100", "use_image_portion": "yes", "grams": ""}
        self.assertEqual(self.c.post("/capture/m/estimated/manual", data=data).status_code, 200)
        with self.app.app_context():
            row = self.app.db().execute("SELECT grams,kcal,quantity FROM meal_items").fetchone()
            self.assertEqual(tuple(row), (60, 53.4, "image estimate"))


if __name__ == "__main__":
    main()
