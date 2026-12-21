"""Self-checks for blink.py. Run: python test_blink.py
DB checks run only when MONGODB_TEST_URI points at a disposable MongoDB."""
import os
import time
import uuid
from datetime import datetime, timedelta

import blink


def face(ratio):
    """Fake FaceMesh landmarks: eye width 100px, lid gap `ratio` px, on both eyes."""
    pts = {i: (0, 0) for i in range(468)}
    pts[130], pts[243], pts[159], pts[23] = (0, 0), (100, 0), (50, 0), (50, ratio)
    pts[362], pts[263], pts[386], pts[374] = (200, 0), (300, 0), (250, 0), (250, ratio)
    return pts


def check_detector():
    blinks = []
    t = blink.EyeTracker(on_blink=blinks.append)
    t.last_minute = "2026-01-01 10:00"
    now = 0.0

    def feed(ratio, frames, dt=1 / 30):
        nonlocal now
        for _ in range(frames):
            now += dt
            t.process_eye_tracking(None, [face(ratio)], now=now)

    feed(30, 40)                        # learn the open-eye baseline
    assert t.blink_counter == 0
    feed(5, 3); feed(30, 5)             # ~0.1s closure -> blink
    assert t.blink_counter == 1, t.blink_counter
    assert blinks == ["2026-01-01 10:00"]
    feed(5, 30); feed(30, 5)            # 1s closure -> not a blink
    assert t.blink_counter == 1
    feed(5, 120)                        # >3s "closed" (looking down) -> relearn, no blink
    assert t.blink_counter == 1 and not t.eye_closed
    t.process_eye_tracking(None, [])    # face lost mid-blink must not count
    assert not t.eye_closed

    # Rolling rate: 2 blinks/s for 61s window would be 120/min; rate must reflect only the last 60s
    t2 = blink.EyeTracker()
    t2.last_minute = "2026-01-01 10:00"
    now = 0.0
    t = t2
    feed(30, 40)
    for _ in range(10):                 # 10 blinks early on
        feed(5, 1); feed(30, 5)
    feed(30, 30 * 90)                   # then 90s without blinking
    assert t2.blink_rate == 0, t2.blink_rate
    assert t2.status == "Critical"      # status follows the rate (not frozen by the alert interval)
    assert t2.alert_id == 1             # alerts are rate-limited to one per MIN_ALERT_INTERVAL
    print("detector ok")


def check_api_guards():
    blink.tracker = blink.EyeTracker()
    c = blink.app.test_client()
    base = {"base_url": f"http://127.0.0.1:{blink.PORT}"}
    assert c.post("/stop", **base).status_code == 403                                     # no client header
    assert c.get("/status", base_url="http://evil.com:9783").status_code == 403            # DNS rebinding
    h = {blink.CLIENT_HEADER: "1"}
    assert c.post("/config", json={"threshold": "x"}, headers=h, **base).status_code == 400
    assert c.post("/config", json=[1], headers=h, **base).status_code == 400
    assert c.post("/api/metrics-by-date", json={"date": ".*"}, headers=h, **base).status_code == 400
    print("api guards ok")


def check_db():
    uri = os.environ.get("MONGODB_TEST_URI")
    if not uri:
        print("db skipped (set MONGODB_TEST_URI)")
        return
    db = blink.MongoBlinkDBManager(uri, "test-" + uuid.uuid4().hex)
    for _ in range(50):
        if db.connected:
            break
        time.sleep(0.1)
    assert db.connected
    now = datetime.now()
    fmt = "%Y-%m-%d %H:%M"
    full = (now - timedelta(minutes=2)).strftime(fmt)
    old = (now - timedelta(minutes=30)).strftime(fmt)
    if full[:10] != now.strftime("%Y-%m-%d") or old[:10] != full[:10]:
        print("db skipped (too close to midnight)")
        return
    for minute, n in ((old, 10), (full, 20), (now.strftime(fmt), 2)):
        for _ in range(n):
            db.add_blink(minute)
    while not db.queue.empty():
        time.sleep(0.05)
    time.sleep(0.3)

    stats = db.get_stats()
    assert stats["totalToday"] == 32, stats                 # partial minute counts towards the total
    assert stats["averageBlinks"] == 15, stats              # ...but not the average (R1)
    assert stats["last20Minutes"] == 20, stats              # 30-min-old row is outside "last 20" (B6)
    assert [r["blinks"] for r in db.get_last_20_minutes_data()] == [20, 2]
    m = db.get_metrics_by_date(now.strftime("%Y-%m-%d"))
    assert (m["min_blinks"], m["max_blinks"], m["count"]) == (10, 20, 2), m
    db._db.blink_data.delete_many({"device_id": db.device_id})
    db._db.devices.delete_many({"device_id": db.device_id})
    db.stop()
    print("db ok")


if __name__ == "__main__":
    check_detector()
    check_api_guards()
    check_db()
