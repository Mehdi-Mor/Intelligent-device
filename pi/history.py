# Smart Desk Guardian - the Pi's "brain" (history.py, version 3)
#
# It listens to the Arduino over MQTT, remembers everything in a small
# SQLite database (sdg.db), LEARNS what is normal for the user and ACTS on it:
#   - personal sitting limit = average of the last 14 days + 15 %
#     (very short sessions under 5 min are ignored: they are just quick
#      auto-away moments and would make the average too low)
#   - if the user often ignores the "time for a break" warning,
#     the limit becomes 10 % stricter
#   - if the user is STILL sitting after a warning, it warns again, stronger
#
# Start it:            venv/bin/python history.py
# Start it for a demo: venv/bin/python history.py --demo   (minutes become seconds)

import json
import sqlite3
import sys
import threading
import time
import paho.mqtt.client as mqtt
from flask import Flask, jsonify
from flask_cors import CORS

DEMO = "--demo" in sys.argv

# ---------- Settings ----------
DEFAULT_SIT = 50        # minutes: used while the Pi is still learning
DEFAULT_BPM = 100       # beats per minute: used while the Pi is still learning
DAYS_TO_LEARN = 3       # days of data needed before the Pi trusts the average
WINDOW_DAYS = 14        # only the last 14 days count, so the limit follows new habits
SHORT_SESSION = 5       # sessions shorter than this (minutes) are ignored when learning
TOO_CLOSE_CM = 50       # same values as the Arduino
TOO_DARK = 200

# Timings in seconds. In demo mode everything happens much faster.
COOLDOWN = 30 if DEMO else 300          # same warning type at most once per 5 min
ESCALATE_AFTER = 60 if DEMO else 600    # still sitting 10 min after a warning = warn again
REACT_WINDOW = 60 if DEMO else 600      # stood up within 10 min of a warning = "reacted"

# ---------- 1. The database ----------
db = sqlite3.connect("sdg.db", check_same_thread=False)
lock = threading.Lock()   # MQTT and the web pages run at the same time: one at a time in the db

db.execute("CREATE TABLE IF NOT EXISTS sessions (ended TEXT, minutes INTEGER)")
columns = [row[1] for row in db.execute("PRAGMA table_info(sessions)")]
if "started" not in columns:   # upgrade an old sdg.db from version 1 or 2 without losing it
    db.execute("ALTER TABLE sessions ADD COLUMN started TEXT")
if "reason" not in columns:
    db.execute("ALTER TABLE sessions ADD COLUMN reason TEXT")
db.execute("CREATE TABLE IF NOT EXISTS heart (measured TEXT, bpm INTEGER)")
# every warning: when, which kind, the text, and did the user react (1 yes, 0 no, empty = unknown)
db.execute("CREATE TABLE IF NOT EXISTS warnings (at TEXT, type TEXT, msg TEXT, reacted INTEGER)")
# one row per minute instead of one every 2 seconds (keeps the file small)
db.execute("CREATE TABLE IF NOT EXISTS minutes (at TEXT, distance REAL, light REAL, sitting REAL)")
db.commit()


def sql(query, params=()):
    """Run one SQL command safely and return all rows."""
    with lock:
        rows = db.execute(query, params).fetchall()
        db.commit()
        return rows


# ---------- 2. Learning: what is normal for this user? ----------
def sitting_limit():
    since = f"-{WINDOW_DAYS} days"
    days, average, ignored = sql(
        "SELECT COUNT(DISTINCT date(ended)), AVG(minutes), "
        "  (SELECT COUNT(*) FROM sessions WHERE minutes < ? AND date(ended) >= date('now', 'localtime', ?)) "
        "FROM sessions WHERE minutes >= ? AND date(ended) >= date('now', 'localtime', ?)",
        (SHORT_SESSION, since, SHORT_SESSION, since))[0]
    ignore_rate = ignored_warnings_rate()
    if days < DAYS_TO_LEARN:
        return {"limit": DEFAULT_SIT, "days": days, "learning": True,
                "average": None, "short_ignored": ignored, "ignore_rate": ignore_rate, "stricter": False}
    limit = average * 1.15                       # normal + 15 %
    stricter = ignore_rate is not None and ignore_rate > 0.5
    if stricter:
        limit = limit * 0.9                      # warnings are often ignored: be 10 % stricter
    return {"limit": round(limit), "days": days, "learning": False, "average": round(average, 1),
            "short_ignored": ignored, "ignore_rate": ignore_rate, "stricter": stricter}


def ignored_warnings_rate():
    """Share of sitting warnings the user ignored (last 14 days). None if fewer than 3."""
    count, reacted = sql("SELECT COUNT(*), SUM(reacted) FROM warnings WHERE type = 'sitting' "
                         "AND reacted IS NOT NULL AND date(at) >= date('now', 'localtime', ?)",
                         (f"-{WINDOW_DAYS} days",))[0]
    if count < 3:
        return None
    return round(1 - reacted / count, 2)


def heart_limit():
    days, average = sql("SELECT COUNT(DISTINCT date(measured)), AVG(bpm) FROM heart")[0]
    if days < DAYS_TO_LEARN:
        return DEFAULT_BPM
    return round(average * 1.15)


# ---------- 3. Acting: send warnings ----------
last_alert = {}          # when each type of alert was last sent
sit_warning = None       # the open sitting warning: {"row": id, "at": time, "level": 1, 2, ...}


def log_warning(kind, text):
    with lock:
        row = db.execute("INSERT INTO warnings VALUES (datetime('now', 'localtime'), ?, ?, NULL)",
                         (kind, text)).lastrowid
        db.commit()
    return row


def send_alert(client, kind, text, force=False):
    if not force and time.time() - last_alert.get(kind, 0) < COOLDOWN:
        return None
    last_alert[kind] = time.time()
    client.publish("sdg/alerts", json.dumps({"type": kind, "msg": text}))
    print("ALERT:", text)
    return log_warning(kind, text)


def check_sitting(client, data):
    global sit_warning
    if not data["sitting"]:
        return
    limit = sitting_limit()["limit"]
    if sit_warning is None and data["sit_minutes"] > limit:
        row = send_alert(client, "sitting", f"You have been sitting for {data['sit_minutes']} min. "
                                            f"Your normal is {limit} min. Time for a break!")
        if row:
            sit_warning = {"row": row, "at": time.time(), "level": 1}
    elif sit_warning and time.time() - sit_warning["at"] > ESCALATE_AFTER:
        # still sitting long after the warning: the user ignored it -> warn again, stronger
        sql("UPDATE warnings SET reacted = 0 WHERE rowid = ?", (sit_warning["row"],))
        sit_warning["level"] += 1
        row = send_alert(client, "sitting", f"Still sitting ({data['sit_minutes']} min)! "
                                            f"Warning {sit_warning['level']}: please stand up now.",
                         force=True)
        sit_warning.update(row=row, at=time.time())


def session_stopped(data):
    """The user stood up: save the session and check if they reacted to a warning."""
    global sit_warning
    minutes = data.get("duration_s", 0) // 60
    reason = data.get("reason", "button")
    sql("INSERT INTO sessions (started, ended, minutes, reason) VALUES "
        "(datetime('now', 'localtime', ?), datetime('now', 'localtime'), ?, ?)",
        (f"-{data.get('duration_s', 0)} seconds", minutes, reason))
    print("Saved a session of", minutes, "minutes, ended by", reason)
    if sit_warning:
        reacted = 1 if time.time() - sit_warning["at"] <= REACT_WINDOW else 0
        sql("UPDATE warnings SET reacted = ? WHERE rowid = ? AND reacted IS NULL",
            (reacted, sit_warning["row"]))
        print("The user", "reacted to" if reacted else "ignored", "the warning")
    sit_warning = None


# ---------- 4. Remembering: desk warnings and one row per minute ----------
desk_warnings_on = set()   # Arduino warnings that are on right now
minute_values = []         # readings of the current minute
current_minute = None


def remember_reading(data):
    global current_minute
    # log Arduino warnings once, when they START (not every 2 seconds)
    now_on = set()
    if 0 < data["distance"] < TOO_CLOSE_CM:
        now_on.add("close")
    if data["light"] < TOO_DARK:
        now_on.add("dark")
    texts = {"close": "Too close to the screen", "dark": "Too dark"}
    for kind in now_on - desk_warnings_on:
        log_warning(kind, texts[kind])
    desk_warnings_on.clear()
    desk_warnings_on.update(now_on)

    # average everything per minute
    minute = time.strftime("%Y-%m-%d %H:%M")
    if minute != current_minute and minute_values:
        n = len(minute_values)
        sql("INSERT INTO minutes VALUES (?, ?, ?, ?)",
            (current_minute + ":00",
             round(sum(r["distance"] for r in minute_values) / n, 1),
             round(sum(r["light"] for r in minute_values) / n, 1),
             round(sum(1 for r in minute_values if r["sitting"]) / n, 2)))
        minute_values.clear()
    current_minute = minute
    minute_values.append(data)


# ---------- 5. What to do when a message arrives ----------
last_heart_save = 0
last_fake = 0   # fake_desk.py is running: ignore the real desk for a moment


def on_message(client, userdata, msg):
    global last_heart_save, last_fake, sit_warning
    try:
        data = json.loads(msg.payload)
    except ValueError:
        return
    if not isinstance(data, dict):
        return
    if data.get("fake"):
        last_fake = time.time()
    elif time.time() - last_fake < 10:
        return   # a demo is playing: don't mix it with the real desk

    try:
        if msg.topic == "sdg/session":
            if data.get("event") == "start":
                sit_warning = None
            elif data.get("event") == "stop":
                session_stopped(data)

        if msg.topic == "sdg/readings":
            remember_reading(data)
            check_sitting(client, data)
            if data["bpm"] > 0:
                # the Arduino repeats the same result for 1 minute, so save it only once
                if time.time() - last_heart_save > 60:
                    sql("INSERT INTO heart VALUES (datetime('now', 'localtime'), ?)", (data["bpm"],))
                    last_heart_save = time.time()
                bpm_limit = heart_limit()
                if data["bpm"] > bpm_limit:
                    send_alert(client, "heart", f"Your heart rate is {data['bpm']} bpm. "
                                                f"Your normal is up to {bpm_limit} bpm.")
    except (KeyError, TypeError) as error:
        print("Skipped a strange message:", msg.topic, error)


# ---------- 6. Connect to Mosquitto and listen in the background ----------
client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
client.on_message = on_message
client.connect("localhost", 1883)
client.subscribe("sdg/session")
client.subscribe("sdg/readings")
client.loop_start()

# ---------- 7. Web pages for the app ----------
app = Flask(__name__)
CORS(app)


@app.get("/history")
def history():
    rows = sql("SELECT ended, minutes, started, reason FROM sessions ORDER BY rowid DESC LIMIT 20")
    return jsonify([{"ended": r[0], "minutes": r[1], "started": r[2], "reason": r[3]} for r in rows])


@app.get("/normal")
def normal():
    sit = sitting_limit()
    return jsonify({"sit_minutes": sit["limit"], "bpm": heart_limit(), "days": sit["days"],
                    "learning": sit["learning"], "average": sit["average"],
                    "short_ignored": sit["short_ignored"], "ignore_rate": sit["ignore_rate"],
                    "stricter": sit["stricter"]})


@app.get("/warnings")
def warnings():
    rows = sql("SELECT at, type, msg, reacted FROM warnings ORDER BY rowid DESC LIMIT 20")
    return jsonify([{"at": r[0], "type": r[1], "msg": r[2], "reacted": r[3]} for r in rows])


print("Demo mode: minutes are seconds" if DEMO else "Normal mode")
app.run(host="0.0.0.0", port=5000)
