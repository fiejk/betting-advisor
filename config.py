# config.py
import logging
import logging.handlers
import os
import sys
from pathlib import Path

from dotenv import load_dotenv


load_dotenv(Path(__file__).resolve().with_name(".env"))


def get_app_data_dir():
    """Каталог для данных приложения (БД betting_advisor.db, логи).

    Windows: %APPDATA%/betting_advisor; macOS: ~/Library/Application
    Support/betting_advisor; прочие POSIX: $XDG_DATA_HOME/betting_advisor
    или ~/.local/share/betting_advisor. Расположение файла БД по-прежнему
    переопределяется переменной BETTING_ADVISOR_DB (см. database.py).
    """
    if sys.platform == "win32":
        base = os.environ.get("APPDATA") or str(Path.home())
    elif sys.platform == "darwin":
        base = str(Path.home() / "Library" / "Application Support")
    else:
        base = os.environ.get("XDG_DATA_HOME") or str(
            Path.home() / ".local" / "share"
        )
    return Path(base) / "betting_advisor"


def _setup_file_logging():
    """Log everything to a rotating file under the app data directory.

    RotatingFileHandler keeps the last LOG_FILE_BACKUP_COUNT files of
    LOG_FILE_MAX_BYTES each; without it a long-lived GUI install would
    either lose diagnostics or grow an unbounded log. A broken log
    directory must never stop the application, so failures here only
    disable file logging.
    """
    max_bytes = 2 * 1024 * 1024
    backup_count = 5
    log_dir = get_app_data_dir() / "logs"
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
    # Kept for API compatibility with older installs: the application now
    # stores everything in a bundled SQLite file and needs no credentials.
    return {
        "path": environ.get("BETTING_ADVISOR_DB", "").strip(),
    }


DB_CONFIG = _build_db_config(os.environ)

APP_VERSION = "5.8.0"

# Страница поддержки проекта (Boosty). Открывается кнопкой в сайдбаре.
SUPPORT_URL = "https://boosty.to"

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

# Per-league overrides for leagues whose calendar differs from their
# sport's default (keyed by the ESPN league code). MLS runs February
# through December, unlike the European fall-spring football seasons.
# NCAA hockey seasons open in October; Olympic tournaments follow the
# calendar year (the 2026 Games fall in February), so their sweep starts
# from January instead of the hockey default (September).
SEASON_START_MONTH_BY_LEAGUE = {
    "soccer/usa.1": 2,
    "hockey/mens-college-hockey": 10,
    "hockey/womens-college-hockey": 10,
    "hockey/olympics-mens-ice-hockey": 1,
    "hockey/olympics-womens-ice-hockey": 1,
}

