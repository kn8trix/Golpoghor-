import os
from pathlib import Path
from dotenv import load_dotenv

load_dotenv(override=True)

BASE_DIR = Path(__file__).resolve().parent.parent
STATIC_DIR = BASE_DIR / "static"
TEMPLATES_DIR = BASE_DIR / "templates"
# Overridable so containers can keep uploads/HLS output on a mounted volume.
MEDIA_DIR = Path(os.getenv("MEDIA_DIR", str(BASE_DIR / "media")))

# Max upload size: 15 GB
MAX_UPLOAD_SIZE = 15 * 1024 * 1024 * 1024

# Room settings
ROOM_CODE_LENGTH = 6
ROOM_EXPIRY_HOURS = int(os.getenv("ROOM_EXPIRY_HOURS", "24"))

# Server
HOST = os.getenv("HOST", "0.0.0.0")
PORT = int(os.getenv("PORT", "8000"))

# Accounts database (created automatically on first run)
USERS_DB = Path(os.getenv("USERS_DB_PATH", str(BASE_DIR / "users.db")))

SESSION_SECRET = os.getenv("SESSION_SECRET", "change-me-to-a-random-string")
BASE_URL = os.getenv("BASE_URL", "http://localhost:8000")

# Giphy GIF API (get from https://developers.giphy.com/)
GIPHY_API_KEY = os.getenv("GIPHY_API_KEY", "")
