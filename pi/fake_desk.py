# Smart Desk Guardian - plays a FAKE desk for the live demo.
# Run it on the Pi while history.py runs with --demo:
#
#   venv/bin/python fake_desk.py           you ignore the warning -> the Pi warns again, stronger
#   venv/bin/python fake_desk.py --react   you stand up after the warning -> counted as "reacted"
#
# It pretends someone sits down, then fast-forwards the sitting time
# (1 minute every half second) until the Pi's personal limit is passed.
# Readings carry "fake": true, so the Pi ignores the real desk meanwhile.
# The real Arduino still shows the Pi's warnings on its LCD
# (and beeps if you pressed the button so the desk is in "sitting").

import json
import sys
import time
import urllib.request
import paho.mqtt.client as mqtt

REACT = "--react" in sys.argv
alerts = []

client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
client.on_message = lambda c, u, msg: alerts.append(json.loads(msg.payload))
client.connect("localhost", 1883)
client.subscribe("sdg/alerts")
client.loop_start()


def send(topic, data):
    data["fake"] = True
    client.publish(topic, json.dumps(data))


def reading(minutes, distance=60):
    send("sdg/readings", {"distance": distance, "light": 500, "sitting": True,
                          "sit_minutes": minutes, "bpm": 0})


limit = json.load(urllib.request.urlopen("http://localhost:5000/normal"))["sit_minutes"]
print(f"The Pi's personal limit is {limit} min. Sitting down...")
send("sdg/session", {"event": "start"})

# 1. Fast-forward: one fake minute every half second, leaning in too close for a moment
minutes = 0
while not alerts and minutes < limit + 5:
    reading(minutes, distance=35 if 20 <= minutes <= 22 else 60)
    time.sleep(0.5)
    minutes += 1
if alerts:
    print("Pi says:", alerts[0]["msg"])
else:
    print("No warning arrived. Is history.py running with --demo?")

# 2. Stay seated (unless --react) and wait for what the Pi does
warnings_seen = len(alerts)
start = time.time()
while not REACT and time.time() - start < 150:
    if len(alerts) > warnings_seen:
        warnings_seen = len(alerts)
        print("Pi says:", alerts[-1]["msg"])
        if warnings_seen >= 2:
            break
    reading(minutes)
    time.sleep(2)

if REACT:
    time.sleep(5)   # a few seconds to read the warning, then stand up
print("Standing up.")
send("sdg/session", {"event": "stop", "duration_s": minutes * 60, "reason": "button"})
time.sleep(1)
client.loop_stop()
