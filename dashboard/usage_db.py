"""トークン量とコストの集計 (設計書 §6.2、§6.7)。受け口 (ingest.py) が書き、画面 (server.py) が読む。"""

import datetime
import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path

KINDS = ("input", "output", "cacheRead", "cacheCreation", "cost")
DAYS = 30
GAP_MIN = 120  # これより短い途切れは出さない
STALE = 120  # 受け口の印がこれより古ければ、止まっているとみなす

SCHEMA = """
CREATE TABLE IF NOT EXISTS usage (
  day TEXT, session TEXT, repo TEXT, model TEXT, source TEXT, kind TEXT, value REAL NOT NULL,
  PRIMARY KEY (day, session, repo, model, source, kind)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS usage_unknown ON usage (session) WHERE repo = '';
CREATE TABLE IF NOT EXISTS seen (hash TEXT PRIMARY KEY, at REAL NOT NULL) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS events (
  session TEXT, at REAL, event TEXT, tool TEXT, tool_use TEXT, agent TEXT, agent_type TEXT,
  dur REAL, interrupted INTEGER, source TEXT, repo TEXT,
  PRIMARY KEY (session, at, event, tool_use, agent)
) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS events_at ON events (at);
CREATE TABLE IF NOT EXISTS uptime (id INTEGER PRIMARY KEY, start REAL, end REAL, boot REAL);
"""
ADD = """INSERT INTO usage VALUES (?, ?, ?, ?, ?, ?, ?)
  ON CONFLICT DO UPDATE SET value = value + excluded.value"""


def db_file() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state"
    return Path(base) / "agent-devkit" / "dashboard" / "usage.db"


def open_rw() -> sqlite3.Connection:
    path = db_file()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    db = sqlite3.connect(path, timeout=5)
    path.chmod(0o600)
    db.execute("PRAGMA journal_mode = WAL")
    db.executescript(SCHEMA)
    return db


def add(db: sqlite3.Connection, digest: str, rows: list[tuple], repos: dict[str, str], now: float) -> bool:
    """1 回の送信を足す。同じ中身の再送 (応答が届かなかったとき) は足さない。"""
    with db:
        if db.execute("INSERT OR IGNORE INTO seen VALUES (?, ?)", (digest, now)).rowcount == 0:
            return False
        db.execute("DELETE FROM seen WHERE at < ?", (now - 86400,))
        db.executemany(ADD, [(d, s, repos.get(s, ""), m, src, k, v) for d, s, m, src, k, v in rows])
    return True


def unknown_sessions(db: sqlite3.Connection) -> list[str]:
    return [r[0] for r in db.execute("SELECT DISTINCT session FROM usage WHERE repo = ''")]


def resolve(db: sqlite3.Connection, session: str, repo: str) -> None:
    """hook より先に着いた分を、後からプロジェクトに結びつける。"""
    with db:
        rows = db.execute(
            "SELECT day, session, ?, model, source, kind, value FROM usage WHERE session = ? AND repo = ''",
            (repo, session)).fetchall()
        db.executemany(ADD, rows)
        db.execute("DELETE FROM usage WHERE session = ? AND repo = ''", (session,))


def find_gaps(spans: list[tuple], now: float) -> list[dict]:
    """受け口が止まっていた時間帯。dev ホストの電源が切れていた間は除く。"""
    gaps = []
    for (_, end, _), (start, _, boot) in zip(spans, spans[1:]):
        begin = max(end, boot)
        if start - begin > GAP_MIN:
            gaps.append({"start": int(begin), "end": int(start)})
    if spans and now - spans[-1][1] > STALE:
        gaps.append({"start": int(spans[-1][1]), "end": None})
    return gaps


def report(name_of, now: float | None = None) -> dict | None:
    """画面に出す集計。name_of は repo のパスから、見せてよい名前を返す。記録がまだ無ければ None。"""
    now = time.time() if now is None else now
    path = db_file()
    if not path.exists():
        return None
    today = datetime.date.fromtimestamp(now)

    def since(days: int) -> str:
        return (today - datetime.timedelta(days=days - 1)).isoformat()

    with closing(sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=2)) as db:
        rows = db.execute(
            "SELECT day, repo, model, source, kind, SUM(value) FROM usage WHERE day >= ? GROUP BY 1, 2, 3, 4, 5",
            (since(DAYS),)).fetchall()
        spans = db.execute(
            "SELECT start, end, boot FROM uptime WHERE end > ? ORDER BY id", (now - DAYS * 86400,)).fetchall()
    names = {repo: name_of(repo) for repo in {r[1] for r in rows}}

    def total(selected) -> dict:
        out = dict.fromkeys(KINDS, 0)
        for r in selected:
            if r[4] in out:
                out[r[4]] += r[5]
        return {k: round(v, 6) if k == "cost" else int(v) for k, v in out.items()}

    def breakdown(selected, key) -> list[dict]:
        groups: dict[str, list] = {}
        for r in selected:
            groups.setdefault(key(r), []).append(r)
        found = [{"name": name, **total(rs)} for name, rs in groups.items()]
        return sorted(found, key=lambda g: (-g["cost"], g["name"]))

    periods = {}
    for days in (1, 7, DAYS):
        selected = [r for r in rows if r[0] >= since(days)]
        periods[str(days)] = {
            **total(selected),
            "projects": breakdown(selected, lambda r: names[r[1]]),
            "models": breakdown(selected, lambda r: r[2]),
            "sources": breakdown(selected, lambda r: r[3]),
        }
    by_day = {d["name"]: d for d in breakdown(rows, lambda r: r[0])}
    dates = [(today - datetime.timedelta(days=i)).isoformat() for i in range(13, -1, -1)]
    return {
        "periods": periods,
        "days": [{**total([]), **by_day.get(d, {}), "name": d} for d in dates],
        "gaps": find_gaps(spans, now)[-5:],
    }
