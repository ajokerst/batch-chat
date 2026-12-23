import sys
from urllib.request import urlopen

try:
    with urlopen('http://127.0.0.1:8501/_stcore/health', timeout=5) as resp:
        body = resp.read().decode('utf-8', errors='ignore').strip().lower()
        if resp.status == 200 and ('ok' in body or body == ''):
            sys.exit(0)
except Exception:
    pass
sys.exit(1)
