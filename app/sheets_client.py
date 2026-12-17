"""Google Sheets connection layer — credentials from Streamlit secrets (cloud)
or a local service_account.json file (development)."""
import hashlib
import os
import secrets as _secrets
import time
from datetime import date

import gspread
from gspread.exceptions import APIError
from google.oauth2.service_account import Credentials


# Anchored to THIS file's location, so scripts work from any working directory
_BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CREDENTIALS_FILE = os.path.join(_BASE_DIR, "..", "secrets", "service_account.json")
SHEET_ID = "17GfHPSW6CBb67IqSz7zxQ82dozlO5Xq2bGxaXMdKT2w"

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
]

_doc = None
_cache = {}  # key -> (expires_at_monotonic, value)


def _cache_get(key):
    entry = _cache.get(key)
    if entry and time.monotonic() < entry[0]:
        return True, entry[1]
    return False, None


def _cache_set(key, value, ttl_sec):
    _cache[key] = (time.monotonic() + ttl_sec, value)
    return value


def _cache_drop(*prefixes):
    for k in list(_cache.keys()):
        if any(k.startswith(p) for p in prefixes):
            _cache.pop(k, None)


def _with_retry(fn, *args, **kwargs):
    """Retry transparently on Google Sheets 429 rate-limit bursts."""
    for attempt in range(4):
        try:
            return fn(*args, **kwargs)
        except APIError as e:
            if "429" in str(e) and attempt < 3:
                time.sleep(2 ** (attempt + 1))  # 2s, 4s, 8s
                continue
            raise


def _get_doc():
    """Credentials priority (base64 first — it survives Streamlit secrets TOML
    with zero escaping issues, unlike raw JSON with \n in private_key):
    1. Streamlit secret GCP_SA_B64               (base64 of service_account.json)
    2. Streamlit secret GCP_SERVICE_ACCOUNT_JSON (raw JSON, legacy)
    3. Environment variable GCP_SA_B64           (scripts / CI)
    4. Local file ../secrets/service_account.json (development)
    """
    global _doc
    if _doc is None:
        import base64
        import json
        creds = None

        def _from_b64(b64, where):
            try:
                info = json.loads(base64.b64decode(b64).decode("utf-8"))
                return Credentials.from_service_account_info(info, scopes=SCOPES)
            except Exception as e:
                raise RuntimeError(f"{where} exists but could not be decoded: {e}")

        sa_b64 = sa_json = None
        try:
            import streamlit as st
            sa_b64 = st.secrets.get("GCP_SA_B64")
            sa_json = st.secrets.get("GCP_SERVICE_ACCOUNT_JSON")
        except Exception:
            pass
        if sa_b64:
            creds = _from_b64(sa_b64, "GCP_SA_B64 secret")
        elif sa_json:
            try:
                info = json.loads(sa_json)
                creds = Credentials.from_service_account_info(info, scopes=SCOPES)
            except Exception as e:
                raise RuntimeError(
                    f"GCP_SERVICE_ACCOUNT_JSON exists but could not be parsed: {e}")

        if creds is None and os.environ.get("GCP_SA_B64"):
            creds = _from_b64(os.environ["GCP_SA_B64"], "GCP_SA_B64 env var")

        if creds is None:
            if not os.path.exists(CREDENTIALS_FILE):
                raise FileNotFoundError(
                    "No credentials found. Cloud: set GCP_SA_B64 in Streamlit app "
                    "secrets (base64 of your service_account.json). Local: put "
                    "service_account.json in the secrets/ folder.")
            creds = Credentials.from_service_account_file(CREDENTIALS_FILE, scopes=SCOPES)
        client = gspread.authorize(creds)
        _doc = _with_retry(client.open_by_key, SHEET_ID)
    return _doc


def _ws(name: str):
    return _with_retry(_get_doc().worksheet, name)


# ---------------- users ----------------
def load_users():
    """Return list of user_ids from the 'users' tab."""
    hit, val = _cache_get("users")
    if hit:
        return list(val)
    ws = _ws("users")
    col = _with_retry(ws.col_values, 1)
    users = [u for u in col[1:] if u.strip()]
    return list(_cache_set("users", users, ttl_sec=60))


def create_user():
    """Create the next participant ID + a secret token. Returns (user_id, token)."""
    ws = _ws("users")
    col = _with_retry(ws.col_values, 1)
    existing = [u for u in col[1:] if u.strip()]
    nums = [int(u[1:]) for u in existing if u.startswith("U") and u[1:].isdigit()]
    new_id = f"U{max(nums, default=0) + 1:03d}"
    token = _secrets.token_urlsafe(12)
    th = hashlib.sha256(token.encode()).hexdigest()
    _with_retry(ws.append_row, [new_id, date.today().isoformat()], value_input_option="RAW")
    _with_retry(
        _ws("tokens").append_row,
        [th, new_id, date.today().isoformat()],
        value_input_option="RAW",
    )
    _cache_drop("users", "tokens")
    return new_id, token


# ---------------- tokens ----------------
def _load_token_records():
    hit, val = _cache_get("tokens:all")
    if hit:
        return val
    records = _with_retry(_ws("tokens").get_all_records)
    return _cache_set("tokens:all", records, ttl_sec=60)


def user_for_token(token: str):
    """Resolve a secret token to a user_id, or None if invalid."""
    th = hashlib.sha256(token.encode()).hexdigest()
    for r in _load_token_records():
        if str(r.get("token_hash")) == th:
            return str(r.get("user_id"))
    return None


def has_token(user_id: str) -> bool:
    return user_id in [str(r.get("user_id")) for r in _load_token_records()]


def append_token(user_id: str, token: str):
    th = hashlib.sha256(token.encode()).hexdigest()
    _with_retry(
        _ws("tokens").append_row,
        [th, user_id, date.today().isoformat()],
        value_input_option="RAW",
    )
    _cache_drop("tokens")


# ---------------- events ----------------
def append_event(row: dict):
    """Append one event row. RAW mode keeps our exact timestamp strings."""
    ws = _ws("events")
    _with_retry(
        ws.append_row,
        [row["event_id"], row["user_id"], row["session_date"], row["seq_index"],
         row["activity_id"], row["ts_utc"], row["local_time"], row["day_type"],
         row["device"], row.get("source", "live")],
        value_input_option="RAW",
    )
    _cache_drop(f"events:{row['user_id']}")


def load_today_events(user_id: str):
    """Reload today's events so the UI survives page refreshes."""
    today = date.today().isoformat()
    ckey = f"events:{user_id}:{today}"
    hit, val = _cache_get(ckey)
    if hit:
        return [dict(e) for e in val]
    ws = _ws("events")
    rows = _with_retry(ws.get_all_records)
    events = [r for r in rows
              if str(r.get("user_id")) == user_id and str(r.get("session_date")) == today]
    events.sort(key=lambda r: int(float(r.get("seq_index") or 0)))
    _cache_set(ckey, events, ttl_sec=15)
    return [dict(e) for e in events]


def delete_today_events(user_id: str):
    """Delete today's event rows for a user (used before a recap rewrite)."""
    ws = _ws("events")
    today = date.today().isoformat()
    rows = _with_retry(ws.get_all_values)
    to_delete = [i for i, r in enumerate(rows[1:], start=2)
                 if len(r) > 2 and r[1] == user_id and r[2] == today]
    for i in reversed(to_delete):
        _with_retry(ws.delete_rows, i)
    _cache_drop(f"events:{user_id}")


# ---------------- sessions ----------------
def append_session(row: dict):
    """Append one session row. closed_by: user / auto / recall."""
    ws = _ws("sessions")
    _with_retry(
        ws.append_row,
        [row["session_id"], row["user_id"], row["session_date"], row["n_events"],
         row["chain"], row["duration_min"], row["complete"],
         row.get("closed_by", "user")],
        value_input_option="RAW",
    )
    _cache_drop(f"session:{row['user_id']}", f"completed_days:{row['user_id'].upper()}")



def load_today_session(user_id: str):
    """Return today's finished session row, or None if the morning is still open."""
    today = date.today().isoformat()
    ckey = f"session:{user_id}:{today}"
    hit, val = _cache_get(ckey)
    if hit:
        return dict(val) if val else None
    ws = _ws("sessions")
    target = f"{user_id}_{today}"
    found = None
    for r in _with_retry(ws.get_all_records):
        if str(r.get("session_id")) == target:
            found = r
            break
    _cache_set(ckey, found, ttl_sec=15)
    return dict(found) if found else None


def count_sessions_by_user():
    """Return {user_id: number_of_past_sessions} in ONE read of the sessions tab."""
    ws = _ws("sessions")
    counts = {}
    for r in _with_retry(ws.get_all_records):
        uid = str(r.get("user_id") or "")
        if uid:
            counts[uid] = counts.get(uid, 0) + 1
    return counts


# ---------------- telegram (backup reminder channel) ----------------
def get_telegram_links():
    return _with_retry(_ws("telegram").get_all_records)


def save_telegram_link(user_id: str, chat_id):
    ws = _ws("telegram")
    try:
        cell = _with_retry(ws.find, user_id)
        _with_retry(ws.update_cell, cell.row, 2, str(chat_id))
    except gspread.CellNotFound:
        _with_retry(ws.append_row, [user_id, str(chat_id), ""], value_input_option="RAW")


def update_last_reminder(user_id: str, iso_ts: str):
    ws = _ws("telegram")
    cell = _with_retry(ws.find, user_id)
    _with_retry(ws.update_cell, cell.row, 3, iso_ts)


# ---------------- web push ----------------
def get_push_subscriptions():
    """All rows from the 'push' tab as dicts."""
    return _with_retry(_ws("push").get_all_records)


def update_push_reminder(user_id: str, iso_ts: str):
    """Record when we last reminded this participant (anti-spam)."""
    ws = _ws("push")
    cell = _with_retry(ws.find, user_id)
    _with_retry(ws.update_cell, cell.row, 4, iso_ts)


def count_completed_days(user_id: str) -> int:
    """Distinct dates with a COMPLETED session for this participant.
    Counts finished mornings, not calendar days since registration,
    so missed days never shorten the study."""
    uid = str(user_id or "").strip().upper()
    ckey = f"completed_days:{uid}"
    hit, val = _cache_get(ckey)
    if hit:
        return val

    ws = _ws("sessions")
    rows = _with_retry(ws.get_all_records)
    done_dates = {
        str(r.get("session_date", "")).strip()
        for r in rows
        if str(r.get("user_id", "")).strip().upper() == uid
        and str(r.get("complete", "")).strip().lower() in ("true", "1", "yes")
    }
    return _cache_set(ckey, len(done_dates), ttl_sec=60)
