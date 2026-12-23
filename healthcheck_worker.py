import sys
from datetime import datetime, timedelta

from db import get_db

THRESHOLD_SECONDS = 90

try:
    conn = get_db()
    try:
        row = conn.execute("SELECT value FROM app_settings WHERE key=%s", ('worker_last_seen',)).fetchone()
        if not row or not row.get('value'):
            sys.exit(1)
        last_seen = datetime.fromisoformat(row['value'])
        if datetime.now() - last_seen <= timedelta(seconds=THRESHOLD_SECONDS):
            sys.exit(0)
    finally:
        conn.close()
except Exception:
    pass
sys.exit(1)
