"""SQLite storage. State survives restarts."""
import sqlite3
import threading

from text import take_pin

SCHEMA = """
CREATE TABLE IF NOT EXISTS incidents(
 id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT, severity TEXT, summary TEXT, lead TEXT, opener TEXT,
 channel TEXT UNIQUE, jira_key TEXT, state TEXT DEFAULT 'opening',
 created REAL, resolved REAL, last_activity REAL, last_sync REAL,
 last_status REAL, last_nudge REAL DEFAULT 0, nudges INTEGER DEFAULT 0, snooze_until REAL DEFAULT 0,
 jira_warned INTEGER DEFAULT 0, pm TEXT, pm_shared INTEGER DEFAULT 0, pm_dirty INTEGER DEFAULT 1);
CREATE TABLE IF NOT EXISTS notes(
 incident INTEGER, ts TEXT, author TEXT, text TEXT, kind TEXT DEFAULT 'note',
 key INTEGER DEFAULT 0, synced INTEGER DEFAULT 0, PRIMARY KEY(incident, ts, kind));
CREATE TABLE IF NOT EXISTS people(
 incident INTEGER, ts TEXT, uid TEXT, wrote INTEGER, PRIMARY KEY(incident, ts, uid, wrote));
CREATE TABLE IF NOT EXISTS decisions(
 id INTEGER PRIMARY KEY AUTOINCREMENT, incident INTEGER, gap INTEGER, risk TEXT, decision TEXT, detail TEXT,
 owner TEXT, dept TEXT, owner_uid TEXT, review TEXT, ticket TEXT, recorded_by TEXT, recorded REAL,
 pushed INTEGER DEFAULT 0, reminded TEXT, advice TEXT, instead TEXT, UNIQUE(incident, gap));
CREATE TABLE IF NOT EXISTS jira_log(incident INTEGER, part TEXT, comment TEXT, digest TEXT, PRIMARY KEY(incident, part));
CREATE TABLE IF NOT EXISTS statuses(id INTEGER PRIMARY KEY AUTOINCREMENT, incident INTEGER, text TEXT);
CREATE TABLE IF NOT EXISTS heartbeat(id INTEGER PRIMARY KEY CHECK(id = 1), since REAL, at REAL);
CREATE TABLE IF NOT EXISTS shares(id INTEGER PRIMARY KEY AUTOINCREMENT, incident INTEGER, kind TEXT, uid TEXT, at REAL);
"""


class Store:
    def __init__(self, path):
        self.lock = threading.RLock()
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        # Without these two, every small write waits for the disk, and clicks wait behind it.
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=NORMAL")
        self.db.executescript(SCHEMA)
        have = {r["name"] for r in self.db.execute("PRAGMA table_info(incidents)")}
        for col in ("pm_page", "pm_url"):  # added after the first version
            if col not in have:
                self.db.execute(f"ALTER TABLE incidents ADD COLUMN {col} TEXT")
        have = {r["name"] for r in self.db.execute("PRAGMA table_info(decisions)")}
        for col in ("advice", "instead"):
            if col not in have:
                self.db.execute(f"ALTER TABLE decisions ADD COLUMN {col} TEXT")
        for r in self.db.execute("SELECT rowid, text FROM notes WHERE text LIKE '%pushpin:%'").fetchall():
            self.db.execute("UPDATE notes SET text=?, key=1 WHERE rowid=?", (take_pin(r["text"])[0], r["rowid"]))

    def q(self, sql, *args):
        with self.lock:
            return self.db.execute(sql, args).fetchall()

    def run(self, sql, *args):
        with self.lock:
            return self.db.execute(sql, args)

    def get(self, iid):
        rows = self.q("SELECT * FROM incidents WHERE id=?", iid)
        return rows[0] if rows else None

    def by_channel(self, channel):
        rows = self.q("SELECT * FROM incidents WHERE channel=? AND state!='archived'", channel)
        return rows[0] if rows else None

    def active(self):
        return self.q("SELECT * FROM incidents WHERE state IN ('open','review')")

    def set(self, iid, **kw):
        self.run(f"UPDATE incidents SET {','.join(k + '=?' for k in kw)} WHERE id=?", *kw.values(), iid)

    def move(self, iid, old, new):
        """Change state only if it is still `old`, so a double click runs once."""
        return self.run("UPDATE incidents SET state=? WHERE id=? AND state=?", new, iid, old).rowcount == 1

    def add_note(self, iid, ts, author, text, kind="note", key=0):
        return self.run("INSERT OR IGNORE INTO notes(incident,ts,author,text,kind,key) VALUES(?,?,?,?,?,?)",
                        iid, ts, author, text, kind, key).rowcount == 1

    def set_people(self, iid, ts, author, mentioned):
        """Remember who wrote a note and who it names."""
        self.run("DELETE FROM people WHERE incident=? AND ts=?", iid, ts)
        for uid, wrote in {(author, 1), *((u, 0) for u in mentioned)}:
            if uid:
                self.run("INSERT OR IGNORE INTO people VALUES(?,?,?,?)", iid, ts, uid, wrote)

    def people(self, iid):
        """Everyone in the notes, most mentioned first."""
        return self.q("SELECT uid, COUNT(*) AS n, MAX(wrote) AS wrote FROM people WHERE incident=? "
                      "GROUP BY uid ORDER BY n DESC, uid", iid)

    def beat(self, now):
        """Lets a monitor see that the bot is running, even when no incident is open."""
        self.run("INSERT INTO heartbeat VALUES(1,?,?) ON CONFLICT(id) DO UPDATE SET at=excluded.at", now, now)

    def add_share(self, iid, kind, uid, now):
        """Who chose to send this to stakeholders."""
        self.run("INSERT INTO shares(incident,kind,uid,at) VALUES(?,?,?,?)", iid, kind, uid, now)

    def decisions(self, iid):
        return self.q("SELECT * FROM decisions WHERE incident=? ORDER BY gap", iid)

    def notes(self, iid, since=0):
        return self.q("SELECT * FROM notes WHERE incident=? AND kind='note' AND CAST(ts AS REAL)>? "
                      "ORDER BY CAST(ts AS REAL)", iid, since)
