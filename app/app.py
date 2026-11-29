"""AssistVision Care: companion app for the meal-intake rig.

One page per older adult for family members and the doctor: what was served,
how much was eaten, the two-week trend, low-intake alerts and a printable
weekly report. The rig posts each cleared plate to /api/meals.

    python app/app.py --seed      # demo data (fictional residents), then serve on :5000
    python app/app.py             # serve existing data
    python app/app.py --glasses 192.168.1.42   # camera glasses address for the Capture page

The Capture page (/capture) shows a live feed from the camera glasses or from
this computer's webcam and saves served/cleared bursts to data/meals/<id>/<phase>/.

Prototype: notifications are recorded in the app, not sent (no SMS/email
provider is configured).
"""
from __future__ import annotations

import argparse
import csv
import io
import os
import json
import random
import re
import shutil
import sqlite3
import threading
import urllib.error
import sys
from datetime import date, datetime, timedelta

from flask import Flask, Response, abort, g, jsonify, make_response, redirect, render_template, request, send_from_directory, url_for

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))
import glasses_client
from intake import (
    photo_intake,
    PROTEIN_G_PER_KG,
    most_left,
    protein_eaten,
    protein_gap_alert,
    LOW_MEAL_PCT,
    LOW_STREAK,
    Meal,
    daily_totals,
    low_intake_alert,
    meal_intake,
    trend_g_per_day,
)

SCHEMA = """
CREATE TABLE IF NOT EXISTS residents (id INTEGER PRIMARY KEY, name TEXT NOT NULL, age INTEGER, notes TEXT,
  low_pct REAL NOT NULL DEFAULT 50, streak INTEGER NOT NULL DEFAULT 3, weight_kg REAL);
CREATE TABLE IF NOT EXISTS contacts (id INTEGER PRIMARY KEY, resident_id INTEGER NOT NULL, name TEXT NOT NULL,
  role TEXT NOT NULL CHECK (role IN ('family', 'doctor')), reach TEXT);
CREATE TABLE IF NOT EXISTS meals (id INTEGER PRIMARY KEY, resident_id INTEGER NOT NULL, served_at TEXT NOT NULL,
  label TEXT, served_g REAL NOT NULL, left_g REAL NOT NULL, source TEXT NOT NULL DEFAULT 'manual');
CREATE TABLE IF NOT EXISTS alerts (id INTEGER PRIMARY KEY, resident_id INTEGER NOT NULL, created TEXT NOT NULL,
  message TEXT NOT NULL, notified TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS meal_items (id INTEGER PRIMARY KEY, meal_id INTEGER NOT NULL, name TEXT NOT NULL,
  protein_g REAL NOT NULL, eaten_pct REAL NOT NULL);
CREATE TABLE IF NOT EXISTS captures (id INTEGER PRIMARY KEY, meal_id TEXT NOT NULL, phase TEXT NOT NULL,
  resident_id INTEGER, label TEXT, created TEXT NOT NULL, frames INTEGER NOT NULL, source TEXT NOT NULL,
  framesize TEXT, sensor TEXT, folder TEXT NOT NULL, UNIQUE (meal_id, phase));
CREATE TABLE IF NOT EXISTS analyses (meal_id TEXT PRIMARY KEY, updated TEXT NOT NULL,
  status TEXT NOT NULL CHECK (status IN ('identifying', 'identified', 'analysing', 'done', 'error', 'unavailable')),
  foods TEXT, items TEXT, method TEXT, eaten_pct REAL, protein_g REAL, error TEXT);
"""

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
MEAL_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
GLASSES_ERRORS = (OSError, urllib.error.URLError, ValueError, KeyError, glasses_client.GlassesError)


def csv_safe(value):
    if isinstance(value, str) and value.startswith(("=", "+", "-", "@", "\t", "\r")):
        return "'" + value
    return value


def load_foods(path: str) -> list[dict]:
    with open(path, newline="", encoding="utf-8-sig") as f:
        return [{"name": row["name"].strip(), "protein_g": float(row["protein_g"])}
                for row in csv.DictReader(f) if row.get("name", "").strip()]


def create_app(db_path: str | None = None, today: date | None = None, meals_root: str | None = None,
               glasses: str | None = None) -> Flask:
    app = Flask(__name__)
    app.config["DB"] = db_path or os.environ.get("CARE_DB", os.path.join(os.path.dirname(__file__), "care.db"))
    app.config["TODAY"] = today
    app.config["MEALS"] = meals_root or os.environ.get("MEALS_ROOT", os.path.join(ROOT, "data", "meals"))
    app.config["GLASSES"] = glasses or os.environ.get("GLASSES_HOST", "assistvision-glasses.local")
    app.config["FOODS"] = os.environ.get("FOODS_CSV", os.path.join(ROOT, "data", "foods.csv"))
    app.config["ANALYSE"] = os.environ.get("ANALYSE", "thread")

    def db():
        if "db" not in g:
            g.db = sqlite3.connect(app.config["DB"])
            g.db.row_factory = sqlite3.Row
            g.db.executescript(SCHEMA)
            try:  # databases made before the protein feature
                g.db.execute("ALTER TABLE residents ADD COLUMN weight_kg REAL")
            except sqlite3.OperationalError:
                pass
            try:  # databases made before capture-to-meal recording
                g.db.execute("ALTER TABLE meals ADD COLUMN capture_id TEXT")
            except sqlite3.OperationalError:
                pass
            g.db.execute("CREATE UNIQUE INDEX IF NOT EXISTS meals_capture ON meals(capture_id) "
                         "WHERE capture_id IS NOT NULL")
        return g.db

    @app.teardown_appcontext
    def close(_):
        d = g.pop("db", None)
        if d is not None:
            d.close()

    def now() -> date:
        return app.config["TODAY"] or date.today()

    def resident(rid):
        r = db().execute("SELECT * FROM residents WHERE id = ?", (rid,)).fetchone()
        if r is None:
            abort(404)
        return r

    def meals_of(rid, since: date | None = None):
        q, args = "SELECT * FROM meals WHERE resident_id = ?", [rid]
        if since:
            q += " AND served_at >= ?"
            args.append(since.isoformat())
        rows = db().execute(q + " ORDER BY served_at", args).fetchall()
        return [Meal(r["served_at"], r["served_g"], r["left_g"], label=r["label"] or "") for r in rows], rows

    def protein_days(rid, before: str):
        """Itemised protein per finished day (days before `before`, ISO date)."""
        rows = db().execute("SELECT substr(m.served_at, 1, 10) AS day, i.name, i.protein_g, i.eaten_pct "
                            "FROM meal_items i JOIN meals m ON m.id = i.meal_id WHERE m.resident_id = ? "
                            "AND m.served_at < ? ORDER BY m.served_at", (rid, before)).fetchall()
        days = {}
        for x in rows:
            days.setdefault(x["day"], []).append({"name": x["name"], "protein_g": x["protein_g"],
                                                  "eaten_pct": x["eaten_pct"]})
        return [{"day": d, "protein_g": protein_eaten(v), "items": v} for d, v in days.items()]

    def summary(r, days=14):
        start = now() - timedelta(days=days - 1)
        meals, rows = meals_of(r["id"], start)
        daily = daily_totals(meals, start, days)
        week = daily[-7:]
        served = sum(d["served_g"] for d in week)
        eaten = sum(d["eaten_g"] for d in week)
        return {
            "resident": dict(r), "daily": daily, "meals": [dict(x, **meal_intake(x["served_g"], x["left_g"])) for x in rows],
            "week_eaten_pct": 100 * eaten / served if served else None,
            "week_eaten_g_per_day": eaten / 7,
            "trend_g_per_day": trend_g_per_day(week),
            "alert": low_intake_alert(meals, r["low_pct"], r["streak"]),
            "protein": protein_summary(r),
        }

    def protein_summary(r):
        done = protein_days(r["id"], now().isoformat())
        week = [d for d in done if d["day"] >= (now() - timedelta(days=7)).isoformat()]
        return {"target_g": PROTEIN_G_PER_KG * r["weight_kg"] if r["weight_kg"] else None,
                "last_day": done[-1] if done else None,
                "alert": protein_gap_alert(done, r["weight_kg"]),
                "most_left": most_left([i for d in week for i in d["items"]])}

    def record_meal(rid, served_at, label, served_g, left_g, source, items=None, capture_id=None):
        r = resident(rid)
        before = low_intake_alert(meals_of(rid)[0], r["low_pct"], r["streak"])
        prev = db().execute("SELECT max(served_at) FROM meals WHERE resident_id = ?", (rid,)).fetchone()[0]
        p_before = protein_gap_alert(protein_days(rid, prev[:10]), r["weight_kg"]) if prev else None
        mid = db().execute("INSERT INTO meals (resident_id, served_at, label, served_g, left_g, source, capture_id) "
                           "VALUES (?,?,?,?,?,?,?)",
                           (rid, served_at, label, served_g, left_g, source, capture_id)).lastrowid
        for it in items or []:
            db().execute("INSERT INTO meal_items (meal_id, name, protein_g, eaten_pct) VALUES (?,?,?,?)",
                         (mid, it["name"], it["protein_g"], it["eaten_pct"]))
        p_alert = protein_gap_alert(protein_days(rid, served_at[:10]), r["weight_kg"])
        if p_alert and not p_before:
            who = [c["name"] for c in db().execute("SELECT name FROM contacts WHERE resident_id = ?", (rid,))]
            msg = (f"{r['name']} ate under {p_alert['target_g']:.0f} g protein on each of the last {p_alert['days']} "
                   f"days (average {p_alert['mean_protein_g']:.0f} g).")
            if p_alert["most_left"]:
                ml = p_alert["most_left"]
                msg += f" Most often left: {ml['name']} ({ml['mean_eaten_pct']:.0f}% eaten)."
            else:
                msg += " Most of each dish was eaten, so the menu itself is short on protein."
            db().execute("INSERT INTO alerts (resident_id, created, message, notified) VALUES (?,?,?,?)",
                         (rid, served_at, msg, ", ".join(who)))
        alert = low_intake_alert(meals_of(rid)[0], r["low_pct"], r["streak"])
        if alert and not before:
            who = [c["name"] for c in db().execute("SELECT name FROM contacts WHERE resident_id = ?", (rid,))]
            msg = f"{r['name']} ate under {r['low_pct']:.0f}% of the last {alert['meals']} meals (average {alert['mean_eaten_pct']:.0f}%)."
            db().execute("INSERT INTO alerts (resident_id, created, message, notified) VALUES (?,?,?,?)",
                         (rid, served_at, msg, ", ".join(who)))
        db().commit()
        return meal_intake(served_g, left_g), alert

    def records_sql(args):
        filters = {key: str(args.get(key, "") or "") for key in ("resident", "source", "q", "from", "to")}
        try:
            page = max(1, int(args.get("page", 1)))
        except (TypeError, ValueError):
            page = 1
        filters["page"] = page
        where, params, resident_id = [], [], None
        if filters["resident"]:
            try:
                resident_id = int(filters["resident"])
            except ValueError:
                resident_id = None
            if resident_id is not None:
                where.append("m.resident_id = ?")
                params.append(resident_id)
        if filters["source"]:
            where.append("m.source = ?")
            params.append(filters["source"])
        if filters["q"]:
            term = filters["q"].replace("!", "!!").replace("%", "!%").replace("_", "!_")
            where.append("lower(COALESCE(m.label, '')) LIKE lower(?) ESCAPE '!'")
            params.append(f"%{term}%")
        for key, op in (("from", ">="), ("to", "<=")):
            try:
                value = date.fromisoformat(filters[key])
                if value.isoformat() == filters[key]:
                    where.append(f"substr(m.served_at, 1, 10) {op} ?")
                    params.append(value.isoformat())
            except ValueError:
                pass
        return (" WHERE " + " AND ".join(where) if where else ""), params, filters, resident_id

    def records_meals(where, params, limit=None, offset=0):
        query = ("SELECT m.*, r.name AS resident, r.low_pct FROM meals m "
                 "JOIN residents r ON r.id = m.resident_id" + where + " ORDER BY m.served_at DESC, m.id DESC")
        values = list(params)
        if limit is not None:
            query += " LIMIT ? OFFSET ?"
            values.extend((limit, offset))
        rows = db().execute(query, values).fetchall()
        ids = [row["id"] for row in rows]
        items = {}
        if ids:
            marks = ",".join("?" for _ in ids)
            for item in db().execute(f"SELECT meal_id, name FROM meal_items WHERE meal_id IN ({marks}) ORDER BY id", ids):
                items.setdefault(item["meal_id"], []).append(item["name"])
        result = []
        for row in rows:
            intake = meal_intake(row["served_g"], row["left_g"])
            pct = intake.get("eaten_pct")
            result.append({"id": row["id"], "served_at": row["served_at"], "resident_id": row["resident_id"],
                           "resident": row["resident"], "label": row["label"], "served_g": row["served_g"],
                           "left_g": row["left_g"], "eaten_pct": pct, "source": row["source"],
                           "capture_id": row["capture_id"], "low": pct is not None and pct < row["low_pct"],
                           "items": items.get(row["id"], [])})
        return result

    def records_context(args):
        where, params, filters, resident_id = records_sql(args)
        total = db().execute("SELECT COUNT(*) FROM meals m" + where, params).fetchone()[0]
        per_page = 50
        pages = max(1, (total + per_page - 1) // per_page)
        page = filters["page"]
        meals = records_meals(where, params, per_page, (page - 1) * per_page)
        start = (now() - timedelta(days=6)).isoformat()
        tiles = {
            "residents": db().execute("SELECT COUNT(*) FROM residents").fetchone()[0],
            "meals_total": db().execute("SELECT COUNT(*) FROM meals").fetchone()[0],
            "meals_today": db().execute("SELECT COUNT(*) FROM meals WHERE substr(served_at, 1, 10) = ?",
                                        (now().isoformat(),)).fetchone()[0],
            "eaten_pct_7d": db().execute(
                "SELECT 100.0 * SUM(served_g - left_g) / NULLIF(SUM(served_g), 0) FROM meals "
                "WHERE substr(served_at, 1, 10) >= ? AND substr(served_at, 1, 10) <= ?",
                (start, now().isoformat())).fetchone()[0],
            "alerts_7d": db().execute("SELECT COUNT(*) FROM alerts WHERE substr(created, 1, 10) >= ?",
                                      (start,)).fetchone()[0],
            "captures": len(capture_rows()),
            "alerting": [{"id": row["id"], "name": row["name"]}
                         for row in db().execute("SELECT * FROM residents ORDER BY name")
                         if summary(row)["alert"] is not None],
        }
        alert_where, alert_params = (" WHERE a.resident_id = ?", [resident_id]) if resident_id is not None else ("", [])
        alerts = [dict(row) for row in db().execute(
            "SELECT a.created, a.resident_id, r.name AS resident, a.message, a.notified "
            "FROM alerts a JOIN residents r ON r.id = a.resident_id" + alert_where +
            " ORDER BY a.created DESC, a.id DESC LIMIT 50", alert_params)]
        return {"filters": filters, "tiles": tiles, "meals": meals, "total": total, "page": page,
                "pages": pages, "per_page": per_page, "alerts": alerts,
                "captures": capture_rows(resident_id), "residents": [dict(r) for r in
                    db().execute("SELECT id, name FROM residents ORDER BY name")],
                "sources": [row[0] for row in db().execute(
                    "SELECT DISTINCT source FROM meals ORDER BY source")],
                "updated": datetime.now().strftime("%H:%M:%S")}

    @app.get("/")
    def home():
        cards = [summary(r) for r in db().execute("SELECT * FROM residents ORDER BY name")]
        return render_template("home.html", cards=cards, today=now())

    @app.get("/records")
    def records():
        return render_template("records.html", today=now(), rec=records_context(request.args))

    @app.get("/records/data")
    def records_data():
        return render_template("_records.html", rec=records_context(request.args))

    @app.get("/api/records")
    def api_records():
        return jsonify(records_context(request.args))

    @app.get("/records/meals.csv")
    def records_meals_csv():
        where, params, _filters, _resident_id = records_sql(request.args)
        meals = records_meals(where, params)
        output = io.StringIO(newline="")
        writer = csv.writer(output)
        writer.writerow(csv_safe(value) for value in (
            "id", "served_at", "resident", "label", "served_g", "left_g", "eaten_pct", "source",
            "capture_id", "items"))
        for meal in meals:
            writer.writerow(csv_safe(value) for value in (
                meal["id"], meal["served_at"], meal["resident"], meal["label"], meal["served_g"],
                meal["left_g"], meal["eaten_pct"], meal["source"], meal["capture_id"],
                ";".join(meal["items"])))
        return Response(output.getvalue(), mimetype="text/csv",
                        headers={"Content-Disposition": "attachment; filename=meals.csv"})

    @app.get("/records/captures.csv")
    def records_captures_csv():
        sync_captures()
        rows = db().execute("SELECT c.meal_id, c.phase, r.name AS resident, c.label, c.created, c.frames, "
                            "c.source, c.framesize, c.sensor, c.folder FROM captures c "
                            "LEFT JOIN residents r ON r.id = c.resident_id ORDER BY c.created DESC").fetchall()
        output = io.StringIO(newline="")
        writer = csv.writer(output)
        writer.writerow(csv_safe(value) for value in (
            "meal_id", "phase", "resident", "label", "created", "frames", "source", "framesize", "sensor", "folder"))
        for row in rows:
            writer.writerow(csv_safe(value) for value in row)
        return Response(output.getvalue(), mimetype="text/csv",
                        headers={"Content-Disposition": "attachment; filename=captures.csv"})

    def resident_form_values():
        f = request.form
        name = f.get("name", "").strip()
        if not name:
            return None
        try:
            age = int(f["age"]) if f.get("age", "").strip() else None
            weight = float(f["weight_kg"]) if f.get("weight_kg", "").strip() else None
            low_pct = min(100.0, max(1.0, float(f.get("low_pct") or 50)))
            streak = min(10, max(1, int(f.get("streak") or 3)))
        except (TypeError, ValueError):
            abort(400)
        return name, age, weight, f.get("notes", "").strip(), low_pct, streak

    @app.get("/residents/new")
    def resident_new():
        return render_template("resident_form.html", today=now(), r=None, contacts=[], action=url_for("residents_create"))

    @app.post("/residents")
    def residents_create():
        values = resident_form_values()
        if values is None:
            abort(400)
        rid = db().execute("INSERT INTO residents (name, age, weight_kg, notes, low_pct, streak) "
                           "VALUES (?,?,?,?,?,?)", values).lastrowid
        db().commit()
        return redirect(url_for("dashboard", rid=rid))

    @app.get("/r/<int:rid>/edit")
    def resident_edit(rid):
        r = resident(rid)
        contacts = db().execute("SELECT * FROM contacts WHERE resident_id = ? ORDER BY role, name", (rid,)).fetchall()
        return render_template("resident_form.html", today=now(), r=r, contacts=contacts,
                               action=url_for("resident_edit_save", rid=rid))

    @app.post("/r/<int:rid>/edit")
    def resident_edit_save(rid):
        resident(rid)
        values = resident_form_values()
        if values is None:
            abort(400)
        db().execute("UPDATE residents SET name = ?, age = ?, weight_kg = ?, notes = ?, low_pct = ?, streak = ? "
                     "WHERE id = ?", (*values, rid))
        db().commit()
        return redirect(url_for("dashboard", rid=rid))

    @app.post("/r/<int:rid>/contacts")
    def resident_contact_add(rid):
        resident(rid)
        name, role = request.form.get("name", "").strip(), request.form.get("role", "")
        if not name or role not in ("family", "doctor"):
            abort(400)
        db().execute("INSERT INTO contacts (resident_id, name, role, reach) VALUES (?,?,?,?)",
                     (rid, name, role, request.form.get("reach", "").strip() or None))
        db().commit()
        return redirect(url_for("resident_edit", rid=rid))

    @app.post("/r/<int:rid>/contacts/<int:cid>/delete")
    def resident_contact_delete(rid, cid):
        resident(rid)
        db().execute("DELETE FROM contacts WHERE id = ? AND resident_id = ?", (cid, rid))
        db().commit()
        return redirect(url_for("resident_edit", rid=rid))

    @app.post("/r/<int:rid>/delete")
    def resident_delete(rid):
        resident(rid)
        d = db()
        d.execute("DELETE FROM meal_items WHERE meal_id IN (SELECT id FROM meals WHERE resident_id = ?)", (rid,))
        d.execute("DELETE FROM meals WHERE resident_id = ?", (rid,))
        d.execute("DELETE FROM alerts WHERE resident_id = ?", (rid,))
        d.execute("DELETE FROM contacts WHERE resident_id = ?", (rid,))
        d.execute("UPDATE captures SET resident_id = NULL WHERE resident_id = ?", (rid,))
        d.execute("DELETE FROM residents WHERE id = ?", (rid,))
        d.commit()
        return redirect(url_for("home"))

    @app.post("/demo")
    def load_demo():
        if db().execute("SELECT 1 FROM residents LIMIT 1").fetchone():
            return "", 409
        seed(app, now())
        return redirect(url_for("home"))

    @app.get("/r/<int:rid>")
    def dashboard(rid):
        r = resident(rid)
        s = summary(r)
        today_meals = [m for m in s["meals"] if m["served_at"][:10] == now().isoformat()]
        contacts = db().execute("SELECT * FROM contacts WHERE resident_id = ? ORDER BY role, name", (rid,)).fetchall()
        alerts = db().execute("SELECT * FROM alerts WHERE resident_id = ? ORDER BY created DESC LIMIT 5", (rid,)).fetchall()
        return render_template("dashboard.html", s=s, r=r, today_meals=today_meals, contacts=contacts, alerts=alerts,
                               today=now(), recent=list(reversed(s["meals"]))[:12], captures=capture_rows(rid)[:10])

    @app.post("/r/<int:rid>/meals")
    def add_meal(rid):
        f = request.form
        served_at = f.get("served_at") or datetime.now().strftime("%Y-%m-%dT%H:%M")
        record_meal(rid, served_at, f.get("label", ""), float(f["served_g"]), float(f["left_g"]), "manual")
        return redirect(url_for("dashboard", rid=rid))

    @app.get("/r/<int:rid>/report")
    def report(rid):
        r = resident(rid)
        s = summary(r, days=7)
        return render_template("report.html", s=s, r=r, today=now())

    @app.post("/api/meals")
    def api_meal():
        j = request.get_json(force=True)
        source = j.get("source", "rig")
        try:
            rid = int(j["resident_id"])
            if "served_ml" in j:  # camera glasses: two reconstructed volumes, no scale
                photo = photo_intake(float(j["served_ml"]), float(j["left_ml"]))
                if photo["eaten_pct"] is None:
                    return jsonify(error=photo["status"]), 422
                # stored as a share of a nominal 100-unit serving; no grams are claimed
                served_g, left_g = 100.0, 100.0 - photo["eaten_pct"]
                source = j.get("source", "glasses")
            else:
                served_g, left_g = float(j["served_g"]), float(j["left_g"])
            items = [{"name": str(i["name"]).strip(), "protein_g": float(i["protein_g"]),
                      "eaten_pct": min(max(float(i["eaten_pct"]), 0.0), 100.0)} for i in j.get("items", [])]
        except (KeyError, TypeError, ValueError):
            return jsonify(error="resident_id plus served_g/left_g or served_ml/left_ml are required numbers; "
                                 "items need name, protein_g and eaten_pct"), 400
        intake, alert = record_meal(rid, j.get("when") or datetime.now().strftime("%Y-%m-%dT%H:%M"),
                                    j.get("label", ""), served_g, left_g, source, items)
        return jsonify(intake=intake, alert=alert), 201

    @app.get("/api/residents/<int:rid>/summary")
    def api_summary(rid):
        return jsonify(summary(resident(rid)))

    def glasses_base():
        h = app.config["GLASSES"].strip().rstrip("/")
        return h if h.startswith(("http://", "https://")) else f"http://{h}"

    def frame_urls(meal_id, phase):
        d = os.path.join(app.config["MEALS"], meal_id, phase)
        names = sorted(n for n in os.listdir(d) if n.endswith(".jpg")) if os.path.isdir(d) else []
        return [url_for("meal_frame", meal_id=meal_id, phase=phase, name=n) for n in names]

    def burst_target():
        f = request.form if request.form else (request.get_json(silent=True) or {})
        meal_id, phase = str(f.get("meal_id", "")).strip(), f.get("phase")
        if not MEAL_ID.match(meal_id):
            abort(make_response(jsonify(error="meal id: letters, digits, - and _ only (e.g. 2026-10-14-lunch)"), 400))
        if phase not in glasses_client.PHASES:
            abort(make_response(jsonify(error=f"phase must be one of {glasses_client.PHASES}"), 400))
        rid = f.get("resident_id")
        rid = int(rid) if str(rid or "").isdigit() else None
        if rid is not None and db().execute("SELECT 1 FROM residents WHERE id = ?", (rid,)).fetchone() is None:
            abort(make_response(jsonify(error="unknown resident"), 400))
        label = str(f.get("label", "")).strip()[:200]
        if phase == "cleared":  # the cleared burst belongs to the served burst's resident and dish
            served = db().execute("SELECT resident_id, label FROM captures WHERE meal_id = ? AND phase = 'served'",
                                  (meal_id,)).fetchone()
            if served:
                rid, label = served["resident_id"] if served["resident_id"] is not None else rid, served["label"] or label
        return meal_id, phase, rid, label

    def capture_folder(meal_id, phase):
        return os.path.abspath(os.path.join(app.config["MEALS"], meal_id, phase))

    def store_capture(meta, rid, label, source, replace=True):
        """One row per saved burst; the JPEGs stay in data/meals/<meal_id>/<phase>/."""
        folder = capture_folder(meta["meal_id"], meta["phase"])
        db().execute(f"INSERT OR {'REPLACE' if replace else 'IGNORE'} INTO captures (meal_id, phase, resident_id, label, created, frames, source, "
                     "framesize, sensor, folder) VALUES (?,?,?,?,?,?,?,?,?,?)",
                     (meta["meal_id"], meta["phase"], rid, label,
                      datetime.fromisoformat(meta["time_utc"]).astimezone().strftime("%Y-%m-%dT%H:%M:%S"),
                      meta["frames"], source, meta.get("framesize"), meta.get("sensor"), folder))
        db().commit()

    def sync_captures():
        """Index bursts saved outside the app (glasses_client.py) and drop rows whose folder was deleted."""
        root = app.config["MEALS"]
        known = {(r["meal_id"], r["phase"]): r["folder"] for r in db().execute("SELECT * FROM captures")}
        for (mid, ph), folder in known.items():
            if not os.path.exists(os.path.join(folder, "meta.json")):
                db().execute("DELETE FROM captures WHERE meal_id = ? AND phase = ?", (mid, ph))
        for mid in sorted(os.listdir(root)) if os.path.isdir(root) else []:
            for ph in glasses_client.PHASES:
                mp = os.path.join(root, mid, ph, "meta.json")
                if MEAL_ID.match(mid) and (mid, ph) not in known and os.path.exists(mp):
                    try:
                        with open(mp) as fh:
                            meta = json.load(fh)
                        store_capture(meta, None, "", "glasses" if meta.get("fw") != "browser-webcam" else "webcam",
                                      replace=False)  # never overwrite a row the app saved meanwhile
                    except (OSError, ValueError, KeyError):
                        continue
        db().commit()

    analysis_locks, analysis_locks_lock = {}, threading.Lock()
    pending_analyses, pending_analyses_lock = set(), threading.Lock()
    unavailable_message = "install requirements-food.txt to identify food"

    def analysis_lock(meal_id):
        with analysis_locks_lock:
            return analysis_locks.setdefault(meal_id, threading.Lock())

    def analysis_data(meal_id):
        row = db().execute("SELECT * FROM analyses WHERE meal_id = ?", (meal_id,)).fetchone()
        if row is None:
            return None
        result = dict(row)
        for key in ("foods", "items"):
            result[key] = json.loads(result[key]) if result[key] else None
        return result

    def save_analysis(meal_id, status, foods=None, items=None, method=None, eaten_pct=None, protein_g=None, error=None):
        db().execute("INSERT INTO analyses (meal_id, updated, status, foods, items, method, eaten_pct, protein_g, error) "
                     "VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(meal_id) DO UPDATE SET "
                     "updated=excluded.updated, status=excluded.status, foods=excluded.foods, items=excluded.items, "
                     "method=excluded.method, eaten_pct=excluded.eaten_pct, protein_g=excluded.protein_g, error=excluded.error",
                     (meal_id, datetime.now().isoformat(timespec="seconds"), status,
                      json.dumps(foods, ensure_ascii=False) if foods is not None else None,
                      json.dumps(items, ensure_ascii=False) if items is not None else None,
                      method, eaten_pct, protein_g, error))
        db().commit()

    def analysis_tools():
        try:
            import cv2
            import food_id
            import plate_items
            if not food_id.available():
                return None
            return cv2, food_id, plate_items
        except Exception:
            return None

    def centre_frame(cv2, meal_id, phase):
        folder = capture_folder(meal_id, phase)
        frames = sorted(name for name in os.listdir(folder) if name.endswith(".jpg"))
        if not frames:
            raise ValueError(f"no frames in {phase} burst")
        image = cv2.imread(os.path.join(folder, frames[len(frames) // 2]))
        if image is None:
            raise ValueError(f"could not read centre frame from {phase} burst")
        return image

    def identify_served(meal_id, cv2, food_id):
        save_analysis(meal_id, "identifying")
        image = centre_frame(cv2, meal_id, "served")
        catalog = load_foods(app.config["FOODS"])
        names = [food["name"] for food in catalog]
        if not names:
            raise ValueError("food list is empty")
        foods = food_id.identify(image, names)
        if not foods:
            raise ValueError("no food identified")
        save_analysis(meal_id, "identified", foods=foods)
        return foods

    def analyse_cleared(meal_id, served_image, cleared_image, foods, cv2, food_id, plate_items):
        catalog = {food["name"].casefold(): food["protein_g"] for food in load_foods(app.config["FOODS"])}
        names = [food["name"] for food in foods]
        save_analysis(meal_id, "analysing", foods=foods)
        method, eaten_pct = None, None
        final_items = []
        if len(names) >= 2:
            try:
                clusters = plate_items.items_eaten(served_image, cleared_image, len(names))
            except ValueError:
                clusters = None
            if clusters is not None:
                served_view, _ = plate_items.view(served_image)
                n = served_view.shape[0]
                regions = []
                for item in clusters:
                    cx, cy = n / 2 + item["x"] * 1000, n / 2 - item["y"] * 1000
                    x, y = int(round(cx)), int(round(cy))
                    regions.append(served_view[max(0, y - 40):min(n, y + 40),
                                               max(0, x - 40):min(n, x + 40)])
                assigned = food_id.classify_regions(regions, names)
                grouped = {}
                for cluster, name in zip(clusters, assigned):
                    area = max(0.0, float(cluster["served_cm2"]))
                    pct = min(max(float(cluster["eaten_pct"]), 0.0), 100.0)
                    if area:
                        item = grouped.setdefault(name, {"area": 0.0, "eaten": 0.0})
                        item["area"] += area
                        item["eaten"] += area * pct
                total_area = sum(item["area"] for item in grouped.values())
                if total_area:
                    eaten_pct = sum(item["eaten"] for item in grouped.values()) / total_area
                    for name in names:
                        item = grouped.get(name)
                        pct = item["eaten"] / item["area"] if item else eaten_pct
                        final_items.append({"name": name, "eaten_pct": round(pct, 1),
                                            "protein_g": float(catalog.get(name.casefold(), 0))})
                    method = clusters[0].get("method", "mat")
        if not final_items:
            result = plate_items.plate_eaten(served_image, cleared_image)
            eaten_pct = float(result["eaten_pct"])
            method = result["method"]
            final_items = [{"name": name, "eaten_pct": round(eaten_pct, 1),
                            "protein_g": float(catalog.get(name.casefold(), 0))} for name in names]
        protein_g = sum(item["protein_g"] * item["eaten_pct"] / 100 for item in final_items)
        save_analysis(meal_id, "done", foods=foods, items=final_items, method=method,
                      eaten_pct=float(eaten_pct), protein_g=protein_g)
        served = db().execute("SELECT resident_id, label, created FROM captures "
                              "WHERE meal_id = ? AND phase = 'served'", (meal_id,)).fetchone()
        if (served and served["resident_id"] is not None and
                db().execute("SELECT 1 FROM residents WHERE id = ?", (served["resident_id"],)).fetchone() and
                db().execute("SELECT 1 FROM meals WHERE capture_id = ? LIMIT 1", (meal_id,)).fetchone() is None):
            label = served["label"] or ", ".join(food["name"].capitalize() for food in foods)
            meal_items = [{"name": item["name"].capitalize(), "protein_g": item["protein_g"],
                           "eaten_pct": item["eaten_pct"]} for item in final_items]
            try:
                record_meal(served["resident_id"], served["created"][:16], label, 100, 100 - eaten_pct,
                            "photo", meal_items, capture_id=meal_id)
            except sqlite3.IntegrityError:
                db().rollback()

    def analyse_locked(meal_id, phase, force=False):
        tools = analysis_tools()
        if tools is None:
            previous = analysis_data(meal_id)
            save_analysis(meal_id, "unavailable", foods=previous.get("foods") if previous else None,
                          error=unavailable_message)
            return
        cv2, food_id, plate_items = tools
        if phase == "served":
            current = analysis_data(meal_id)
            if not force and current and current["status"] == "done":
                return
            foods = identify_served(meal_id, cv2, food_id)
            if db().execute("SELECT 1 FROM captures WHERE meal_id = ? AND phase = 'cleared'",
                            (meal_id,)).fetchone():
                analyse_cleared(meal_id, centre_frame(cv2, meal_id, "served"),
                                centre_frame(cv2, meal_id, "cleared"), foods, cv2, food_id, plate_items)
        elif phase == "cleared":
            current = analysis_data(meal_id)
            if current and current["status"] == "done":
                return
            foods = current["foods"] if current and current["status"] in ("identified", "done") else None
            if not foods:
                foods = identify_served(meal_id, cv2, food_id)
            analyse_cleared(meal_id, centre_frame(cv2, meal_id, "served"),
                            centre_frame(cv2, meal_id, "cleared"), foods, cv2, food_id, plate_items)

    def save_analysis_error(meal_id, error):
        previous = analysis_data(meal_id)
        save_analysis(meal_id, "error", foods=previous.get("foods") if previous else None,
                      items=previous.get("items") if previous else None,
                      method=previous.get("method") if previous else None,
                      eaten_pct=previous.get("eaten_pct") if previous else None,
                      protein_g=previous.get("protein_g") if previous else None, error=str(error))

    def analyse(meal_id, phase):
        try:
            with analysis_lock(meal_id):
                analyse_locked(meal_id, phase)
        except Exception as error:
            app.logger.exception("Food analysis failed for capture %s", meal_id)
            try:
                save_analysis_error(meal_id, error)
            except Exception:
                app.logger.exception("Could not save food analysis error for capture %s", meal_id)

    def reanalyse(meal_id):
        try:
            with analysis_lock(meal_id):
                tools = analysis_tools()
                if tools is None:
                    previous = analysis_data(meal_id)
                    save_analysis(meal_id, "unavailable", foods=previous.get("foods") if previous else None,
                                  error=unavailable_message)
                    return
                cv2, food_id, plate_items = tools
                foods = identify_served(meal_id, cv2, food_id)
                if db().execute("SELECT 1 FROM captures WHERE meal_id = ? AND phase = 'cleared'",
                                (meal_id,)).fetchone():
                    analyse_cleared(meal_id, centre_frame(cv2, meal_id, "served"),
                                    centre_frame(cv2, meal_id, "cleared"), foods, cv2, food_id, plate_items)
        except Exception as error:
            app.logger.exception("Food analysis failed for capture %s", meal_id)
            try:
                save_analysis_error(meal_id, error)
            except Exception:
                app.logger.exception("Could not save food analysis error for capture %s", meal_id)

    def start_analysis_thread(meal_id, target, *args):
        key = (meal_id, target.__name__, args)
        with pending_analyses_lock:
            if key in pending_analyses:
                return
            pending_analyses.add(key)

        def run():
            try:
                with app.app_context():
                    target(meal_id, *args)
            finally:
                with pending_analyses_lock:
                    pending_analyses.discard(key)

        try:
            threading.Thread(target=run, daemon=True).start()
        except Exception as error:
            with pending_analyses_lock:
                pending_analyses.discard(key)
            app.logger.exception("Could not start food analysis for capture %s", meal_id)
            try:
                save_analysis_error(meal_id, error)
            except Exception:
                app.logger.exception("Could not save food analysis error for capture %s", meal_id)

    def dispatch_analysis(meal_id, phase):
        mode = app.config.get("ANALYSE", "thread")
        if mode == "off":
            return
        if mode == "sync":
            analyse(meal_id, phase)
            return
        start_analysis_thread(meal_id, analyse, phase)

    def dispatch_reanalysis(meal_id):
        mode = app.config.get("ANALYSE", "thread")
        if mode == "off":
            return
        if mode == "sync":
            reanalyse(meal_id)
            return
        start_analysis_thread(meal_id, reanalyse)

    def capture_rows(rid=None):
        sync_captures()
        q = ("SELECT c.*, r.name AS resident, linked.served_g AS recorded_served_g, "
             "linked.left_g AS recorded_left_g, a.updated AS analysis_updated, a.status AS analysis_status, "
             "a.foods AS analysis_foods, a.items AS analysis_items, a.method AS analysis_method, "
             "a.eaten_pct AS analysis_eaten_pct, a.protein_g AS analysis_protein_g, a.error AS analysis_error "
             "FROM captures c LEFT JOIN residents r ON r.id = c.resident_id "
             "LEFT JOIN meals linked ON linked.capture_id = c.meal_id "
             "LEFT JOIN analyses a ON a.meal_id = c.meal_id"
             + (" WHERE c.resident_id = ?" if rid else "") + " ORDER BY c.created DESC")
        meals = {}
        for c in db().execute(q, (rid,) if rid else ()):
            m = meals.setdefault(c["meal_id"], {"meal_id": c["meal_id"], "resident": None, "resident_id": None,
                                                "label": "", "created": c["created"], "recorded": None,
                                                "analysis": None})
            urls = frame_urls(c["meal_id"], c["phase"])
            m[c["phase"]] = dict(c, thumb=urls[len(urls) // 2] if urls else None)
            if c["recorded_served_g"] is not None:
                m["recorded"] = meal_intake(c["recorded_served_g"], c["recorded_left_g"]).get("eaten_pct")
            if c["analysis_status"] is not None:
                m["analysis"] = {"updated": c["analysis_updated"], "status": c["analysis_status"],
                                 "foods": json.loads(c["analysis_foods"]) if c["analysis_foods"] else [],
                                 "items": json.loads(c["analysis_items"]) if c["analysis_items"] else [],
                                 "method": c["analysis_method"], "eaten_pct": c["analysis_eaten_pct"],
                                 "protein_g": c["analysis_protein_g"], "error": c["analysis_error"]}
            m["resident"] = m["resident"] or c["resident"]
            m["resident_id"] = m["resident_id"] or c["resident_id"]
            m["label"] = m["label"] or c["label"]
        return sorted(meals.values(), key=lambda m: m["created"], reverse=True)

    @app.get("/capture")
    def capture():
        residents = db().execute("SELECT id, name FROM residents ORDER BY name").fetchall()
        return render_template("capture.html", today=now(), glasses=app.config["GLASSES"], residents=residents,
                               burst_frames=13, burst_gap_ms=350, captures=capture_rows(),
                               store=os.path.abspath(app.config["MEALS"]))

    @app.get("/capture/table")
    def capture_table():
        return render_template("_captures.html", captures=capture_rows())

    @app.get("/api/captures")
    def api_captures():
        return jsonify(capture_rows())

    @app.get("/capture/m/<meal_id>")
    def capture_detail(meal_id):
        m = next((x for x in capture_rows() if x["meal_id"] == meal_id), None)
        if m is None:
            abort(404)
        frames = {ph: frame_urls(meal_id, ph) for ph in glasses_client.PHASES}
        row = db().execute("SELECT m.*, r.name AS resident FROM meals m "
                           "JOIN residents r ON r.id = m.resident_id WHERE m.capture_id = ? ORDER BY m.id LIMIT 1",
                           (meal_id,)).fetchone()
        meal = dict(row, **meal_intake(row["served_g"], row["left_g"])) if row else None
        residents = db().execute("SELECT id, name FROM residents ORDER BY name").fetchall()
        return render_template("capture_detail.html", today=now(), m=m, frames=frames, meal=meal, residents=residents)

    @app.post("/capture/m/<meal_id>/record")
    def capture_record(meal_id):
        if not MEAL_ID.match(meal_id):
            abort(404)
        bursts = {row["phase"]: row for row in db().execute(
            "SELECT * FROM captures WHERE meal_id = ? AND phase IN ('served', 'cleared')", (meal_id,))}
        if "served" not in bursts or "cleared" not in bursts:
            return "", 409
        if db().execute("SELECT 1 FROM meals WHERE capture_id = ? LIMIT 1", (meal_id,)).fetchone():
            return "", 409
        served = bursts["served"]
        raw_rid = request.form.get("resident_id", "").strip()
        try:
            rid = int(raw_rid) if raw_rid else served["resident_id"]
        except ValueError:
            return "", 400
        if rid is None or db().execute("SELECT 1 FROM residents WHERE id = ?", (rid,)).fetchone() is None:
            return "", 400
        label = request.form.get("label", "").strip() or served["label"] or ""
        pct_text = request.form.get("eaten_pct", "").strip()
        served_text, left_text = request.form.get("served_g", "").strip(), request.form.get("left_g", "").strip()
        items_text = request.form.get("items", "")
        items = [name.strip() for name in items_text.split(",") if name.strip()]
        if served_text and left_text:
            try:
                served_g, left_g = float(served_text), float(left_text)
                if served_g <= 0 or left_g < 0 or left_g > served_g:
                    return "", 400
            except ValueError:
                return "", 400
            source = "scale"
            pct = meal_intake(served_g, left_g).get("eaten_pct")
        elif pct_text:
            try:
                pct = float(pct_text)
                if not 0 <= pct <= 100:
                    return "", 400
            except ValueError:
                return "", 400
            served_g, left_g, source = 100.0, 100.0 - pct, "photo"
        else:
            return "", 400
        protein = {food["name"].casefold(): food["protein_g"] for food in load_foods(app.config["FOODS"])}
        item_rows = [{"name": name, "protein_g": protein.get(name.casefold(), 0), "eaten_pct": pct}
                     for name in items]
        try:
            record_meal(rid, served["created"][:16], label, served_g, left_g, source, item_rows,
                        capture_id=meal_id)
        except sqlite3.IntegrityError:
            db().rollback()
            return "", 409
        return redirect(url_for("capture_detail", meal_id=meal_id))

    @app.post("/capture/m/<meal_id>/analyse")
    def capture_analyse(meal_id):
        if not MEAL_ID.match(meal_id) or db().execute("SELECT 1 FROM captures WHERE meal_id = ?", (meal_id,)).fetchone() is None:
            abort(404)
        dispatch_reanalysis(meal_id)
        return redirect(url_for("capture_detail", meal_id=meal_id))

    @app.post("/capture/m/<meal_id>/unrecord")
    def capture_unrecord(meal_id):
        db().execute("DELETE FROM meal_items WHERE meal_id IN (SELECT id FROM meals WHERE capture_id = ?)",
                     (meal_id,))
        db().execute("DELETE FROM meals WHERE capture_id = ?", (meal_id,))
        db().commit()
        return redirect(url_for("capture_detail", meal_id=meal_id))

    @app.post("/capture/m/<meal_id>/delete")
    def capture_delete(meal_id):
        if not MEAL_ID.match(meal_id):
            abort(404)
        shutil.rmtree(os.path.join(app.config["MEALS"], meal_id), ignore_errors=True)
        db().execute("DELETE FROM captures WHERE meal_id = ?", (meal_id,))
        db().execute("DELETE FROM analyses WHERE meal_id = ?", (meal_id,))
        db().commit()
        return redirect(url_for("capture"))

    @app.post("/capture/settings")
    def capture_settings():
        host = (request.get_json(silent=True) or request.form).get("glasses", "").strip()
        if not host or any(c.isspace() for c in host):
            return jsonify(error="enter the glasses IP address or hostname"), 400
        app.config["GLASSES"] = host
        return jsonify(glasses=host)

    @app.get("/capture/glasses/status")
    def glasses_status():
        try:
            return jsonify(ok=True, host=app.config["GLASSES"], **glasses_client.status(glasses_base(), timeout=3))
        except GLASSES_ERRORS as e:
            return jsonify(ok=False, host=app.config["GLASSES"], error=str(e)), 502

    @app.get("/capture/glasses/frame")
    def glasses_frame():
        try:
            jpg = glasses_client.preview(glasses_base(), timeout=5)
        except GLASSES_ERRORS as e:
            return jsonify(error=f"glasses not reachable at {app.config['GLASSES']}: {e}"), 502
        return Response(jpg, mimetype="image/jpeg", headers={"Cache-Control": "no-store"})

    @app.post("/capture/glasses/burst")
    def glasses_burst():
        meal_id, phase, rid, label = burst_target()
        try:
            glasses_client.check_meal_phase(app.config["MEALS"], meal_id, phase)
            st, frames = glasses_client.take_burst(glasses_base())
            meta = glasses_client.save_meal_phase(app.config["MEALS"], meal_id, phase, st, frames)
        except GLASSES_ERRORS as e:
            return jsonify(error=str(e)), 409 if isinstance(e, glasses_client.GlassesError) else 502
        store_capture(meta, rid, label, "glasses")
        dispatch_analysis(meal_id, phase)
        return jsonify(meta=meta, frames=frame_urls(meal_id, phase), folder=capture_folder(meal_id, phase)), 201

    @app.post("/capture/upload")
    def capture_upload():
        """Burst taken in the browser (webcam): JPEG files in the `frames` field."""
        meal_id, phase, rid, label = burst_target()
        frames = [f.read() for f in request.files.getlist("frames")]
        if not frames:
            return jsonify(error="no frames received"), 400
        if any(not f.startswith(b"\xff\xd8") for f in frames):
            return jsonify(error="frames must be JPEG"), 400
        st = {"burst_id": 0, "frames": len(frames), "burst_frames": len(frames), "firmware": "browser-webcam",
              "framesize": request.form.get("framesize")}
        try:
            meta = glasses_client.save_meal_phase(app.config["MEALS"], meal_id, phase, st, frames)
        except glasses_client.GlassesError as e:
            return jsonify(error=str(e)), 409
        store_capture(meta, rid, label, "webcam")
        dispatch_analysis(meal_id, phase)
        return jsonify(meta=meta, frames=frame_urls(meal_id, phase), folder=capture_folder(meal_id, phase)), 201

    @app.get("/capture/meals/<meal_id>/<phase>/<name>")
    def meal_frame(meal_id, phase, name):
        if not MEAL_ID.match(meal_id) or phase not in glasses_client.PHASES:
            abort(404)
        return send_from_directory(os.path.join(app.config["MEALS"], meal_id, phase), name)

    @app.template_filter("pct")
    def pct(v):
        return "–" if v is None else f"{v:.0f}%"

    @app.template_filter("hm")
    def hm(v):
        t = datetime.fromisoformat(v)  # no "%-I": Windows strftime rejects it
        return f"{t.hour % 12 or 12}:{t:%M %p}"

    @app.template_filter("dshort")
    def dshort(v):
        d = date.fromisoformat(v[:10])
        return f"{d:%a} {d.day}"

    @app.template_filter("dlong")
    def dlong(d):
        return f"{d:%A}, {d.day} {d:%B %Y}"

    app.jinja_env.globals.update(LOW_MEAL_PCT=LOW_MEAL_PCT, LOW_STREAK=LOW_STREAK)
    app.record_meal = record_meal
    app.db = db
    return app


MENU = {8: ["Idli, sambar", "Pongal, chutney", "Upma", "Dosa, chutney", "Ragi porridge"],
        13: ["Rice, dal, beans poriyal", "Rice, sambar, cabbage", "Curd rice, pickle", "Rice, rasam, keerai", "Chapati, dal"],
        19: ["Chapati, mixed veg", "Idiyappam, kurma", "Rice, dal", "Dosa, sambar", "Wheat upma"]}


# Illustrative protein per served portion (g) for the demo only; a kitchen enters
# its own values from its recipes or IFCT 2017.
DEMO_PROTEIN = {"idli": 6, "sambar": 6, "pongal": 8, "chutney": 2, "upma": 5, "dosa": 6, "ragi porridge": 8,
                "rice": 5, "dal": 9, "beans poriyal": 3, "cabbage": 2, "curd rice": 8, "pickle": 0, "rasam": 2,
                "keerai": 3, "chapati": 6, "mixed veg": 3, "idiyappam": 3, "kurma": 6, "wheat upma": 5, "milk": 8,
                "curd": 6}
PROTEIN_RICH = {"dal", "sambar", "kurma", "milk", "curd", "curd rice", "pongal"}


def seed(app: Flask, today: date, days: int = 14):
    """Fictional demo data: one resident eating well, one whose intake falls over the last week."""
    rnd = random.Random(3)
    with app.app_context():
        d = app.db()
        d.executescript("DELETE FROM residents; DELETE FROM contacts; DELETE FROM meals; DELETE FROM alerts;")
        people = [("Lakshmi Narayanan", 78, "Type 2 diabetes. Prefers soft food.", False,
                   [("Priya (daughter)", "family", "+91 98xxx xxx21"), ("Dr. R. Meenakshi", "doctor", "Geriatric clinic")]),
                  ("Abdul Kareem", 84, "Recovering from a fall, on new medication since last week.", True,
                   [("Imran (son)", "family", "+971 5x xxx xx48"), ("Dr. S. Varadharajan", "doctor", "Family physician")])]
        d.execute("DELETE FROM meal_items")
        d.execute("UPDATE captures SET resident_id = NULL")
        for (name, age, notes, declining, contacts), kg in zip(people, (46, 58)):
            rid = d.execute("INSERT INTO residents (name, age, notes, weight_kg) VALUES (?,?,?,?)",
                            (name, age, notes, kg)).lastrowid
            for c in contacts:
                d.execute("INSERT INTO contacts (resident_id, name, role, reach) VALUES (?,?,?,?)", (rid, *c))
            d.commit()
            for k in range(days):
                day = today - timedelta(days=days - 1 - k)
                for hour, items in MENU.items():
                    if day == today and hour > 13:
                        continue
                    served = rnd.uniform(230, 420) if hour != 8 else rnd.uniform(180, 300)
                    eaten = rnd.uniform(0.7, 0.98)
                    if declining and k >= days - 6:
                        eaten = max(0.15, 0.72 - 0.09 * (k - (days - 6)) + rnd.uniform(-0.05, 0.05))
                    when = f"{day.isoformat()}T{hour:02d}:{rnd.randint(0, 40):02d}"
                    label = rnd.choice(items) + {8: ", milk", 13: ", curd", 19: ", milk"}[hour]
                    parts = []
                    for n in label.split(", "):
                        e = eaten * (0.45 if declining and k >= days - 6 and n in PROTEIN_RICH else 1.0)
                        e = min(1.0, max(0.0, e + rnd.uniform(-0.08, 0.08)))
                        parts.append({"name": n.capitalize(), "protein_g": DEMO_PROTEIN.get(n, 3),
                                      "eaten_pct": round(100 * e)})
                    app.record_meal(rid, when, label, round(served),
                                    round(served * (1 - eaten)), "glasses" if rnd.random() < 0.8 else "manual", parts)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--seed", action="store_true")
    ap.add_argument("--port", type=int, default=5000)
    ap.add_argument("--glasses", help="camera glasses IP/hostname (default: assistvision-glasses.local)")
    a = ap.parse_args()
    application = create_app(glasses=a.glasses)
    if a.seed:
        seed(application, date.today())
    application.run(host="0.0.0.0", port=a.port)
