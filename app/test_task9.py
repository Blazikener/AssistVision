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
    values[0, names.index("banana")] = .09  # Exercise the uncertain-food review flow.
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

    def test_pending_capture_becomes_one_logged_meal_after_confirmation(self):
        from json import loads
        import re

        self.upload("rice-sambar", label="Rice, Samber")
        entry = self.c.get("/api/captures").json[0]
        day = entry["served"]["created"][:10]
        thumb = entry["served"]["thumb"]
        dashboard_url = f"/r/1/data?day={day}"
        response = self.c.get(dashboard_url)
        page = response.text
        self.assertEqual(response.headers["X-Pending-Review-Count"], "1")
        self.assertIn('id="pendingCount" aria-live="polite"> (1)</span>', self.c.get(f"/r/1?day={day}").text)
        self.assertNotIn(thumb, page)
        self.assertEqual(self.c.get("/r/1/data?day=2000-01-01").headers["X-Pending-Review-Count"], "1")
        queue = self.c.get("/r/1/pending-review").text
        self.assertEqual(queue.count(thumb), 1)
        self.assertIn("Unidentified Food – Pending Review", queue)
        self.assertIn("/capture/m/rice-sambar?edit=1#food-editor", queue)
        self.assertIn('<div class="big">0</div><div class="muted">meals logged</div>', page)
        self.assertEqual(self.c.get("/api/records").json["total"], 0)

        detail = self.c.get("/capture/m/rice-sambar").text
        rows = loads(re.search(r'id="initialFoods"[^>]*>(.*?)<', detail)[1])
        self.assertEqual(rows, [{"id": "legacy:rice"}, {"id": "legacy:sambar"}])
        form = MultiDict([("food_id", "legacy:rice"), ("food_id", "legacy:sambar"),
                          ("grams", "120"), ("grams", "80")])
        self.assertEqual(self.c.post("/capture/m/rice-sambar/manual", data=form).status_code, 200)
        response = self.c.get(dashboard_url)
        page = response.text
        self.assertEqual(page.count(thumb), 1)
        self.assertIn("Open entry", page)
        self.assertEqual(response.headers["X-Pending-Review-Count"], "0")
        dashboard = self.c.get(f"/r/1?day={day}").text
        self.assertIn('/r/1/pending-review?', dashboard)
        self.assertIn('Pending Review<span id="pendingCount" aria-live="polite" hidden></span>', dashboard)
        queue = self.c.get("/r/1/pending-review").text
        self.assertIn("<h1>Pending Review</h1>", queue)
        self.assertNotIn(thumb, queue)
        self.assertEqual(self.c.get("/api/records").json["total"], 1)
        self.assertEqual(self.c.get(thumb).data, picture(40))

    def test_dashboard_preserves_upload_when_analysis_fails_or_is_off(self):
        for mode in ("sync", "off"):
            with self.subTest(mode=mode):
                self.app.config["ANALYSE"] = mode
                with patch.object(food_id, "available", return_value=True), patch.object(
                    food_id, "scores", side_effect=RuntimeError("Unavailable model")
                ):
                    response = self.c.post("/capture/upload", data={"meal_id": mode, "phase": "served",
                                                                   "frames": (BytesIO(picture(40)), "meal.jpg")})
                self.assertEqual(response.status_code, 201)
                capture = next(row for row in self.c.get("/api/captures").json if row["meal_id"] == mode)
                if mode == "sync":
                    self.assertEqual(capture["analysis"]["status"], "error")
                day = capture["served"]["created"][:10]
                thumb = capture["served"]["thumb"]
                page = self.c.get(f"/r/1/pending-review?day={day}").text
                self.assertIn("Unidentified Food – Pending Review", page)
                self.assertIn(thumb, page)
                self.assertEqual(self.c.get(thumb).data, picture(40))
                self.assertEqual(self.c.get("/api/records").json["total"], 0)

    def test_incomplete_linked_capture_stays_out_of_daily_totals(self):
        self.upload("incomplete")
        capture, = self.c.get("/api/captures").json
        created = capture["served"]["created"]
        with self.app.app_context():
            self.app.record_meal(1, created, "Awaiting quantity", 100, 0, "manual", capture_id="incomplete")
        response = self.c.get(f"/r/1/data?day={created[:10]}")
        page = response.text
        self.assertEqual(response.headers["X-Pending-Review-Count"], "1")
        self.assertIn("Food Details Incomplete – Pending Review", self.c.get("/r/1/pending-review").text)
        self.assertIn('<div class="big">0</div><div class="muted">meals logged</div>', page)
        self.assertIn('<div class="big">0 g</div><div class="muted">food logged</div>', page)

    def test_mixed_capture_retry_updates_records_and_resident(self):
        image = cv2.imencode(".jpg", np.zeros((480, 240, 3), np.uint8))[1].tobytes()
        values = {"mixed": False}

        def predict(views, names):
            result = np.zeros((len(views), len(names)), np.float32)
            result[0, names.index("kootu")] = .39
            if len(views) == 2 and values["mixed"]:
                result[:, names.index("white rice with sambar")] = [.65, .76]
                result[1, names.index("white rice with kootu")] = .66
            return result

        with patch.object(food_id, "available", return_value=True), patch.object(food_id, "scores", side_effect=predict):
            response = self.c.post("/capture/upload", data={"meal_id": "mixed", "phase": "served",
                                   "frames": (BytesIO(image), "meal.jpg")})
            self.assertEqual(response.status_code, 201)
            values["mixed"] = True
            self.assertEqual(self.c.post("/capture/m/mixed/analyse").status_code, 302)
        capture, = self.c.get("/api/captures").json
        self.assertEqual(capture["resident"], "Me")
        self.assertEqual([i["name"] for i in capture["analysis"]["items"]], ["Rice", "Sambar"])
        response = self.c.get("/r/1/data?day=" + capture["served"]["created"][:10])
        page = response.text
        self.assertIn(capture["served"]["thumb"], page)
        self.assertIn("Rice, Sambar", page)
        self.assertEqual(response.headers["X-Pending-Review-Count"], "0")
        self.assertIn("Rice, Sambar", self.c.get("/records").text)

    def test_edit_capture_reuses_saved_weights_when_food_changes(self):
        self.upload("reuse-weights")
        url = "/capture/m/reuse-weights/manual"
        self.assertEqual(self.c.post(url, data={"food_id": "legacy:rice", "served_weight": "100",
                                               "remaining_weight": "24"}).status_code, 200)
        with self.app.app_context():
            db = self.app.db()
            item_id = str(db.execute("SELECT id FROM meal_items").fetchone()[0])
            original_meal = tuple(db.execute("SELECT id,served_at,capture_id FROM meals").fetchone())
        form = {"food_id": "legacy:idli", "meal_item_id": item_id}
        self.assertEqual(self.c.post(url, data={**form, "food_id": ["legacy:idli", "legacy:rice"],
                                               "meal_item_id": [item_id, ""]}).status_code, 400)
        self.assertEqual(self.c.post(url, data=form).status_code, 200)
        with self.app.app_context():
            db = self.app.db()
            self.assertEqual([tuple(row) for row in db.execute("SELECT id,served_at,capture_id FROM meals")],
                             [original_meal])
            self.assertEqual(tuple(db.execute("SELECT served_g,left_g FROM meals").fetchone()), (100, 24))
            self.assertEqual(tuple(db.execute("SELECT name,grams,quantity FROM meal_items").fetchone()),
                             ("Idli", 76, "weighed difference"))

    def test_unrecognized_capture_can_save_tea_from_full_catalog(self):
        from csv import DictWriter

        from meal_catalog import INDB_MACROS, INDB_MICROS

        catalog = self.root / "tea.csv"
        with catalog.open("w", newline="", encoding="utf-8") as file:
            writer = DictWriter(file, ["food_code", "food_name", "normalized_food_name",
                                       *INDB_MACROS.values(), *INDB_MICROS])
            writer.writeheader()
            writer.writerow({"food_code": "TEA", "food_name": "Hot tea (Garam Chai)",
                             "normalized_food_name": "garam_chai", "energy_kcal": 30})
        self.app.config["INDB"] = str(catalog)
        self.upload("tea-photo")
        entry = "/capture/m/tea-photo"
        photo = "/capture/meals/tea-photo/served/frame_00.jpg"
        page = self.c.get(entry).text
        self.assertIn("Hot tea (Garam Chai)", page)
        self.assertIn('data-estimate="/capture/m/tea-photo/portion-estimate"', page)
        self.assertIn(entry + "?edit=1#food-editor", self.c.get("/capture").text)

        draft = self.c.post(entry + "/manual", data={"food_id": "indb:TEA", "save_draft": "yes"})
        self.assertEqual(draft.status_code, 200)
        self.assertIn("The photo and your food choices are saved", self.c.get(entry).text)
        confident = np.zeros((1, 61), np.float32)
        confident[0, 0] = .95
        with patch.object(food_id, "available", return_value=True), patch.object(food_id, "scores", return_value=confident):
            self.assertEqual(self.c.post(entry + "/analyse").status_code, 302)
        self.assertEqual(self.c.get("/api/records").json["total"], 0)

        saved = self.c.post(entry + "/manual", data={"food_id": "indb:TEA", "grams": "100"})
        self.assertEqual(saved.json["location"], entry)
        self.assertEqual(self.c.get(photo).data, picture(40))
        self.assertIn('<details class="capture-food-editor" open>', self.c.get(entry + "?edit=1").text)
        self.assertIn("Hot tea (Garam Chai)", self.c.get("/records").text)

    def test_photo_portion_can_be_saved_as_fully_consumed(self):
        self.upload("photo-estimate")
        with patch("plate_items.items_on_plate", return_value=[{"area_cm2": 50, "method": "plate"}]):
            estimate = self.c.get("/capture/m/photo-estimate/portion-estimate?food_id=legacy:rice").json
        self.assertEqual(estimate, {"grams": 70, "method": "plate"})
        form = {"food_id": "legacy:rice", "served_weight": "70", "grams": "70", "portion_basis": "plate"}
        self.assertEqual(self.c.post("/capture/m/photo-estimate/manual", data=form).status_code, 200)
        with self.app.app_context():
            db = self.app.db()
            self.assertEqual(tuple(db.execute("SELECT served_g,left_g FROM meals").fetchone()), (70, 0))
            self.assertEqual(db.execute("SELECT quantity FROM meal_items").fetchone()[0], "plate")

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
