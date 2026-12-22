import math
from collections import deque
import cv2
from cvzone.FaceMeshModule import FaceMeshDetector
import time
import threading
import random
import json
import os
import re
import platform
import hashlib
import uuid
from queue import Queue, Empty
from flask import Flask, jsonify, request
from flask_cors import CORS
from datetime import datetime, timedelta
import logging

try:
    from pymongo import MongoClient
    from pymongo.errors import PyMongoError
except ImportError:
    MongoClient = None
    PyMongoError = Exception

try:
    import getmac
except ImportError:
    getmac = None

DEFAULT_THRESHOLD = 34
# Default MongoDB URI when MONGODB_URI env is not set (same as the original implementation)
DEFAULT_MONGODB_URI = "mongodb+srv://maintainer_philix:qwertyuiop@carbonpi.hiozz58.mongodb.net/?retryWrites=true&w=majority"
MONGODB_DATABASE_NAME = "blink"
PORT = 9783
RECONNECT_DELAY = 10  # seconds between MongoDB reconnect attempts
DATA_DIR = os.environ.get("BLINK_DATA_DIR") or os.path.join(os.path.expanduser("~"), ".blink")
CAMERA_INDEX = int(os.environ.get("BLINK_CAMERA_INDEX", "0"))
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# Only the Tauri webview (and the Vite dev server) may call the API from a browser context.
ALLOWED_ORIGINS = [
    "tauri://localhost",
    "http://tauri.localhost",
    "https://tauri.localhost",
    "http://localhost:1420",
]
ALLOWED_HOSTS = {f"127.0.0.1:{PORT}", f"localhost:{PORT}"}
# POSTs must carry this header: it forces a CORS preflight, so other websites can't fire /stop etc.
CLIENT_HEADER = "X-Blink-Client"

log = logging.getLogger("blink")


def _normalize_mongo_uri(uri):
    """Ensure the URI includes the database name so the DB is created on first write (e.g. Atlas)."""
    if not uri or not uri.strip():
        return uri
    uri = uri.strip()
    try:
        # Split off query string: ...host/db?options -> base=...host/db, opts=?options
        if "?" in uri:
            base, opts = uri.split("?", 1)
            opts = "?" + opts
        else:
            base, opts = uri, ""
        # Database is the path segment after the host
        if "@" in base:
            after_at = base.split("@", 1)[1]
            if "/" in after_at:
                path_part = after_at.split("/", 1)[1].strip()
                if path_part and path_part != "?":
                    return uri  # already has database name
            return base.rstrip("/") + "/" + MONGODB_DATABASE_NAME + opts
        # No @ (e.g. simple mongodb://host:27017/)
        if "/" in base:
            after_slash = base.split("/", 3)[-1] if base.count("/") >= 3 else ""
            if after_slash and ":" not in after_slash:
                return uri
        return base.rstrip("/") + "/" + MONGODB_DATABASE_NAME + opts
    except Exception:
        return uri


def _compute_device_id():
    try:
        if getmac is not None:
            mac = getmac.get_mac_address()
            if mac and mac != "00:00:00:00:00:00":
                return hashlib.sha256(mac.encode()).hexdigest()[:32]
    except Exception:
        pass
    # uuid.getnode() is random when no MAC is found, which is why the result is persisted below
    combined = f"{platform.node() or 'unknown'}-{uuid.getnode()}"
    return hashlib.sha256(combined.encode()).hexdigest()[:32]


def get_device_id():
    """Return a device identifier that stays the same across launches (computed once, then stored)."""
    path = os.path.join(DATA_DIR, "device_id")
    try:
        with open(path) as f:
            stored = f.read().strip()
        if stored:
            return stored
    except OSError:
        pass
    device_id = _compute_device_id()
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        with open(path, "w") as f:
            f.write(device_id)
    except OSError as e:
        log.warning("Could not persist device id: %s", e)
    return device_id


def _current_minute():
    return datetime.now().strftime("%Y-%m-%d %H:%M")


MOTIVATIONAL_MESSAGES = [
    "Don't forget to blink—your eyes need a break too!",
    "Blink now! Your tears are waiting to refresh your eyes.",
    "Your eyes called—they're thirsty. Blink!",
    "Blinking is your eye's built-in refresh button.",
    "Keep the dryness away—just a blink at a time.",
    "Don't stare too long—remember the blink rule: every 20 minutes!"
    ]

app = Flask(__name__)
CORS(app, origins=ALLOWED_ORIGINS, allow_headers=["Content-Type", CLIENT_HEADER])


@app.before_request
def _guard():
    # Host check blocks DNS rebinding; header check blocks cross-site simple POSTs
    if request.host not in ALLOWED_HOSTS:
        return jsonify({"error": "Forbidden"}), 403
    if request.method == "POST" and not request.headers.get(CLIENT_HEADER):
        return jsonify({"error": f"Missing {CLIENT_HEADER} header"}), 403


def _parse_timestamp(ts):
    """Helper to parse timestamp with or without seconds."""
    try:
        return datetime.strptime(ts, "%Y-%m-%d %H:%M")
    except ValueError:
        try:
            return datetime.strptime(ts, "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return None


def _avg(values):
    return round(sum(values) / len(values), 1) if values else 0


class MongoBlinkDBManager:
    """Writes go through a queue that survives outages: the writer thread (re)connects with
    backoff and only drops an item once MongoDB has acknowledged it."""

    def __init__(self, uri, device_id, on_connect=None):
        self.uri = uri
        self.device_id = device_id
        self.on_connect = on_connect
        self.queue = Queue()
        self.running = True
        self._client = None
        self._db = None
        self._connected = False
        self.last_error = ""
        if MongoClient is None:
            self.last_error = "pymongo not installed"
            log.error("[MongoDB] pymongo not installed. Run: pip install -r requirements.txt")
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    @property
    def connected(self):
        return self._connected

    def _connect(self):
        if MongoClient is None:
            return False
        try:
            if self._client is None:
                normalized_uri = _normalize_mongo_uri(self.uri)
                kwargs = {"serverSelectionTimeoutMS": 10000}
                # Same as the original: allow invalid certs so embedded Python (no CA bundle) can reach Atlas.
                # Only for TLS URIs, so a plain mongodb://localhost override still works.
                if normalized_uri.startswith("mongodb+srv://") or "tls=true" in normalized_uri.lower():
                    kwargs["tlsAllowInvalidCertificates"] = True
                self._client = MongoClient(normalized_uri, **kwargs)
                self._db = self._client.get_default_database()
                if self._db.name is None or self._db.name == "test":
                    self._db = self._client[MONGODB_DATABASE_NAME]
            self._client.admin.command("ping")
            self._ensure_database_and_collections()
            self._ensure_device()
            self._db.blink_data.create_index([("device_id", 1), ("timestamp", 1)])
        except PyMongoError as e:
            if str(e) != self.last_error:
                log.warning("[MongoDB] Connection failed: %s (retrying every %ss)", e, RECONNECT_DELAY)
            self.last_error = str(e)
            return False
        self._connected = True
        self.last_error = ""
        log.info("[MongoDB] Connected to database '%s'", self._db.name)
        if self.on_connect:
            self.on_connect()
        return True

    def _ensure_database_and_collections(self):
        """Create the collections if they do not exist (as in the original implementation)."""
        existing = self._db.list_collection_names()
        for coll_name in ("devices", "blink_data"):
            if coll_name in existing:
                continue
            try:
                self._db.create_collection(coll_name)
            except PyMongoError:
                # Atlas may not allow createCollection; the first write creates it instead
                pass

    def _ensure_device(self):
        now = datetime.utcnow()
        self._db.devices.update_one(
            {"device_id": self.device_id},
            {
                "$set": {"last_seen": now},
                "$setOnInsert": {"device_id": self.device_id, "first_seen": now},
            },
            upsert=True,
        )

    def _run(self):
        while self.running:
            if not self._connected and not self._connect():
                time.sleep(RECONNECT_DELAY)
                continue
            try:
                timestamp = self.queue.get(timeout=1)
            except Empty:
                continue
            try:
                # $inc per blink: correct across backend restarts within the same minute
                self._db.blink_data.update_one(
                    {"device_id": self.device_id, "timestamp": timestamp},
                    {"$inc": {"blink_count": 1}},
                    upsert=True,
                )
            except PyMongoError as e:
                log.warning("[MongoDB] Write failed, will retry: %s", e)
                self.last_error = str(e)
                self.queue.put(timestamp)
                self._connected = False

    def add_blink(self, minute: str):
        self.queue.put(minute)

    def get_device_threshold(self):
        if not self._connected:
            return DEFAULT_THRESHOLD
        try:
            doc = self._db.devices.find_one({"device_id": self.device_id})
            if doc and "threshold" in doc:
                return max(20, min(50, int(doc["threshold"])))
        except PyMongoError as e:
            log.warning("[MongoDB] Could not read threshold: %s", e)
        return DEFAULT_THRESHOLD

    def set_device_threshold(self, value):
        if not self._connected:
            return False
        try:
            self._db.devices.update_one(
                {"device_id": self.device_id},
                {"$set": {"threshold": value}},
                upsert=True,
            )
            return True
        except PyMongoError as e:
            log.warning("[MongoDB] Could not save threshold: %s", e)
            return False

    def _get_blink_rows(self, query):
        """Return [(datetime, count, is_current_minute)] sorted by time."""
        if not self._connected:
            return []
        try:
            q = {"device_id": self.device_id}
            q.update(query)
            rows = [(doc["timestamp"], doc.get("blink_count", 0)) for doc in self._db.blink_data.find(q)]
        except PyMongoError as e:
            log.warning("[MongoDB] Read failed: %s", e)
            return []
        current = _current_minute()
        result = []
        for ts, count in rows:
            dt = _parse_timestamp(ts)
            if dt:
                result.append((dt, count, ts == current))
        result.sort(key=lambda r: r[0])
        return result

    def _rows_for_date(self, date_str):
        # date_str is validated against DATE_RE by callers, so it is safe as an anchored prefix
        return self._get_blink_rows({"timestamp": {"$regex": f"^{date_str}"}})

    def _rows_since(self, minutes):
        start = datetime.now() - timedelta(minutes=minutes)
        rows = self._get_blink_rows({"timestamp": {"$gte": start.strftime("%Y-%m-%d %H:%M")}})
        return [r for r in rows if r[0] >= start.replace(second=0, microsecond=0)]

    # The in-progress minute is counted in totals and charts, but excluded from
    # averages/min because it is only a partial minute.
    def get_today_data(self):
        rows = self._rows_for_date(datetime.now().strftime("%Y-%m-%d"))
        return {
            "total_blinks": sum(c for _, c, _ in rows),
            "average_blinks": _avg([c for _, c, cur in rows if not cur]),
            "data": [{"time": dt.strftime("%H:%M"), "blinks": c} for dt, c, _ in rows[-20:]],
        }

    def get_last_20_minutes_data(self):
        return [{"time": dt.strftime("%H:%M"), "blinks": c} for dt, c, _ in self._rows_since(20)]

    def get_stats(self):
        today_data = self.get_today_data()
        last_20_avg = _avg([c for _, c, cur in self._rows_since(20) if not cur])
        today_avg = today_data["average_blinks"]
        percent_change = (last_20_avg - today_avg) / today_avg * 100 if today_avg else 0
        return {
            "averageBlinks": today_avg,
            "last20Minutes": last_20_avg,
            "totalToday": today_data["total_blinks"],
            "percentageAbove": round(percent_change, 1),
        }

    def get_last_10_minutes_average(self):
        counts = [c for _, c, cur in self._rows_since(10) if not cur]
        return {"average": _avg(counts), "count": len(counts)}

    def get_today_entries_and_average(self):
        rows = self._rows_for_date(datetime.now().strftime("%Y-%m-%d"))
        complete = [c for _, c, cur in rows if not cur]
        return {
            "entries": [{"time": dt.strftime("%H:%M"), "blinks": c} for dt, c, _ in rows],
            "average": _avg(complete),
            "count": len(complete),
        }

    def get_last_minute_average(self):
        counts = [c for _, c, cur in self._rows_since(1) if not cur]
        return {"average": _avg(counts), "count": len(counts)}

    def get_last_entry(self):
        if not self._connected:
            return {"timestamp": None, "blink_count": None}
        try:
            doc = self._db.blink_data.find_one(
                {"device_id": self.device_id},
                sort=[("timestamp", -1)],
                projection=["timestamp", "blink_count"],
            )
            if doc:
                return {"timestamp": doc["timestamp"], "blink_count": doc.get("blink_count", 0)}
        except PyMongoError as e:
            log.warning("[MongoDB] Read failed: %s", e)
        return {"timestamp": None, "blink_count": None}

    def get_metrics_by_date(self, date_str):
        counts = [c for _, c, cur in self._rows_for_date(date_str) if not cur]
        return {
            "date": date_str,
            "average_blinks": _avg(counts),
            "max_blinks": max(counts, default=0),
            "min_blinks": min(counts, default=0),
            "count": len(counts),
        }

    def get_recent_blinks_for_route(self, limit=60):
        if not self._connected:
            return []
        try:
            cursor = (
                self._db.blink_data.find({"device_id": self.device_id})
                .sort("timestamp", -1)
                .limit(limit)
            )
            return [{"timestamp": doc["timestamp"], "blink_count": doc.get("blink_count", 0)} for doc in cursor]
        except PyMongoError as e:
            log.warning("[MongoDB] Read failed: %s", e)
            return []

    def stop(self):
        self.running = False
        self.thread.join(timeout=2)
        if self._client:
            self._client.close()


# Main eye tracker logic
class EyeTracker:
    RATE_WINDOW = 60.0  # seconds; blink rate is measured over this rolling window

    def __init__(self, on_blink=None, initial_threshold=None):
        self.on_blink = on_blink or (lambda minute: None)
        self.running = False
        self.paused = False
        self.thread = None
        self.cap = None
        self.detector = None
        self.start_time = None
        self.last_alert_time = 0
        self.MIN_ALERT_INTERVAL = 1200

        self.NORMAL_BLINK_RATE = 12
        self.LOW_BLINK_RATE = 8
        self.LOW_MINUTE_COUNT = 7

        self.blink_counter = 0
        self.threshold = initial_threshold if initial_threshold is not None else DEFAULT_THRESHOLD

        # Blink state machine (see process_eye_tracking)
        self.open_history = deque(maxlen=150)  # ~5s of "eyes open" ratios
        self.baseline = 0.0
        self.last_ratio = 0.0
        self.eye_closed = False
        self.closed_since = 0.0
        self.frame_times = deque(maxlen=30)
        self.blink_times = deque()
        self.window_start = None

        self.status = "Not Started"
        self.error = ""
        self.elapsed_time = 0
        self.blink_rate = 0.0
        self.last_alert = ""
        self.alert_id = 0
        self.session_data = {}

        self.last_minute = None
        self.blinks_this_minute = 0

    def process_eye_tracking(self, img, faces, now=None):
        if not faces:
            self.eye_closed = False  # face lost mid-closure must not count as a blink
            return
        now = time.monotonic() if now is None else now
        if self.start_time is None:
            self.start_time = time.time()
            self.status = "Running"
        if self.window_start is None:
            self.window_start = now

        face = faces[0]
        leftUp = face[159]
        leftDown = face[23]
        leftLeft = face[130]
        leftRight = face[243]
        rightUp = face[386]
        rightDown = face[374]
        rightLeft = face[362]
        rightRight = face[263]

        def _dist(a, b):
            return math.hypot(a[0] - b[0], a[1] - b[1])

        LlengthHor = _dist(leftLeft, leftRight)
        RlengthHor = _dist(rightLeft, rightRight)
        if LlengthHor == 0 or RlengthHor == 0:
            return

        # Eye openness: lid gap / eye width, averaged over BOTH eyes (float, not truncated)
        Lratio = _dist(leftUp, leftDown) / LlengthHor * 100
        Rratio = _dist(rightUp, rightDown) / RlengthHor * 100
        ratio = (Lratio + Rratio) / 2.0
        self.last_ratio = ratio

        # Closing level relative to this person's own open-eye baseline.
        # Sensitivity slider 20..50 -> closes at 65%..90% of baseline.
        close_frac = 0.65 + (self.threshold - 20) / 30.0 * 0.25
        reopen_frac = min(close_frac + 0.10, 0.95)
        self.frame_times.append(now)

        blink_detected = False
        if not self.eye_closed:
            if len(self.open_history) >= 30:
                ordered = sorted(self.open_history)
                self.baseline = ordered[int(len(ordered) * 0.9)]  # robust "eyes open" level
                if ratio < self.baseline * close_frac:
                    self.eye_closed = True
                    self.closed_since = now
                else:
                    self.open_history.append(ratio)
            else:
                self.open_history.append(ratio)
        else:
            closed_for = now - self.closed_since
            if ratio > self.baseline * reopen_frac:
                # Eye reopened: it is a blink only if the closure was short
                self.eye_closed = False
                if closed_for <= 0.7:  # a fast blink may span a single frame
                    blink_detected = True
            elif closed_for > 3.0:
                # Looking down / posture change, not a blink: relearn the baseline
                self.eye_closed = False
                self.open_history.clear()

        if blink_detected:
            self.blink_counter += 1
            self.blinks_this_minute += 1
            self.blink_times.append(now)
            log.info("Blink detected")
            if self.last_minute is not None:
                self.on_blink(self.last_minute)

        self.elapsed_time = time.time() - self.start_time

        # Rolling-window rate, so it reflects the recent past and not the whole session
        while self.blink_times and now - self.blink_times[0] > self.RATE_WINDOW:
            self.blink_times.popleft()
        window = min(now - self.window_start, self.RATE_WINDOW)
        if window > 30:
            self.blink_rate = len(self.blink_times) / (window / 60)
            self.check_blink_rate(self.blink_rate, time.time())

    def update_status(self, blink_rate):
        if blink_rate < self.LOW_BLINK_RATE:
            self.status = "Critical"
        elif blink_rate < self.NORMAL_BLINK_RATE:
            self.status = "Below Average"
        else:
            self.status = "Normal"

    def _alert(self, text, current_time):
        """Publish an alert for the UI (polled via /status), at most once per MIN_ALERT_INTERVAL."""
        if current_time - self.last_alert_time < self.MIN_ALERT_INTERVAL:
            return
        self.last_alert = f"{text}\n\n{random.choice(MOTIVATIONAL_MESSAGES)}"
        self.last_alert_time = current_time
        self.alert_id += 1

    def check_blink_rate(self, blink_rate, current_time):
        self.update_status(blink_rate)
        if blink_rate < self.LOW_BLINK_RATE:
            self._alert(f"Warning: Very low blink rate detected ({blink_rate:.1f} bpm)! Please take a break.", current_time)
        elif blink_rate < self.NORMAL_BLINK_RATE:
            self._alert(f"Your blink rate ({blink_rate:.1f} bpm) is below average. Try the 20-20-20 rule.", current_time)

    def _roll_minute(self):
        """Advance the per-minute bucket. Runs every frame, with or without a face."""
        current_minute = _current_minute()
        if self.last_minute is None:
            self.last_minute = current_minute
        elif current_minute != self.last_minute:
            if 0 < self.blinks_this_minute < self.LOW_MINUTE_COUNT:
                self._alert(f"Blink count is too low: {self.blinks_this_minute} in the last minute", time.time())
            self.last_minute = current_minute
            self.blinks_this_minute = 0

    def tracking_loop(self):
        try:
            while self.running:
                if not self.paused:
                    self._roll_minute()
                    success, img = self.cap.read()
                    if not success:
                        self.status = "Camera Error"
                        self.error = "Lost the camera feed (disconnected or taken by another app)."
                        self.running = False
                        break
                    img, faces = self.detector.findFaceMesh(img, draw=False)
                    self.process_eye_tracking(img, faces)
                time.sleep(0.01)
        finally:
            # The loop owns the camera, so release it here (also turns the camera light off)
            self.cap.release()
            self.cap = None

    def start_tracking(self):
        if self.running:
            return False
        if self.thread is not None and self.thread.is_alive():
            self.thread.join(timeout=2.0)
        if self.detector is None:
            self.detector = FaceMeshDetector(maxFaces=1)
        self.cap = cv2.VideoCapture(CAMERA_INDEX)
        if not self.cap.isOpened():
            self.cap.release()
            self.cap = None
            self.status = "Camera Error"
            self.error = f"Could not open camera {CAMERA_INDEX} (in use by another app, or camera permission denied)."
            return False
        self.error = ""
        self.running = True
        self.status = "Starting"
        self.thread = threading.Thread(target=self.tracking_loop, daemon=True)
        self.thread.start()
        return True

    def stop_tracking(self):
        if not self.running:
            return False
        self.running = False
        self.status = "Stopped"
        if self.thread is not None and self.thread.is_alive():
            self.thread.join(timeout=2.0)
        return True

    def pause_tracking(self):
        self.paused = True
        self.status = "Paused"

    def resume_tracking(self):
        self.paused = False
        self.status = "Running"
        # Paused time must not count towards the blink rate
        self.blink_times.clear()
        self.window_start = None

    def save_session(self):
        if self.start_time is None:
            return False

        sessions_dir = os.path.join(DATA_DIR, "sessions")
        os.makedirs(sessions_dir, exist_ok=True)

        self.session_data = {
            'date': datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            'duration': self.elapsed_time,
            'total_blinks': self.blink_counter,
            'blink_rate': self.blink_rate,
            'status': self.status
        }

        filename = os.path.join(sessions_dir, f"session_{int(time.time())}.json")
        with open(filename, 'w') as f:
            json.dump(self.session_data, f)

        return True

    def get_status(self):
        return {
            "status": self.status,
            "running": self.running,
            "paused": self.paused,
            "error": self.error,
            "blink_count": self.blink_counter,
            "blinks_this_minute": self.blinks_this_minute,
            "fps": round((len(self.frame_times) - 1) / (self.frame_times[-1] - self.frame_times[0]), 1)
                   if len(self.frame_times) > 1 and self.frame_times[-1] > self.frame_times[0] else 0,
            "eye_ratio": round(self.last_ratio, 1),
            "eye_baseline": round(self.baseline, 1),
            "blink_rate": round(self.blink_rate, 1),
            "elapsed_time": round(self.elapsed_time, 1),
            "last_alert": self.last_alert,
            "alert_id": self.alert_id,
            "threshold": self.threshold
        }


# Created in main() so importing this module has no side effects (no camera, no DB)
_device_id = None
db_manager = None
tracker = None


# Flask endpoints
@app.route('/start', methods=['POST'])
def start_tracking():
    if tracker.running:
        return jsonify({"status": "Tracking already running"}), 200
    if tracker.start_tracking():
        return jsonify({"status": "Tracking started"}), 200
    return jsonify({"error": tracker.error or "Could not start tracking"}), 500

@app.route('/stop', methods=['POST'])
def stop_tracking():
    if tracker.stop_tracking():
        return jsonify({"status": "Tracking stopped"}), 200
    return jsonify({"error": "Tracking not running"}), 400

@app.route('/pause', methods=['POST'])
def pause_tracking():
    tracker.pause_tracking()
    return jsonify({"status": "Tracking paused"}), 200

@app.route('/resume', methods=['POST'])
def resume_tracking():
    tracker.resume_tracking()
    return jsonify({"status": "Tracking resumed"}), 200

@app.route('/status', methods=['GET'])
def get_status():
    status = tracker.get_status()
    status["db_connected"] = db_manager.connected
    status["db_error"] = "" if db_manager.connected else (db_manager.last_error or "Connecting...")
    return jsonify(status), 200

@app.route('/save', methods=['POST'])
def save_session():
    if tracker.save_session():
        return jsonify({"status": "Session saved"}), 200
    return jsonify({"error": "No session to save"}), 400

@app.route('/config', methods=['POST'])
def update_config():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Expected a JSON object"}), 400
    saved = None
    if "threshold" in data:
        try:
            new_threshold = max(20, min(50, int(data["threshold"])))
        except (TypeError, ValueError):
            return jsonify({"error": "threshold must be an integer"}), 400
        tracker.threshold = new_threshold
        saved = db_manager.set_device_threshold(new_threshold)
    return jsonify({
        "threshold": tracker.threshold,
        "saved": saved,
        "normal_blink_rate": tracker.NORMAL_BLINK_RATE,
        "low_blink_rate": tracker.LOW_BLINK_RATE,
    }), 200


@app.route('/blinks', methods=['GET'])
def get_blink_data():
    return jsonify(db_manager.get_recent_blinks_for_route(60)), 200

@app.route('/shutdown', methods=['POST'])
def shutdown():
    tracker.stop_tracking()
    db_manager.stop()
    # Exit after the response has been sent
    threading.Timer(0.5, os._exit, args=(0,)).start()
    return jsonify({"status": "Shutting down"}), 200

@app.route('/api/blink-rate')
def blink_rate():
    return jsonify(db_manager.get_today_data()["data"])

@app.route('/api/recent-activity')
def recent_activity():
    return jsonify(db_manager.get_last_20_minutes_data())

@app.route('/api/stats')
def blink_stats():
    return jsonify(db_manager.get_stats())

@app.route('/api/10min-average')
def ten_min_average():
    return jsonify(db_manager.get_last_10_minutes_average())

@app.route('/api/today-entries')
def today_entries():
    return jsonify(db_manager.get_today_entries_and_average())

@app.route('/api/last-minute-average')
def last_minute_average():
    return jsonify(db_manager.get_last_minute_average())

@app.route('/api/last-entry')
def last_entry():
    return jsonify(db_manager.get_last_entry())

@app.route('/api/metrics-by-date', methods=['POST'])
def metrics_by_date():
    data = request.get_json(silent=True)
    date_str = data.get("date") if isinstance(data, dict) else None
    if not isinstance(date_str, str) or not DATE_RE.match(date_str):
        return jsonify({"error": "date must be YYYY-MM-DD"}), 400
    return jsonify(db_manager.get_metrics_by_date(date_str))


@app.route('/api/device-id', methods=['GET'])
def device_id_route():
    return jsonify({"device_id": _device_id}), 200


def main():
    global _device_id, db_manager, tracker
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    _device_id = get_device_id()
    tracker = EyeTracker(on_blink=lambda minute: db_manager.add_blink(minute))
    # The saved sensitivity is applied as soon as MongoDB is reachable; until then DEFAULT_THRESHOLD is used
    db_manager = MongoBlinkDBManager(
        os.environ.get("MONGODB_URI") or DEFAULT_MONGODB_URI,
        _device_id,
        on_connect=lambda: setattr(tracker, "threshold", db_manager.get_device_threshold()),
    )
    tracker.start_tracking()
    try:
        from waitress import serve
        serve(app, host="127.0.0.1", port=PORT, threads=8)
    except ImportError:
        app.run(host="127.0.0.1", port=PORT, threaded=True)


if __name__ == '__main__':
    main()
