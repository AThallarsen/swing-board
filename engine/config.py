"""Settings from environment variables (GitHub secrets in the workflows). No secret is ever written to the repo."""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

APP_KEY = os.getenv("SCHWAB_APP_KEY", "").strip()
APP_SECRET = os.getenv("SCHWAB_APP_SECRET", "").strip()
CALLBACK_URL = os.getenv("SCHWAB_CALLBACK_URL", "").strip()

STATE_KEY = os.getenv("STATE_KEY", "").strip()            # encrypts the saved state (history, Schwab login)
SITE_PASSPHRASE = os.getenv("SITE_PASSPHRASE", "").strip()  # encrypts what the site shows; you type it on your phone
NTFY_TOPIC = os.getenv("NTFY_TOPIC", "").strip()            # optional push alerts (ntfy.sh)
# The $25k pattern-day-trader rule was approved for removal in 2026, but how Schwab applies the change is not
# confirmed, so the auto-trader keeps its guard unless PDT_GUARD=0.
PDT_GUARD = os.getenv("PDT_GUARD", "1") != "0"

# No Schwab app key: demo data, so the site can be built and tested without an account.
DEMO_MODE = not (APP_KEY and APP_SECRET) or os.getenv("DEMO_MODE") == "1"

AUTH_BASE = "https://api.schwabapi.com/v1/oauth"
TRADER_BASE = "https://api.schwabapi.com/trader/v1"
MARKET_BASE = "https://api.schwabapi.com/marketdata/v1"

ACCESS_TOKEN_TTL = 30 * 60          # Schwab access tokens last 30 minutes
REFRESH_TOKEN_TTL = 7 * 24 * 3600   # refresh tokens last 7 days, then you log in again
