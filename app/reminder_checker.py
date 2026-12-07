"""Deadline-driven reminder checker.

Instead of polling blindly on a fixed cron, we compute the NEXT time anything
could need attention (a silence nudge, a fixed reminder slot, or the nightly
auto-close) and sleep until exactly then. Run it as a loop:

    python reminder_checker.py --loop

Or run a single check (e.g. from GitHub Actions cron):

    python reminder_checker.py

Reminder rules (participant local time)
---------------------------------------
LIVE TRACKING IN PROGRESS (events logged today, session not closed):
  - Between LIVE_START_HOUR (5:00) and LIVE_END_HOUR (12:00): after
    SILENCE_MIN minutes without a new activity, send a check-in nudge,
    at most one every REMIND_EVERY_MIN.
  - After 12:00 the app itself switches the participant to recap mode;
    remaining slots (12:00, 16:00, 20:00) nudge him to finish it.

NOTHING LOGGED TODAY (existing user who hasn't opened the app):
  - Fixed slots: 10:00 -> 12:00 -> 16:00 -> 20:00.
  - As soon as he logs something (or closes a session), nudges stop.
  - At most one push per slot.

NIGHTLY CONSISTENCY (21:00):
  - Sessions still unfinished are auto-closed (closed_by="auto") so the
    events/sessions tabs stay consistent even if the participant never
    completes the recap.

All push payloads carry the participant's personal token URL so tapping
the notification opens the app already logged in.
"""
import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo

from pywebpush import webpush, WebPushException

import sheets_client

# --- live tracking (morning) ---
SILENCE_MIN = 15            # quiet this long during live -> check-in nudge
REMIND_EVERY_MIN = 30       # min spacing between two silence nudges
LIVE_START_HOUR = 5         # live window starts at 5:00
LIVE_END_HOUR = 12          # ...and ends at noon

# --- fixed reminder slots (local time) ---
SLOTS_NO_EVENTS = [10, 12, 16, 20]   # nothing logged today
SLOTS_UNFINISHED = [12, 16, 20]      # live started but never finished
AUTO_CLOSE_HOUR = 21                 # after the last slot: close orphans

APP_TZ = ZoneInfo("Africa/Casablanca") 

# Anchored to THIS file's location, so the script works from any directory
_SECRETS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "secrets")
VAPID_PRIVATE_KEY_PATH = os.path.join(_SECRETS_DIR, "private_key.pem")
VAPID_PUBLIC_KEY_PATH = os.path.join(_SECRETS_DIR, "public_key.pem")
VAPID_CLAIMS = {"sub": "mailto:lfayach@gmail.com"}  
APP_URL = "https://iob-behavior-graph-ehfisophxqtinrgvxsxryr.streamlit.app" 

MORNING_BODY = "Quick check-in — what are you up to?"
FIRST_SLOT_BODY = "☀️ Don't forget your morning — logging takes 30 seconds!"
RECAP_BODY = "📝 How was your morning? A 30-second recap keeps your streak going!"


def _now():
    return datetime.now(timezone.utc)


def _parse(value):
    try:
        return datetime.fromisoformat(str(value))
    except Exception:
        return None


def _pem_to_b64url(pem_text):
    """Convert a PEM private key to the base64url-DER string that
    pywebpush's Vapid.from_string() expects."""
    import base64
    from cryptography.hazmat.primitives.serialization import (
        Encoding, NoEncryption, PrivateFormat, load_pem_private_key)
    key = load_pem_private_key(pem_text.encode(), password=None)
    der = key.private_bytes(Encoding.DER, PrivateFormat.PKCS8, NoEncryption())
    return base64.urlsafe_b64encode(der).rstrip(b"=").decode()


def _load_vapid_private_key(path):
    """Return the VAPID private key as a base64url-DER string, whatever
    format the file is stored in:
      - raw PEM (starts with -----BEGIN ...)   -> converted to base64url-DER
      - base64-encoded PEM (whole-file base64) -> decoded, then converted
      - py-vapid base64url DER string          -> returned as-is

    This prevents crashes like:
        ValueError: ... ASN.1 parsing error: invalid length
    which happen when a PEM (or base64-of-PEM, e.g. a GitHub secret
    restored via echo) is handed to py_vapid, which only parses DER.
    """
    import base64
    with open(path) as f:
        raw = f.read().strip().replace("\r", "")
    if raw.startswith("-----BEGIN"):
        return _pem_to_b64url(raw)
    # base64 of a PEM (double-encoded secret) -> decode back to PEM first
    try:
        padded = raw + "=" * (-len(raw) % 4)
        decoded = base64.b64decode(padded).decode("utf-8", "ignore").strip()
        if decoded.startswith("-----BEGIN"):
            return _pem_to_b64url(decoded)
    except Exception:
        pass
    return raw  # base64url DER — pywebpush parses this natively


def send_push(subscription_json, user_id, token, body=MORNING_BODY):
    try:
        private_key = _load_vapid_private_key(VAPID_PRIVATE_KEY_PATH)
    except Exception as e:
        print(f"  [push] cannot read VAPID key: {e}")
        return False

    url = f"{APP_URL}?token={token}" if token else APP_URL
    try:
        webpush(
            subscription_info=json.loads(subscription_json),
            data=json.dumps({
                "title": "☀️ Morning Companion",
                "body": body,
                "url": url,
            }),
            vapid_private_key=private_key,
            vapid_claims=VAPID_CLAIMS,
            ttl=43200,
        )
        return True
    except WebPushException as e:
        print(f"  [push] failed for {user_id}: {e}")
        return False
    except Exception as e:
        # a malformed key or subscription must never crash the whole check
        print(f"  [push] failed for {user_id}: {e}")
        return False


def _slot_nudge(uid, sub_json, tok, hours, now, now_local, last_local):
    """Send at most one push per fixed slot. Returns next deadline (UTC) or None."""
    slots = [now_local.replace(hour=h, minute=0, second=0, microsecond=0)
             for h in hours]
    past = [s for s in slots if s <= now_local]
    future = [s for s in slots if s > now_local]
    if past:
        latest = past[-1]
        if not last_local or last_local < latest:
            body = FIRST_SLOT_BODY if latest.hour < 12 else RECAP_BODY
            if send_push(sub_json, uid, tok, body):
                sheets_client.update_push_reminder(
                    uid, now.isoformat(timespec="seconds"))
                print(f"[check] slot {latest.strftime('%H:%M')} nudge -> {uid}")
    if future:
        return future[0].astimezone(timezone.utc)
    return None


def check():
    """One pass: send due reminders, return the next deadline (datetime, UTC)."""
    now = _now()
    now_local = datetime.now(APP_TZ)
    next_deadline = now + timedelta(minutes=10)   # fallback

    try:
        subs = sheets_client.get_push_subscriptions()
    except Exception as e:
        print(f"[check] cannot read push tab: {e}")
        return next_deadline

    for row in subs:
        uid = row.get("user_id", "")
        sub_json = row.get("subscription_json", "")
        tok = (row.get("token") or "").strip()
        if not uid or not sub_json:
            continue

        # finished today? nothing to do
        if sheets_client.load_today_session(uid):
            continue

        events = sheets_client.load_today_events(uid)
        last_reminder = _parse(row.get("last_reminder_utc", ""))
        last_local = last_reminder.astimezone(APP_TZ) if last_reminder else None

        # ---- case 1: live tracking in progress, inside the 5:00-12:00 window ----
        if events and LIVE_START_HOUR <= now_local.hour < LIVE_END_HOUR:
            last_ts = _parse(events[-1].get("ts_utc"))
            if not last_ts:
                continue
            due_at = last_ts + timedelta(minutes=SILENCE_MIN)
            if last_reminder:
                due_at = max(due_at, last_reminder + timedelta(minutes=REMIND_EVERY_MIN))
            if now >= due_at:
                if send_push(sub_json, uid, tok, MORNING_BODY):
                    sheets_client.update_push_reminder(
                        uid, now.isoformat(timespec="seconds"))
                    silence = int((now - last_ts).total_seconds() // 60)
                    print(f"[check] live check-in -> {uid} (quiet {silence} min)")
                next_deadline = min(next_deadline,
                                    now + timedelta(minutes=REMIND_EVERY_MIN))
            else:
                next_deadline = min(next_deadline, due_at)
            # wake up at noon to switch this user to the slot schedule
            noon = now_local.replace(hour=LIVE_END_HOUR, minute=0,
                                     second=0, microsecond=0)
            next_deadline = min(next_deadline, noon.astimezone(timezone.utc))
            continue

        # ---- case 2: fixed reminder slots ----
        hours = SLOTS_NO_EVENTS if not events else SLOTS_UNFINISHED
        dl = _slot_nudge(uid, sub_json, tok, hours, now, now_local, last_local)
        if dl:
            next_deadline = min(next_deadline, dl)

    close_orphan_sessions()
    return next_deadline


def close_orphan_sessions():
    """Auto-close sessions that were started but never finished (at 21:00,
    after the last recap slot — the participant had all day to finish)."""
    now_local = datetime.now(APP_TZ)
    if now_local.hour != AUTO_CLOSE_HOUR:
        return
    today = now_local.date().isoformat()

    try:
        users = sheets_client.load_users()
    except Exception:
        return

    for uid in users:
        if sheets_client.load_today_session(uid):
            continue
        events = sheets_client.load_today_events(uid)
        if len(events) < 3:
            continue
        t0, t1 = _parse(events[0].get("ts_utc")), _parse(events[-1].get("ts_utc"))
        row = {
            "session_id": f"{uid}_{today}",
            "user_id": uid,
            "session_date": today,
            "n_events": len(events),
            "chain": ">".join(e["activity_id"] for e in events),
            "duration_min": round((t1 - t0).total_seconds() / 60, 1) if t0 and t1 else "",
            "complete": True,
            "closed_by": "auto",
        }
        try:
            sheets_client.append_session(row)
            print(f"[auto-close] closed orphan session for {uid}")
        except Exception as e:
            print(f"[auto-close] failed for {uid}: {e}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--loop", action="store_true",
                        help="keep running, sleeping until each next deadline")
    args = parser.parse_args()

    if not args.loop:
        check()
        return

    print("[loop] deadline-driven reminder checker started")
    while True:
        try:
            deadline = check()
        except Exception as e:
            print(f"[loop] check failed: {e}")
            deadline = _now() + timedelta(minutes=10)
        sleep_s = max(30, (deadline - _now()).total_seconds())
        print(f"[loop] sleeping {int(sleep_s)}s until {deadline.isoformat(timespec='seconds')}")
        time.sleep(sleep_s)


if __name__ == "__main__":
    sys.exit(main())
