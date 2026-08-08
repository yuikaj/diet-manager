import os
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()

BASE_DIR = Path(__file__).parent
DATA_DIR = BASE_DIR / "data"
DB_PATH = DATA_DIR / "diet.db"
CHROMA_PATH = DATA_DIR / "chroma"

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
USDA_API_KEY = os.getenv("USDA_API_KEY")
APP_ACCESS_PASSWORD = os.getenv("APP_ACCESS_PASSWORD")

# ── Cloudflare Access (Zero Trust) ────────────────────────────
# Set BOTH to have the app verify the Cf-Access-Jwt-Assertion header that
# Cloudflare's edge attaches to every authenticated request. Leave either blank
# and the check is skipped.
#
# Why this exists: the app-layer password above is disabled (empty value), so
# with the check off the only thing standing between the public hostname and
# every write endpoint is Cloudflare's own policy. If that policy is disabled,
# expires, or its Application domain is mistyped — which has happened once
# already — the tunnel keeps forwarding and the app answers with no auth at all.
# Verifying the signed assertion here means a request that did not pass Access
# is rejected by the origin too.
#
#   CF_ACCESS_TEAM_DOMAIN=yourteam.cloudflareaccess.com
#   CF_ACCESS_AUD=<Application Audience (AUD) tag from the Access app>
CF_ACCESS_TEAM_DOMAIN = (os.getenv("CF_ACCESS_TEAM_DOMAIN") or "").strip()
CF_ACCESS_AUD = (os.getenv("CF_ACCESS_AUD") or "").strip()

# Nutrition advisor: max calls per day (Gemini free tier protection)
AI_ADVICE_DAILY_LIMIT = 3

# Cooking constraints
MAX_WOK_DISHES = 1

# Serving size
SERVING_PEOPLE = 2
MIN_VEGGIE_WEIGHT_G = 700   # per dinner for 2 people
MIN_PROTEIN_WEIGHT_G = 400  # per dinner for 2 people

# Protein target multiplier range (g per kg body weight per day)
PROTEIN_MULTIPLIER_MIN = 1.2
PROTEIN_MULTIPLIER_MAX = 1.5

# iCloud backup path (macOS default)
ICLOUD_BACKUP_PATH = Path.home() / "Library/Mobile Documents/com~apple~CloudDocs/diet_backup"
