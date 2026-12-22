# Blink: Real-Time Eye Blink Analytics Desktop App

## Overview

**Blink** is a cross-platform desktop application for real-time eye blink detection and analytics. It combines a modern React-based dashboard (via Tauri and Vite) with a robust Python backend leveraging computer vision to track and analyze eye blinks using your webcam. The system is designed for productivity, health monitoring, or research, providing detailed visualizations, statistics, and user-adjustable sensitivity.

---

## Features

- **Real-Time Blink Detection:** Uses your webcam and advanced facial landmark detection to monitor blinks.
- **Analytics Dashboard:** Visualizes blink rate, trends, and recent activity with interactive charts.
- **User Controls:** Start/stop tracking, adjust sensitivity, and save session data from an intuitive UI.
- **Configurable Sensitivity:** Fine-tune blink detection threshold for individual needs.
- **MongoDB Data Storage:** Blink data and sensitivity (threshold) are stored in MongoDB, keyed by a unique device ID (e.g. MAC-derived). Uses the built-in Atlas cluster by default (override with `MONGODB_URI`); while the DB is unreachable the threshold falls back to 34 and blinks are queued until it reconnects.
- **Cross-Platform:** Desktop app powered by Tauri, React, and Vite.

---

## Architecture

### 1. Frontend (`/application`)
- **Tech:** React, Tauri, Vite, TailwindCSS, Recharts, Lucide.
- **UI:** Provides a dashboard with real-time stats, charts, and controls.
- **Communication:** Sends HTTP requests to the backend for tracking control, analytics, and configuration.

### 2. Backend (`/application/blink.py`)
- **Tech:** Python, Flask, OpenCV, cvzone (FaceMeshModule), MongoDB (pymongo).
- **Detection:** Captures webcam frames, detects blinks using FaceMesh, and logs data.
- **Data Management:** Stores blink events and stats in MongoDB per device; sensitivity (threshold) is stored in MongoDB and applied on each restart (fallback 34 if network fails). Mongo URI from env `MONGODB_URI`, else the built-in Atlas default.
- **API:** Exposes endpoints for all frontend operations (start, stop, status, analytics, config, device-id, etc.).

---

## How It Works

1. **Start the App:** Launch the desktop application.
2. **Begin Tracking:** Start blink detection from the dashboard. The backend activates your webcam and begins processing frames in real time.
3. **Blink Detection:** The backend uses FaceMesh to identify eye landmarks and applies a configurable threshold to detect blinks. Each blink is timestamped and saved.
4. **Analytics & Control:** The frontend fetches statistics (blink rates, averages, trends) and displays them. Users can adjust sensitivity, pause/resume tracking, or save sessions.
5. **Persistence:** Blink data and sensitivity are stored in MongoDB per device; on each restart the app registers the device (by device ID) and loads threshold from Mongo (fallback 34 if unreachable).

---

## Installation & Setup

### Prerequisites
- **Python 3.8+** (for backend)
- **Node.js 18+** (for frontend)
- **Rust toolchain** (for Tauri)
- **Webcam**


### 1. Backend (Python)
```bash
cd application
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
# optional: export MONGODB_URI="mongodb://localhost:27017" to use a local DB instead of the default Atlas cluster
python blink.py
```
The API listens on `127.0.0.1:9783` (loopback only). On Windows the bundled embeddable Python
(`application/python-3.10.4-embed-amd64`) is used instead of a venv.

### 2. Desktop app (Tauri)
```bash
cd application
npm install
BLINK_PYTHON="$PWD/.venv/bin/python" npm run tauri dev
```
`BLINK_PYTHON` tells the app which Python to launch; without it the app uses the embedded Python
on Windows and `python3` on PATH elsewhere.

### Tests
```bash
cd application
MONGODB_TEST_URI="mongodb://localhost:27017" python test_blink.py   # DB checks skip without it
```

---

## Configuration
- **MongoDB:** Set `MONGODB_URI` in the environment to override the default connection string (default: the built-in Atlas cluster). Used for blink data and sensitivity (threshold) per device.
- **Sensitivity (Threshold):** Stored per device in MongoDB and applied on each server restart. If the network or MongoDB is unreachable, threshold **34** is used.
- **Session Data:** Saved as JSON in `~/.blink/sessions/` (override the folder with `BLINK_DATA_DIR`).
- **Camera:** `BLINK_CAMERA_INDEX` selects the webcam (default `0`).

---

## API Endpoints (Backend)
- `POST /start` – Start blink tracking
- `POST /stop` – Stop blink tracking
- `POST /pause` – Pause tracking
- `POST /resume` – Resume tracking
- `GET /status` – Get current tracker status
- `POST /save` – Save current session
- `POST /config` – Update sensitivity/config
- `GET /blinks` – Get recent blink data
- `GET /api/blink-rate` – Get today's blink rate data
- `GET /api/recent-activity` – Get last 20 minutes activity
- `GET /api/stats` – Get blink statistics
- `GET /api/device-id` – Get current device ID (MongoDB per-device data)
- `POST /shutdown` – Stop tracking and exit the backend

All `POST` requests must send the header `X-Blink-Client: 1`.

---

## Technical Details
- **Blink Detection:** Uses OpenCV for video capture and cvzone's FaceMeshModule for facial landmark detection. Blinks are detected by monitoring the vertical distance between eyelid landmarks, compared against a user-configurable threshold.
- **Data Processing:** Blink events are queued and written to MongoDB (per device) asynchronously. Statistics are computed on demand for analytics.
- **Threshold:** Sensitivity is stored in MongoDB per device and loaded on startup; fallback 34 on network failure. Updated via `POST /config`.
- **Frontend-Backend Communication:** All control and data flows use HTTP APIs over `localhost`.

---

## Stability & Robustness
- **Threading:** Backend uses threading and queues to ensure non-blocking video processing and database writes.
- **Persistence:** Data and configuration are safely persisted locally.
- **Validation:** Sensitivity and config updates are validated before being applied.
- **Privacy:** Blink data and threshold are stored in your MongoDB instance (local or Atlas); device is identified by a stable device ID (e.g. MAC-derived).

---

## Credits
- Built with [Tauri](https://tauri.app/), [React](https://react.dev/), [Vite](https://vitejs.dev/), [OpenCV](https://opencv.org/), [cvzone](https://www.cvzone.com/), and [Flask](https://flask.palletsprojects.com/).

---

## License
MIT (or specify your license here)
