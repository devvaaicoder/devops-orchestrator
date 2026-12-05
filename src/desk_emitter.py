import json
import os
import threading
import urllib.request

def emit_desk(**kwargs):
    url = os.getenv("JAMAL_DESK_URL")
    token = os.getenv("JAMAL_DESK_TOKEN", "")
    if not url:
        return

    payload = {k: v for k, v in kwargs.items() if v is not None}

    def _send():
        try:
            req = urllib.request.Request(
                url,
                data=json.dumps(payload).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {token}",
                },
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=2):
                pass
        except Exception:
            pass

    threading.Thread(target=_send, daemon=True).start()
