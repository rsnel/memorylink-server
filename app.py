"""MemoryLink photoframe server.

A small FastAPI service that:
  * stores images,
  * exposes a browser UI to upload / delete / edit them,
  * tells the Android frame app what to show right now.

Run:

    python -m venv .venv && . .venv/bin/activate
    pip install -r requirements.txt
    uvicorn app:app --host 0.0.0.0 --port 8000

The Android app is configured with the public HTTPS URL only, so put a
reverse proxy (Caddy / nginx) in front of this service in production.
"""

import base64
import contextvars
import hashlib
import io
import json
import math
import os
import random
import re
import secrets
import shutil
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, Response, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
import eink_dither
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont, ImageOps
from pydantic import BaseModel

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(
    os.getenv("MEMORYLINK_DATA_DIR", str(BASE_DIR / "data"))
).expanduser().resolve()
THUMBS_DIR = DATA_DIR / "thumbs"
# Photos deleted by upload-only accounts: DELETED_DIR/<user>/<file>, with the
# thumbnail in DELETED_DIR/<user>/thumbs/<file>, until an admin restores them.
DELETED_DIR = DATA_DIR / "deleted"
SCALED_DIR = DATA_DIR / "scaled"
STATIC_DIR = BASE_DIR / "static"
DB_PATH = DATA_DIR / "frame.db"
UPDATE_PATH = DATA_DIR / "update.apk"
# One file per pushed APK (named by its SHA-256), so frames that are waiting
# for different builds each keep theirs.
UPDATES_DIR = DATA_DIR / "updates"
GITHUB_TOKEN_PATH = DATA_DIR / "github_token"
GITHUB_STAGED_PATH = DATA_DIR / "github_latest.apk"
GITHUB_STAGED_META = DATA_DIR / "github_latest.json"

DATA_DIR.mkdir(parents=True, exist_ok=True)
THUMBS_DIR.mkdir(parents=True, exist_ok=True)
SCALED_DIR.mkdir(parents=True, exist_ok=True)
STATIC_DIR.mkdir(parents=True, exist_ok=True)

FRAME_ID = "default"
DEFAULT_INTERVAL = 30
# E-ink frames redraw slowly (and often run on a battery): their slideshow
# interval is at least this long (seconds), at most a day.
EINK_MIN_INTERVAL = int(os.getenv("MEMORYLINK_EINK_MIN_INTERVAL", "600"))
# E-ink frames wake on the wall clock (hourly: on the hour, counted from
# local midnight), this many seconds early, so the new photo is on the
# screen (download + two refresh passes) at the boundary.
EINK_LEAD_SECONDS = int(os.getenv("MEMORYLINK_EINK_LEAD_SECONDS", "25"))
EINK_MAX_INTERVAL = 24 * 3600
FRAME_W, FRAME_H = 1080, 1920
MAX_APK_BYTES = 200 * 1024 * 1024
MAX_GITHUB_DOWNLOAD_BYTES = MAX_APK_BYTES + 20 * 1024 * 1024
GITHUB_REPO = os.getenv("MEMORYLINK_GITHUB_REPO", "rsnel/memorylink-app")
# Basic auth usernames (checked by the reverse proxy) with full access. Any
# other username is a frame account: it may only do what a frame does, as one
# frame. Unset: everyone has full access, as before.
ADMIN_USERS = {
    u for u in re.split(r"[\s,]+", os.getenv("MEMORYLINK_ADMIN_USERS", "")) if u
}
# Usernames that may only look at the photos (without tags) and upload new
# ones; their uploads are tagged source:<username>. Only used together with
# MEMORYLINK_ADMIN_USERS.
UPLOAD_USERS = {
    u for u in re.split(r"[\s,]+", os.getenv("MEMORYLINK_UPLOAD_USERS", "")) if u
}
# Must match AuthName in the Apache config, so that logging out replaces the
# browser's stored login for that realm.
AUTH_REALM = os.getenv("MEMORYLINK_AUTH_REALM", "MemoryLink")
# The dummy login the logout button stores in the browser (not a real account).
LOGOUT_USER = "logout"

# The (proxy-checked) username of the request being handled.
CURRENT_USER: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "current_user", default=None
)
# The frame polls every ~6 s; allow a few missed polls before calling it offline.
ONLINE_TIMEOUT_SECONDS = 20
MAX_TAG_LENGTH = 40

# Bump this together with the VERSION file when the server code changes. If the
# file is newer than this constant, the running process is out of date.
SERVER_VERSION = 51
VERSION_PATH = BASE_DIR / "VERSION"

# Must match the Transition enum names in the Android app.
TRANSITIONS = [
    "DISSOLVE",
    "SLIDE_LEFT",
    "SLIDE_RIGHT",
    "SLIDE_UP",
    "SLIDE_DOWN",
    "ZOOM_IN",
    "ZOOM_OUT",
    # 3D
    "LEAPFROG",
    "TURNAROUND",
    "CUBE",
    "DOOR",
    "FALL_AWAY",
    "CAROUSEL",
    "CARD_STACK",
    "BLINDS",
]

app = FastAPI(title="MemoryLink Photoframe Server")


# ---- accounts -------------------------------------------------------------

# What a frame account may do: (method, path or path prefix ending in "/").
FRAME_ROUTES = [
    ("GET", "/api/health"),
    ("GET", "/api/frame/current"),
    ("GET", "/api/frame/wake"),
    ("GET", "/api/frame/wait"),
    ("POST", "/api/frame/shown"),
    ("POST", "/api/frame/heartbeat"),
    ("GET", "/api/update"),
    ("POST", "/api/frame/update-result"),
    ("POST", "/api/bluetooth"),
    ("GET", "/api/frame/image/"),
    ("GET", "/images/"),
    ("GET", "/update/"),
    ("GET", "/update.apk"),
    ("GET", "/firmware/"),
]

# Requests that are a frame speaking for itself (these carry frame_id).
FRAME_SELF_PATHS = {
    "/api/frame/current", "/api/frame/wake", "/api/frame/wait", "/api/frame/shown",
    "/api/frame/heartbeat", "/api/update", "/api/frame/update-result",
}


# What an upload-only account may do.
UPLOADER_ROUTES = [
    ("GET", "/"),
    ("GET", "/api/health"),
    ("GET", "/api/me"),
    ("GET", "/api/images"),
    ("POST", "/api/images"),
    ("DELETE", "/api/images/"),
    ("GET", "/images/"),
    ("GET", "/thumbs/"),
    ("GET", "/static/"),
]


def is_admin(user: str | None) -> bool:
    """Full access: no admin list configured, no login, or a listed admin."""
    return not ADMIN_USERS or not user or user in ADMIN_USERS


def user_role(user: str | None) -> str:
    """admin, uploader or frame."""
    if is_admin(user):
        return "admin"
    if user in UPLOAD_USERS:
        return "uploader"
    return "frame"


def current_role() -> str:
    return user_role(CURRENT_USER.get())


def source_tag(user: str) -> str:
    return normalize_tag("source:" + user)


def basic_auth_user(headers: list[tuple[bytes, bytes]]) -> str | None:
    """Username from the Basic auth header the proxy has already checked."""
    for key, value in headers:
        if key.lower() != b"authorization":
            continue
        scheme, _, token = value.decode("latin-1").partition(" ")
        if scheme.lower() != "basic":
            return None
        try:
            decoded = base64.b64decode(token.strip(), validate=True).decode("utf-8")
        except (ValueError, UnicodeDecodeError):
            return None
        return decoded.partition(":")[0] or None
    return None


def route_allowed(routes, method: str, path: str) -> bool:
    for allowed_method, allowed in routes:
        if method != allowed_method and not (method == "HEAD" and allowed_method == "GET"):
            continue
        if path == allowed or (
            len(allowed) > 1 and allowed.endswith("/") and path.startswith(allowed)
        ):
            return True
    return False


def query_frame_id(query_string: bytes) -> str:
    from urllib.parse import parse_qs

    values = parse_qs(query_string.decode("latin-1")).get("frame_id")
    return values[0] if values and values[0] else FRAME_ID


def check_frame_account(user: str, frame_id: str, admin: bool) -> str | None:
    """Link frames to accounts; None if allowed, else the reason it isn't.

    A frame account is linked to the first frame that uses it, and may only
    speak for that frame. Admin logins used by a frame are only noted, so
    the web UI can show them, and are replaced by a frame account later.
    """
    try:
        frame_id = normalize_frame_id(frame_id)
    except HTTPException:
        return None  # the endpoint reports the bad id
    with db_conn() as db:
        if admin:
            state = ensure_frame(db, frame_id)
            if not state["account"]:
                db.execute(
                    "UPDATE frame_state SET account = ? WHERE id = ?", (user, state["id"])
                )
            return None
        other = db.execute(
            "SELECT id FROM frame_state WHERE account = ? AND id != ?",
            (user, frame_id),
        ).fetchone()
        if other is not None:
            return f"Account {user} belongs to another frame"
        row = db.execute(
            "SELECT account FROM frame_state WHERE id = ?", (frame_id,)
        ).fetchone()
        if row is not None and row["account"] and row["account"] != user \
                and not is_admin(row["account"]):
            return f"This frame uses another account ({row['account']})"
        state = ensure_frame(db, frame_id)
        if state["account"] != user:
            db.execute(
                "UPDATE frame_state SET account = ? WHERE id = ?", (user, state["id"])
            )
    return None


class AccessControl:
    """Limit frame accounts to the frame endpoints, each for its own frame."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        user = basic_auth_user(scope.get("headers", []))
        path = scope.get("path", "")
        if path == "/api/logout":
            # Open to everyone (Apache lets it through without a login check);
            # the endpoint itself only ever answers 401 or a plain "ok".
            token = CURRENT_USER.set(user)
            try:
                await self.app(scope, receive, send)
            finally:
                CURRENT_USER.reset(token)
            return
        role = user_role(user)
        admin = role == "admin"
        method = scope.get("method", "GET")
        path = scope.get("path", "")
        reason = None
        if role == "uploader":
            if not route_allowed(UPLOADER_ROUTES, method, path):
                reason = "This account can only view and upload photos"
        elif role == "frame" and not route_allowed(FRAME_ROUTES, method, path):
            reason = "This account is for a frame and has no access to the web app"
        elif user and path in FRAME_SELF_PATHS:
            from starlette.concurrency import run_in_threadpool

            reason = await run_in_threadpool(
                check_frame_account, user, query_frame_id(scope.get("query_string", b"")), admin
            )
        if reason is not None:
            from starlette.responses import JSONResponse, PlainTextResponse

            response = (
                JSONResponse({"detail": reason}, status_code=403)
                if path.startswith("/api/")
                else PlainTextResponse(reason + ".\n", status_code=403)
            )
            await response(scope, receive, send)
            return
        token = CURRENT_USER.set(user)
        try:
            await self.app(scope, receive, send)
        finally:
            CURRENT_USER.reset(token)


app.add_middleware(AccessControl)


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


@contextmanager
def db_conn():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db() -> None:
    with db_conn() as db:
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS images (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                filename TEXT NOT NULL,
                original_name TEXT,
                width INTEGER,
                height INTEGER,
                position INTEGER,
                created_at TEXT NOT NULL
            )
            """
        )
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS deleted_images (
                id INTEGER PRIMARY KEY,
                filename TEXT NOT NULL,
                original_name TEXT,
                width INTEGER,
                height INTEGER,
                position INTEGER,
                created_at TEXT NOT NULL,
                tags TEXT NOT NULL DEFAULT '[]',
                deleted_by TEXT NOT NULL,
                folder TEXT NOT NULL,
                deleted_at TEXT NOT NULL
            )
            """
        )
        # Other versions of a photo: the same picture in another shape (say a
        # portrait and a landscape crop). The photo is one photo (tags, order,
        # deletion); each frame gets the version that fits its screen best.
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS image_variants (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                image_id INTEGER NOT NULL REFERENCES images(id) ON DELETE CASCADE,
                filename TEXT NOT NULL,
                width INTEGER,
                height INTEGER,
                created_at TEXT NOT NULL
            )
            """
        )
        db.execute("CREATE INDEX IF NOT EXISTS image_variants_image ON image_variants(image_id)")
        img_cols = {r["name"] for r in db.execute("PRAGMA table_info(images)").fetchall()}
        if "taken_at" not in img_cols:
            # When the photo was taken (YYYY-MM-DD): from EXIF at upload, from
            # the file name, or set in the web app.
            db.execute("ALTER TABLE images ADD COLUMN taken_at TEXT")
            # Photos uploaded before this: the stored files have no EXIF any
            # more, but camera file names often carry the date.
            for r in db.execute("SELECT id, original_name FROM images").fetchall():
                found = date_from_name(r["original_name"])
                if found:
                    db.execute("UPDATE images SET taken_at = ? WHERE id = ?", (found, r["id"]))
        if "dither" not in img_cols:
            # A photo's own e-ink dither settings (JSON), overriding the frame's.
            db.execute("ALTER TABLE images ADD COLUMN dither TEXT")
        if "caption" not in img_cols:
            # A line of text for the photo, set in the web app; frames can
            # show it.
            db.execute("ALTER TABLE images ADD COLUMN caption TEXT")
        if "lat" not in img_cols:
            # Where the photo was taken (degrees, WGS 84): from EXIF GPS at
            # upload or set in the web app. Stored files carry no EXIF.
            db.execute("ALTER TABLE images ADD COLUMN lat REAL")
            db.execute("ALTER TABLE images ADD COLUMN lon REAL")
        del_cols = {r["name"] for r in db.execute("PRAGMA table_info(deleted_images)").fetchall()}
        if "taken_at" not in del_cols:
            db.execute("ALTER TABLE deleted_images ADD COLUMN taken_at TEXT")
        if "caption" not in del_cols:
            db.execute("ALTER TABLE deleted_images ADD COLUMN caption TEXT")
        if "dither" not in del_cols:
            db.execute("ALTER TABLE deleted_images ADD COLUMN dither TEXT")
        if "lat" not in del_cols:
            db.execute("ALTER TABLE deleted_images ADD COLUMN lat REAL")
            db.execute("ALTER TABLE deleted_images ADD COLUMN lon REAL")
        if "variants" not in del_cols:
            db.execute("ALTER TABLE deleted_images ADD COLUMN variants TEXT NOT NULL DEFAULT '[]'")
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS tags (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE
            )
            """
        )
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS image_tags (
                image_id INTEGER NOT NULL REFERENCES images(id) ON DELETE CASCADE,
                tag_id INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
                PRIMARY KEY (image_id, tag_id)
            )
            """
        )
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS bluetooth_devices (
                address TEXT PRIMARY KEY,
                name TEXT,
                rssi INTEGER,
                first_seen TEXT NOT NULL,
                last_seen TEXT NOT NULL,
                seen_count INTEGER NOT NULL DEFAULT 1,
                comment TEXT
            )
            """
        )
        # Which frame saw which device, and when.
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS bluetooth_seen_by (
                address TEXT NOT NULL,
                frame_id TEXT NOT NULL,
                last_seen TEXT NOT NULL,
                seen_count INTEGER NOT NULL DEFAULT 1,
                PRIMARY KEY (address, frame_id)
            )
            """
        )
        # Older databases predate the sighting counter.
        bt_cols = {r["name"] for r in db.execute("PRAGMA table_info(bluetooth_devices)").fetchall()}
        if "seen_count" not in bt_cols:
            db.execute(
                "ALTER TABLE bluetooth_devices ADD COLUMN seen_count INTEGER NOT NULL DEFAULT 1"
            )
        db.execute(
            """
            CREATE TABLE IF NOT EXISTS frame_state (
                id TEXT PRIMARY KEY,
                name TEXT,
                created_at TEXT,
                mode TEXT NOT NULL DEFAULT 'slideshow',
                current_image_id INTEGER,
                interval_seconds INTEGER NOT NULL DEFAULT 30,
                version INTEGER NOT NULL DEFAULT 0,
                tag_filter TEXT NOT NULL DEFAULT '[]',
                exclude_tags TEXT NOT NULL DEFAULT '[]',
                match_all INTEGER NOT NULL DEFAULT 1,
                random INTEGER NOT NULL DEFAULT 0,
                show_clock INTEGER NOT NULL DEFAULT 0,
                blur_background INTEGER NOT NULL DEFAULT 0,
                transitions TEXT NOT NULL DEFAULT '[]',
                shown_image_id INTEGER,
                shown_at TEXT,
                last_seen_at TEXT,
                restart_id INTEGER NOT NULL DEFAULT 0,
                frame_version_code INTEGER,
                frame_version_name TEXT,
                frame_version_at TEXT,
                update_id INTEGER NOT NULL DEFAULT 0,
                update_name TEXT,
                update_sha256 TEXT,
                update_size INTEGER,
                update_uploaded_at TEXT,
                update_status TEXT,
                update_error TEXT,
                update_result_at TEXT
            )
            """
        )
        # Migrate existing databases that predate the newer columns.
        cols = {r["name"] for r in db.execute("PRAGMA table_info(frame_state)").fetchall()}
        if "name" not in cols:
            db.execute("ALTER TABLE frame_state ADD COLUMN name TEXT")
        if "created_at" not in cols:
            db.execute("ALTER TABLE frame_state ADD COLUMN created_at TEXT")
        db.execute(
            "UPDATE frame_state SET created_at = ? WHERE created_at IS NULL", (now(),)
        )
        if "tag_filter" not in cols:
            db.execute("ALTER TABLE frame_state ADD COLUMN tag_filter TEXT NOT NULL DEFAULT '[]'")
        if "exclude_tags" not in cols:
            db.execute("ALTER TABLE frame_state ADD COLUMN exclude_tags TEXT NOT NULL DEFAULT '[]'")
        if "match_all" not in cols:
            db.execute("ALTER TABLE frame_state ADD COLUMN match_all INTEGER NOT NULL DEFAULT 1")
        if "random" not in cols:
            db.execute("ALTER TABLE frame_state ADD COLUMN random INTEGER NOT NULL DEFAULT 0")
        if "filter_draft" not in cols:
            # Tag choices made in the web app but not yet sent to the frame.
            db.execute("ALTER TABLE frame_state ADD COLUMN filter_draft TEXT")
        if "show_clock" not in cols:
            db.execute("ALTER TABLE frame_state ADD COLUMN show_clock INTEGER NOT NULL DEFAULT 0")
        if "blur_background" not in cols:
            db.execute("ALTER TABLE frame_state ADD COLUMN blur_background INTEGER NOT NULL DEFAULT 0")
        if "transitions" not in cols:
            db.execute("ALTER TABLE frame_state ADD COLUMN transitions TEXT NOT NULL DEFAULT '[]'")
        if "display_mode" not in cols:
            db.execute("ALTER TABLE frame_state ADD COLUMN display_mode TEXT NOT NULL DEFAULT ''")
        if "border_color" not in cols:
            # Colour around a whole photo in "fit" mode (#rrggbb).
            db.execute("ALTER TABLE frame_state ADD COLUMN border_color TEXT NOT NULL DEFAULT '#000000'")
        if "fw_sha256" not in cols:
            # Firmware offered to an ESP32 frame: file, its version code, and
            # how it went (pending, installing, done, failed + message).
            db.execute("ALTER TABLE frame_state ADD COLUMN fw_sha256 TEXT")
            db.execute("ALTER TABLE frame_state ADD COLUMN fw_code INTEGER")
            db.execute("ALTER TABLE frame_state ADD COLUMN fw_status TEXT")
            db.execute("ALTER TABLE frame_state ADD COLUMN fw_message TEXT")
            db.execute("ALTER TABLE frame_state ADD COLUMN fw_at TEXT")
        if "show_captions" not in cols:
            # Show photo captions on the frame (Android: over the photo;
            # e-ink: drawn into the picture by the server).
            db.execute("ALTER TABLE frame_state ADD COLUMN show_captions INTEGER NOT NULL DEFAULT 0")
        if "fw_settings" not in cols:
            # Where an ESP32 frame keeps its settings: "nvs" (0.5.0 and
            # newer, survive any firmware) or NULL (built into the firmware).
            db.execute("ALTER TABLE frame_state ADD COLUMN fw_settings TEXT")
        if "on_this_day" not in cols:
            # Slideshow prefers photos taken around today's date in earlier years.
            db.execute("ALTER TABLE frame_state ADD COLUMN on_this_day INTEGER NOT NULL DEFAULT 0")
            db.execute("ALTER TABLE frame_state ADD COLUMN otd_day TEXT")
        if "dither_settings" not in cols:
            # How photos are dithered for an e-ink frame (JSON, see dither_settings()).
            db.execute("ALTER TABLE frame_state ADD COLUMN dither_settings TEXT NOT NULL DEFAULT '{}'")
        if "orientation_lock" not in cols:
            db.execute("ALTER TABLE frame_state ADD COLUMN orientation_lock TEXT NOT NULL DEFAULT 'auto'")
        if "clock_rate" not in cols:
            # E-ink wake timing: when it last asked, how long it was told to
            # sleep, and how fast its sleep clock runs (real / asked).
            db.execute("ALTER TABLE frame_state ADD COLUMN eink_asked_at TEXT")
            db.execute("ALTER TABLE frame_state ADD COLUMN eink_sleep INTEGER")
            db.execute("ALTER TABLE frame_state ADD COLUMN clock_rate REAL")
        if "brownouts" not in cols:
            # Battery frames (ESP32): the brown-out resets the frame counted
            # (last report), and since when its batteries look low (a new
            # brown-out; cleared by a real power-on: new batteries).
            db.execute("ALTER TABLE frame_state ADD COLUMN brownouts INTEGER")
            db.execute("ALTER TABLE frame_state ADD COLUMN battery_low_at TEXT")
        for column, ddl in (
            ("sleep_cmd", "TEXT NOT NULL DEFAULT ''"),
            ("sleep_cmd_id", "INTEGER NOT NULL DEFAULT 0"),
            ("sleep_cmd_at", "TEXT"),
            ("sleep_at", "TEXT NOT NULL DEFAULT ''"),
            ("wake_at", "TEXT NOT NULL DEFAULT ''"),
            ("frame_asleep", "INTEGER"),
        ):
            if column not in cols:
                db.execute(f"ALTER TABLE frame_state ADD COLUMN {column} {ddl}")
        if "screen_width" not in cols:
            db.execute("ALTER TABLE frame_state ADD COLUMN screen_width INTEGER")
        if "screen_height" not in cols:
            db.execute("ALTER TABLE frame_state ADD COLUMN screen_height INTEGER")
        if "shown_image_id" not in cols:
            db.execute("ALTER TABLE frame_state ADD COLUMN shown_image_id INTEGER")
        if "shown_at" not in cols:
            db.execute("ALTER TABLE frame_state ADD COLUMN shown_at TEXT")
        if "last_seen_at" not in cols:
            db.execute("ALTER TABLE frame_state ADD COLUMN last_seen_at TEXT")
        if "restart_id" not in cols:
            db.execute("ALTER TABLE frame_state ADD COLUMN restart_id INTEGER NOT NULL DEFAULT 0")
        if "frame_version_code" not in cols:
            db.execute("ALTER TABLE frame_state ADD COLUMN frame_version_code INTEGER")
        if "frame_version_name" not in cols:
            db.execute("ALTER TABLE frame_state ADD COLUMN frame_version_name TEXT")
        if "frame_version_at" not in cols:
            db.execute("ALTER TABLE frame_state ADD COLUMN frame_version_at TEXT")
        if "update_id" not in cols:
            db.execute("ALTER TABLE frame_state ADD COLUMN update_id INTEGER NOT NULL DEFAULT 0")
        if "update_name" not in cols:
            db.execute("ALTER TABLE frame_state ADD COLUMN update_name TEXT")
        if "update_sha256" not in cols:
            db.execute("ALTER TABLE frame_state ADD COLUMN update_sha256 TEXT")
        if "update_size" not in cols:
            db.execute("ALTER TABLE frame_state ADD COLUMN update_size INTEGER")
        if "update_uploaded_at" not in cols:
            db.execute("ALTER TABLE frame_state ADD COLUMN update_uploaded_at TEXT")
        if "update_status" not in cols:
            db.execute("ALTER TABLE frame_state ADD COLUMN update_status TEXT")
        if "update_error" not in cols:
            db.execute("ALTER TABLE frame_state ADD COLUMN update_error TEXT")
        if "update_result_at" not in cols:
            db.execute("ALTER TABLE frame_state ADD COLUMN update_result_at TEXT")
        if "account" not in cols:
            db.execute("ALTER TABLE frame_state ADD COLUMN account TEXT")
        # What kind of frame it is (reported by the frame).
        for col in ("platform", "display_type", "display_colors", "device_model", "os_version",
                    "next_contact_at"):
            if col not in cols:
                db.execute(f"ALTER TABLE frame_state ADD COLUMN {col} TEXT")

        # Give existing libraries a manual order: the order they were shown in
        # before reordering existed (newest first).
        image_cols = {r["name"] for r in db.execute("PRAGMA table_info(images)").fetchall()}
        if "position" not in image_cols:
            db.execute("ALTER TABLE images ADD COLUMN position INTEGER")
            db.execute(
                "UPDATE images SET position = "
                "(SELECT COUNT(*) FROM images newer WHERE newer.id > images.id)"
            )
        # Any rows that somehow lack a position go to the end of the order.
        null_rows = db.execute("SELECT id FROM images WHERE position IS NULL ORDER BY id").fetchall()
        if null_rows:
            next_pos = db.execute("SELECT COALESCE(MAX(position), -1) + 1 FROM images").fetchone()[0]
            for offset, row in enumerate(null_rows):
                db.execute(
                    "UPDATE images SET position = ? WHERE id = ?",
                    (next_pos + offset, row["id"]),
                )
        # Seed the legacy singleton only on an empty database. Once a real
        # frame has adopted that row, restarts must not recreate a stale
        # "default" entry.
        if db.execute("SELECT COUNT(*) FROM frame_state").fetchone()[0] == 0:
            db.execute(
                """
                INSERT INTO frame_state
                    (id, mode, current_image_id, interval_seconds, version,
                     tag_filter, match_all, created_at)
                VALUES (?, 'slideshow', NULL, ?, 0, '[]', 1, ?)
                """,
                (FRAME_ID, DEFAULT_INTERVAL, now()),
            )


def normalize_frame_id(value: str | None) -> str:
    """Validate the frame identity sent by an app; empty means legacy default."""
    if value is None:
        return FRAME_ID
    value = value.strip()
    if not value:
        return FRAME_ID
    if not re.fullmatch(r"[A-Za-z0-9._:-]{1,64}", value):
        raise HTTPException(status_code=400, detail="Invalid frame id")
    return value


def ensure_frame(db, frame_id: str = FRAME_ID) -> sqlite3.Row:
    """Return the frame row, creating it on first contact.

    The first real frame adopts the legacy singleton row so existing settings
    survive the upgrade. Later frames get fresh rows.
    """
    frame_id = normalize_frame_id(frame_id)
    if frame_id != FRAME_ID:
        ids = [row["id"] for row in db.execute("SELECT id FROM frame_state").fetchall()]
        if ids == [FRAME_ID]:
            db.execute("UPDATE frame_state SET id = ? WHERE id = ?", (frame_id, FRAME_ID))
    db.execute(
        "INSERT OR IGNORE INTO frame_state (id, interval_seconds, created_at) "
        "VALUES (?, ?, ?)",
        (frame_id, DEFAULT_INTERVAL, now()),
    )
    return db.execute("SELECT * FROM frame_state WHERE id = ?", (frame_id,)).fetchone()


ORIENTATIONS = ("auto", "portrait", "landscape")


def orientation_lock(state) -> str:
    value = state["orientation_lock"] if "orientation_lock" in state.keys() else "auto"
    return value if value in ORIENTATIONS else "auto"


# ---- frame types -----------------------------------------------------------
#
# A frame reports its platform ("android" for the app; "esp32", "esp32c3",
# "esp32s3" or "esp8266" for the e-ink firmware) and
# its display: "lcd" (full colour) or "eink" with the colours it can show.
# Frames that never reported one are the Android app (older builds).

KNOWN_PLATFORMS = {"android", "esp32", "esp32c3", "esp32s3", "esp8266"}
# Platforms that run MemoryLink's own firmware (updates over the air); the
# firmware's marker names its target: "<platform>-eink".
FIRMWARE_PLATFORMS = {"esp32", "esp32c3", "esp32s3", "esp8266"}


def firmware_target(state) -> str | None:
    platform = frame_platform(state)
    return f"{platform}-eink" if platform in FIRMWARE_PLATFORMS else None
KNOWN_DISPLAYS = {"lcd", "eink"}


def frame_platform(state) -> str:
    return (state["platform"] if "platform" in state.keys() else None) or "android"


def frame_display_type(state) -> str:
    return (state["display_type"] if "display_type" in state.keys() else None) or "lcd"


def frame_colors(state) -> list[str] | None:
    """The e-ink panel's colours (#rrggbb), if the frame reported them."""
    raw = state["display_colors"] if "display_colors" in state.keys() else None
    if not raw:
        return None
    try:
        colors = json.loads(raw)
    except ValueError:
        return None
    return colors or None


def frame_features(state) -> dict:
    """What the server and web app offer for this kind of frame. For now
    everything frame-specific is Android only (updates, sleep, restart,
    orientation, clock, transitions, Bluetooth)."""
    android = frame_platform(state) == "android"
    return {
        "updates": android,
        "sleep": android,
        "restart": android,
        "orientation": android,
        "clock": android,
        "transitions": android,
        "bluetooth": android,
        "dithered_images": frame_display_type(state) == "eink",
        # Firmware over the air (ESP32 frames; the web app uploads a .bin).
        "firmware_updates": frame_platform(state) in FIRMWARE_PLATFORMS,
        # A slow pan needs a screen that redraws smoothly: not e-ink.
        "panning": frame_display_type(state) != "eink",
        # Captions on the frame: Android draws them, e-ink gets them drawn in.
        "captions": frame_platform(state) == "android" or frame_display_type(state) == "eink",
    }


def frame_kind(state) -> dict:
    display = frame_display_type(state)
    colors = frame_colors(state)
    if display == "eink" and not colors:
        colors = ["#000000", "#ffffff"]
    return {
        "platform": frame_platform(state),
        "display_type": display,
        "colors": colors if display == "eink" else None,
        "model": state["device_model"] if "device_model" in state.keys() else None,
        "os_version": state["os_version"] if "os_version" in state.keys() else None,
        "features": frame_features(state),
        "interval_min": EINK_MIN_INTERVAL if display == "eink" else 5,
        "interval_max": EINK_MAX_INTERVAL if display == "eink" else 3600,
    }


def clamp_interval(state, seconds: int) -> int:
    kind = frame_kind(state)
    return max(kind["interval_min"], min(kind["interval_max"], seconds))


def screen_dict(state) -> dict | None:
    """The frame's screen in pixels as it is held now, if it reported it."""
    keys = state.keys()
    if "screen_width" not in keys or not state["screen_width"] or not state["screen_height"]:
        return None
    return {"width": state["screen_width"], "height": state["screen_height"]}


def sleep_dict(state) -> dict:
    """What the frame needs to decide whether to sleep.

    The schedule is in the frame's own local time. The last Sleep/Wake
    command holds until the next scheduled switch; its age (not a clock
    time) is sent, so the frame does not depend on the server's clock.
    """
    keys = state.keys()
    if "sleep_cmd" not in keys:
        return {"command": None, "command_id": 0, "command_age_seconds": None, "schedule": None}
    age = None
    if state["sleep_cmd"] and state["sleep_cmd_at"]:
        try:
            issued = datetime.fromisoformat(state["sleep_cmd_at"])
            age = max(0, int((datetime.now(timezone.utc) - issued).total_seconds()))
        except ValueError:
            age = None
    schedule = None
    if state["sleep_at"] and state["wake_at"]:
        schedule = {"sleep_at": state["sleep_at"], "wake_at": state["wake_at"]}
    return {
        "command": state["sleep_cmd"] or None,
        "command_id": state["sleep_cmd_id"],
        "command_age_seconds": age,
        "schedule": schedule,
    }


def sleep_token(state) -> str:
    """Changes whenever a sleep command or the schedule changes (for the long poll)."""
    if "sleep_cmd_id" not in state.keys():
        return "0||"
    return f"{state['sleep_cmd_id']}|{state['sleep_at']}|{state['wake_at']}"


def frame_asleep(state):
    value = state["frame_asleep"] if "frame_asleep" in state.keys() else None
    return None if value is None else bool(value)


def frame_public(state: sqlite3.Row) -> dict:
    name = (state["name"] or "").strip()
    short_id = "default" if state["id"] == FRAME_ID else state["id"][:8]
    return {
        "id": state["id"],
        "name": name or None,
        "short_id": short_id,
        "display_name": name or short_id,
        "created_at": state["created_at"],
        "last_seen_at": state["last_seen_at"],
        **presence_fields(state),
        "screen": screen_dict(state),
        "orientation": orientation_lock(state),
        "asleep": frame_asleep(state),
        "account": state["account"],
        "account_admin": bool(state["account"]) and is_admin(state["account"]),
        "accounts_enabled": bool(ADMIN_USERS),
        "kind": frame_kind(state),
    }


def bump_all_frames(db) -> None:
    """The shared image library changed; wake every frame's slideshow."""
    db.execute("UPDATE frame_state SET version = version + 1")


def bump_version(db, frame_id: str = FRAME_ID) -> None:
    ensure_frame(db, frame_id)
    db.execute(
        "UPDATE frame_state SET version = version + 1 WHERE id = ?", (frame_id,)
    )


def normalize_tag(name: str) -> str:
    return " ".join(name.strip().lower().split())[:MAX_TAG_LENGTH].strip()


def clean_tags(raw: list[str]) -> list[str]:
    """Normalise a list of tag names, dropping blanks and duplicates."""
    cleaned: list[str] = []
    for item in raw:
        # Accept "a, b; c" in a single entry as well as separate entries.
        for part in re.split(r"[,;]", item):
            name = normalize_tag(part)
            if name and name not in cleaned:
                cleaned.append(name)
    return cleaned


def image_tags(db, image_id: int) -> list[str]:
    rows = db.execute(
        "SELECT t.name FROM tags t JOIN image_tags it ON it.tag_id = t.id "
        "WHERE it.image_id = ? ORDER BY t.name",
        (image_id,),
    ).fetchall()
    return [r["name"] for r in rows]


def tags_by_image(db) -> dict[int, list[str]]:
    """Tags of every image, in one query."""
    result: dict[int, list[str]] = {}
    rows = db.execute(
        "SELECT it.image_id, t.name FROM image_tags it "
        "JOIN tags t ON t.id = it.tag_id ORDER BY t.name"
    ).fetchall()
    for r in rows:
        result.setdefault(r["image_id"], []).append(r["name"])
    return result


def tag_id(db, name: str, create: bool = False) -> int | None:
    row = db.execute("SELECT id FROM tags WHERE name = ?", (name,)).fetchone()
    if row is not None:
        return row["id"]
    if not create:
        return None
    return db.execute("INSERT INTO tags (name) VALUES (?)", (name,)).lastrowid


def drop_unused_tags(db) -> None:
    db.execute("DELETE FROM tags WHERE id NOT IN (SELECT DISTINCT tag_id FROM image_tags)")


def add_image_tags(db, image_id: int, tags: list[str]) -> None:
    """Add already-normalised tags to an image, keeping the ones it has."""
    for name in tags:
        db.execute(
            "INSERT OR IGNORE INTO image_tags (image_id, tag_id) VALUES (?, ?)",
            (image_id, tag_id(db, name, create=True)),
        )


def remove_image_tags(db, image_id: int, tags: list[str]) -> None:
    for name in tags:
        tid = tag_id(db, name)
        if tid is not None:
            db.execute(
                "DELETE FROM image_tags WHERE image_id = ? AND tag_id = ?",
                (image_id, tid),
            )


def set_image_tags(db, image_id: int, tags: list[str]) -> list[str]:
    """Replace the image's tags and drop any tags that become unused."""
    cleaned = clean_tags(tags)
    db.execute("DELETE FROM image_tags WHERE image_id = ?", (image_id,))
    add_image_tags(db, image_id, cleaned)
    drop_unused_tags(db)
    return cleaned


def get_setting(db, key: str, default: str) -> str:
    row = db.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row is not None else default


def put_setting(db, key: str, value: str) -> None:
    db.execute(
        "INSERT INTO settings (key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


def upload_tag_templates(db) -> list[str]:
    """Tags given to every newly uploaded image, as configured (unexpanded)."""
    try:
        value = json.loads(get_setting(db, "upload_tags", "[]"))
    except ValueError:
        return []
    return [t for t in value if isinstance(t, str)] if isinstance(value, list) else []


def expand_upload_tags(templates: list[str], when: datetime | None = None) -> list[str]:
    """Fill in the date placeholders: {year}, {month} (2026-11) and {date}."""
    when = when or datetime.now()
    values = {
        "{year}": when.strftime("%Y"),
        "{month}": when.strftime("%Y-%m"),
        "{date}": when.strftime("%Y-%m-%d"),
    }
    expanded = []
    for template in templates:
        for key, value in values.items():
            template = template.replace(key, value)
        expanded.append(template)
    return clean_tags(expanded)


def rename_in_filters(db, old: str, new: str | None) -> None:
    """Keep every frame's slideshow filter in step with a renamed/deleted tag."""
    states = db.execute(
        "SELECT id, tag_filter, exclude_tags, filter_draft FROM frame_state"
    ).fetchall()
    for state in states:
        draft = filter_draft(state)
        if draft and (old in draft["tags"] or old in draft["exclude_tags"]):
            for key in ("tags", "exclude_tags"):
                draft[key] = [t for t in dict.fromkeys(new if t == old else t for t in draft[key]) if t]
            db.execute("UPDATE frame_state SET filter_draft = ? WHERE id = ?",
                       (json.dumps(draft), state["id"]))
        updated = {}
        for column in ("tag_filter", "exclude_tags"):
            names = json.loads(state[column] or "[]")
            if old not in names:
                continue
            replaced: list[str] = []
            for name in names:
                name = new if name == old else name
                if name and name not in replaced:
                    replaced.append(name)
            updated[column] = json.dumps(replaced)
        for column, value in updated.items():
            db.execute(
                f"UPDATE frame_state SET {column} = ? WHERE id = ?",
                (value, state["id"]),
            )

    # Keep the "tags every upload gets" templates in step too; otherwise a
    # renamed/deleted tag is silently recreated by the next upload.
    templates = upload_tag_templates(db)
    new_templates: list[str] = []
    changed = False
    for template in templates:
        if template == old:
            changed = True
            if new and new not in new_templates:
                new_templates.append(new)
        elif template not in new_templates:
            new_templates.append(template)
    if changed:
        put_setting(db, "upload_tags", json.dumps(new_templates))


def all_tags(db) -> list[dict]:
    rows = db.execute(
        "SELECT t.name, COUNT(it.image_id) AS count FROM tags t "
        "LEFT JOIN image_tags it ON it.tag_id = t.id "
        "GROUP BY t.id ORDER BY t.name"
    ).fetchall()
    return [{"name": r["name"], "count": r["count"]} for r in rows]


def variants_by_image(db) -> dict[int, list[sqlite3.Row]]:
    """The other versions of every photo, in one query (oldest first)."""
    result: dict[int, list[sqlite3.Row]] = {}
    for r in db.execute("SELECT * FROM image_variants ORDER BY id").fetchall():
        result.setdefault(r["image_id"], []).append(r)
    return result


def image_variants(db, image_id: int) -> list[sqlite3.Row]:
    return db.execute(
        "SELECT * FROM image_variants WHERE image_id = ? ORDER BY id", (image_id,)
    ).fetchall()


def variant_dict(v) -> dict:
    return {
        "id": v["id"],
        "url": f"/images/{v['filename']}",
        "thumb": f"/thumbs/{v['filename']}",
        "width": v["width"],
        "height": v["height"],
    }


def best_file(row, variants, screen: dict | None) -> tuple[str, int | None]:
    """(filename, variant id or None for the main file) of the version of a
    photo whose shape is closest to the screen's. Shapes are compared as
    aspect ratios on a log scale (so 3:2 vs 2:3 is as far off as 2:3 vs
    3:2); on a tie, or without a screen, the main file."""
    best = (row["filename"], None)
    if not variants or not screen or not screen.get("width") or not screen.get("height"):
        return best

    def off(w, h) -> float:
        if not w or not h:
            return float("inf")
        return abs(math.log((w / h) / (screen["width"] / screen["height"])))

    best_off = off(row["width"], row["height"])
    for v in variants:
        d = off(v["width"], v["height"])
        if d < best_off - 1e-9:
            best, best_off = (v["filename"], v["id"]), d
    return best


def image_dict(db, row, tags: list[str] | None = None, variants=None) -> dict:
    if tags is None:
        tags = image_tags(db, row["id"])
    if variants is None:
        variants = image_variants(db, row["id"])
    return {
        "id": row["id"],
        "url": f"/images/{row['filename']}",
        "thumb": f"/thumbs/{row['filename']}",
        "name": row["original_name"],
        "width": row["width"],
        "height": row["height"],
        "created_at": row["created_at"],
        "taken": row["taken_at"] if "taken_at" in row.keys() else None,
        "location": location_dict(row),
        "caption": row["caption"] if "caption" in row.keys() else None,
        "dither": photo_dither(row["dither"]) if "dither" in row.keys() else None,
        "tags": tags,
        # Other versions (shapes) of this photo; frames get the best fit.
        "variants": [variant_dict(v) for v in variants],
    }


def _parse_time(value) -> datetime | None:
    if not value:
        return None
    try:
        t = datetime.fromisoformat(value)
    except ValueError:
        return None
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


# How late a frame may be for the check-in it asked for before it counts as
# offline.
CHECKIN_GRACE_SECONDS = ONLINE_TIMEOUT_SECONDS + 60


def frame_presence(state) -> tuple[str, str | None]:
    """online: checked in recently. waiting: went quiet after asking for a
    check-in time (sleeping e-ink frames), returned as the second value,
    and that time (plus some grace) hasn't passed. offline: otherwise."""
    seen_at = _parse_time(state["last_seen_at"])
    if seen_at is None:
        return "offline", None
    now_ = datetime.now(timezone.utc)
    if (now_ - seen_at).total_seconds() <= ONLINE_TIMEOUT_SECONDS:
        return "online", None
    checkin = _parse_time(state["next_contact_at"] if "next_contact_at" in state.keys() else None)
    if checkin and checkin > seen_at and now_ <= checkin + timedelta(seconds=CHECKIN_GRACE_SECONDS):
        return "waiting", checkin.isoformat()
    return "offline", None


def frame_online(state) -> bool:
    """True if the frame checked in recently."""
    return frame_presence(state)[0] == "online"


def presence_fields(state) -> dict:
    presence, checkin = frame_presence(state)
    low = state["battery_low_at"] if "battery_low_at" in state.keys() else None
    return {"online": presence == "online", "presence": presence, "checkin_at": checkin,
            "battery_low": bool(low), "battery_low_at": low}


def server_files_version() -> int:
    """Version marker on disk, so a running old process can spot a deployment."""
    try:
        return int(VERSION_PATH.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return SERVER_VERSION


def queued_build_number(update_name: str | None) -> int | None:
    if not update_name:
        return None
    match = re.search(r"(\d+)(?:-debug)?\.apk$", update_name)
    return int(match.group(1)) if match else None


def version_info(state) -> dict:
    files_version = server_files_version()
    queued_build = queued_build_number(state["update_name"])
    frame_code = state["frame_version_code"]
    update_status = state["update_status"] or "pending"
    frame_behind = bool(
        frame_features(state)["updates"]
        and frame_code
        and queued_build
        and queued_build > frame_code
        and update_status not in ("installed", "canceled", "installing")
    )
    return {
        "server_version": SERVER_VERSION,
        "server_files_version": files_version,
        "server_behind": files_version > SERVER_VERSION,
        "restart_supported": True,
        "frame_version_code": frame_code,
        "frame_version_name": state["frame_version_name"],
        "queued_update_build": queued_build,
        "frame_behind": frame_behind,
    }


def update_file(sha256: str | None) -> Path | None:
    """The stored APK with this checksum (or the old shared file)."""
    if sha256 and re.fullmatch(r"[0-9a-f]{64}", sha256):
        path = UPDATES_DIR / f"{sha256}.apk"
        if path.is_file():
            return path
    return UPDATE_PATH if UPDATE_PATH.is_file() else None


def update_dict(state) -> dict | None:
    """Describe the pushed APK, if there is one the frame can fetch."""
    if not state["update_id"]:
        return None
    path = update_file(state["update_sha256"])
    if path is None:
        return None
    url = f"/update/{path.stem}.apk" if path.parent == UPDATES_DIR else "/update.apk"
    return {
        "id": state["update_id"],
        "url": url,
        "name": state["update_name"],
        "sha256": state["update_sha256"],
        "size": state["update_size"],
        "uploaded_at": state["update_uploaded_at"],
        "status": state["update_status"] or "pending",
        "error": state["update_error"],
        "result_at": state["update_result_at"],
    }


def list_images(
    db,
    tag_filter: list[str] | None = None,
    match_all: bool = True,
    exclude_tags: list[str] | None = None,
) -> list[dict]:
    """All images, optionally restricted by include and exclude tag filters.

    With match_all=True an image must carry every included tag (AND); with
    match_all=False it must carry at least one (OR). An image carrying any
    excluded tag is always skipped.
    """
    rows = db.execute(
        "SELECT * FROM images ORDER BY position IS NULL, position, id DESC"
    ).fetchall()
    tag_map = tags_by_image(db)
    variant_map = variants_by_image(db)
    result = []
    for row in rows:
        tags = tag_map.get(row["id"], [])
        if tag_filter:
            if match_all:
                if not all(t in tags for t in tag_filter):
                    continue
            elif not any(t in tags for t in tag_filter):
                continue
        if exclude_tags and any(t in tags for t in exclude_tags):
            continue
        result.append(image_dict(db, row, tags, variant_map.get(row["id"], [])))
    return result


def insert_image(
    filename: str,
    original_name: str,
    width: int,
    height: int,
    tags: list[str] | None = None,
    taken_at: str | None = None,
    location: tuple[float, float] | None = None,
) -> dict:
    if taken_at is None:
        taken_at = date_from_name(original_name)
    lat, lon = location or (None, None)
    with db_conn() as db:
        position = db.execute("SELECT COALESCE(MAX(position), -1) + 1 FROM images").fetchone()[0]
        cur = db.execute(
            "INSERT INTO images (filename, original_name, width, height, position, created_at, taken_at, "
            "lat, lon) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (filename, original_name, width, height, position, now(), taken_at, lat, lon),
        )
        if tags:
            add_image_tags(db, cur.lastrowid, tags)
        bump_all_frames(db)
        row = db.execute("SELECT * FROM images WHERE id = ?", (cur.lastrowid,)).fetchone()
        return image_dict(db, row)


def safe_filename(filename: str) -> Path:
    if not filename or "/" in filename or "\\" in filename or filename in (".", ".."):
        raise HTTPException(status_code=404, detail="not found")
    return DATA_DIR / filename


_scaled_locks: dict[str, threading.Lock] = {}
_scaled_locks_guard = threading.Lock()


def _scaled_lock(filename: str) -> threading.Lock:
    with _scaled_locks_guard:
        lock = _scaled_locks.get(filename)
        if lock is None:
            lock = threading.Lock()
            _scaled_locks[filename] = lock
        return lock


def scaled_image_path(filename: str) -> Path:
    """Return a copy of the image capped to the frame size, cached on disk.

    The original is left untouched. Stored filenames never change (they are
    UUIDs), so a cache hit is always valid. Images that already fit are served
    from the originals and nothing is cached.
    """
    original = safe_filename(filename)
    if not original.is_file():
        return original

    cached = SCALED_DIR / filename
    if cached.is_file():
        return cached

    # Serialise generation per file so concurrent requests do not race.
    with _scaled_lock(filename):
        if cached.is_file():
            return cached
        tmp = None
        try:
            img = Image.open(original)
            img.load()
            img = ImageOps.exif_transpose(img)
            if img.width <= FRAME_W and img.height <= FRAME_H:
                return original
            has_alpha = img.mode in ("RGBA", "LA") or (
                img.mode == "P" and "transparency" in img.info
            )
            img.thumbnail((FRAME_W, FRAME_H), Image.LANCZOS)
            tmp = cached.with_name(cached.name + ".tmp")
            if has_alpha:
                img.convert("RGBA").save(tmp, "PNG", optimize=True)
            else:
                img.convert("RGB").save(tmp, "JPEG", quality=92, optimize=True)
            tmp.replace(cached)
        except Exception:  # noqa: BLE001 - fall back to the original
            if tmp is not None:
                tmp.unlink(missing_ok=True)
            return original

    return cached


# ---- when a photo was taken ---------------------------------------------------

_NAME_DATE = re.compile(r"(?<!\d)((?:19|20)\d\d)[-_.]?(0[1-9]|1[0-2])[-_.]?(0[1-9]|[12]\d|3[01])(?!\d)")


def valid_date(year: int, month: int, day: int) -> str | None:
    try:
        d = date(year, month, day)
    except ValueError:
        return None
    if d.year < 1826 or d > date.today() + timedelta(days=1):
        return None
    return d.isoformat()


def exif_taken(data: bytes) -> str | None:
    """YYYY-MM-DD from the photo's EXIF (DateTimeOriginal, else
    DateTimeDigitized, else DateTime), or None."""
    try:
        with Image.open(io.BytesIO(data)) as img:
            exif = img.getexif()
            sub = exif.get_ifd(0x8769) if exif else {}
            for value in (sub.get(36867), sub.get(36868), exif.get(306) if exif else None):
                if isinstance(value, bytes):
                    value = value.decode(errors="ignore")
                m = re.match(r"\s*(\d{4})[:\-](\d\d)[:\-](\d\d)", str(value or ""))
                if m:
                    taken = valid_date(int(m[1]), int(m[2]), int(m[3]))
                    if taken:
                        return taken
    except Exception:  # noqa: BLE001 - no EXIF is fine
        return None
    return None


def valid_location(lat, lon) -> tuple[float, float] | None:
    try:
        lat, lon = float(lat), float(lon)
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(lat) and math.isfinite(lon)) or abs(lat) > 90 or abs(lon) > 180:
        return None
    if abs(lat) < 1e-6 and abs(lon) < 1e-6:
        return None  # 0,0: a camera without a fix
    return round(lat, 6), round(lon, 6)


def exif_location(data: bytes) -> tuple[float, float] | None:
    """(lat, lon) from the photo's EXIF GPS block, or None."""
    def degrees(value):
        d, m, sec = (float(x) for x in value)
        return d + m / 60 + sec / 3600
    try:
        with Image.open(io.BytesIO(data)) as img:
            gps = img.getexif().get_ifd(0x8825)
            if not gps or 2 not in gps or 4 not in gps:
                return None
            lat, lon = degrees(gps[2]), degrees(gps[4])
            ref_lat = gps.get(1, "N")
            ref_lon = gps.get(3, "E")
            if isinstance(ref_lat, bytes):
                ref_lat = ref_lat.decode(errors="ignore")
            if isinstance(ref_lon, bytes):
                ref_lon = ref_lon.decode(errors="ignore")
            if str(ref_lat).strip().upper().startswith("S"):
                lat = -lat
            if str(ref_lon).strip().upper().startswith("W"):
                lon = -lon
            return valid_location(lat, lon)
    except Exception:  # noqa: BLE001 - no (usable) GPS is fine
        return None


def location_dict(row) -> dict | None:
    keys = row.keys()
    if "lat" not in keys or row["lat"] is None or row["lon"] is None:
        return None
    return {"lat": row["lat"], "lon": row["lon"]}


def date_from_name(name: str | None) -> str | None:
    """YYYY-MM-DD from a file name like IMG_20190612_101530.jpg,
    PXL_20261207_…, IMG-20190612-WA0001.jpg or 2019-06-12 beach.jpg."""
    m = _NAME_DATE.search(name or "")
    return valid_date(int(m[1]), int(m[2]), int(m[3])) if m else None


def normalize_and_save(data: bytes) -> tuple[str, int, int]:
    """Return (stored filename, width, height), writing image + thumbnail."""
    try:
        img = Image.open(io.BytesIO(data))
        img.load()
        img = ImageOps.exif_transpose(img)
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail="Could not read image file") from exc

    has_alpha = img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info)
    width, height = img.size
    filename = uuid.uuid4().hex + (".png" if has_alpha else ".jpg")

    if has_alpha:
        img = img.convert("RGBA")
        img.save(DATA_DIR / filename, "PNG", optimize=True)
    else:
        img = img.convert("RGB")
        img.save(DATA_DIR / filename, "JPEG", quality=92, optimize=True)

    thumb = img.copy()
    thumb.thumbnail((400, 400))
    thumb.convert("RGB").save(THUMBS_DIR / filename, "JPEG", quality=85)

    # Populate the scaled cache up front so the frame does not wait for a
    # resize the first time it fetches the image.
    scaled_image_path(filename)

    return filename, width, height


def save_generated(
    img: Image.Image, original_name: str, tags: list[str] | None = None
) -> dict:
    filename = uuid.uuid4().hex + ".jpg"
    img.save(DATA_DIR / filename, "JPEG", quality=92, optimize=True)
    thumb = img.copy()
    thumb.thumbnail((400, 400))
    thumb.convert("RGB").save(THUMBS_DIR / filename, "JPEG", quality=85)
    return insert_image(filename, original_name, img.width, img.height, tags)


# --------------------------------------------------------------------------
# Routes
# --------------------------------------------------------------------------

@app.get("/api/health")
def health():
    return {"ok": True}


@app.post("/api/server/restart")
def api_restart_server():
    """Re-exec the running uvicorn process after the response has been sent."""

    def restart():
        time.sleep(0.4)
        try:
            os.execv(sys.executable, [sys.executable] + sys.argv)
        except Exception as exc:  # noqa: BLE001
            print(f"MemoryLink server restart failed: {exc}", file=sys.stderr, flush=True)

    threading.Thread(target=restart, daemon=True).start()
    return {"ok": True, "restarting": True}


@app.get("/")
def index():
    # Not cached: after logging out, the browser must ask the server (and so
    # be asked for a login) instead of showing a stored copy.
    page = "upload.html" if current_role() == "uploader" else "index.html"
    return FileResponse(STATIC_DIR / page, headers={"Cache-Control": "no-store"})


LOGGED_OUT_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>MemoryLink - logged out</title>
<style>
body { margin: 0; background: #0f1115; color: #e7e9ee;
       font: 16px/1.45 system-ui, -apple-system, Segoe UI, Roboto, sans-serif; }
div { max-width: 30em; margin: 15vh auto; padding: 0 20px; text-align: center; }
h1 { font-size: 22px; } p { color: #9aa1ad; }
a { display: inline-block; background: #4f8cff; color: #fff; text-decoration: none;
    font-weight: 600; border-radius: 8px; padding: 9px 16px; }
</style></head>
<body><div><h1>You are logged out</h1>
<p>Close this tab, or log in again with the same or another account.</p>
<p><a href="/">Log in again</a></p></div></body></html>
"""


@app.get("/api/logout")
def api_logout(page: bool = False):
    """Help the browser forget its Basic auth login.

    The logout button asks for this URL with the dummy login "logout". The
    first try (with the real login, or none) gets a 401 challenge; the
    browser then retries with the dummy login, which gets 200, so the
    browser stores the dummy login for the realm in place of the real one.
    The next page load sends it, Apache refuses it and the browser asks for
    a username and password again. Apache must not check the login for this
    path (see deploy/apache2-memorylink.conf).
    """
    if CURRENT_USER.get() == LOGOUT_USER:
        if page:
            return HTMLResponse(LOGGED_OUT_PAGE, headers={"Cache-Control": "no-store"})
        return {"ok": True}
    return Response(
        status_code=401,
        headers={"WWW-Authenticate": f'Basic realm="{AUTH_REALM}"', "Cache-Control": "no-store"},
    )


@app.get("/api/me")
def api_me():
    """Who is logged in, and what they may do."""
    user = CURRENT_USER.get()
    return {"user": user, "role": user_role(user)}


@app.get("/images/{filename}")
def get_image(filename: str):
    path = safe_filename(filename)
    if not path.is_file():
        raise HTTPException(status_code=404, detail="not found")
    return FileResponse(scaled_image_path(filename))


@app.get("/thumbs/{filename}")
def get_thumb(filename: str):
    safe_filename(filename)
    thumb = THUMBS_DIR / filename
    if not thumb.is_file():
        raise HTTPException(status_code=404, detail="not found")
    return FileResponse(thumb)


@app.get("/update/{sha256}.apk")
def get_update_apk_by_sha(sha256: str):
    if not re.fullmatch(r"[0-9a-f]{64}", sha256):
        raise HTTPException(status_code=404, detail="not found")
    path = UPDATES_DIR / f"{sha256}.apk"
    if not path.is_file():
        raise HTTPException(status_code=404, detail="No such update")
    return FileResponse(
        path,
        media_type="application/vnd.android.package-archive",
        filename="memorylink.apk",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/update.apk")
def get_update_apk():
    if not UPDATE_PATH.is_file():
        raise HTTPException(status_code=404, detail="No update has been pushed")
    return FileResponse(
        UPDATE_PATH,
        media_type="application/vnd.android.package-archive",
        filename="memorylink.apk",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/api/images")
def api_list_images():
    with db_conn() as db:
        images = list_images(db)
    user = CURRENT_USER.get()
    if user_role(user) == "uploader":
        # Upload-only accounts see the photos but not the tags; they do
        # learn which ones they uploaded themselves.
        mine = source_tag(user)
        for img in images:
            img["mine"] = mine in img["tags"]
            img["tags"] = []
    return {"images": images}


@app.get("/api/tags")
def api_list_tags():
    with db_conn() as db:
        return {"tags": all_tags(db)}


class BluetoothDeviceIn(BaseModel):
    address: str
    name: str | None = None
    rssi: int | None = None


class BluetoothReport(BaseModel):
    devices: list[BluetoothDeviceIn]


# Devices without a comment that no frame has seen for this many days are
# forgotten (phones change their Bluetooth address every few minutes, so the
# list would otherwise keep growing).
BT_FORGET_DAYS = int(os.getenv("MEMORYLINK_BLUETOOTH_FORGET_DAYS", "7"))


def forget_old_bluetooth(db) -> None:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=BT_FORGET_DAYS)).isoformat()
    db.execute(
        "DELETE FROM bluetooth_devices WHERE last_seen < ? "
        "AND (comment IS NULL OR comment = '')",
        (cutoff,),
    )
    db.execute(
        "DELETE FROM bluetooth_seen_by WHERE address NOT IN "
        "(SELECT address FROM bluetooth_devices)"
    )


def reporting_frame_id(db, frame_id: str | None) -> str | None:
    """The frame a Bluetooth report comes from (a frame account's own frame)."""
    user = CURRENT_USER.get()
    if user_role(user) == "frame":
        row = db.execute("SELECT id FROM frame_state WHERE account = ?", (user,)).fetchone()
        return row["id"] if row else None
    if not frame_id:
        return None
    try:
        return normalize_frame_id(frame_id)
    except HTTPException:
        return None


@app.post("/api/bluetooth")
def api_bluetooth_report(req: BluetoothReport, frame_id: str | None = None):
    """Upsert devices seen by a frame's Bluetooth scan."""
    seen = now()
    count = 0
    with db_conn() as db:
        source = reporting_frame_id(db, frame_id)
        for dev in req.devices:
            address = dev.address.strip().upper()
            if not address or len(address) > 64:
                continue
            name = (dev.name or "").strip()[:200] or None
            db.execute(
                """
                INSERT INTO bluetooth_devices
                    (address, name, rssi, first_seen, last_seen, seen_count)
                VALUES (?, ?, ?, ?, ?, 1)
                ON CONFLICT(address) DO UPDATE SET
                    name = COALESCE(excluded.name, bluetooth_devices.name),
                    rssi = COALESCE(excluded.rssi, bluetooth_devices.rssi),
                    last_seen = excluded.last_seen,
                    seen_count = bluetooth_devices.seen_count + 1
                """,
                (address, name, dev.rssi, seen, seen),
            )
            if source:
                db.execute(
                    """
                    INSERT INTO bluetooth_seen_by (address, frame_id, last_seen, seen_count)
                    VALUES (?, ?, ?, 1)
                    ON CONFLICT(address, frame_id) DO UPDATE SET
                        last_seen = excluded.last_seen,
                        seen_count = bluetooth_seen_by.seen_count + 1
                    """,
                    (address, source, seen),
                )
            count += 1
        forget_old_bluetooth(db)
    return {"ok": True, "count": count}


def bluetooth_noise(row) -> bool:
    """Unnamed or seen only once, and without a comment: hidden by default."""
    if (row["comment"] or "").strip():
        return False
    return not row["name"] or (row["seen_count"] or 0) <= 1


@app.get("/api/bluetooth")
def api_bluetooth_list(all: bool = False):
    """Nearby devices, newest first; without [all], unnamed and one-off
    devices without a comment are left out (and counted)."""
    with db_conn() as db:
        forget_old_bluetooth(db)
        rows = db.execute(
            "SELECT * FROM bluetooth_devices ORDER BY last_seen DESC"
        ).fetchall()
        names = {
            r["id"]: r["name"] or r["id"]
            for r in db.execute("SELECT id, name FROM frame_state").fetchall()
        }
        seen_by: dict[str, list[dict]] = {}
        for r in db.execute(
            "SELECT * FROM bluetooth_seen_by ORDER BY last_seen DESC"
        ).fetchall():
            seen_by.setdefault(r["address"], []).append({
                "frame_id": r["frame_id"],
                "frame_name": names.get(r["frame_id"], r["frame_id"]),
                "last_seen": r["last_seen"],
                "seen_count": r["seen_count"],
            })
    devices = []
    hidden = 0
    for row in rows:
        if not all and bluetooth_noise(row):
            hidden += 1
            continue
        device = dict(row)
        device["seen_by"] = seen_by.get(row["address"], [])
        devices.append(device)
    return {
        "devices": devices,
        "hidden": hidden,
        "total": len(rows),
        "forget_days": BT_FORGET_DAYS,
    }


class BluetoothCommentRequest(BaseModel):
    comment: str = ""


@app.put("/api/bluetooth/{address}/comment")
def api_bluetooth_comment(address: str, req: BluetoothCommentRequest):
    address = address.strip().upper()
    comment = req.comment.strip()[:500]
    with db_conn() as db:
        row = db.execute(
            "SELECT * FROM bluetooth_devices WHERE address = ?", (address,)
        ).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Device not found")
        db.execute(
            "UPDATE bluetooth_devices SET comment = ? WHERE address = ?",
            (comment or None, address),
        )
        row = db.execute(
            "SELECT * FROM bluetooth_devices WHERE address = ?", (address,)
        ).fetchone()
    return {"ok": True, "device": dict(row)}


class SetTagsRequest(BaseModel):
    tags: list[str]


class OrderRequest(BaseModel):
    image_ids: list[int]


@app.put("/api/images/order")
def api_reorder(req: OrderRequest):
    """Replace the gallery order. Must list every image exactly once."""
    ids = req.image_ids
    if len(ids) != len(set(ids)):
        raise HTTPException(status_code=400, detail="image_ids contains duplicates")
    with db_conn() as db:
        existing = {r["id"] for r in db.execute("SELECT id FROM images").fetchall()}
        if set(ids) != existing:
            raise HTTPException(
                status_code=400,
                detail="image_ids must contain every image exactly once",
            )
        for position, image_id in enumerate(ids):
            db.execute(
                "UPDATE images SET position = ? WHERE id = ?", (position, image_id)
            )
        bump_all_frames(db)
    return {"ok": True, "image_ids": ids}


@app.put("/api/images/{image_id}/tags")
def api_set_tags(image_id: int, req: SetTagsRequest):
    with db_conn() as db:
        row = db.execute("SELECT * FROM images WHERE id = ?", (image_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Image not found")
        tags = set_image_tags(db, image_id, req.tags)
        bump_all_frames(db)
    return {"ok": True, "tags": tags}


@app.post("/api/images")
async def api_upload(
    files: list[UploadFile] = File(...),
    tags: str | None = Form(None),
):
    """Store uploaded images.

    Every new image gets the configured upload tags, plus any given in the
    optional comma-separated `tags` form field. Unreadable files are skipped
    and reported, so one bad file does not sink the whole batch.
    """
    with db_conn() as db:
        new_tags = expand_upload_tags(upload_tag_templates(db))
    user = CURRENT_USER.get()
    if user_role(user) == "uploader":
        # Upload-only accounts can't choose tags; their photos are marked
        # with where they came from (plus the usual upload tags).
        tags = source_tag(user)
    for name in clean_tags([tags or ""]):
        if name not in new_tags:
            new_tags.append(name)

    saved = []
    skipped = []
    for uf in files:
        data = await uf.read()
        if not data:
            continue
        try:
            filename, width, height = normalize_and_save(data)
            taken_at = exif_taken(data) or date_from_name(uf.filename)
            location = exif_location(data)
        except HTTPException:
            skipped.append(uf.filename or "unnamed file")
            continue
        saved.append(
            insert_image(filename, uf.filename or filename, width, height, new_tags, taken_at, location)
        )
    if not saved:
        raise HTTPException(status_code=400, detail="No readable images uploaded")
    if user_role(user) == "uploader":
        for img in saved:
            img["mine"] = True
            img["tags"] = []
        return {"ok": True, "images": saved, "skipped": skipped}
    return {"ok": True, "images": saved, "tags": new_tags, "skipped": skipped}


@app.get("/api/update")
def api_get_update(frame_id: str = FRAME_ID):
    with db_conn() as db:
        state = ensure_frame(db, frame_id)
    return {"update": update_dict(state)}


def store_update_apk(src: Path, sha256: str) -> None:
    """Move an APK into the per-checksum store and keep /update.apk current."""
    UPDATES_DIR.mkdir(parents=True, exist_ok=True)
    dest = UPDATES_DIR / f"{sha256}.apk"
    shutil.copyfile(src, UPDATE_PATH.with_name(UPDATE_PATH.name + ".new"))
    UPDATE_PATH.with_name(UPDATE_PATH.name + ".new").replace(UPDATE_PATH)
    src.replace(dest)


def prune_update_apks(db) -> None:
    """Remove stored APKs no frame is waiting for any more."""
    if not UPDATES_DIR.is_dir():
        return
    wanted = {
        row["update_sha256"]
        for row in db.execute(
            "SELECT update_sha256 FROM frame_state WHERE update_id > 0 "
            "AND COALESCE(update_status, 'pending') NOT IN ('installed', 'canceled')"
        ).fetchall()
        if row["update_sha256"]
    }
    for path in UPDATES_DIR.glob("*.apk"):
        if path.stem not in wanted:
            path.unlink(missing_ok=True)


def command_stamp() -> int:
    """Id for a command to a frame: the time in milliseconds.

    Frames remember the last update and restart they handled and ignore
    ids at or below it (and repeat ids for sleep/wake), so ids must never
    go back, also not for a frame that was removed and came back (its row,
    with the counters, starts over).
    """
    return int(time.time() * 1000)


def record_update(
    name: str, sha256: str, size: int, frame_id: str = FRAME_ID, all_frames: bool = False
) -> dict | None:
    """Queue an APK for the selected frame, or for every known frame."""
    with db_conn() as db:
        frames = db.execute("SELECT id, update_id, platform FROM frame_state").fetchall()
        if not frames:
            ensure_frame(db, frame_id)
            frames = db.execute("SELECT id, update_id, platform FROM frame_state").fetchall()
        # A legacy caller without a frame id should not recreate a "default"
        # row when real frames exist; use the first frame instead.
        known = {frame["id"] for frame in frames}
        target_id = frame_id if frame_id in known else frames[0]["id"]
        if not all_frames:
            frames = [frame for frame in frames if frame["id"] == target_id]
        # APKs are for the Android app only.
        frames = [frame for frame in frames if (frame["platform"] or "android") == "android"]
        if not frames:
            raise HTTPException(status_code=400, detail="Updates are only for Android frames")
        uploaded = now()
        # Update ids are the push time in milliseconds (and always more than
        # the frame's previous one). A frame skips updates with an id at or
        # below the last one it handled, so ids must never go back, also not
        # for a frame that was removed and came back (its row starts over).
        stamp = command_stamp()
        for frame in frames:
            update_id = max((frame["update_id"] or 0) + 1, stamp)
            db.execute(
                "UPDATE frame_state SET update_id = ?, update_name = ?, "
                "update_sha256 = ?, update_size = ?, update_uploaded_at = ?, "
                "update_status = 'pending', update_error = NULL, "
                "update_result_at = NULL WHERE id = ?",
                (update_id, name, sha256, size, uploaded, frame["id"]),
            )
        prune_update_apks(db)
        state = ensure_frame(db, target_id)
        return update_dict(state)


GITHUB_API = "https://api.github.com"


class GitHubRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Artifact downloads redirect to a signed URL that rejects our token."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None:
            new.remove_header("Authorization")
            new.remove_header("X-GitHub-Api-Version")
        return new


_github_download_opener = urllib.request.build_opener(GitHubRedirectHandler())


def github_token() -> str | None:
    try:
        token = GITHUB_TOKEN_PATH.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return token or None


def github_headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "MemoryLinkServer",
    }


def github_json(url: str, token: str) -> dict:
    request = urllib.request.Request(url, headers=github_headers(token))
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        raise HTTPException(
            status_code=502, detail=f"GitHub API returned HTTP {exc.code}"
        ) from exc
    except urllib.error.URLError as exc:
        raise HTTPException(status_code=502, detail="Could not reach GitHub") from exc


def latest_apk_artifact(token: str) -> dict:
    data = github_json(
        f"{GITHUB_API}/repos/{GITHUB_REPO}/actions/artifacts?per_page=100",
        token,
    )
    best: tuple[int, dict] | None = None
    for artifact in data.get("artifacts", []):
        if artifact.get("expired"):
            continue
        name = artifact.get("name") or ""
        if not name.startswith("MemoryLink-") or not name.endswith(".apk"):
            continue
        if "-debug" in name:
            continue
        match = re.search(r"(\d+)\.apk$", name)
        if not match:
            continue
        run = artifact.get("workflow_run") or {}
        branch = run.get("head_branch")
        if branch and branch != "main":
            continue
        build = int(match.group(1))
        if best is None or build > best[0]:
            best = (build, artifact)
    if best is None:
        raise HTTPException(status_code=404, detail="No release APK artifact found")
    return best[1]


def download_github_artifact(artifact: dict, token: str, dest: Path) -> None:
    url = artifact.get("archive_download_url")
    if not url:
        raise HTTPException(status_code=502, detail="Artifact has no download URL")
    request = urllib.request.Request(url, headers=github_headers(token))
    try:
        with _github_download_opener.open(request, timeout=60) as response, dest.open("wb") as out:
            total = 0
            while chunk := response.read(1024 * 1024):
                total += len(chunk)
                if total > MAX_GITHUB_DOWNLOAD_BYTES:
                    raise HTTPException(status_code=413, detail="GitHub artifact is too large")
                out.write(chunk)
    except HTTPException:
        raise
    except urllib.error.HTTPError as exc:
        raise HTTPException(
            status_code=502,
            detail=f"GitHub artifact download returned HTTP {exc.code}",
        ) from exc
    except urllib.error.URLError as exc:
        raise HTTPException(status_code=502, detail="Could not download GitHub artifact") from exc


def extract_github_apk(download: Path, dest: Path, artifact: dict) -> tuple[str, Path]:
    name = artifact.get("name") or "update.apk"
    if zipfile.is_zipfile(download):
        with zipfile.ZipFile(download) as archive:
            names = [n for n in archive.namelist() if n.lower().endswith(".apk")]
            if names:
                entry = max(names, key=lambda n: archive.getinfo(n).file_size)
                info = archive.getinfo(entry)
                if info.file_size > MAX_APK_BYTES:
                    raise HTTPException(
                        status_code=413, detail="APK in artifact is too large"
                    )
                with archive.open(entry) as src, dest.open("wb") as out:
                    shutil.copyfileobj(src, out)
                return os.path.basename(entry), dest
    return name, download


class GithubTokenRequest(BaseModel):
    token: str = ""


def staged_github_update() -> dict | None:
    if not GITHUB_STAGED_PATH.is_file():
        return None
    try:
        meta = json.loads(GITHUB_STAGED_META.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return meta if isinstance(meta, dict) else None


def write_staged_github_meta(meta: dict) -> None:
    tmp = GITHUB_STAGED_META.with_name(GITHUB_STAGED_META.name + ".tmp")
    tmp.write_text(json.dumps(meta), encoding="utf-8")
    tmp.replace(GITHUB_STAGED_META)


def clear_staged_github_update() -> None:
    GITHUB_STAGED_PATH.unlink(missing_ok=True)
    GITHUB_STAGED_META.unlink(missing_ok=True)


@app.get("/api/github/status")
def api_github_status():
    return {
        "configured": github_token() is not None,
        "repo": GITHUB_REPO,
        "downloaded": staged_github_update(),
    }


@app.post("/api/github/token")
def api_github_set_token(req: GithubTokenRequest):
    token = req.token.strip()
    if token:
        tmp = GITHUB_TOKEN_PATH.with_name(GITHUB_TOKEN_PATH.name + ".tmp")
        tmp.write_text(token, encoding="utf-8")
        tmp.chmod(0o600)
        tmp.replace(GITHUB_TOKEN_PATH)
    else:
        GITHUB_TOKEN_PATH.unlink(missing_ok=True)
    return {"ok": True, "configured": bool(token), "repo": GITHUB_REPO}


@app.post("/api/github/download")
def api_github_download():
    token = github_token()
    if not token:
        raise HTTPException(status_code=400, detail="No GitHub token configured")
    artifact = latest_apk_artifact(token)
    download = DATA_DIR / "github_artifact.tmp"
    extracted = DATA_DIR / "github_artifact.apk.tmp"
    try:
        download_github_artifact(artifact, token, download)
        name, apk_path = extract_github_apk(download, extracted, artifact)
        size = apk_path.stat().st_size
        if size <= 0 or size > MAX_APK_BYTES:
            raise HTTPException(status_code=400, detail="Downloaded APK has an invalid size")
        with apk_path.open("rb") as f:
            if not f.read(2).startswith(b"PK"):
                raise HTTPException(status_code=400, detail="Downloaded artifact is not an APK")
        hasher = hashlib.sha256()
        with apk_path.open("rb") as f:
            while chunk := f.read(1024 * 1024):
                hasher.update(chunk)
        apk_path.replace(GITHUB_STAGED_PATH)
        downloaded = {
            "name": name,
            "sha256": hasher.hexdigest(),
            "size": size,
            "artifact_id": artifact.get("id"),
            "created_at": artifact.get("created_at"),
        }
        write_staged_github_meta(downloaded)
    finally:
        download.unlink(missing_ok=True)
        extracted.unlink(missing_ok=True)
    return {
        "ok": True,
        "downloaded": downloaded,
        "artifact": {
            "name": artifact.get("name"),
            "id": artifact.get("id"),
            "created_at": artifact.get("created_at"),
        },
    }


@app.post("/api/github/push")
def api_github_push(frame_id: str = FRAME_ID, all_frames: bool = False):
    """Queue the APK fetched by the last Download latest build action."""
    meta = staged_github_update()
    if meta is None:
        raise HTTPException(
            status_code=404,
            detail="No downloaded build; use Download latest build first",
        )
    name = meta.get("name") or "update.apk"
    size = GITHUB_STAGED_PATH.stat().st_size
    if size <= 0 or size > MAX_APK_BYTES:
        clear_staged_github_update()
        raise HTTPException(status_code=400, detail="Downloaded APK has an invalid size")
    hasher = hashlib.sha256()
    with GITHUB_STAGED_PATH.open("rb") as f:
        while chunk := f.read(1024 * 1024):
            hasher.update(chunk)
    digest = hasher.hexdigest()
    expected = meta.get("sha256")
    if expected and expected.lower() != digest:
        clear_staged_github_update()
        raise HTTPException(status_code=409, detail="Downloaded APK checksum mismatch")
    store_update_apk(GITHUB_STAGED_PATH, digest)
    GITHUB_STAGED_META.unlink(missing_ok=True)
    update = record_update(name, digest, size, frame_id, all_frames)
    return {"ok": True, "update": update}


@app.post("/api/update")
async def api_push_update(
    apk: UploadFile = File(...), frame_id: str = FRAME_ID, all_frames: bool = False
):
    """Store an APK and announce it to the frame as a new update."""
    tmp = UPDATE_PATH.with_name(UPDATE_PATH.name + ".tmp")
    hasher = hashlib.sha256()
    size = 0
    first_bytes = b""
    try:
        with tmp.open("wb") as out:
            while chunk := await apk.read(1024 * 1024):
                if not first_bytes:
                    first_bytes = chunk[:4]
                size += len(chunk)
                if size > MAX_APK_BYTES:
                    raise HTTPException(status_code=400, detail="APK is too large")
                hasher.update(chunk)
                out.write(chunk)
        if not first_bytes.startswith(b"PK"):
            raise HTTPException(status_code=400, detail="Not an APK file")
        store_update_apk(tmp, hasher.hexdigest())
    finally:
        tmp.unlink(missing_ok=True)

    update = record_update(
        apk.filename or "update.apk", hasher.hexdigest(), size, frame_id, all_frames
    )
    return {"ok": True, "update": update}


class UpdateResultRequest(BaseModel):
    update_id: int
    status: str
    message: str | None = None


@app.post("/api/frame/update-result")
def api_update_result(req: UpdateResultRequest, frame_id: str = FRAME_ID):
    """Record the install state reported by the frame."""
    if req.status not in ("installing", "installed", "failed", "canceled"):
        raise HTTPException(status_code=400, detail="Invalid update status")
    with db_conn() as db:
        state = ensure_frame(db, frame_id)
        if not state["update_id"] or state["update_id"] != req.update_id:
            raise HTTPException(status_code=409, detail="Not the current update")
        error = (req.message or "")[:500] if req.status == "failed" else None
        db.execute(
            "UPDATE frame_state SET update_status = ?, update_error = ?, "
            "update_result_at = ? WHERE id = ?",
            (req.status, error, now(), state["id"]),
        )
        state = ensure_frame(db, state["id"])
        update = update_dict(state)
    return {"ok": True, "update": update}


@app.post("/api/update/cancel")
def api_cancel_update(frame_id: str = FRAME_ID, all_frames: bool = False):
    """Withdraw the queued APK for the selected frame (or every frame)."""
    with db_conn() as db:
        state = ensure_frame(db, frame_id)
        where = "update_id > 0" + ("" if all_frames else " AND id = ?")
        args = () if all_frames else (state["id"],)
        any_update = db.execute(
            f"SELECT 1 FROM frame_state WHERE {where} LIMIT 1", args
        ).fetchone()
        if any_update is None:
            raise HTTPException(status_code=404, detail="No update to cancel")
        db.execute(
            "UPDATE frame_state SET update_status = 'canceled', update_error = NULL, "
            f"update_result_at = ? WHERE {where}",
            (now(), *args),
        )
        prune_update_apks(db)
        state = ensure_frame(db, state["id"])
        update = update_dict(state)
    return {"ok": True, "update": update}


def discard_files(filename: str) -> None:
    """Remove a stored picture file with its thumbnail and cached copies."""
    for path in (DATA_DIR / filename, THUMBS_DIR / filename, SCALED_DIR / filename):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
    forget_dithered(filename)


def delete_images(ids: list[int]) -> int:
    """Delete images (with all their versions) and their files; unknown ids
    are ignored."""
    filenames = []
    count = 0
    with db_conn() as db:
        for image_id in ids:
            row = db.execute("SELECT * FROM images WHERE id = ?", (image_id,)).fetchone()
            if row is None:
                continue
            count += 1
            filenames += [v["filename"] for v in image_variants(db, image_id)]
            db.execute("DELETE FROM image_variants WHERE image_id = ?", (image_id,))
            db.execute("DELETE FROM image_tags WHERE image_id = ?", (image_id,))
            db.execute("DELETE FROM images WHERE id = ?", (image_id,))
            db.execute(
                "UPDATE frame_state SET current_image_id = NULL, mode = 'slideshow' "
                "WHERE current_image_id = ?",
                (image_id,),
            )
            db.execute(
                "UPDATE frame_state SET shown_image_id = NULL, shown_at = NULL "
                "WHERE shown_image_id = ?",
                (image_id,),
            )
            filenames.append(row["filename"])
        if filenames:
            drop_unused_tags(db)
            bump_all_frames(db)

    for filename in filenames:
        discard_files(filename)
    return count


@app.delete("/api/images/{image_id}")
def api_delete(image_id: int):
    user = CURRENT_USER.get()
    if user_role(user) == "uploader":
        # Upload-only accounts may remove their own photos; they are kept
        # in the deleted folder, so an admin can restore them.
        move_to_deleted(image_id, user)
        return {"ok": True}
    if not delete_images([image_id]):
        raise HTTPException(status_code=404, detail="Image not found")
    return {"ok": True}


def user_folder(user: str) -> str:
    """A safe directory name for a username."""
    name = re.sub(r"[^A-Za-z0-9._-]", "_", user).strip(".") or "_"
    return name[:64]


def forget_image(db, image_id: int) -> None:
    """Remove an image from the library (database only)."""
    db.execute("DELETE FROM image_variants WHERE image_id = ?", (image_id,))
    db.execute("DELETE FROM image_tags WHERE image_id = ?", (image_id,))
    db.execute("DELETE FROM images WHERE id = ?", (image_id,))
    db.execute(
        "UPDATE frame_state SET current_image_id = NULL, mode = 'slideshow' "
        "WHERE current_image_id = ?",
        (image_id,),
    )
    db.execute(
        "UPDATE frame_state SET shown_image_id = NULL, shown_at = NULL "
        "WHERE shown_image_id = ?",
        (image_id,),
    )


def move_to_deleted(image_id: int, user: str) -> None:
    """Take a photo uploaded by [user] out of the library, keeping its files."""
    folder = user_folder(user)
    target = DELETED_DIR / folder
    with db_conn() as db:
        row = db.execute("SELECT * FROM images WHERE id = ?", (image_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Image not found")
        tags = image_tags(db, image_id)
        if source_tag(user) not in tags:
            raise HTTPException(status_code=403, detail="You can only delete photos you uploaded")
        (target / "thumbs").mkdir(parents=True, exist_ok=True)
        filename = row["filename"]
        if (DATA_DIR / filename).is_file():
            os.replace(DATA_DIR / filename, target / filename)
        try:
            os.replace(THUMBS_DIR / filename, target / "thumbs" / filename)
        except OSError:
            pass
        (SCALED_DIR / filename).unlink(missing_ok=True)
        forget_dithered(filename)
        # The photo's other versions go along.
        kept_variants = []
        for v in image_variants(db, image_id):
            if (DATA_DIR / v["filename"]).is_file():
                os.replace(DATA_DIR / v["filename"], target / v["filename"])
            try:
                os.replace(THUMBS_DIR / v["filename"], target / "thumbs" / v["filename"])
            except OSError:
                pass
            (SCALED_DIR / v["filename"]).unlink(missing_ok=True)
            forget_dithered(v["filename"])
            kept_variants.append({"filename": v["filename"], "width": v["width"], "height": v["height"]})
        db.execute(
            "INSERT OR REPLACE INTO deleted_images (id, filename, original_name, width, "
            "height, position, created_at, tags, deleted_by, folder, deleted_at, variants, taken_at, "
            "lat, lon, caption, dither) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                row["id"], filename, row["original_name"], row["width"], row["height"],
                row["position"], row["created_at"], json.dumps(tags), user, folder, now(),
                json.dumps(kept_variants), row["taken_at"], row["lat"], row["lon"], row["caption"],
                row["dither"],
            ),
        )
        forget_image(db, image_id)
        drop_unused_tags(db)
        bump_all_frames(db)


def deleted_row(db, deleted_id: int) -> sqlite3.Row:
    row = db.execute("SELECT * FROM deleted_images WHERE id = ?", (deleted_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Deleted photo not found")
    return row


def deleted_file(row, thumb: bool = False) -> Path:
    folder = DELETED_DIR / user_folder(row["folder"])
    return (folder / "thumbs" if thumb else folder) / row["filename"]


@app.get("/api/deleted")
def api_deleted_list():
    """Photos deleted by upload-only accounts, newest deletion first."""
    with db_conn() as db:
        rows = db.execute(
            "SELECT * FROM deleted_images ORDER BY deleted_at DESC, id DESC"
        ).fetchall()
    return {
        "deleted": [
            {
                "id": row["id"],
                "name": row["original_name"],
                "width": row["width"],
                "height": row["height"],
                "created_at": row["created_at"],
                "deleted_at": row["deleted_at"],
                "deleted_by": row["deleted_by"],
                "tags": json.loads(row["tags"] or "[]"),
                "versions": 1 + len(json.loads(row["variants"] or "[]")),
                "url": f"/api/deleted/{row['id']}/image",
                "thumb": f"/api/deleted/{row['id']}/thumb",
            }
            for row in rows
        ]
    }


@app.get("/api/deleted/{deleted_id}/image")
def api_deleted_image(deleted_id: int):
    with db_conn() as db:
        row = deleted_row(db, deleted_id)
    path = deleted_file(row)
    if not path.is_file():
        raise HTTPException(status_code=404, detail="File missing")
    return FileResponse(path)


@app.get("/api/deleted/{deleted_id}/thumb")
def api_deleted_thumb(deleted_id: int):
    with db_conn() as db:
        row = deleted_row(db, deleted_id)
    path = deleted_file(row, thumb=True)
    if not path.is_file():
        path = deleted_file(row)
    if not path.is_file():
        raise HTTPException(status_code=404, detail="File missing")
    return FileResponse(path)


@app.post("/api/deleted/{deleted_id}/restore")
def api_deleted_restore(deleted_id: int):
    """Put a deleted photo back in the library, with its tags and place."""
    with db_conn() as db:
        row = deleted_row(db, deleted_id)
        src = deleted_file(row)
        if not src.is_file():
            raise HTTPException(status_code=404, detail="The photo's file is missing")
        filename = row["filename"]
        if (DATA_DIR / filename).exists():
            filename = uuid.uuid4().hex + Path(filename).suffix
        os.replace(src, DATA_DIR / filename)
        thumb = deleted_file(row, thumb=True)
        try:
            os.replace(thumb, THUMBS_DIR / filename)
        except OSError:
            pass
        image_id = row["id"]
        if db.execute("SELECT 1 FROM images WHERE id = ?", (image_id,)).fetchone():
            image_id = None  # the id was reused somehow; take a new one
        cur = db.execute(
            "INSERT INTO images (id, filename, original_name, width, height, position, "
            "created_at, taken_at, lat, lon, caption, dither) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                image_id, filename, row["original_name"], row["width"], row["height"],
                row["position"], row["created_at"], row["taken_at"], row["lat"], row["lon"], row["caption"],
                row["dither"],
            ),
        )
        tags = json.loads(row["tags"] or "[]")
        if tags:
            add_image_tags(db, cur.lastrowid, tags)
        folder = DELETED_DIR / user_folder(row["folder"])
        for v in json.loads(row["variants"] or "[]"):
            name = v["filename"]
            if not (folder / name).is_file():
                continue
            if (DATA_DIR / name).exists():
                name = uuid.uuid4().hex + Path(name).suffix
            os.replace(folder / v["filename"], DATA_DIR / name)
            try:
                os.replace(folder / "thumbs" / v["filename"], THUMBS_DIR / name)
            except OSError:
                pass
            db.execute(
                "INSERT INTO image_variants (image_id, filename, width, height, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (cur.lastrowid, name, v.get("width"), v.get("height"), now()),
            )
        db.execute("DELETE FROM deleted_images WHERE id = ?", (deleted_id,))
        bump_all_frames(db)
        image = db.execute("SELECT * FROM images WHERE id = ?", (cur.lastrowid,)).fetchone()
        restored = image_dict(db, image)
    if not (THUMBS_DIR / filename).is_file():
        try:
            with Image.open(DATA_DIR / filename) as img:
                img.thumbnail((400, 400))
                img.convert("RGB").save(THUMBS_DIR / filename, "JPEG", quality=85)
        except OSError:
            pass
    return {"ok": True, "image": restored}


@app.delete("/api/deleted/{deleted_id}")
def api_deleted_purge(deleted_id: int):
    """Remove a deleted photo for good."""
    with db_conn() as db:
        row = deleted_row(db, deleted_id)
        for path in (deleted_file(row), deleted_file(row, thumb=True)):
            path.unlink(missing_ok=True)
        folder = DELETED_DIR / user_folder(row["folder"])
        for v in json.loads(row["variants"] or "[]"):
            name = Path(v["filename"]).name
            (folder / name).unlink(missing_ok=True)
            (folder / "thumbs" / name).unlink(missing_ok=True)
        db.execute("DELETE FROM deleted_images WHERE id = ?", (deleted_id,))
    return {"ok": True}


class BulkDeleteRequest(BaseModel):
    image_ids: list[int]


@app.post("/api/images/delete")
def api_bulk_delete(req: BulkDeleteRequest):
    """Delete several images at once."""
    return {"ok": True, "deleted": delete_images(list(dict.fromkeys(req.image_ids)))}


# ---- versions of a photo ---------------------------------------------------
#
# A photo can have other versions: the same picture in another shape (a
# portrait and a landscape crop, say). It stays one photo (tags, order,
# slideshow, deletion); each frame gets the version closest to its screen's
# shape (best_file). The main file is the one the gallery shows.

def image_row(db, image_id: int) -> sqlite3.Row:
    row = db.execute("SELECT * FROM images WHERE id = ?", (image_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Image not found")
    return row


def variant_row(db, variant_id: int) -> sqlite3.Row:
    row = db.execute("SELECT * FROM image_variants WHERE id = ?", (variant_id,)).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Version not found")
    return row


@app.post("/api/images/{image_id}/variants")
async def api_add_variants(image_id: int, files: list[UploadFile] = File(...)):
    """Add other versions (shapes) of a photo."""
    with db_conn() as db:
        image_row(db, image_id)
    stored = []
    skipped = []
    for uf in files:
        data = await uf.read()
        if not data:
            continue
        try:
            stored.append(normalize_and_save(data))
        except HTTPException:
            skipped.append(uf.filename or "unnamed file")
    if not stored:
        raise HTTPException(status_code=400, detail="No readable images uploaded")
    with db_conn() as db:
        row = db.execute("SELECT * FROM images WHERE id = ?", (image_id,)).fetchone()
        if row is not None:
            for filename, width, height in stored:
                db.execute(
                    "INSERT INTO image_variants (image_id, filename, width, height, created_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (image_id, filename, width, height, now()),
                )
            bump_all_frames(db)
            image = image_dict(db, row)
    if row is None:  # deleted meanwhile
        for filename, _, _ in stored:
            discard_files(filename)
        raise HTTPException(status_code=404, detail="Image not found")
    return {"ok": True, "image": image, "skipped": skipped}


class TakenRequest(BaseModel):
    image_ids: list[int]
    taken: str | None = None  # YYYY-MM-DD, or None/"" to clear


@app.post("/api/images/taken")
def api_set_taken(req: TakenRequest):
    """Set (or clear) when photos were taken."""
    taken = None
    if req.taken:
        m = re.fullmatch(r"\s*(\d{4})-(\d{1,2})-(\d{1,2})\s*", req.taken)
        taken = valid_date(int(m[1]), int(m[2]), int(m[3])) if m else None
        if taken is None:
            raise HTTPException(status_code=400, detail="Not a date: use YYYY-MM-DD")
    with db_conn() as db:
        for image_id in req.image_ids:
            db.execute("UPDATE images SET taken_at = ? WHERE id = ?", (taken, image_id))
        bump_all_frames(db)
    return {"ok": True, "taken": taken, "image_ids": req.image_ids}


CAPTION_MAX = 200


class CaptionRequest(BaseModel):
    image_ids: list[int]
    caption: str | None = None  # None/"" to clear


def clean_caption(text: str | None) -> str | None:
    text = re.sub(r"\s+", " ", text or "").strip()
    return text[:CAPTION_MAX].rstrip() or None


@app.post("/api/images/caption")
def api_set_caption(req: CaptionRequest):
    """Set (or clear) the caption of photos (one line, at most 200 characters)."""
    caption = clean_caption(req.caption)
    with db_conn() as db:
        for image_id in req.image_ids:
            db.execute("UPDATE images SET caption = ? WHERE id = ?", (caption, image_id))
        bump_all_frames(db)
    return {"ok": True, "caption": caption, "image_ids": req.image_ids}


class LocationRequest(BaseModel):
    image_ids: list[int]
    location: str | None = None  # "lat, lon" or a map link; None/"" to clear


_LOC_PATTERNS = [
    re.compile(r"[?&#]mlat=(-?\d+(?:\.\d+)?)&mlon=(-?\d+(?:\.\d+)?)"),  # openstreetmap.org/?mlat=…&mlon=…
    re.compile(r"[?&](?:q|query|ll)=(-?\d+(?:\.\d+)?)(?:,|%2C)\s*(-?\d+(?:\.\d+)?)"),  # maps links
    re.compile(r"@(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)"),  # google.com/maps/@lat,lon,zoom
    re.compile(r"#map=\d+/(-?\d+(?:\.\d+)?)/(-?\d+(?:\.\d+)?)"),  # openstreetmap.org/#map=z/lat/lon
    re.compile(r"geo:(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)"),
    re.compile(r"^\s*(-?\d+(?:\.\d+)?)\s*[,; ]\s*(-?\d+(?:\.\d+)?)\s*$"),  # 52.37, 4.89
]


def parse_location(text: str) -> tuple[float, float] | None:
    for pattern in _LOC_PATTERNS:
        m = pattern.search(text)
        if m:
            return valid_location(m[1], m[2])
    return None


@app.post("/api/images/location")
def api_set_location(req: LocationRequest):
    """Set (or clear) where photos were taken."""
    lat = lon = None
    if req.location and req.location.strip():
        found = parse_location(req.location.strip())
        if found is None:
            raise HTTPException(status_code=400, detail="Not a place: use “52.3731, 4.8922” or a map link")
        lat, lon = found
    with db_conn() as db:
        for image_id in req.image_ids:
            db.execute("UPDATE images SET lat = ?, lon = ? WHERE id = ?", (lat, lon, image_id))
    location = {"lat": lat, "lon": lon} if lat is not None else None
    return {"ok": True, "location": location, "image_ids": req.image_ids}


# ---- on this day ---------------------------------------------------------------
#
# A slideshow option: photos taken around today's date in earlier years get
# the slideshow to themselves (within its tag filter); on days without any,
# the normal selection plays. Days are the server's local days.

ON_THIS_DAY_WINDOW = 3  # days either side


def on_this_day_matches(images: list[dict], today: date | None = None) -> list[dict]:
    today = today or date.today()
    found = []
    for img in images:
        taken = img.get("taken")
        if not taken:
            continue
        try:
            t = date.fromisoformat(taken)
        except ValueError:
            continue
        if t.year >= today.year:
            continue
        # Same day of the year (29 Feb counts as 28 Feb in other years),
        # also across the turn of the year.
        day = min(t.day, 28) if t.month == 2 and t.day == 29 else t.day
        best = min(abs((date(today.year + dy, t.month, day) - today).days) for dy in (-1, 0, 1))
        if best <= ON_THIS_DAY_WINDOW:
            found.append(img)
    return found


class MergeVersionsRequest(BaseModel):
    image_ids: list[int]  # the first one stays; the others become its versions


@app.post("/api/images/merge-versions")
def api_merge_versions(req: MergeVersionsRequest):
    """Make several photos (the same picture in different shapes) one photo:
    the first keeps its place and gets the others as versions, with all
    their tags."""
    ids = list(dict.fromkeys(req.image_ids))
    if len(ids) < 2:
        raise HTTPException(status_code=400, detail="Select at least two photos")
    with db_conn() as db:
        rows = [image_row(db, i) for i in ids]
        main = rows[0]
        tags: list[str] = []
        for r in rows:
            for t in image_tags(db, r["id"]):
                if t not in tags:
                    tags.append(t)
        for r in rows[1:]:
            db.execute(
                "INSERT INTO image_variants (image_id, filename, width, height, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (main["id"], r["filename"], r["width"], r["height"], now()),
            )
            db.execute("UPDATE image_variants SET image_id = ? WHERE image_id = ?", (main["id"], r["id"]))
            db.execute(
                "UPDATE frame_state SET current_image_id = ? WHERE current_image_id = ?",
                (main["id"], r["id"]),
            )
            db.execute(
                "UPDATE frame_state SET shown_image_id = ? WHERE shown_image_id = ?",
                (main["id"], r["id"]),
            )
            db.execute("DELETE FROM image_tags WHERE image_id = ?", (r["id"],))
            db.execute("DELETE FROM images WHERE id = ?", (r["id"],))
        add_image_tags(db, main["id"], tags)
        # The same picture: when and where it was taken carry over if the
        # main photo doesn't know.
        taken = main["taken_at"] or next((r["taken_at"] for r in rows if r["taken_at"]), None)
        place = next(((r["lat"], r["lon"]) for r in rows if r["lat"] is not None), (None, None))
        if main["lat"] is not None:
            place = (main["lat"], main["lon"])
        caption = main["caption"] or next((r["caption"] for r in rows if r["caption"]), None)
        db.execute("UPDATE images SET taken_at = ?, lat = ?, lon = ?, caption = ? WHERE id = ?",
                   (taken, *place, caption, main["id"]))
        drop_unused_tags(db)
        bump_all_frames(db)
        image = image_dict(db, image_row(db, main["id"]))
    return {"ok": True, "image": image, "merged": ids[1:]}


@app.post("/api/variants/{variant_id}/main")
def api_variant_make_main(variant_id: int):
    """Make a version the photo's main file (the one the gallery shows, and
    frames get when no version fits better)."""
    with db_conn() as db:
        v = variant_row(db, variant_id)
        row = image_row(db, v["image_id"])
        db.execute(
            "UPDATE images SET filename = ?, width = ?, height = ? WHERE id = ?",
            (v["filename"], v["width"], v["height"], row["id"]),
        )
        db.execute(
            "UPDATE image_variants SET filename = ?, width = ?, height = ? WHERE id = ?",
            (row["filename"], row["width"], row["height"], variant_id),
        )
        bump_all_frames(db)
        image = image_dict(db, image_row(db, row["id"]))
    return {"ok": True, "image": image}


@app.post("/api/variants/{variant_id}/separate")
def api_variant_separate(variant_id: int):
    """Take a version out of its photo: it becomes a photo of its own (with
    the same tags), at the end of the gallery."""
    with db_conn() as db:
        v = variant_row(db, variant_id)
        row = image_row(db, v["image_id"])
        tags = image_tags(db, row["id"])
        position = db.execute("SELECT COALESCE(MAX(position), -1) + 1 FROM images").fetchone()[0]
        cur = db.execute(
            "INSERT INTO images (filename, original_name, width, height, position, created_at, taken_at, "
            "lat, lon, caption, dither) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (v["filename"], row["original_name"], v["width"], v["height"], position, now(), row["taken_at"],
             row["lat"], row["lon"], row["caption"], row["dither"]),
        )
        if tags:
            add_image_tags(db, cur.lastrowid, tags)
        db.execute("DELETE FROM image_variants WHERE id = ?", (variant_id,))
        bump_all_frames(db)
        image = image_dict(db, image_row(db, row["id"]))
        new_image = image_dict(db, image_row(db, cur.lastrowid))
    return {"ok": True, "image": image, "new_image": new_image}


@app.delete("/api/variants/{variant_id}")
def api_variant_delete(variant_id: int):
    """Delete one version of a photo (its file too)."""
    with db_conn() as db:
        v = variant_row(db, variant_id)
        db.execute("DELETE FROM image_variants WHERE id = ?", (variant_id,))
        bump_all_frames(db)
        row = db.execute("SELECT * FROM images WHERE id = ?", (v["image_id"],)).fetchone()
        image = image_dict(db, row) if row is not None else None
    discard_files(v["filename"])
    return {"ok": True, "image": image}


class BulkTagRequest(BaseModel):
    image_ids: list[int]
    add: list[str] = []
    remove: list[str] = []


@app.post("/api/images/tags")
def api_bulk_tags(req: BulkTagRequest):
    """Add tags to, and/or remove tags from, a group of images."""
    add = clean_tags(req.add)
    remove = clean_tags(req.remove)
    if not add and not remove:
        raise HTTPException(status_code=400, detail="No tags given")
    ids = list(dict.fromkeys(req.image_ids))
    if not ids:
        raise HTTPException(status_code=400, detail="No images selected")
    with db_conn() as db:
        existing = {r["id"] for r in db.execute("SELECT id FROM images").fetchall()}
        ids = [i for i in ids if i in existing]
        if not ids:
            raise HTTPException(status_code=404, detail="Images not found")
        for image_id in ids:
            remove_image_tags(db, image_id, remove)
            add_image_tags(db, image_id, add)
        drop_unused_tags(db)
        bump_all_frames(db)
        tag_map = tags_by_image(db)
    return {
        "ok": True,
        "added": add,
        "removed": remove,
        "images": {str(i): tag_map.get(i, []) for i in ids},
    }


class RenameTagRequest(BaseModel):
    name: str
    new_name: str


@app.post("/api/tags/rename")
def api_rename_tag(req: RenameTagRequest):
    """Rename a tag everywhere. Renaming onto an existing tag merges the two."""
    old = normalize_tag(req.name)
    new_names = clean_tags([req.new_name])
    if not new_names:
        raise HTTPException(status_code=400, detail="New tag name is empty")
    new = new_names[0]
    with db_conn() as db:
        old_id = tag_id(db, old)
        if old_id is None:
            raise HTTPException(status_code=404, detail="Tag not found")
        merged = False
        if new != old:
            new_id = tag_id(db, new)
            if new_id is None:
                db.execute("UPDATE tags SET name = ? WHERE id = ?", (new, old_id))
            else:
                merged = True
                db.execute(
                    "INSERT OR IGNORE INTO image_tags (image_id, tag_id) "
                    "SELECT image_id, ? FROM image_tags WHERE tag_id = ?",
                    (new_id, old_id),
                )
                db.execute("DELETE FROM image_tags WHERE tag_id = ?", (old_id,))
                db.execute("DELETE FROM tags WHERE id = ?", (old_id,))
            rename_in_filters(db, old, new)
            bump_all_frames(db)
    return {"ok": True, "name": new, "merged": merged}


class DeleteTagRequest(BaseModel):
    name: str


@app.post("/api/tags/delete")
def api_delete_tag(req: DeleteTagRequest):
    """Remove a tag from every image. The images themselves are kept."""
    name = normalize_tag(req.name)
    with db_conn() as db:
        tid = tag_id(db, name)
        if tid is None:
            raise HTTPException(status_code=404, detail="Tag not found")
        db.execute("DELETE FROM image_tags WHERE tag_id = ?", (tid,))
        db.execute("DELETE FROM tags WHERE id = ?", (tid,))
        rename_in_filters(db, name, None)
        bump_all_frames(db)
    return {"ok": True}


def upload_tags_dict(db) -> dict:
    templates = upload_tag_templates(db)
    return {"upload_tags": templates, "upload_tags_now": expand_upload_tags(templates)}


@app.get("/api/settings")
def api_get_settings():
    with db_conn() as db:
        return upload_tags_dict(db)


class UploadTagsRequest(BaseModel):
    tags: list[str]


@app.put("/api/settings/upload-tags")
def api_set_upload_tags(req: UploadTagsRequest):
    """Choose the tags every newly uploaded image gets (empty = none).

    {year}, {month} and {date} are replaced by the upload date.
    """
    templates = clean_tags(req.tags)
    with db_conn() as db:
        put_setting(db, "upload_tags", json.dumps(templates))
        return {"ok": True, **upload_tags_dict(db)}


@app.post("/api/images/{image_id}/display")
def api_display(image_id: int, frame_id: str = FRAME_ID):
    with db_conn() as db:
        state = ensure_frame(db, frame_id)
        row = db.execute("SELECT * FROM images WHERE id = ?", (image_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Image not found")
        db.execute(
            "UPDATE frame_state SET mode = 'single', current_image_id = ?, "
            "version = version + 1 WHERE id = ?",
            (image_id, state["id"]),
        )
    return {"ok": True, "mode": "single", "image_id": image_id}


class SlideshowRequest(BaseModel):
    interval_seconds: int = DEFAULT_INTERVAL
    tags: list[str] = []
    exclude_tags: list[str] = []
    match_all: bool = True
    random: bool = False
    on_this_day: bool = False


@app.post("/api/frame/slideshow")
def api_slideshow(req: SlideshowRequest, frame_id: str = FRAME_ID):
    tags = clean_tags(req.tags)
    excludes = clean_tags(req.exclude_tags)
    with db_conn() as db:
        state = ensure_frame(db, frame_id)
        # E-ink frames get a much longer minimum interval.
        interval = clamp_interval(state, req.interval_seconds)
        db.execute(
            "UPDATE frame_state SET mode = 'slideshow', interval_seconds = ?, "
            "tag_filter = ?, exclude_tags = ?, match_all = ?, random = ?, on_this_day = ?, "
            "otd_day = ?, filter_draft = NULL, version = version + 1 WHERE id = ?",
            (
                interval,
                json.dumps(tags),
                json.dumps(excludes),
                1 if req.match_all else 0,
                1 if req.random else 0,
                1 if req.on_this_day else 0,
                date.today().isoformat(),
                state["id"],
            ),
        )
    return {
        "ok": True,
        "mode": "slideshow",
        "interval_seconds": interval,
        "tags": tags,
        "exclude_tags": excludes,
        "match_all": req.match_all,
        "random": req.random,
        "on_this_day": req.on_this_day,
    }


def filter_draft(state) -> dict | None:
    """Tag choices made in the web app and not yet sent with Start
    slideshow (kept per frame, also while it is offline), or None."""
    raw = state["filter_draft"] if "filter_draft" in state.keys() else None
    if not raw:
        return None
    try:
        draft = json.loads(raw)
        return {
            "tags": clean_tags(draft.get("tags") or []),
            "exclude_tags": clean_tags(draft.get("exclude_tags") or []),
            "match_all": draft.get("match_all", True) is not False,
        }
    except (ValueError, AttributeError):
        return None


class FilterDraftRequest(BaseModel):
    tags: list[str] = []
    exclude_tags: list[str] = []
    match_all: bool = True


@app.put("/api/frame/filter-draft")
def api_put_filter_draft(req: FilterDraftRequest, frame_id: str = FRAME_ID):
    """Remember unsent tag choices for this frame. Doesn't change what the
    frame shows (no version bump); Start slideshow sends and clears them."""
    draft = {"tags": clean_tags(req.tags), "exclude_tags": clean_tags(req.exclude_tags),
             "match_all": req.match_all}
    with db_conn() as db:
        state = ensure_frame(db, frame_id)
        db.execute("UPDATE frame_state SET filter_draft = ? WHERE id = ?",
                   (json.dumps(draft), state["id"]))
    return {"ok": True, "filter_draft": draft}


@app.delete("/api/frame/filter-draft")
def api_delete_filter_draft(frame_id: str = FRAME_ID):
    with db_conn() as db:
        state = ensure_frame(db, frame_id)
        db.execute("UPDATE frame_state SET filter_draft = NULL WHERE id = ?", (state["id"],))
    return {"ok": True, "filter_draft": None}


class TransitionsRequest(BaseModel):
    transitions: list[str]


@app.put("/api/frame/transitions")
def api_set_transitions(req: TransitionsRequest, frame_id: str = FRAME_ID):
    """Choose which transition effects the frame may use (empty = all)."""
    selected: list[str] = []
    for raw in req.transitions:
        name = raw.strip().upper()
        if name in TRANSITIONS and name not in selected:
            selected.append(name)
    with db_conn() as db:
        state = ensure_frame(db, frame_id)
        db.execute(
            "UPDATE frame_state SET transitions = ? WHERE id = ?",
            (json.dumps(selected), state["id"]),
        )
    return {"ok": True, "transitions": selected}


class ClockRequest(BaseModel):
    show_clock: bool


@app.put("/api/frame/clock")
def api_set_clock(req: ClockRequest, frame_id: str = FRAME_ID):
    with db_conn() as db:
        state = ensure_frame(db, frame_id)
        db.execute(
            "UPDATE frame_state SET show_clock = ? WHERE id = ?",
            (1 if req.show_clock else 0, state["id"]),
        )
    return {"ok": True, "show_clock": req.show_clock}


class CaptionsRequest(BaseModel):
    show_captions: bool


@app.put("/api/frame/captions")
def api_set_captions(req: CaptionsRequest, frame_id: str = FRAME_ID):
    """Show photo captions on this frame."""
    with db_conn() as db:
        state = ensure_frame(db, frame_id)
        db.execute(
            "UPDATE frame_state SET show_captions = ?, version = version + 1 WHERE id = ?",
            (1 if req.show_captions else 0, state["id"]),
        )
    return {"ok": True, "show_captions": req.show_captions}


class BlurRequest(BaseModel):
    blur_background: bool


# How the frame shows a photo whose shape differs from the screen:
#   fill  - zoomed to fill the screen, the overflow cut off
#   fit   - whole photo, black borders
#   blur  - whole photo on a blurred, zoomed copy of itself
#   pan   - zoomed to fill the screen and slowly panned across the photo
DISPLAY_MODES = ("fill", "fit", "blur", "pan")


def display_mode(state) -> str:
    mode = state["display_mode"] if "display_mode" in state.keys() else ""
    if mode in DISPLAY_MODES:
        return mode
    return "blur" if state["blur_background"] else "fit"


# The long poll has a parameter called display_mode; this name stays reachable.
current_display_mode = display_mode


def normalize_color(value: str | None) -> str | None:
    """#rrggbb (lower case) from "#rgb", "#rrggbb" or without the #; None if
    it isn't a colour."""
    text = (value or "").strip().lstrip("#").lower()
    if re.fullmatch(r"[0-9a-f]{3}", text):
        text = "".join(c * 2 for c in text)
    if not re.fullmatch(r"[0-9a-f]{6}", text):
        return None
    return "#" + text


def border_color(state) -> str:
    """The colour around a whole photo in "fit" mode."""
    value = state["border_color"] if "border_color" in state.keys() else None
    return normalize_color(value) or "#000000"


# ---- firmware over the air (ESP32 frames) -----------------------------------
#
# A firmware is either "custom" (built with the frame's own config.h, so
# uploaded here) or "generic" (no settings of its own, e.g. the one GitHub
# Actions builds, fetched here with the GitHub token). A .bin must be an
# ESP32 app image (first byte 0xE9) carrying the marker
#   MemoryLinkFW:<version code>:<version name>:esp32-eink[:generic|custom]
# (main.cpp; without the last field: custom, 0.4.x), and fit an OTA slot
# (min_spiffs: 1,966,080 bytes). A generic firmware is only offered to
# frames that report their settings are in NVS (0.5.0 and newer): an older
# frame would lose its Wi-Fi and server settings with it. Pushed to a
# frame, it is offered in /api/frame/current until the frame runs that
# version (done) or reports failed; the frame installs it on waking up.

FIRMWARE_DIR = DATA_DIR / "firmware"
FIRMWARE_MAX_BYTES = 0x1E0000
_FW_MARKER = re.compile(
    rb"MemoryLinkFW:(\d{1,9}):([0-9A-Za-z.+\-]{1,32}):([a-z0-9\-]{1,32})(?::(generic|custom))?\x00"
)
# GitHub Actions artifacts: memorylink-<target>-firmware (one per chip).
FIRMWARE_TARGETS = ("esp32-eink", "esp32c3-eink", "esp32s3-eink", "esp8266-eink")
GENERIC_NEEDS_NVS = ("keeps its settings in its firmware (older than 0.5.0), so a generic firmware would "
                     "lose its Wi-Fi and server settings: install a custom 0.5.0 or newer first")


def settings_in_nvs(state) -> bool:
    return state["fw_settings"] == "nvs"


def firmware_info(sha256: str) -> dict | None:
    meta = FIRMWARE_DIR / f"{sha256}.json"
    if not re.fullmatch(r"[0-9a-f]{64}", sha256 or "") or not meta.is_file():
        return None
    try:
        return firmware_defaults(json.loads(meta.read_text()))
    except ValueError:
        return None


def firmware_defaults(info: dict) -> dict:
    # Stored before server 42: uploaded custom builds.
    info.setdefault("kind", "custom")
    info.setdefault("source", "upload")
    return info


def firmware_offer(state) -> dict | None:
    """What an ESP32/ESP8266 frame should install now, or None."""
    if firmware_target(state) is None or not state["fw_sha256"]:
        return None
    if state["fw_status"] not in ("pending", "installing"):
        return None
    info = firmware_info(state["fw_sha256"])
    if info is None or (info.get("kind") == "generic" and not settings_in_nvs(state)):
        return None
    if info.get("target") != firmware_target(state):  # never an ESP32 build on an ESP8266
        return None
    return {
        "url": f"/firmware/{info['sha256']}.bin",
        "size": info["size"],
        "md5": info["md5"],
        "version_code": info["version_code"],
        "version_name": info["version_name"],
    }


def firmware_status(state) -> dict | None:
    if not state["fw_sha256"]:
        return None
    info = firmware_info(state["fw_sha256"]) or {}
    return {
        "sha256": state["fw_sha256"],
        "version_code": state["fw_code"],
        "version_name": info.get("version_name"),
        "status": state["fw_status"],
        "message": state["fw_message"],
        "at": state["fw_at"],
    }


def firmware_list() -> list[dict]:
    if not FIRMWARE_DIR.is_dir():
        return []
    items = []
    for meta in FIRMWARE_DIR.glob("*.json"):
        try:
            items.append(firmware_defaults(json.loads(meta.read_text())))
        except ValueError:
            continue
    return sorted(items, key=lambda i: i.get("uploaded_at", ""), reverse=True)


def store_firmware(data: bytes, name: str, source: str) -> dict:
    """Check a firmware image and store it by SHA-256; returns its info."""
    if len(data) > FIRMWARE_MAX_BYTES:
        raise HTTPException(status_code=413, detail="Too large for an OTA slot (max 1,966,080 bytes)")
    if len(data) < 1024 or data[0] != 0xE9:
        raise HTTPException(status_code=400, detail="Not an ESP32/ESP8266 firmware image (.pio/build/<board>/firmware.bin)")
    m = _FW_MARKER.search(data)
    if not m:
        raise HTTPException(status_code=400, detail="Not MemoryLink e-ink firmware (no version marker; 0.4.0 or newer)")
    sha256 = hashlib.sha256(data).hexdigest()
    info = {
        "sha256": sha256,
        "md5": hashlib.md5(data).hexdigest(),
        "size": len(data),
        "version_code": int(m[1]),
        "version_name": m[2].decode(),
        "target": m[3].decode(),
        "kind": (m[4] or b"custom").decode(),
        "source": source,
        "name": name,
        "uploaded_at": now(),
    }
    FIRMWARE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = FIRMWARE_DIR / f"{sha256}.part"
    tmp.write_bytes(data)
    tmp.replace(FIRMWARE_DIR / f"{sha256}.bin")
    (FIRMWARE_DIR / f"{sha256}.json").write_text(json.dumps(info))
    return info


@app.post("/api/firmware")
async def api_upload_firmware(file: UploadFile = File(...)):
    """Store a firmware image for ESP32 frames (checked, by SHA-256)."""
    data = await file.read(FIRMWARE_MAX_BYTES + 1)
    return {"ok": True, "firmware": store_firmware(data, file.filename or "firmware.bin", "upload")}


def latest_firmware_artifact(token: str, target: str = "esp32-eink") -> dict:
    name = f"memorylink-{target}-firmware"
    data = github_json(
        f"{GITHUB_API}/repos/{GITHUB_REPO}/actions/artifacts?name={name}&per_page=50",
        token,
    )
    best = None
    for artifact in data.get("artifacts", []):
        if artifact.get("expired") or artifact.get("name") != name:
            continue
        branch = (artifact.get("workflow_run") or {}).get("head_branch")
        if branch and branch != "main":
            continue
        if best is None or (artifact.get("created_at") or "") > (best.get("created_at") or ""):
            best = artifact
    if best is None:
        raise HTTPException(status_code=404, detail=f"No {name} artifact found on GitHub")
    return best


@app.post("/api/firmware/github")
def api_firmware_from_github(target: str = "esp32-eink"):
    """Fetch the firmware GitHub Actions built last (a generic one) for a
    chip (target esp32-eink or esp8266-eink) and store it like an uploaded
    one."""
    if target not in FIRMWARE_TARGETS:
        raise HTTPException(status_code=400, detail="target must be " + " or ".join(FIRMWARE_TARGETS))
    token = github_token()
    if token is None:
        raise HTTPException(status_code=400, detail="No GitHub token configured")
    artifact = latest_firmware_artifact(token, target)
    download = DATA_DIR / f"github_fw_{secrets.token_hex(4)}.tmp"
    try:
        download_github_artifact(artifact, token, download)
        data = None
        if zipfile.is_zipfile(download):
            with zipfile.ZipFile(download) as archive:
                names = [n for n in archive.namelist() if n.lower().endswith(".bin")]
                if names:
                    entry = "firmware.bin" if "firmware.bin" in names else names[0]
                    if archive.getinfo(entry).file_size > FIRMWARE_MAX_BYTES:
                        raise HTTPException(status_code=413, detail="Firmware in artifact is too large")
                    data = archive.read(entry)
        if data is None:
            raise HTTPException(status_code=502, detail="The artifact has no firmware.bin")
    finally:
        download.unlink(missing_ok=True)
    run = artifact.get("workflow_run") or {}
    sha = (run.get("head_sha") or "")[:7]
    info = store_firmware(data, f"GitHub build {sha or artifact.get('id')}", "github")
    if info.get("target") != target:
        raise HTTPException(status_code=502, detail=f"The artifact holds {info.get('target')} firmware, not {target}")
    return {"ok": True, "firmware": info}


@app.get("/api/firmware")
def api_list_firmware():
    return {"firmware": firmware_list()}


@app.get("/firmware/{sha256}.bin")
def get_firmware(sha256: str):
    info = firmware_info(sha256)
    if info is None or not (FIRMWARE_DIR / f"{sha256}.bin").is_file():
        raise HTTPException(status_code=404, detail="Firmware not found")
    return FileResponse(FIRMWARE_DIR / f"{sha256}.bin", media_type="application/octet-stream",
                        filename=f"memorylink-eink-{info['version_name']}.bin")


class FirmwarePushRequest(BaseModel):
    sha256: str
    all_frames: bool = False


@app.post("/api/frame/firmware")
def api_push_firmware(req: FirmwarePushRequest, frame_id: str = FRAME_ID):
    """Offer firmware to this frame (or every frame with the same chip);
    each installs it when it next wakes up."""
    info = firmware_info(req.sha256)
    if info is None:
        raise HTTPException(status_code=404, detail="Firmware not found")
    generic = info.get("kind") == "generic"
    skipped = []
    with db_conn() as db:
        if req.all_frames:
            states = [s for s in db.execute("SELECT * FROM frame_state").fetchall()
                      if firmware_target(s) == info.get("target")]
            if generic:
                skipped = [s["id"] for s in states if not settings_in_nvs(s)]
                states = [s for s in states if settings_in_nvs(s)]
        else:
            states = [ensure_frame(db, frame_id)]
            target = firmware_target(states[0])
            if target is None:
                raise HTTPException(status_code=400, detail="This frame doesn't take firmware updates")
            if info.get("target") != target:
                raise HTTPException(status_code=400, detail=f"This is {info.get('target')} firmware; "
                                                            f"this frame needs {target}")
            if generic and not settings_in_nvs(states[0]):
                raise HTTPException(status_code=400, detail="This frame " + GENERIC_NEEDS_NVS)
        for st in states:
            db.execute(
                "UPDATE frame_state SET fw_sha256 = ?, fw_code = ?, fw_status = 'pending', "
                "fw_message = NULL, fw_at = ?, version = version + 1 WHERE id = ?",
                (info["sha256"], info["version_code"], now(), st["id"]),
            )
    return {"ok": True, "frames": [s["id"] for s in states], "skipped": skipped, "firmware": info}


@app.delete("/api/frame/firmware")
def api_cancel_firmware(frame_id: str = FRAME_ID):
    """Stop offering firmware to this frame."""
    with db_conn() as db:
        state = ensure_frame(db, frame_id)
        db.execute("UPDATE frame_state SET fw_sha256 = NULL, fw_code = NULL, fw_status = NULL, "
                   "fw_message = NULL, fw_at = NULL WHERE id = ?", (state["id"],))
    return {"ok": True}


class BorderColorRequest(BaseModel):
    color: str


@app.put("/api/frame/border")
def api_set_border_color(req: BorderColorRequest, frame_id: str = FRAME_ID):
    """Colour of the border around a whole photo ("fit" mode): #rrggbb."""
    color = normalize_color(req.color)
    if color is None:
        raise HTTPException(status_code=400, detail="Not a colour: use #rrggbb")
    with db_conn() as db:
        state = ensure_frame(db, frame_id)
        if border_color(state) != color:
            db.execute("UPDATE frame_state SET border_color = ? WHERE id = ?", (color, state["id"]))
            # The frame picks it up with its state.
            bump_version(db, state["id"])
    return {"ok": True, "border_color": color}


@app.put("/api/frame/blur")
def api_set_blur(req: BlurRequest, frame_id: str = FRAME_ID):
    """Older API: on/off for the blurred border. Prefer /api/frame/display."""
    mode = "blur" if req.blur_background else "fit"
    with db_conn() as db:
        state = ensure_frame(db, frame_id)
        db.execute(
            "UPDATE frame_state SET blur_background = ?, display_mode = ? WHERE id = ?",
            (1 if req.blur_background else 0, mode, state["id"]),
        )
    return {"ok": True, "blur_background": req.blur_background, "display_mode": mode}


class DisplayModeRequest(BaseModel):
    display_mode: str


@app.put("/api/frame/display")
def api_set_display_mode(req: DisplayModeRequest, frame_id: str = FRAME_ID):
    mode = req.display_mode.strip().lower()
    if mode not in DISPLAY_MODES:
        raise HTTPException(status_code=400, detail="Unknown display mode")
    with db_conn() as db:
        state = ensure_frame(db, frame_id)
        if mode == "pan" and not frame_features(state)["panning"]:
            raise HTTPException(status_code=400, detail="Panning is not available on e-ink frames")
        # Keep the old flag in step for frame apps that only know about blur.
        db.execute(
            "UPDATE frame_state SET display_mode = ?, blur_background = ? WHERE id = ?",
            (mode, 1 if mode == "blur" else 0, state["id"]),
        )
    return {"ok": True, "display_mode": mode}


class SleepRequest(BaseModel):
    action: str


@app.post("/api/frame/sleep")
def api_frame_sleep(req: SleepRequest, frame_id: str = FRAME_ID):
    """Put the frame to sleep or wake it; holds until the next scheduled switch."""
    action = req.action.strip().lower()
    if action not in ("sleep", "wake"):
        raise HTTPException(status_code=400, detail="Action must be sleep or wake")
    with db_conn() as db:
        state = ensure_frame(db, frame_id)
        if not frame_features(state)["sleep"]:
            raise HTTPException(status_code=400, detail="This kind of frame has no sleep control yet")
        db.execute(
            "UPDATE frame_state SET sleep_cmd = ?, sleep_cmd_id = MAX(sleep_cmd_id + 1, ?), "
            "sleep_cmd_at = ? WHERE id = ?",
            (action, command_stamp(), now(), state["id"]),
        )
        state = ensure_frame(db, state["id"])
    return {"ok": True, "sleep": sleep_dict(state)}


class SleepScheduleRequest(BaseModel):
    sleep_at: str = ""
    wake_at: str = ""


def clean_time(value: str) -> str:
    value = value.strip()
    if not value:
        return ""
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", value)
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        raise HTTPException(status_code=400, detail=f"Not a time: {value}")
    return f"{int(m.group(1)):02d}:{m.group(2)}"


@app.put("/api/frame/sleep-schedule")
def api_frame_sleep_schedule(req: SleepScheduleRequest, frame_id: str = FRAME_ID):
    """Sleep every day at sleep_at and wake at wake_at (frame's local time); empty = off."""
    sleep_at, wake_at = clean_time(req.sleep_at), clean_time(req.wake_at)
    if bool(sleep_at) != bool(wake_at):
        raise HTTPException(status_code=400, detail="Give both times, or neither")
    if sleep_at and sleep_at == wake_at:
        raise HTTPException(status_code=400, detail="Sleep and wake times are the same")
    with db_conn() as db:
        state = ensure_frame(db, frame_id)
        db.execute(
            "UPDATE frame_state SET sleep_at = ?, wake_at = ? WHERE id = ?",
            (sleep_at, wake_at, state["id"]),
        )
        state = ensure_frame(db, state["id"])
    return {"ok": True, "sleep": sleep_dict(state)}


class OrientationRequest(BaseModel):
    orientation: str


@app.put("/api/frame/orientation")
def api_set_orientation(req: OrientationRequest, frame_id: str = FRAME_ID):
    """Lock the frame upright (portrait), on its side (landscape), or not (auto)."""
    value = req.orientation.strip().lower()
    if value not in ORIENTATIONS:
        raise HTTPException(status_code=400, detail="Unknown orientation")
    with db_conn() as db:
        state = ensure_frame(db, frame_id)
        db.execute(
            "UPDATE frame_state SET orientation_lock = ? WHERE id = ?",
            (value, state["id"]),
        )
    return {"ok": True, "orientation": value}


class FrameNameRequest(BaseModel):
    name: str = ""


@app.get("/api/frames")
def api_frames():
    """All frames that have contacted this server."""
    with db_conn() as db:
        rows = db.execute(
            "SELECT * FROM frame_state ORDER BY COALESCE(created_at, ''), id"
        ).fetchall()
    return {"frames": [frame_public(row) for row in rows]}


@app.put("/api/frames/{frame_id}")
def api_set_frame_name(frame_id: str, req: FrameNameRequest):
    """Set or clear the friendly name shown for a frame."""
    fid = normalize_frame_id(frame_id)
    name = " ".join(req.name.strip().split())[:80]
    with db_conn() as db:
        state = ensure_frame(db, fid)
        db.execute(
            "UPDATE frame_state SET name = ? WHERE id = ?",
            (name or None, state["id"]),
        )
        state = ensure_frame(db, state["id"])
    return {"ok": True, "frame": frame_public(state)}


@app.post("/api/frames/{frame_id}/unlink-account")
def api_unlink_frame_account(frame_id: str):
    """Forget which account a frame uses, so it (or a new one) can link again."""
    fid = normalize_frame_id(frame_id)
    with db_conn() as db:
        state = ensure_frame(db, fid)
        db.execute("UPDATE frame_state SET account = NULL WHERE id = ?", (state["id"],))
        state = ensure_frame(db, state["id"])
    return {"ok": True, "frame": frame_public(state)}


@app.delete("/api/frames/{frame_id}")
def api_delete_frame(frame_id: str, force: bool = False):
    """Remove an unused frame row. Shared photos and APKs are kept."""
    fid = normalize_frame_id(frame_id)
    with db_conn() as db:
        state = db.execute("SELECT * FROM frame_state WHERE id = ?", (fid,)).fetchone()
        if state is None:
            raise HTTPException(status_code=404, detail="Frame not found")
        if frame_online(state) and not force:
            raise HTTPException(
                status_code=409,
                detail="Frame is online; stop it before removing it",
            )
        db.execute("DELETE FROM frame_state WHERE id = ?", (fid,))
    return {"ok": True, "deleted": fid}


def build_frame_state(frame_id: str = FRAME_ID) -> dict:
    with db_conn() as db:
        state = ensure_frame(db, frame_id)
        tag_filter = json.loads(state["tag_filter"] or "[]")
        exclude_tags = json.loads(state["exclude_tags"] or "[]")
        match_all = bool(state["match_all"])
        transitions = json.loads(state["transitions"] or "[]")
        images = list_images(db, tag_filter or None, match_all, exclude_tags or None)
        # "On this day": photos from around today in earlier years, if any.
        otd = None
        if state["on_this_day"]:
            today = date.today()
            matches = on_this_day_matches(images, today)
            otd = {"enabled": True, "date": today.isoformat(), "matches": len(matches),
                   "window_days": ON_THIS_DAY_WINDOW}
            if matches:
                images = matches
            if state["otd_day"] != today.isoformat():
                db.execute("UPDATE frame_state SET otd_day = ? WHERE id = ?", (today.isoformat(), state["id"]))
        # The whole library in gallery order, so the frame can browse beyond
        # the slideshow's selection and keep every photo for offline use.
        tag_map = tags_by_image(db)
        variant_map = variants_by_image(db)
        rows_by_id = {}
        library = []
        for r in db.execute(
            "SELECT id, filename, width, height, caption FROM images "
            "ORDER BY position IS NULL, position, id DESC"
        ).fetchall():
            rows_by_id[r["id"]] = r
            library.append({"id": r["id"], "url": f"/images/{r['filename']}",
                            "tags": tag_map.get(r["id"], []), "caption": r["caption"]})

    mode = state["mode"]
    single = None
    if mode == "single" and state["current_image_id"] is not None:
        with db_conn() as db:
            row = db.execute(
                "SELECT * FROM images WHERE id = ?", (state["current_image_id"],)
            ).fetchone()
            if row is None:
                mode = "slideshow"
            else:
                single = image_dict(db, row)

    # Photos with several versions: each frame gets the one that fits its
    # screen (as it is held now) best. The frame caches by URL, so a turned
    # frame fetches the other version by itself.
    screen = screen_dict(state)
    for ref in ([single] if single else []) + images + library:
        row = rows_by_id.get(ref["id"])
        variants = variant_map.get(ref["id"])
        if row is not None and variants:
            filename, variant_id = best_file(row, variants, screen)
            ref["url"] = f"/images/{filename}"
            ref["variant_id"] = variant_id

    kind = frame_kind(state)
    if kind["features"]["dithered_images"]:
        # E-ink frames fetch photos already scaled and dithered for their panel.
        fid = urllib.parse.quote(state["id"])
        for ref in ([single] if single else []) + images + library:
            ref["display_url"] = f"/api/frame/image/{ref['id']}?frame_id={fid}"

    return {
        "frame_id": state["id"],
        "kind": kind,
        "mode": mode,
        "version": state["version"],
        "interval_seconds": clamp_interval(state, state["interval_seconds"]),
        "image": single,
        "images": images,
        "on_this_day_today": otd,
        "library": library,
        "filter": {
            "tags": tag_filter,
            "exclude_tags": exclude_tags,
            "match_all": match_all,
        },
        "filter_draft": filter_draft(state),
        "random": bool(state["random"]),
        "on_this_day": bool(state["on_this_day"]),
        "show_clock": bool(state["show_clock"]),
        "show_captions": bool(state["show_captions"]),
        "blur_background": display_mode(state) == "blur",
        "display_mode": display_mode(state),
        "border_color": border_color(state),
        "dither": dither_settings(state),
        "firmware": firmware_offer(state),
        "firmware_status": firmware_status(state),
        "settings_in_nvs": settings_in_nvs(state),
        "orientation": orientation_lock(state),
        "screen": screen_dict(state),
        "sleep": sleep_dict(state),
        "asleep": frame_asleep(state),
        "transitions": transitions,
        "shown_image_id": state["shown_image_id"],
        "shown_at": state["shown_at"],
        "last_seen_at": state["last_seen_at"],
        "restart_id": state["restart_id"],
        **presence_fields(state),
        "update": update_dict(state) if kind["features"]["updates"] else None,
        "version_info": version_info(state),
    }


# ---- dithered images for e-ink frames --------------------------------------

DITHERED_DIR = DATA_DIR / "dithered"


def forget_dithered(filename: str) -> None:
    """Remove the cached dithered copies of a photo."""
    if not DITHERED_DIR.is_dir():
        return
    stem = Path(filename).stem
    for path in DITHERED_DIR.glob(f"{stem}_*"):
        path.unlink(missing_ok=True)


# ---- e-ink dithering ----------------------------------------------------------
#
# Per e-ink frame, and optionally per photo (overriding the frame's): the
# method (error diffusion kernels or an ordered pattern, see eink_dither),
# "perceptual" colour choice (fit into the panel's gamut, spread the error
# in linear light, pick colours by OKLab; truer colours, needs numpy),
# serpentine rows, strength (how much of the error is passed on), and a
# little help for the panel's limited colours: auto levels, contrast and
# saturation (applied to the photo only, not to a border around it).

DITHER_METHODS = eink_dither.METHODS
DITHER_DEFAULTS = {"method": "floyd-steinberg", "saturation": 1.0, "contrast": 1.0, "autolevels": False,
                   "perceptual": False, "serpentine": False, "strength": 1.0}


def clean_dither(raw: dict | None) -> dict:
    """Dither settings with defaults filled in and values kept in range."""
    raw = raw or {}
    out = dict(DITHER_DEFAULTS)
    if raw.get("method") in DITHER_METHODS:
        out["method"] = raw["method"]
    for key, lo, hi in (("saturation", 0.5, 2.5), ("contrast", 0.5, 2.0), ("strength", 0.3, 1.0)):
        try:
            out[key] = round(min(hi, max(lo, float(raw.get(key, out[key])))), 2)
        except (TypeError, ValueError):
            pass
    for key in ("autolevels", "perceptual", "serpentine"):
        out[key] = bool(raw.get(key, out[key]))
    return out


def dither_settings(state) -> dict:
    raw = state["dither_settings"] if "dither_settings" in state.keys() else None
    try:
        return clean_dither(json.loads(raw or "{}"))
    except ValueError:
        return dict(DITHER_DEFAULTS)


def dither_key(settings: dict) -> str:
    """Short name for a set of dither settings (part of a cached file's name);
    the defaults give "" so existing cached pictures stay valid."""
    if settings == DITHER_DEFAULTS:
        return ""
    return "_d" + hashlib.sha1(json.dumps(settings, sort_keys=True).encode()).hexdigest()[:8]


def enhance(img: Image.Image, settings: dict) -> Image.Image:
    if settings["autolevels"]:
        img = ImageOps.autocontrast(img, cutoff=1)
    if settings["contrast"] != 1.0:
        img = ImageEnhance.Contrast(img).enhance(settings["contrast"])
    if settings["saturation"] != 1.0:
        img = ImageEnhance.Color(img).enhance(settings["saturation"])
    return img


def dithered_image(source: Path, width: int, height: int, mode: str, colors: list[str],
                   border: str = "#000000", settings: dict | None = None) -> Image.Image:
    """The photo at the panel's size (as the display mode asks) in the
    panel's colours, dithered as the frame's settings say (a palette image
    whose palette is the panel's colours)."""
    settings = clean_dither(settings)
    with Image.open(source) as opened:
        img = ImageOps.exif_transpose(opened).convert("RGB")
    if mode in ("fill", "pan"):
        img = enhance(ImageOps.fit(img, (width, height), Image.LANCZOS), settings)
    else:
        fitted = enhance(ImageOps.contain(img, (width, height), Image.LANCZOS), settings)
        if mode == "blur":
            canvas = enhance(ImageOps.fit(img, (width, height), Image.BILINEAR).filter(
                ImageFilter.GaussianBlur(max(width, height) / 40)
            ), settings)
        else:
            canvas = Image.new("RGB", (width, height), border)
        canvas.paste(fitted, ((width - fitted.width) // 2, (height - fitted.height) // 2))
        img = canvas
    rgb = [(int(c[1:3], 16), int(c[3:5], 16), int(c[5:7], 16)) for c in colors]
    palette = [v for c in rgb for v in c]
    palette += palette[:3] * (256 - len(colors))
    plain = (settings["method"] == "floyd-steinberg" and not settings["perceptual"]
             and not settings["serpentine"] and settings["strength"] == 1.0)
    if not plain:
        out = Image.frombytes("P", img.size, eink_dither.dither(
            img.tobytes(), img.width, img.height, rgb, settings["method"], settings["perceptual"],
            settings["serpentine"], settings["strength"]))
        out.putpalette(palette)
        return out
    # The defaults: Pillow's own Floyd-Steinberg (fast, in C).
    pal_img = Image.new("P", (1, 1))
    pal_img.putpalette(palette)
    return img.quantize(palette=pal_img, dither=Image.Dither.FLOYDSTEINBERG)


CAPTION_FONTS = (
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/TTF/DejaVuSans.ttf",
)


def caption_font(size: int):
    for path in CAPTION_FONTS:
        try:
            return ImageFont.truetype(path, size)
        except OSError:
            continue
    return ImageFont.load_default(size)


def wrap_caption(draw, text: str, font, width: int, max_lines: int = 2) -> list[str]:
    """The caption in lines that fit, at most max_lines (the last one cut
    short with an ellipsis if needed)."""
    lines: list[str] = []
    words = text.split(" ")
    while words and len(lines) < max_lines:
        line = words.pop(0)
        while words and draw.textlength(line + " " + words[0], font=font) <= width:
            line += " " + words.pop(0)
        if draw.textlength(line, font=font) > width:  # one very long word: break it
            cut = len(line) - 1
            while cut > 1 and draw.textlength(line[:cut], font=font) > width:
                cut -= 1
            words.insert(0, line[cut:])
            line = line[:cut]
        lines.append(line)
    if words:
        last = lines[-1]
        while last and draw.textlength(last + "…", font=font) > width:
            last = last[:-1]
        lines[-1] = last.rstrip() + "…"
    return lines


def draw_caption(image: Image.Image, caption: str, colors: list[str]) -> None:
    """Draw a caption into a dithered e-ink picture (palette image): a strip
    of the panel's lightest colour along the bottom with the text in its
    darkest, undithered so it stays sharp."""
    def lightness(c):
        r, g, b = int(c[1:3], 16), int(c[3:5], 16), int(c[5:7], 16)
        return 0.299 * r + 0.587 * g + 0.114 * b
    order = sorted(range(len(colors)), key=lambda i: lightness(colors[i]))
    dark, light = order[0], order[-1]
    w, h = image.size
    size = max(12, round(min(w, h) / 24))
    font = caption_font(size)
    draw = ImageDraw.Draw(image)
    pad = round(size * 0.6)
    lines = wrap_caption(draw, caption, font, w - 2 * pad)
    line_h = round(size * 1.25)
    strip = len(lines) * line_h + 2 * pad - (line_h - size)
    draw.rectangle((0, h - strip, w, h), fill=light)
    y = h - strip + pad
    for line in lines:
        x = (w - draw.textlength(line, font=font)) / 2
        draw.text((x, y), line, font=font, fill=dark)
        y += line_h


def eink_picture(state, image_id: int, settings: dict | None = None) -> Path:
    """The cached dithered picture of a photo for an e-ink frame (made if
    needed): the version that fits best, the frame's size, display mode,
    border, palette and dither settings (or the settings given)."""
    with db_conn() as db:
        row = db.execute(
            "SELECT filename, width, height, caption, dither FROM images WHERE id = ?", (image_id,)
        ).fetchone()
        variants = image_variants(db, image_id) if row is not None else []
    if row is None:
        raise HTTPException(status_code=404, detail="Image not found")
    caption = row["caption"] if state["show_captions"] else None
    kind = frame_kind(state)
    screen = screen_dict(state)
    if kind["display_type"] != "eink" or not screen:
        raise HTTPException(status_code=400, detail="Only for e-ink frames that reported their size")
    # The version of the photo that fits the panel best.
    filename, _ = best_file(row, variants, screen)
    width, height = screen["width"], screen["height"]
    mode = display_mode(state)
    colors = kind["colors"]
    if settings is not None:
        settings = clean_dither(settings)
    else:  # the photo's own settings, else the frame's
        settings = photo_dither(row["dither"]) or dither_settings(state)
    # v2: black borders in fit mode (were paper white), so old copies differ.
    key = hashlib.sha1((",".join(colors) + "|v2").encode()).hexdigest()[:10]
    stem = Path(filename).stem
    border = border_color(state)
    # The border colour is part of a "fit" picture, so of its name.
    mode_part = f"fit{border[1:]}" if mode == "fit" else mode
    caption_part = "_c" + hashlib.sha1(caption.encode()).hexdigest()[:8] if caption else ""
    path = DITHERED_DIR / f"{stem}_{width}x{height}_{mode_part}_{key}{dither_key(settings)}{caption_part}.png"
    if not path.is_file():
        DITHERED_DIR.mkdir(parents=True, exist_ok=True)
        image = dithered_image(DATA_DIR / filename, width, height, mode, colors, border, settings)
        if caption:
            draw_caption(image, caption, colors)
        tmp = path.with_suffix(".part")
        image.save(tmp, "PNG", optimize=True)
        tmp.replace(path)
    return path


class DitherRequest(BaseModel):
    method: str = "floyd-steinberg"
    saturation: float = 1.0
    contrast: float = 1.0
    autolevels: bool = False
    perceptual: bool = False
    serpentine: bool = False
    strength: float = 1.0


def dither_from_request(req: DitherRequest) -> dict:
    if req.method not in DITHER_METHODS:
        raise HTTPException(status_code=400, detail="method must be one of " + ", ".join(DITHER_METHODS))
    return clean_dither(req.model_dump() if hasattr(req, "model_dump") else req.dict())


def photo_dither(raw) -> dict | None:
    """A photo's own dither settings (overriding the frame's), or None."""
    if not raw:
        return None
    try:
        return clean_dither(json.loads(raw))
    except ValueError:
        return None


class PhotoDitherRequest(BaseModel):
    dither: DitherRequest | None = None  # None: use the frame's settings again


@app.put("/api/images/{image_id}/dither")
def api_set_photo_dither(image_id: int, req: PhotoDitherRequest):
    """Dither settings for one photo, used on every e-ink frame instead of
    the frame's own (or None to go back to those)."""
    settings = dither_from_request(req.dither) if req.dither is not None else None
    with db_conn() as db:
        image_row(db, image_id)
        db.execute("UPDATE images SET dither = ? WHERE id = ?",
                   (json.dumps(settings) if settings else None, image_id))
        bump_all_frames(db)
    return {"ok": True, "image_id": image_id, "dither": settings}


@app.put("/api/frame/dither")
def api_set_dither(req: DitherRequest, frame_id: str = FRAME_ID):
    """How photos are dithered for this (e-ink) frame."""
    settings = dither_from_request(req)
    with db_conn() as db:
        state = ensure_frame(db, frame_id)
        if dither_settings(state) != settings:
            db.execute("UPDATE frame_state SET dither_settings = ? WHERE id = ?",
                       (json.dumps(settings), state["id"]))
            bump_version(db, state["id"])
    return {"ok": True, "dither": settings}


@app.get("/api/frame/preview/{image_id}")
def api_frame_preview(
    image_id: int, frame_id: str = FRAME_ID, method: str | None = None,
    saturation: float | None = None, contrast: float | None = None,
    autolevels: bool | None = None, perceptual: bool | None = None,
    serpentine: bool | None = None, strength: float | None = None,
    seen: int | None = None,
):
    """A photo as this e-ink frame shows it (PNG in the panel's colours),
    with the settings it gets (the photo's own, else the frame's) or the
    ones given (to try them out).

    seen=<width>: scaled down to that width the way the eye takes in the
    dots, in linear light (a browser scales in sRGB, which makes a dithered
    picture look darker and off-colour)."""
    with db_conn() as db:
        state = ensure_frame(db, frame_id)
        row = db.execute("SELECT dither FROM images WHERE id = ?", (image_id,)).fetchone()
    given = {"method": method, "saturation": saturation, "contrast": contrast, "autolevels": autolevels,
             "perceptual": perceptual, "serpentine": serpentine, "strength": strength}
    settings = None
    if any(v is not None for v in given.values()):
        settings = (photo_dither(row["dither"]) if row else None) or dither_settings(state)
        settings.update({k: v for k, v in given.items() if v is not None})
    path = eink_picture(state, image_id, settings)
    if seen:
        path = seen_picture(path, max(32, min(seen, 2000)))
    return FileResponse(path, media_type="image/png", headers={"Cache-Control": "private, max-age=3600"})


_SRGB_TO_LINEAR = [eink_dither.srgb_to_linear(v) for v in range(256)]


def seen_picture(path: Path, width: int) -> Path:
    """A dithered picture scaled down in linear light (cached next to it)."""
    out = path.with_name(f"{path.stem}_seen{width}.png")
    if out.is_file():
        return out
    with Image.open(path) as opened:
        rgb = opened.convert("RGB")
    if width >= rgb.width:
        return path
    height = max(1, round(rgb.height * width / rgb.width))
    try:
        import numpy as np
    except ImportError:  # not installed yet (pip install -r requirements.txt)
        return path

    lin = np.array(_SRGB_TO_LINEAR, dtype=np.float32)[np.asarray(rgb)]
    small = np.stack([
        np.asarray(Image.fromarray(lin[:, :, c], "F").resize((width, height), Image.BOX))
        for c in range(3)
    ], axis=2)
    small = np.clip(small, 0.0, 1.0)
    enc = np.where(small <= 0.0031308, 12.92 * small, 1.055 * small ** (1 / 2.4) - 0.055)
    picture = Image.fromarray((enc * 255 + 0.5).astype(np.uint8), "RGB")
    tmp = out.with_suffix(".part")
    picture.save(tmp, "PNG")
    tmp.replace(out)
    return out


@app.get("/api/frame/image/{image_id}")
def api_frame_image(
    image_id: int, frame_id: str = FRAME_ID, format: str = "png", rotate: int = 0
):
    """A photo as an e-ink frame should show it: its panel's size and
    colours (PNG, palette). Made once per photo, size, mode and palette.

    rotate (0, 90, 180, 270): turn the picture clockwise afterwards, for a
    panel mounted differently from the way it scans (the frame reports its
    screen as it is seen). format=raw4: no PNG but the palette indices, two
    pixels per byte (first pixel in the high nibble), row by row, so a
    small microcontroller can stream it straight to the panel."""
    with db_conn() as db:
        state = ensure_frame(db, frame_id)
    if rotate not in (0, 90, 180, 270):
        raise HTTPException(status_code=400, detail="rotate must be 0, 90, 180 or 270")
    if format not in ("png", "raw4"):
        raise HTTPException(status_code=400, detail="format must be png or raw4")
    out = turned_picture(state, image_id, format, rotate)
    return FileResponse(out, media_type="application/octet-stream" if format == "raw4" else "image/png")


def turned_picture(state, image_id: int, format: str, rotate: int) -> Path:
    """The e-ink picture turned for the panel, as PNG or raw4 (cached)."""
    colors = frame_kind(state)["colors"]
    path = eink_picture(state, image_id)
    if rotate == 0 and format == "png":
        return path
    out = path.with_name(f"{path.stem}_r{rotate}.{'bin' if format == 'raw4' else 'png'}")
    if not out.is_file():
        with Image.open(path) as dithered:
            img = dithered.copy()
        if rotate:
            img = img.transpose({90: Image.Transpose.ROTATE_270, 180: Image.Transpose.ROTATE_180,
                                 270: Image.Transpose.ROTATE_90}[rotate])
        tmp = out.with_suffix(".part")
        if format == "png":
            img.save(tmp, "PNG", optimize=True)
        else:
            if len(colors) > 16:
                raise HTTPException(status_code=400, detail="raw4 needs at most 16 colours")
            data = img.tobytes()  # one palette index per pixel
            w = img.width
            packed = bytearray()
            for y in range(img.height):
                row_bytes = data[y * w:(y + 1) * w]
                if w % 2:
                    row_bytes += b"\x00"
                packed += bytes((row_bytes[i] << 4) | row_bytes[i + 1] for i in range(0, len(row_bytes), 2))
            tmp.write_bytes(bytes(packed))
        tmp.replace(out)
    return out


# ---- the e-ink frame's wake-up: one request ----------------------------------
#
# A small microcontroller (the ESP8266 above all) spends most of its battery
# on Wi-Fi and TLS handshakes. So everything it needs on a wake-up comes in
# one request: it says what it is (the heartbeat's values) and what it shows;
# the answer is one line of JSON (what to do, how long to sleep) and, if
# there is a picture to draw, the picture right after it, ready for the
# panel: its two passes one after the other, each 2 bits per pixel, four
# pixels per byte (first pixel in the top bits), with the colour map the
# frame sent for each pass. The frame only copies bytes to the panel, needs
# no memory for a second pass, and downloads it once.

def parse_pass_maps(maps: str, colors: int) -> list[list[int]]:
    """"0123..,0123..": per pass the 2-bit value for each palette colour."""
    parts = maps.split(",")
    if len(parts) != 2 or any(len(p) != colors or any(c not in "0123" for c in p) for p in parts):
        raise HTTPException(status_code=400,
                            detail=f"maps must be two comma-separated strings of {colors} digits 0-3")
    return [[int(c) for c in p] for p in parts]


def pass_picture(raw_path: Path, maps: str, pass_maps: list[list[int]]) -> Path:
    """raw4 (two pixels per byte) -> the panel's two passes (cached)."""
    out = raw_path.with_name(f"{raw_path.stem}_p{maps.replace(',', '-')}.bin")
    if out.is_file():
        return out
    raw = raw_path.read_bytes()
    data = bytearray()
    for m in pass_maps:
        # Each raw4 byte (2 pixels) -> 4 bits; two of them -> one panel byte.
        nib = bytes(((m[b >> 4] if (b >> 4) < len(m) else 1) << 2) | (m[b & 15] if (b & 15) < len(m) else 1)
                    for b in range(256))
        hi = bytes((v << 4) & 0xFF for v in nib)
        four = raw.translate(nib)
        shifted = raw.translate(hi)
        n = len(raw) // 2
        joined = (int.from_bytes(shifted[0::2][:n], "big") | int.from_bytes(four[1::2][:n], "big"))
        data += joined.to_bytes(n, "big")
    tmp = out.with_suffix(".part")
    tmp.write_bytes(bytes(data))
    tmp.replace(out)
    return out


def pick_for_frame(st: dict, showing: int) -> int | None:
    """The photo a slideshow frame shows next (as the ESP firmware picked it)."""
    if st.get("mode") == "single" and st.get("image"):
        return st["image"]["id"]
    ids = [img["id"] for img in st.get("images") or []]
    if not ids:
        return None
    if st.get("random"):
        others = [i for i in ids if i != showing]
        return random.choice(others or ids)
    if showing in ids:
        return ids[(ids.index(showing) + 1) % len(ids)]
    return ids[0]


def wall_clock_slot(at: datetime, interval: int, lead: int) -> tuple[float, bool]:
    """Seconds from `at` until the frame should ask again, and whether `at`
    is (about) one of its wall-clock times: local midnight plus multiples
    of the interval (each day starts a new count), minus the lead. Within
    the drift we allow of one, this wake counts as that one and the answer
    is the one after."""
    local = at.astimezone()
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    day = 86400.0
    x = (local - midnight).total_seconds() + lead  # may pass midnight

    def after(t):
        if t < day:
            return min((math.floor(t / interval) + 1) * interval, day)
        return day + (math.floor((t - day) / interval) + 1) * interval

    def before(t):
        if t < day:
            return math.floor(t / interval) * interval
        return day + math.floor((t - day) / interval) * interval

    tolerance = min(interval / 2, max(120.0, interval * 0.15))
    on_time = x - before(x) <= tolerance or after(x) - x <= tolerance
    target = after(x)
    if target - x <= tolerance:  # just before a boundary: this wake is that one
        target = after(target)
    return target - x, on_time


@app.get("/api/frame/wake")
def api_frame_wake(
    frame_id: str = FRAME_ID,
    showing: int = -1,
    rotate: int = 0,
    maps: str | None = None,
    refresh: bool = False,
    max_sleep: int | None = None,
    version_code: int | None = None,
    version_name: str | None = None,
    screen_width: int | None = None,
    screen_height: int | None = None,
    platform: str | None = None,
    display_type: str | None = None,
    display_colors: str | None = None,
    device_model: str | None = None,
    os_version: str | None = None,
    settings: str | None = None,
    brownouts: int | None = None,
    reset: str | None = None,
):
    """An e-ink frame's wake-up in one request (see above).

    showing: the photo on its screen (-1: none); refresh: draw it again
    even if nothing changed (the panel's daily refresh); max_sleep: the
    longest the frame will sleep (until its daily refresh), so the web app
    knows when to expect it. The JSON line: mode, interval_seconds,
    sleep_seconds, firmware (an offer: install that first, no picture) and
    picture ({id, bytes}) when a picture follows."""
    if rotate not in (0, 90, 180, 270):
        raise HTTPException(status_code=400, detail="rotate must be 0, 90, 180 or 270")
    api_frame_heartbeat(
        version_code=version_code, version_name=version_name, screen_width=screen_width,
        screen_height=screen_height, asleep=False, frame_id=frame_id, platform=platform,
        display_type=display_type, display_colors=display_colors, device_model=device_model,
        os_version=os_version, settings=settings, brownouts=brownouts, reset=reset,
    )
    st = build_frame_state(frame_id)
    interval = int(st.get("interval_seconds") or 600)
    # Timing: wake on the wall clock, corrected for how fast this frame's
    # sleep clock runs (measured from its previous wakes: it sleeps exactly
    # what it is told minus the time it was awake, so from one request to
    # the next is the told sleep, on its clock).
    at = datetime.now(timezone.utc)
    with db_conn() as db:
        state = ensure_frame(db, frame_id)
    rate = state["clock_rate"] or None
    last_at, last_sleep = _parse_time(state["eink_asked_at"]), state["eink_sleep"]
    if last_at and last_sleep and last_sleep >= 120:
        r = (at - last_at).total_seconds() / last_sleep
        if 0.85 < r < 1.15:  # not a missed or extra wake
            rate = r if rate is None else rate * 0.7 + r * 0.3
    until, on_time = wall_clock_slot(at, interval, EINK_LEAD_SECONDS)
    if max_sleep and 0 < max_sleep < until / (rate or 1.0):
        until = max_sleep * (rate or 1.0)  # its daily refresh comes first
    sleep = max(30, round(until / (rate or 1.0)))
    with db_conn() as db:
        db.execute("UPDATE frame_state SET eink_asked_at = ?, eink_sleep = ?, clock_rate = ? WHERE id = ?",
                   (at.isoformat(), sleep, rate, state["id"]))
    head = {"mode": st.get("mode"), "interval_seconds": interval, "sleep_seconds": sleep,
            "firmware": st.get("firmware"), "picture": None}
    picture = None
    if not st.get("firmware"):
        pick = pick_for_frame(st, showing)
        # Off its wall-clock time (the panel's daily refresh, a reset): a
        # slideshow keeps the photo it shows until the next one.
        if (not on_time and st.get("mode") != "single" and showing >= 0
                and showing in [img["id"] for img in st.get("images") or []]):
            pick = None
        if pick is None and refresh and showing >= 0:
            pick = showing
        if pick is not None and (pick != showing or refresh):
            with db_conn() as db:
                state = ensure_frame(db, frame_id)
                exists = db.execute("SELECT 1 FROM images WHERE id = ?", (pick,)).fetchone()
            if exists:
                colors = frame_kind(state)["colors"]
                pass_maps = parse_pass_maps(maps or "", len(colors))
                raw = turned_picture(state, pick, "raw4", rotate)
                picture = pass_picture(raw, maps, pass_maps)
                head["picture"] = {"id": pick, "bytes": picture.stat().st_size}
                with db_conn() as db:
                    db.execute("UPDATE frame_state SET shown_image_id = ?, shown_at = ? WHERE id = ?",
                               (pick, now(), state["id"]))
        if head["picture"] is None:
            head["showing"] = showing  # nothing new: keep what is on the screen
    # When it will check in again (real seconds, its clock corrected).
    api_frame_heartbeat(frame_id=frame_id, sleep_seconds=round(until))
    line = (json.dumps(head, separators=(",", ":")) + "\n").encode()

    def body():
        yield line
        if picture is not None:
            with open(picture, "rb") as f:
                while chunk := f.read(16384):
                    yield chunk

    size = len(line) + (picture.stat().st_size if picture is not None else 0)
    return StreamingResponse(body(), media_type="application/octet-stream",
                             headers={"Content-Length": str(size), "Cache-Control": "no-store"})


@app.get("/api/frame/current")
def api_frame_current(frame_id: str = FRAME_ID):
    return build_frame_state(frame_id)


@app.get("/api/frame/wait")
def api_frame_wait(
    version: int,
    update_id: int = 0,
    update_status: str | None = None,
    show_clock: bool | None = None,
    blur_background: bool | None = None,
    display_mode: str | None = None,
    orientation: str | None = None,
    sleep: str | None = None,
    restart_id: int | None = None,
    timeout: int = 15,
    frame_id: str = FRAME_ID,
):
    """Long poll: return as soon as the frame state changes.

    The frame stays online while waiting because this endpoint refreshes
    last_seen_at periodically. On timeout it responds with 204 so the client
    simply reconnects.
    """
    frame_id = normalize_frame_id(frame_id)
    with db_conn() as db:
        ensure_frame(db, frame_id)
    timeout = max(1, min(30, timeout))
    deadline = time.monotonic() + timeout
    last_ping = 0.0
    while True:
        now_mono = time.monotonic()
        changed = False
        with db_conn() as db:
            state = db.execute(
                "SELECT version, update_id, update_status, show_clock, "
                "blur_background, display_mode, orientation_lock, restart_id, "
                "sleep_cmd_id, sleep_at, wake_at, on_this_day, otd_day FROM frame_state WHERE id = ?",
                (frame_id,),
            ).fetchone()
            if state is None:
                state = ensure_frame(db, frame_id)
            # A new day: an "on this day" slideshow has other photos.
            today = date.today().isoformat()
            if state["on_this_day"] and state["otd_day"] != today:
                db.execute(
                    "UPDATE frame_state SET otd_day = ?, version = version + 1 WHERE id = ?",
                    (today, frame_id),
                )
                state = db.execute("SELECT * FROM frame_state WHERE id = ?", (frame_id,)).fetchone()
            current_status = (
                (state["update_status"] or "pending")
                if (state["update_id"] or 0)
                else ""
            )
            changed = (
                state["version"] != version
                or (state["update_id"] or 0) != update_id
            )
            if update_status is not None:
                changed = changed or current_status != update_status
            if show_clock is not None:
                changed = changed or bool(state["show_clock"]) != show_clock
            if blur_background is not None:
                changed = changed or bool(state["blur_background"]) != blur_background
            if display_mode is not None:
                changed = changed or current_display_mode(state) != display_mode
            if orientation is not None:
                changed = changed or orientation_lock(state) != orientation
            if sleep is not None:
                changed = changed or sleep_token(state) != sleep
            if restart_id is not None:
                changed = changed or (state["restart_id"] or 0) != restart_id
            if not changed and now_mono - last_ping >= 5:
                db.execute(
                    "UPDATE frame_state SET last_seen_at = ? WHERE id = ?",
                    (now(), frame_id),
                )
                last_ping = now_mono
        if changed:
            return build_frame_state(frame_id)
        if now_mono >= deadline:
            break
        time.sleep(0.5)
    return Response(status_code=204)


class ShownRequest(BaseModel):
    image_id: int


@app.get("/api/frame/status")
def api_frame_status(frame_id: str = FRAME_ID):
    """Lightweight state for the web UI to show what the frame reported."""
    with db_conn() as db:
        state = ensure_frame(db, frame_id)
    return {
        "frame_id": state["id"],
        "mode": state["mode"],
        "version": state["version"],
        "current_image_id": state["current_image_id"],
        "interval_seconds": state["interval_seconds"],
        "filter": {
            "tags": json.loads(state["tag_filter"] or "[]"),
            "exclude_tags": json.loads(state["exclude_tags"] or "[]"),
            "match_all": bool(state["match_all"]),
        },
        "random": bool(state["random"]),
        "on_this_day": bool(state["on_this_day"]),
        "screen": screen_dict(state),
        "orientation": orientation_lock(state),
        "sleep": sleep_dict(state),
        "asleep": frame_asleep(state),
        "shown_image_id": state["shown_image_id"],
        "shown_at": state["shown_at"],
        "firmware_status": firmware_status(state),
        "settings_in_nvs": settings_in_nvs(state),
        "last_seen_at": state["last_seen_at"],
        "restart_id": state["restart_id"],
        **presence_fields(state),
        "update": update_dict(state) if frame_features(state)["updates"] else None,
        "version_info": version_info(state),
        "kind": frame_kind(state),
    }


@app.post("/api/frame/restart")
def api_frame_restart(frame_id: str = FRAME_ID):
    """Ask the selected frame to restart itself on its next poll."""
    with db_conn() as db:
        state = ensure_frame(db, frame_id)
        if not frame_features(state)["restart"]:
            raise HTTPException(status_code=400, detail="This kind of frame can't be restarted from here")
        db.execute(
            "UPDATE frame_state SET restart_id = MAX(restart_id + 1, ?) WHERE id = ?",
            (command_stamp(), state["id"]),
        )
        state = db.execute(
            "SELECT restart_id FROM frame_state WHERE id = ?", (state["id"],)
        ).fetchone()
    return {"ok": True, "restart_id": state["restart_id"]}


@app.post("/api/frame/heartbeat")
def api_frame_heartbeat(
    version_code: int | None = None,
    version_name: str | None = None,
    screen_width: int | None = None,
    screen_height: int | None = None,
    asleep: bool | None = None,
    frame_id: str = FRAME_ID,
    platform: str | None = None,
    display_type: str | None = None,
    display_colors: str | None = None,
    device_model: str | None = None,
    os_version: str | None = None,
    sleep_seconds: int | None = None,
    checkin_at: str | None = None,
    fw_status: str | None = None,
    fw_error: str | None = None,
    settings: str | None = None,
    brownouts: int | None = None,
    reset: str | None = None,
):
    """Mark the frame as alive; called on every poll (and when it turns).

    Frames also say what they are: platform (android, esp32), display type
    (lcd, eink) and for e-ink the colours it can show, as comma-separated
    #rrggbb values (e.g. "#000000,#ffffff,#ff0000").
    """
    with db_conn() as db:
        state = ensure_frame(db, frame_id)
        kind_updates = {}
        if platform:
            p = platform.strip().lower()[:20]
            if re.fullmatch(r"[a-z0-9_-]+", p):
                kind_updates["platform"] = p
        if display_type:
            d = display_type.strip().lower()
            if d in KNOWN_DISPLAYS:
                kind_updates["display_type"] = d
        if display_colors is not None:
            colors = [
                c.strip().lower() for c in display_colors.split(",")
                if re.fullmatch(r"#[0-9a-fA-F]{6}", c.strip())
            ][:256]
            kind_updates["display_colors"] = json.dumps(colors) if colors else None
        # ESP32 frames from 0.5.0 (and ESP8266 ones) keep their settings in
        # NVS / LittleFS and say so; an older (or downgraded) one doesn't.
        if (platform or "").strip().lower() in FIRMWARE_PLATFORMS:
            kind_updates["fw_settings"] = "nvs" if settings == "nvs" else None
        # Batteries: a brown-out reset (reported as the reset reason, or as
        # a higher count than last time, for one that couldn't reach us
        # then) means they are low; a real power-on (new batteries, USB)
        # clears that.
        new_brownout = False
        if brownouts is not None and brownouts >= 0:
            new_brownout = state["brownouts"] is not None and brownouts > state["brownouts"]
            kind_updates["brownouts"] = brownouts
        if reset == "poweron":
            kind_updates["battery_low_at"] = None
        elif (reset == "brownout" or new_brownout) and not state["battery_low_at"]:
            kind_updates["battery_low_at"] = now()
        if device_model is not None:
            kind_updates["device_model"] = device_model.strip()[:80] or None
        if os_version is not None:
            kind_updates["os_version"] = os_version.strip()[:40] or None
        # A frame that goes quiet until a check-in time it asks for (e-ink
        # frames sleeping between photos): either an absolute time or a
        # number of seconds. The web app shows "waiting for check-in".
        if checkin_at:
            at = _parse_time(checkin_at)
            if at is None:
                raise HTTPException(status_code=400, detail="checkin_at must be an ISO 8601 time")
            limit = datetime.now(timezone.utc) + timedelta(days=7)
            kind_updates["next_contact_at"] = min(at, limit).isoformat()
        elif sleep_seconds is not None:
            kind_updates["next_contact_at"] = (
                (datetime.now(timezone.utc) + timedelta(seconds=max(0, min(sleep_seconds, 7 * 86400)))).isoformat()
                if sleep_seconds > 0 else None
            )
        if kind_updates:
            sets = ", ".join(f"{k} = ?" for k in kind_updates)
            db.execute(
                f"UPDATE frame_state SET {sets} WHERE id = ?",
                (*kind_updates.values(), state["id"]),
            )
        if asleep is not None:
            db.execute(
                "UPDATE frame_state SET frame_asleep = ? WHERE id = ?",
                (1 if asleep else 0, state["id"]),
            )
        if screen_width and screen_height and screen_width > 0 and screen_height > 0:
            old = screen_dict(state)
            db.execute(
                "UPDATE frame_state SET screen_width = ?, screen_height = ? WHERE id = ?",
                (screen_width, screen_height, state["id"]),
            )
            # Turned (or a new screen): photos with several versions may now
            # fit better in another one, so the frame should fetch its state.
            if (old is None or old["width"] * screen_height != old["height"] * screen_width) and \
                    db.execute("SELECT 1 FROM image_variants LIMIT 1").fetchone():
                bump_version(db, state["id"])
        # Firmware over the air: the frame says how it went; running the
        # offered version means it worked.
        if state["fw_sha256"] and state["fw_status"] in ("pending", "installing"):
            if version_code is not None and version_code == state["fw_code"]:
                db.execute("UPDATE frame_state SET fw_status = 'done', fw_message = NULL, fw_at = ? "
                           "WHERE id = ?", (now(), state["id"]))
            elif fw_status in ("installing", "failed"):
                db.execute("UPDATE frame_state SET fw_status = ?, fw_message = ?, fw_at = ? WHERE id = ?",
                           (fw_status, (fw_error or "")[:200] or None, now(), state["id"]))
        if version_code is not None:
            db.execute(
                "UPDATE frame_state SET last_seen_at = ?, frame_version_code = ?, "
                "frame_version_name = ?, frame_version_at = ? WHERE id = ?",
                (now(), version_code, version_name, now(), state["id"]),
            )
        else:
            db.execute(
                "UPDATE frame_state SET last_seen_at = ? WHERE id = ?",
                (now(), state["id"]),
            )
    return {"ok": True}


@app.post("/api/frame/shown")
def api_frame_shown(req: ShownRequest, frame_id: str = FRAME_ID):
    """Record which image the frame is actually displaying.

    This deliberately does not bump the frame version: reporting must not make
    the frame reload its slideshow.
    """
    with db_conn() as db:
        state = ensure_frame(db, frame_id)
        row = db.execute("SELECT id FROM images WHERE id = ?", (req.image_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Image not found")
        db.execute(
            "UPDATE frame_state SET shown_image_id = ?, shown_at = ?, "
            "last_seen_at = ? WHERE id = ?",
            (req.image_id, now(), now(), state["id"]),
        )
    return {"ok": True}


class CombineRequest(BaseModel):
    image_ids: list[int]


@app.post("/api/edit/combine")
def api_combine(req: CombineRequest):
    """Stack several (typically 3 landscape) images into one 1080x1920 portrait."""
    ids = list(dict.fromkeys(req.image_ids))
    if not (1 <= len(ids) <= 12):
        raise HTTPException(status_code=400, detail="Select between 1 and 12 images")

    paths = []
    tags: list[str] = []
    with db_conn() as db:
        for iid in ids:
            row = db.execute("SELECT * FROM images WHERE id = ?", (iid,)).fetchone()
            if row is None:
                raise HTTPException(status_code=404, detail=f"Image {iid} not found")
            paths.append(DATA_DIR / row["filename"])
            # The composite carries the tags all of its parts have in common.
            own = image_tags(db, iid)
            tags = own if iid == ids[0] else [t for t in tags if t in own]

    cell_h = FRAME_H // len(paths)
    canvas = Image.new("RGB", (FRAME_W, FRAME_H), "black")
    y = 0
    for path in paths:
        img = Image.open(path).convert("RGB")
        cell = ImageOps.fit(img, (FRAME_W, cell_h), method=Image.LANCZOS, centering=(0.5, 0.5))
        canvas.paste(cell, (0, y))
        y += cell_h

    return {"ok": True, "image": save_generated(canvas, f"combined-{len(ids)}.jpg", tags)}


class FitRequest(BaseModel):
    image_id: int


@app.post("/api/edit/fit")
def api_fit(req: FitRequest):
    """Cover-crop a single image to fill the 1080x1920 frame."""
    with db_conn() as db:
        row = db.execute("SELECT * FROM images WHERE id = ?", (req.image_id,)).fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail=f"Image {req.image_id} not found")
        path = DATA_DIR / row["filename"]
        name = row["original_name"]
        tags = image_tags(db, req.image_id)

    img = Image.open(path).convert("RGB")
    out = ImageOps.fit(img, (FRAME_W, FRAME_H), method=Image.LANCZOS, centering=(0.5, 0.5))
    return {"ok": True, "image": save_generated(out, f"{name}-fit.jpg", tags)}


init_db()
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
