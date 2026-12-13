"""セッションの時系列 (設計書 §6.7 の 4c)。hud-event が残したイベントから、何をどの順でしたかを組み立てる。"""

import hashlib
import re
import sqlite3
from contextlib import closing

import usage_db

KEEP_DAYS = 14
SESSIONS = 20
ITEMS = 300  # 1 つのセッションで画面に送る数。古いものから省く
TURNS = 100
JITTER = 1.0  # hook ごとにプロセスが別なので、ほぼ同時のイベントは時刻の順が入れ替わる
PUBLIC_ID = re.compile(r"[0-9a-f]{12}")

COLUMNS = ("session", "at", "event", "tool", "tool_use", "agent", "agent_type", "dur", "interrupted", "source", "repo")


def public_id(session: str) -> str:
    return hashlib.sha256(session.encode()).hexdigest()[:12]


def add(db: sqlite3.Connection, rows: list[tuple]) -> None:
    with db:
        db.executemany(f"INSERT OR IGNORE INTO events VALUES ({', '.join('?' * len(COLUMNS))})", rows)


def expire(db: sqlite3.Connection, now: float) -> None:
    with db:
        db.execute("DELETE FROM events WHERE at < ?", (now - KEEP_DAYS * 86400,))


def project_of(repos: set[str], last: str, shown: dict[str, str]) -> str | None:
    """セッションのプロジェクトの名前。一度でも見せない場所にいたら None。

    shown は、見せてよい登録済みのパスと名前。完全に一致するものだけにする。親のディレクトリで
    判定すると、その中にあった未登録のリポジトリを消した後に、親の名前で出てしまう。
    """
    return shown.get(last) if all(r in shown for r in repos) else None


def open_ro() -> sqlite3.Connection | None:
    path = usage_db.db_file()
    if not path.exists():
        return None
    return sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True, timeout=2)


def recent(shown: dict[str, str]) -> list[dict]:
    """最近のセッション (新しい順)。"""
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
        repos = {r[0]: {x for (x,) in db.execute("SELECT DISTINCT repo FROM events WHERE session = ?", (r[0],))} for r in rows}
    return [
        {
            "id": public_id(session), "project": project_of(repos[session], repo, shown) or "その他",
            "start": int(start), "end": int(end), "turns": turns, "tools": tools, "failed": failed,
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
    tools: dict[str, dict] = {}  # tool_use_id → ツール (終わったものも含む)
    agents: dict[str, dict] = {}  # 終わっていないサブエージェント
    homes: dict[str, dict] = {}  # サブエージェント → 始まった指示
    early_results: dict[str, dict] = {}  # 始まりより先に並んだ結果
    early_asks: list[dict] = []  # 始まりより先に並んだ許可の確認
    last = 0.0  # 直前のイベントの時刻
    paused = 0.0  # 最後の指示の、直前のイベントの時刻

    def current(at: float) -> dict:
        if not turns:
            turns.append({"start": at, "end": None, "status": "running", "items": []})
        return turns[-1]

    def drop(agent: str | None, at: float) -> None:
        """agent (None なら全部、"" なら親) の、結果の来ていないツールを閉じる。"""
        for t in tools.values():
            if t["end"] is None and (agent is None or t["agent"] == agent):
                t.update(status="none", end=max(at, t["start"]))

    def close_turn(at: float) -> None:
        if turns and turns[-1]["status"] == "running":
            turns[-1].update(status="none", end=max(at, turns[-1]["start"]))

    def close_all(at: float) -> None:
        drop(None, at)
        for item in agents.values():
            item.update(status="none", end=max(at, item["start"]))
        agents.clear()
        close_turn(at)

    def finish(item: dict, e: dict) -> None:
        status = "ok" if e["event"] == "PostToolUse" else "interrupted" if e["interrupted"] else "failed"
        if e["at"] < item["start"]:
            item["start"] = e["at"] - (e["dur"] or 0) / 1000
        total = e["at"] - item["start"]
        # duration_ms は許可を待った時間を含まないので、差が待ち時間になる
        dur = total if e["dur"] is None else min(e["dur"] / 1000, total)
        item.update(status=status, end=e["at"], dur=dur, wait=total - dur if item["asked"] else None)

    for e in events:
        at, event, agent = e["at"], e["event"], e["agent"] or ""
        if event == "SessionStart":
            # kill や電源オフの後の再開では、前の SessionEnd が無い。compact は作業の途中でも来る
            if e["source"] != "compact" and turns:
                if at - turns[-1]["start"] > JITTER:
                    close_all(last)
                else:  # 再開の直後の指示が、先に並んだ。その指示より前のものだけを閉じる
                    began = turns[-1]["start"]
                    for item in (*tools.values(), *agents.values()):
                        if item["end"] is None and item["start"] < began:
                            item.update(status="none", end=max(paused, item["start"]))
                    for a in [a for a, item in agents.items() if item["end"] is not None]:
                        del agents[a]
        elif event == "UserPromptSubmit":
            # Esc の中断には Stop が来ない。次の指示までの放置を含めないよう、最後に動いた時刻で閉じる
            paused = last
            drop("", last)
            close_turn(last)
            turns.append({"start": at, "end": None, "status": "running", "items": []})
        elif event in ("Stop", "StopFailure"):
            drop("", at)
            current(at).update(status="ok" if event == "Stop" else "failed", end=at)
        elif event == "PreToolUse":
            item = {"kind": "tool", "name": e["tool"], "agent": agent, "start": at, "end": None, "dur": None,
                    "wait": None, "asked": False, "status": "running"}
            tools[e["tool_use"]] = item
            turn = homes.get(agent) or current(at)
            turn["items"].append(item)
            if not agent and turn["end"] is not None and at - turn["end"] > 0:
                turn.update(status="running", end=None)  # Stop hook が差し戻して、続きをしている
            for ask in early_asks:
                if (ask["tool"], ask["agent"] or "") == (e["tool"], agent) and at - ask["at"] <= JITTER:
                    item.update(asked=True, status="permission")
                    early_asks.remove(ask)
                    break
            if result := early_results.pop(e["tool_use"], None):
                finish(item, result)
        elif event == "PermissionRequest":
            # tool_use_id が付かないので、同じ名前で最後に始まったものに結びつける
            for t in reversed(tools.values()):
                if t["end"] is None and t["name"] == e["tool"] and t["agent"] == agent and not t["asked"]:
                    t.update(asked=True, status="permission")
                    break
            else:
                early_asks.append(e)
        elif event in ("PostToolUse", "PostToolUseFailure"):
            if item := tools.get(e["tool_use"]):
                finish(item, e)
            else:
                early_results[e["tool_use"]] = e
        elif event == "SubagentStart":
            item = {"kind": "agent", "name": e["agent_type"], "agent": agent, "start": at, "end": None, "status": "running"}
            agents[agent] = item
            homes[agent] = current(at)
            homes[agent]["items"].append(item)
        elif event == "SubagentStop":
            drop(agent, at)
            if item := agents.pop(agent, None):
                item.update(status="ok", end=at)
        elif event == "SessionEnd":
            close_all(last)  # 中断してから終了するまでの放置を含めない
        last = at

    if not alive:  # kill や電源オフでは SessionEnd が来ない
        close_all(last)
    return turns


def public(events: list[dict], project: str | None, alive: bool) -> dict:
    """画面に送る形。見せないプロジェクトでは、ツールとサブエージェントの名前を出さない。"""
    turns, left = [], ITEMS
    built = build(events, alive)
    for t in reversed(built[-TURNS:]):
        if t["items"] and not left:
            break  # これより古い指示は、まるごと省く
        items = t["items"][-left:] if left else []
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
        turns.append({"start": round(t["start"], 2), "end": t["end"] and round(t["end"], 2), "status": t["status"],
                      "items": shown, "omitted": len(t["items"]) - len(items)})
    return {"project": project or "その他", "turns": turns, "omitted": len(built) - len(turns)}
