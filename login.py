"""The weekly Schwab login, run by .github/workflows/login.yml.

Schwab's one-time code expires quickly, so the exchange runs first and uses only the standard library
(no installs before it). The tokens are then encrypted with STATE_KEY and handed to the build through
the Actions cache. Nothing secret is printed.

    python3 login.py exchange   # CODE, SCHWAB_APP_KEY, SCHWAB_APP_SECRET, SCHWAB_CALLBACK_URL in the environment
    python login.py seal        # STATE_KEY in the environment; writes .state/tokens.enc
"""
import base64
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

RAW = Path(os.getenv("RUNNER_TEMP", "/tmp")) / "schwab-tokens.json"
OUT = Path(__file__).resolve().parent / ".state" / "tokens.enc"


def exchange() -> None:
    code = os.environ["CODE"].strip()
    if "code=" in code:  # the whole redirect URL was pasted
        code = urllib.parse.parse_qs(urllib.parse.urlparse(code).query)["code"][0]
    key, secret, callback = (os.environ[k].strip() for k in ("SCHWAB_APP_KEY", "SCHWAB_APP_SECRET", "SCHWAB_CALLBACK_URL"))
    req = urllib.request.Request(
        "https://api.schwabapi.com/v1/oauth/token",
        data=urllib.parse.urlencode({"grant_type": "authorization_code", "code": code, "redirect_uri": callback}).encode(),
        headers={"Authorization": "Basic " + base64.b64encode(f"{key}:{secret}".encode()).decode(),
                 "Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            tokens = json.loads(r.read())
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")[:300]
        sys.exit(f"Schwab refused the code ({e.code}): {body}\n"
                 "The code may have expired (they're short-lived) or the callback URL doesn't match exactly. Log in again.")
    tokens["refresh_issued_at"] = time.time()
    fd = os.open(RAW, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(tokens, f)
    print("Schwab login exchanged.")


def seal() -> None:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from engine import crypto  # noqa: PLC0415

    tokens = json.loads(RAW.read_text())
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_bytes(crypto.encrypt_state(tokens, os.environ["STATE_KEY"]))
    RAW.unlink()
    print("Login saved (encrypted).")


if __name__ == "__main__":
    {"exchange": exchange, "seal": seal}[sys.argv[1]]()
