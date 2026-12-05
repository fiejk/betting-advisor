# config.py
import logging
import logging.handlers
import os
import sys
from pathlib import Path

from dotenv import load_dotenv


load_dotenv(Path(__file__).resolve().with_name(".env"))


def _setup_file_logging():
    """Log everything to a rotating file under the user's APPDATA.

    RotatingFileHandler keeps the last LOG_FILE_BACKUP_COUNT files of
    LOG_FILE_MAX_BYTES each; without it a long-lived GUI install would
    either lose diagnostics or grow an unbounded log. A broken log
    directory must never stop the application, so failures here only
    disable file logging.
    """
    max_bytes = 2 * 1024 * 1024
    backup_count = 5
    base = os.environ.get("APPDATA") or str(Path.home())
    log_dir = Path(base) / "betting_advisor" / "logs"
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        handler = logging.handlers.RotatingFileHandler(
            log_dir / "betting_advisor.log",
            maxBytes=max_bytes,
            backupCount=backup_count,
            encoding="utf-8",
        )
        handler.setFormatter(logging.Formatter(
            "%(asctime)s %(levelname)s %(name)s: %(message)s"
        ))
        root = logging.getLogger()
        root.addHandler(handler)
        if root.level > logging.INFO or root.level == logging.NOTSET:
            root.setLevel(logging.INFO)
    except OSError:
        # No writable log location: console logging still applies.
        pass


_setup_file_logging()


def _make_console_prints_safe(stream):
    """Keep emoji prints from crashing on a cp1251 Windows console."""
    if stream is not None and hasattr(stream, "reconfigure"):
        try:
            stream.reconfigure(errors="replace")
        except (ValueError, OSError):
            pass


_make_console_prints_safe(sys.stdout)
_make_console_prints_safe(sys.stderr)


def _build_db_config(environ):
    required = ("DB_HOST", "DB_NAME", "DB_USER", "DB_PASSWORD")
    missing = [
        name for name in required
        if not environ.get(name) or not environ[name].strip()
    ]
    if missing:
        raise RuntimeError(
            "Missing required database settings: " + ", ".join(missing)
        )

    try:
        port = int(environ.get("DB_PORT", "5432"))
    except (TypeError, ValueError) as exc:
        raise ValueError("DB_PORT must be an integer from 1 to 65535.") from exc
    if not 1 <= port <= 65535:
        raise ValueError("DB_PORT must be an integer from 1 to 65535.")

    return {
        "host": environ["DB_HOST"].strip(),
        "port": port,
        "dbname": environ["DB_NAME"].strip(),
        "user": environ["DB_USER"].strip(),
        "password": environ["DB_PASSWORD"],
    }


DB_CONFIG = _build_db_config(os.environ)

APP_VERSION = "5.4.0"

# Month (1-12) when each sport's season starts; a sport not listed
# defaults to January. Used by the data collectors and the database.
SEASON_START_MONTH = {
    "football": 7,
    "hockey": 9,
    "basketball": 9,
    "ufc": 1,
    "mma": 1,
    "tennis": 1,
}

# Lichess (https://lichess.org) provides a free open broadcast API for
# chess; no API key is required. Override the base URL only for tests.
LI_CHESS_BASE_URL = os.getenv(
    "LI_CHESS_BASE_URL", "https://lichess.org"
).strip().rstrip("/")

# Pseudo-league shown in the GUI sidebar: it stands for every Lichess
# broadcast tournament instead of one exact league_name.
CHESS_MENU_LEAGUE = "Lichess"