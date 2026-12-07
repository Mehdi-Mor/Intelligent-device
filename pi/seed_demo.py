# Smart Desk Guardian - fills sdg.db with 14 days of FAKE history for the demo.
#
#   venv/bin/python seed_demo.py          adds the fake days to sdg.db
#   venv/bin/python seed_demo.py --reset  empties sdg.db first (real data is lost!)
#
# The fake user has habits the Pi can learn:
#   - sits about 35 min in the morning and about 50 min in the afternoon
#   - has some very short sessions (1-4 min) when the desk switched to away by itself
#   - often ignores the "time for a break" warning
# Stop history.py before running this, then start it again.

import random
import sqlite3
import sys

random.seed(7)   # same "random" numbers every time, so the demo always shows the same result
db = sqlite3.connect("sdg.db")

db.execute("CREATE TABLE IF NOT EXISTS sessions (ended TEXT, minutes INTEGER)")
columns = [row[1] for row in db.execute("PRAGMA table_info(sessions)")]
if "started" not in columns:
    db.execute("ALTER TABLE sessions ADD COLUMN started TEXT")
if "reason" not in columns:
    db.execute("ALTER TABLE sessions ADD COLUMN reason TEXT")
db.execute("CREATE TABLE IF NOT EXISTS heart (measured TEXT, bpm INTEGER)")
db.execute("CREATE TABLE IF NOT EXISTS warnings (at TEXT, type TEXT, msg TEXT, reacted INTEGER)")
db.execute("CREATE TABLE IF NOT EXISTS minutes (at TEXT, distance REAL, light REAL, sitting REAL)")

if "--reset" in sys.argv:
    for table in ["sessions", "heart", "warnings", "minutes"]:
        db.execute(f"DELETE FROM {table}")
    print("Emptied the database")


def moment(days_ago, hour, minute):
    """A date and time in the past, in the same format SQLite uses."""
    return db.execute("SELECT datetime('now', 'localtime', 'start of day', ?, ?, ?)",
                      (f"-{days_ago} days", f"+{hour} hours", f"+{minute} minutes")).fetchone()[0]


all_minutes = []
warning_count = 0
for days_ago in range(14, 0, -1):
    # (start hour, typical length in minutes) for a normal school/work day
    for hour, typical in [(9, 35), (11, 35), (14, 50), (16, 50)]:
        minutes = max(10, typical + random.randint(-8, 8))
        start_minute = random.randint(0, 20)
        started = moment(days_ago, hour, start_minute)
        ended = moment(days_ago, hour, start_minute + minutes)
        db.execute("INSERT INTO sessions (started, ended, minutes, reason) VALUES (?, ?, ?, 'button')",
                   (started, ended, minutes))
        all_minutes.append(minutes)

        # long sessions got a warning; the fake user ignored most of them
        if minutes > 45:
            warning_count += 1
            reacted = 1 if warning_count % 3 == 0 else 0   # stood up only 1 time in 3
            db.execute("INSERT INTO warnings VALUES (?, 'sitting', ?, ?)",
                       (moment(days_ago, hour, start_minute + 45),
                        f"You have been sitting for 46 min. Time for a break!", reacted))

        # sometimes the desk switched to away by itself after a few minutes
        if random.random() < 0.4:
            short = random.randint(1, 4)
            when = moment(days_ago, hour + 1, 0)
            db.execute("INSERT INTO sessions (started, ended, minutes, reason) VALUES "
                       "(datetime(?, ?), ?, ?, 'nobody')", (when, f"-{short} minutes", when, short))
            all_minutes.append(short)

    # a few desk warnings and one ECG check per day
    if random.random() < 0.5:
        db.execute("INSERT INTO warnings VALUES (?, 'close', 'Too close to the screen', NULL)",
                   (moment(days_ago, 15, 20),))
    db.execute("INSERT INTO heart VALUES (?, ?)", (moment(days_ago, 10, 0), random.randint(68, 76)))

db.commit()

real = [m for m in all_minutes if m >= 5]
short = len(all_minutes) - len(real)
print(f"Added 14 days: {len(all_minutes)} sessions ({short} of them under 5 min)")
print(f"Average WITH the short ones:    {sum(all_minutes) / len(all_minutes):.1f} min")
print(f"Average WITHOUT the short ones: {sum(real) / len(real):.1f} min  <- what the Pi uses")
print("Now start history.py and open http://sdg-pi.local:5000/normal")
