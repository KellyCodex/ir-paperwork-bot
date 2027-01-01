"""Says whether the bot is still working. Docker runs this every minute."""
import sqlite3
import sys
import time

from config import Config

SILENT = 180  # seconds. The bot checks in every 30


def check(path, now=None):
    try:
        db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        try:
            row = db.execute("SELECT at FROM heartbeat").fetchone()
        finally:
            db.close()
    except sqlite3.Error:
        row = None
    if not row:
        return False, "It hasn't checked in yet."
    if (now or time.time()) - row[0] > SILENT:
        return False, "It has stopped checking in."
    return True, "Running."


if __name__ == "__main__":
    ok, why = check(Config().db_path)
    print(why)
    sys.exit(0 if ok else 1)
