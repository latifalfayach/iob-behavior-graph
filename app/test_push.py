"""Direct push test — isolates delivery from the reminder schedule.

Run from the app/ folder:
    python test_push.py

It sends ONE test notification to every subscription in the push tab,
immediately, bypassing all reminder rules. If this arrives, your plumbing
(VAPID keys, subscription, Apps Script) is fine and any "no notification"
issue is about the reminder schedule/rules. If it fails, the error message
tells you exactly what is broken.
"""
import json
import os

from pywebpush import webpush, WebPushException

import sheets_client

VAPID_PRIVATE_KEY_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "secrets", "private_key.pem")
VAPID_CLAIMS = {"sub": "mailto:lfayach@gmail.com"}
APP_URL ="https://iob-behavior-graph-ehfisophxqtinrgvxsxryr.streamlit.app"


def main():
    try:
        with open(VAPID_PRIVATE_KEY_PATH) as f:
            private_key = f.read().strip()
    except Exception as e:
        print(f"❌ Cannot read VAPID private key at {VAPID_PRIVATE_KEY_PATH}: {e}")
        return

    subs = sheets_client.get_push_subscriptions()
    print(f"Subscriptions found in push tab: {len(subs)}")
    if not subs:
        print("❌ Nothing to test. Enable reminders from the ☀️ Morning page first,")
        print("   then check that a row appeared in the push tab of your Sheet.")
        return

    for row in subs:
        uid = row.get("user_id", "?")
        tok = (row.get("token") or "").strip()
        url = f"{APP_URL}?token={tok}" if tok else APP_URL
        try:
            webpush(
                subscription_info=json.loads(row["subscription_json"]),
                data=json.dumps({
                    "title": "☀️ Morning Companion",
                    "body": "Test notification — it works! 🎉",
                    "url": url,
                }),
                vapid_private_key=private_key,
                vapid_claims=VAPID_CLAIMS,
            )
            print(f"✅ Sent to {uid}")
        except WebPushException as e:
            print(f"❌ Failed for {uid}: {e}")
            print("   (410 Gone = subscription expired → re-enable from the ☀️ icon;")


if __name__ == "__main__":
    main()
