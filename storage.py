"""SQLite: какие вакансии видели, куда откликнулись, чёрный список из Telegram."""
from __future__ import annotations

import datetime as dt
import json
import sqlite3
import threading

from filters import Blacklist

SCHEMA = """
CREATE TABLE IF NOT EXISTS vacancies (
    id TEXT PRIMARY KEY,
    url TEXT, title TEXT, company TEXT, employer_id TEXT, salary TEXT,
    status TEXT,              -- applied | skipped | manual | failed | dry
    reasons TEXT,             -- JSON {ok: [...], bad: [...]}
    letter TEXT,
    ts TEXT
);
CREATE TABLE IF NOT EXISTS blacklist (
    kind TEXT, value TEXT, ts TEXT, PRIMARY KEY (kind, value)
);
CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT);
"""

KINDS = ("companies", "employer_ids", "vacancy_ids", "title_words", "description_words")


class Store:
    def __init__(self, path: str = "hh.db"):
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.executescript(SCHEMA)
        self.lock = threading.Lock()

    # ---- вакансии ----
    def seen(self, vid: str) -> bool:
        with self.lock:
            return self.db.execute("SELECT 1 FROM vacancies WHERE id=?", (vid,)).fetchone() is not None

    def save(self, v, status: str, ok=None, bad=None, letter: str = ""):
        with self.lock:
            self.db.execute(
                "INSERT OR REPLACE INTO vacancies VALUES (?,?,?,?,?,?,?,?,?,?)",
                (v.id, v.url, v.title, v.company, v.employer_id,
                 v.salary.human() if v.salary else v.salary_text,
                 status, json.dumps({"ok": ok or [], "bad": bad or []}, ensure_ascii=False),
                 letter, dt.datetime.now().isoformat(timespec="seconds")))
            self.db.commit()

    def get(self, vid: str) -> dict | None:
        with self.lock:
            r = self.db.execute("SELECT id,url,title,company,employer_id FROM vacancies WHERE id=?",
                                (vid,)).fetchone()
        return dict(zip(("id", "url", "title", "company", "employer_id"), r)) if r else None

    def applied_today(self) -> int:
        since = (dt.datetime.now() - dt.timedelta(hours=24)).isoformat(timespec="seconds")
        with self.lock:
            return self.db.execute(
                "SELECT COUNT(*) FROM vacancies WHERE status='applied' AND ts>=?", (since,)).fetchone()[0]

    def history(self, limit: int = 500, status: str | None = None) -> list[dict]:
        q = "SELECT ts,status,title,company,salary,reasons,url,id FROM vacancies"
        args: tuple = ()
        if status:
            q += " WHERE status=?"
            args = (status,)
        q += " ORDER BY ts DESC LIMIT ?"
        with self.lock:
            rows = self.db.execute(q, args + (limit,)).fetchall()
        out = []
        for ts, st, title, comp, sal, reasons, url, vid in rows:
            try:
                r = json.loads(reasons or "{}")
            except ValueError:
                r = {}
            out.append(dict(ts=ts, status=st, title=title, company=comp, salary=sal,
                            ok=r.get("ok", []), bad=r.get("bad", []), url=url, id=vid))
        return out

    def forget(self, vid: str):
        """Убрать вакансию из истории — чтобы её проверили заново."""
        with self.lock:
            self.db.execute("DELETE FROM vacancies WHERE id=?", (vid,))
            self.db.commit()

    def bl_remove_exact(self, kind: str, value: str):
        with self.lock:
            self.db.execute("DELETE FROM blacklist WHERE kind=? AND value=?", (kind, value))
            self.db.commit()

    def stats(self) -> dict:
        with self.lock:
            rows = self.db.execute("SELECT status, COUNT(*) FROM vacancies GROUP BY status").fetchall()
        return dict(rows)

    # ---- чёрный список ----
    def bl_add(self, kind: str, value: str):
        assert kind in KINDS
        with self.lock:
            self.db.execute("INSERT OR IGNORE INTO blacklist VALUES (?,?,?)",
                            (kind, value.strip().lower() if kind != "employer_ids" else value.strip(),
                             dt.datetime.now().isoformat(timespec="seconds")))
            self.db.commit()

    def bl_remove(self, value: str) -> int:
        with self.lock:
            n = self.db.execute("DELETE FROM blacklist WHERE value=?", (value.strip().lower(),)).rowcount
            n += self.db.execute("DELETE FROM blacklist WHERE value=?", (value.strip(),)).rowcount
            self.db.commit()
        return n

    def bl_list(self) -> list[tuple[str, str]]:
        with self.lock:
            return self.db.execute("SELECT kind, value FROM blacklist ORDER BY kind, ts").fetchall()

    def blacklist(self, from_config: dict) -> Blacklist:
        bl = Blacklist()
        for k in KINDS:
            vals = from_config.get(k) or []
            getattr(bl, k).update(str(x).strip() if k in ("employer_ids", "vacancy_ids")
                                  else str(x).strip().lower() for x in vals)
        for kind, value in self.bl_list():
            getattr(bl, kind).add(value)
        return bl

    # ---- флаги (пауза и т.п.) ----
    def get_state(self, key: str, default: str = "") -> str:
        with self.lock:
            r = self.db.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
        return r[0] if r else default

    def set_state(self, key: str, value: str):
        with self.lock:
            self.db.execute("INSERT OR REPLACE INTO state VALUES (?,?)", (key, value))
            self.db.commit()
