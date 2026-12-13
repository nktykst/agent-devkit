"""セッションの時系列 (設計書 §6.7 の 4c)。hud-event が残したイベントから、何をどの順でしたかを組み立てる。"""

import hashlib
import re
import sqlite3
from contextlib import closing

import usage_db

KEEP_DAYS = 14
SESSIONS = 20
ITEMS = 300  # 1 つのセッションで画面に送る数。古いものから省く
PUBLIC_ID = re.compile(r"[0-9a-f]{12}")

COLUMNS = ("session", "at", "event", "tool", "tool_use", "agent", "agent_type", "dur", "interrupted", "repo")


def public_id(session: str) -> str:
    return hashlib.sha256(session.encode()).hexdigest()[:12]


def add(db: sqlite3.Connection, rows: list[tuple], now: float) -> None:
    with db:
        db.executemany(f"INSERT OR IGNORE INTO events VALUES ({', '.join('?' * len(COLUMNS))})", rows)
        db.execute("DELETE FROM events WHERE at < ?", (now - KEEP_DAYS * 86400,))


def open_ro() -> sqlite3.Connection | None:
    path = usage_db.db_file()
    if not path.exists():
        return None
    return sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=2)


def recent(name_of, alive: set[str]) -> list[dict]:
    """最近のセッション (新しい順)。alive は、今動いているものの公開用の ID。"""
    db = open_ro()
    if db is None:
        return []
    with closing(db):
        rows = db.execute(
            """SELECT session, MIN(at), MAX(at), SUM(event = 'UserPromptSubmit'),
                 SUM(event IN ('PostToolUse', 'PostToolUseFailure')), SUM(event = 'PostToolUseFailure'),
                 (SELECT repo FROM events e WHERE e.session = events.session ORDER BY at DESC LIMIT 1)
               FROM events GROUP BY session HAVING SUM(event = 'UserPromptSubmit') > 0
               ORDER BY MAX(at) DESC LIMIT ?""", (SESSIONS,)).fetchall()
    return [
        {
            "id": public_id(session), "project": name_of(repo) or "その他", "start": int(start), "end": int(end),
            "turns": turns, "tools": tools, "failed": failed, "alive": public_id(session) in alive,
        }
        for session, start, end, turns, tools, failed, repo in rows
    ]


def load(wanted: str) -> list[dict] | None:
    db = open_ro()
    if db is None:
        return None
    with closing(db):
        for (session,) in db.execute("SELECT DISTINCT session FROM events").fetchall():
            if public_id(session) == wanted:
                rows = db.execute("SELECT * FROM events WHERE session = ? ORDER BY at", (session,)).fetchall()
                return [dict(zip(COLUMNS, r)) for r in rows]
    return None


def build(events: list[dict], alive: bool) -> list[dict]:
    """イベントを、指示ごと (UserPromptSubmit から Stop まで) に分けて並べる。

    tool の status: ok、failed、interrupted、running、permission (許可待ち)、
    none (結果が来なかった: 拒否、中断、kill)
    """
    turns: list[dict] = []
    tools: dict[str, dict] = {}  # 終わっていないツール
    agents: dict[str, dict] = {}  # 終わっていないサブエージェント

    def turn(at: float) -> dict:
        if not turns:
            turns.append({"start": at, "end": None, "status": "running", "items": []})
        return turns[-1]

    def drop(agent: str | None, at: float) -> None:
        """agent (None なら全部、"" なら親) の、結果の来なかったツールを閉じる。"""
        for key, t in list(tools.items()):
            if agent is None or t["agent"] == agent:
                t.update(status="none", end=at)
                del tools[key]

    for e in events:
        at, event, agent = e["at"], e["event"], e["agent"] or ""
        if event == "UserPromptSubmit":
            drop("", at)
            if turns and turns[-1]["status"] == "running":
                turns[-1].update(status="none", end=at)
            turns.append({"start": at, "end": None, "status": "running", "items": []})
        elif event in ("Stop", "StopFailure"):
            drop("", at)
            turn(at).update(status="ok" if event == "Stop" else "failed", end=at)
        elif event == "PreToolUse":
            item = {"kind": "tool", "name": e["tool"], "agent": agent, "start": at, "end": None, "dur": None,
                    "wait": None, "asked": False, "status": "running"}
            tools[e["tool_use"]] = item
            turn(at)["items"].append(item)
        elif event == "PermissionRequest":
            # tool_use_id が付かないので、同じ名前で最後に始まったものに結びつける
            for t in reversed(tools.values()):
                if t["name"] == e["tool"] and t["agent"] == agent and not t["asked"]:
                    t.update(asked=True, status="permission")
                    break
        elif event in ("PostToolUse", "PostToolUseFailure"):
            item = tools.pop(e["tool_use"], None)
            if item is None:
                continue  # 始まりが記録の外
            status = "ok" if event == "PostToolUse" else "interrupted" if e["interrupted"] else "failed"
            total = max(0.0, at - item["start"])
            # duration_ms は許可を待った時間を含まないので、差が待ち時間になる
            dur = total if e["dur"] is None else min(e["dur"] / 1000, total)
            item.update(status=status, end=at, dur=dur, wait=total - dur if item["asked"] else None)
        elif event == "SubagentStart":
            item = {"kind": "agent", "name": e["agent_type"], "agent": agent, "start": at, "end": None, "status": "running"}
            agents[agent] = item
            turn(at)["items"].append(item)
        elif event == "SubagentStop":
            drop(agent, at)
            if item := agents.pop(agent, None):
                item.update(status="ok", end=at)
        elif event == "SessionEnd":
            drop(None, at)
            for item in agents.values():
                item.update(status="none", end=at)
            agents.clear()
            if turns and turns[-1]["status"] == "running":
                turns[-1].update(status="none", end=at)

    if not alive and events:  # kill や電源オフでは SessionEnd が来ない
        last = events[-1]["at"]
        for item in [*tools.values(), *agents.values(), *(t for t in turns if t["status"] == "running")]:
            item.update(status="none", end=last)
    return turns


def public(events: list[dict], project: str | None, alive: bool) -> dict:
    """画面に送る形。見せないプロジェクトでは、ツールとサブエージェントの名前を出さない。"""
    turns, left, omitted = [], ITEMS, 0
    for t in reversed(build(events, alive)):
        items = t["items"][-left:] if left else []
        omitted += len(t["items"]) - len(items)
        left -= len(items)
        ids = {a: n for n, a in enumerate(dict.fromkeys(i["agent"] for i in t["items"] if i["agent"]), 1)}
        shown = [
            {
                "kind": i["kind"], "name": i["name"] if project else None, "agent": ids.get(i["agent"], 0),
                "start": round(i["start"], 2), "end": i["end"] and round(i["end"], 2), "status": i["status"],
                "dur": None if i.get("dur") is None else round(i["dur"], 2),
                "wait": None if i.get("wait") is None else round(i["wait"], 2),
            }
            for i in items
        ]
        # サブエージェントのしたことは、そのサブエージェントのすぐ下に並べる
        first = {n: min(i["start"] for i in shown if i["agent"] == n) for n in {i["agent"] for i in shown}}
        shown.sort(key=lambda i: (first[i["agent"]] if i["agent"] else i["start"], i["agent"], i["kind"] != "agent", i["start"]))
        turns.append({"start": round(t["start"], 2), "end": t["end"] and round(t["end"], 2), "status": t["status"], "items": shown})
    return {"project": project or "その他", "turns": turns, "omitted": omitted}
