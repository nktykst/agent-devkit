"""ダッシュボードに出すデータを集める (設計書 §6.2)。読むだけで、どこにも書かない。

画面は tailnet の全端末から見えるので、返すのは表示に要る項目だけにする (§6.5)。
"""

import asyncio
import hashlib
import json
import os
import signal
import time
import tomllib
from pathlib import Path

OTHER = "その他"  # リストに無いプロジェクトのセッションをまとめる名前 (§6.4)
VERIFY_HISTORY = 20
GITHUB_LIMIT = 50


class CollectError(Exception):
    """集められなかった。「0 件」と区別するために使う。"""


def config_file() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config"
    return Path(base) / "agent-devkit" / "projects.toml"


def verify_dir() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state"
    return Path(base) / "agent-devkit" / "verify"


def usage_file() -> Path:
    # hooks/hud-event と bin/statusline の置き場所と同じ決め方
    base = os.environ.get("XDG_RUNTIME_DIR") or ""
    if not base or not Path(base).is_dir():
        base = f"/tmp/agent-devkit-{os.getuid()}"
    return Path(base) / "agent-devkit" / "usage.json"


async def run(*cmd: str, cwd: str | None = None, timeout: float = 20) -> str:
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=cwd,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True,  # 時間切れのとき、孫プロセスまで止める
        )
    except OSError as e:
        raise CollectError(f"{cmd[0]}: {e.strerror}") from e
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except BaseException as e:
        # 時間切れでも、サーバーの終了による中断でも、子プロセスを残さない
        if proc.returncode is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await proc.wait()
        if isinstance(e, TimeoutError):
            raise CollectError(f"{cmd[0]}: 時間切れ") from e
        raise
    if proc.returncode != 0:
        raise CollectError(f"{cmd[0]}: exit {proc.returncode}")
    return out.decode("utf-8", "replace")


async def git(root: str, *args: str) -> str:
    # 作業中のエージェントの git とぶつからないよう、index の lock を取らない
    return await run("git", "--no-optional-locks", "-C", root, *args)


def load_projects() -> list[dict]:
    """projects.toml の [[project]]。

    `dashboard = false` のものも hidden を付けて返す。捨てると、その中のセッションが
    登録済みの親ディレクトリのものに見えてしまう。true 以外の値は、出さないほうに倒す。
    """
    try:
        conf = tomllib.loads(config_file().read_text())
    except FileNotFoundError:
        return []
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as e:
        raise CollectError("projects.toml を読めません") from e
    entries = conf.get("project", [])
    if not isinstance(entries, list):
        raise CollectError("projects.toml の project の形が違います")
    found = []
    for p in entries:
        if not isinstance(p, dict):
            continue
        path = p.get("path")
        if not isinstance(path, str) or not path:
            continue
        root = os.path.realpath(os.path.expanduser(path))
        name = str(p.get("name") or os.path.basename(root))
        found.append({"name": name, "path": root, "hidden": p.get("dashboard", True) is not True})
    return found


def parse_worktrees(text: str) -> list[dict]:
    """`git worktree list --porcelain -z` の出力。消えたものと bare は除く。"""
    found = []
    for block in text.split("\0\0"):
        item: dict = {}
        for line in block.split("\0"):
            key, _, value = line.partition(" ")
            if key:
                item[key] = value
        if "worktree" not in item or "bare" in item or "prunable" in item:
            continue
        branch = item.get("branch", "").removeprefix("refs/heads/")
        found.append(
            {
                "path": os.path.realpath(item["worktree"]),
                "branch": branch or f"({item.get('HEAD', '')[:7]})",
            }
        )
    return found


def read_verify(root: str) -> list[dict] | None:
    """verify のゲートの記録 (新しい順)。書きかけなどで壊れた行は飛ばす。読めなければ None。"""
    name = hashlib.sha256(root.encode()).hexdigest()[:16]
    try:
        lines = (verify_dir() / f"{name}.jsonl").read_text(errors="replace").split("\n")
    except FileNotFoundError:
        return []
    except OSError:
        return None
    found: list[dict] = []
    for line in reversed(lines):
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if not isinstance(r, dict):
            continue
        # 記録は worktree のパスごとなので、別のブランチのときの結果も混ざる。branch で見分ける
        keys = ("time", "branch", "ok", "consecutive_fails", "duration_s", "skipped", "gave_up")
        found.append({k: r.get(k) for k in keys})
        if len(found) == VERIFY_HISTORY:
            break
    return found


async def preview_info(root: str) -> dict | None:
    """agent-devkit-preview が残した記録。URL と、アプリが動いているか。"""
    base = os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state"
    file = Path(base) / "agent-devkit" / "preview" / f"{hashlib.sha256(root.encode()).hexdigest()[:12]}.json"
    try:
        p = json.loads(file.read_text())
        url, ports = str(p["url"]), (int(p["port"]), int(p["app_port"]))
    except (OSError, ValueError, KeyError, TypeError):
        return None
    for port in ports:  # 中継とアプリの両方
        try:
            _, writer = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", port), 1)
            writer.close()
        except (OSError, TimeoutError, OverflowError):
            return {"url": url, "running": False}
    return {"url": url, "running": True}


async def worktree_info(wt: dict) -> dict:
    try:
        dirty = (await git(wt["path"], "status", "--porcelain")).count("\n")
    except CollectError:
        dirty = None  # 1 つの失敗で、ほかの worktree まで消さない
    return {**wt, "dirty": dirty, "verify": read_verify(wt["path"]), "preview": await preview_info(wt["path"])}


async def project_info(project: dict) -> dict:
    """ローカルの git からわかること。path は内部用で、画面には送らない。"""
    info = {**project, "git": True, "worktrees": [], "commits": [], "error": None}
    if not os.path.isdir(project["path"]):
        info["error"] = "ディレクトリがありません"
        return info
    # git で管理していないディレクトリも登録できる (チャンネルだけ使うものなど)。失敗とは分ける
    if not any((Path(d) / ".git").exists() for d in (project["path"], *Path(project["path"]).parents)):
        info["git"] = False
        return info
    try:
        listed = parse_worktrees(await git(project["path"], "worktree", "list", "--porcelain", "-z"))
        info["worktrees"] = list(await asyncio.gather(*(worktree_info(w) for w in listed)))
    except CollectError:
        info["error"] = "git の情報を取れません"
        return info
    try:
        log = await git(project["path"], "log", "-5", "-z", "--no-show-signature",
                        "--format=%h%x1f%ct%x1f%s")
    except CollectError:
        return info  # まだ commit が無い
    for line in log.split("\0"):
        parts = line.split("\x1f", 2)
        if len(parts) == 3 and parts[1].isdecimal():
            info["commits"].append({"sha": parts[0], "at": int(parts[1]), "subject": parts[2]})
    return info


def check_state(rollup: list[dict] | None) -> str | None:
    """PR の statusCheckRollup を 1 つにまとめる。失敗 > 実行中 > 成功。"""
    if not rollup:
        return None
    states = set()
    for c in rollup:
        # CheckRun は status と conclusion、StatusContext は state を持つ
        if "state" in c:
            value = c["state"]
        else:
            value = c.get("conclusion") if c.get("status") == "COMPLETED" else "PENDING"
        if value in ("SUCCESS", "NEUTRAL", "SKIPPED"):
            states.add("ok")
        elif value in ("PENDING", "EXPECTED"):
            states.add("running")
        else:
            states.add("failed")
    return next(s for s in ("failed", "running", "ok") if s in states)


def branch_ci(runs: list[dict], branch: str) -> dict | None:
    """最新の commit の run を、workflow ごとに最新の 1 つにして、1 つにまとめる。"""
    # --branch は head の名前で絞るので、fork の同じ名前のブランチからの PR も混ざる
    runs = [r for r in runs if r["event"] not in ("pull_request", "pull_request_target")]
    latest: dict[str, dict] = {}
    for r in runs:  # 新しい順
        if r["headSha"] == runs[0]["headSha"]:
            latest.setdefault(r["workflowName"], r)
    for state in ("failed", "running", "ok"):
        for r in latest.values():
            if run_state(r) == state:
                return {"state": state, "url": r["url"], "branch": branch}
    return None


def run_state(r: dict) -> str:
    if r.get("status") != "completed":
        return "running"
    return "ok" if r.get("conclusion") in ("success", "neutral", "skipped") else "failed"


async def github_info(root: str) -> dict | None:
    """開いている Issue と PR、既定のブランチの CI。GitHub の remote が無ければ None。"""
    remotes = await git(root, "remote", "-v")
    if "github.com" not in remotes:
        return None

    async def gh(*args: str):
        out = await run("gh", *args, cwd=root, timeout=30)
        try:
            return json.loads(out)
        except ValueError as e:
            raise CollectError("gh の出力を読めません") from e

    repo = await gh("repo", "view", "--json", "defaultBranchRef,hasIssuesEnabled")
    branch = (repo.get("defaultBranchRef") or {}).get("name") or "main"

    async def issues():
        if not repo.get("hasIssuesEnabled"):
            return None
        return await gh("issue", "list", "--limit", str(GITHUB_LIMIT + 1), "--json", "number,title,url")

    issue_list, prs, runs = await asyncio.gather(
        issues(),
        gh("pr", "list", "--limit", str(GITHUB_LIMIT + 1), "--json",
           "number,title,url,isDraft,headRefName,statusCheckRollup"),
        gh("run", "list", "--branch", branch, "--limit", "20", "--json",
           "status,conclusion,url,workflowName,headSha,event"),
    )
    return {
        # 上限より 1 件多く頼み、超えたかどうかを画面で「50+」と示す
        "issues": None if issue_list is None else issue_list[:GITHUB_LIMIT],
        "more_issues": len(issue_list or []) > GITHUB_LIMIT,
        "more_prs": len(prs) > GITHUB_LIMIT,
        "prs": [
            {
                "number": p["number"],
                "title": p["title"],
                "url": p["url"],
                "draft": p["isDraft"],
                "branch": p["headRefName"],
                "ci": check_state(p.get("statusCheckRollup")),
            }
            for p in prs[:GITHUB_LIMIT]
        ],
        "ci": branch_ci(runs, branch),
        "at": int(time.time()),
    }


def locate(cwd: str, projects: list[dict]) -> str | None:
    """cwd のプロジェクトの名前。リストに無いものと、出さないもの (hidden) は None。"""
    best = None
    real = os.path.realpath(cwd)
    for p in projects:
        for root in [p["path"], *(w["path"] for w in p.get("worktrees", []))]:
            if real == root or real.startswith(root.rstrip("/") + "/"):
                if best is None or len(root) > len(best[1]):
                    best = (p, root)
    if best is None or best[0].get("hidden"):
        return None
    # 登録したディレクトリの中に、リストに無い別のリポジトリがあれば、その名前やブランチを出さない
    for d in (Path(real), *Path(real).parents):
        if str(d) == best[1]:
            break
        if (d / ".git").exists():
            return None
    return best[0]["name"]


async def agents(projects: list[dict]) -> list[dict]:
    """セッションの一覧。状態の決め方 (§6.3) は agent-devkit-hud に任せ、二重に持たない。"""
    out = await run("agent-devkit-hud", "json")
    try:
        sessions = json.loads(out)
    except ValueError as e:
        raise CollectError("agent-devkit-hud の出力を読めません") from e
    found = []
    for s in sessions:
        place = locate(s.get("cwd") or "/", projects)
        active = s.get("view") in ("working", "stalled", "permission")
        found.append(
            {
                "id": hashlib.sha256(str(s.get("session_id")).encode()).hexdigest()[:12],
                "project": place or OTHER,
                "branch": (s.get("branch") or "") if place else "",
                "view": s.get("view"),
                "tool": s.get("tool") if place and active else None,  # MCP のツール名には案件の名前が入りうる
                "subagents": len(s.get("subagents") or []),
                "model": s.get("model") or None,
                "effort": s.get("effort") or None,
                "at": s.get("at"),
            }
        )
    order = {"permission": 0, "stalled": 1, "working": 2, "idle": 3}
    found.sort(key=lambda a: (order.get(a["view"], 9), a["project"] == OTHER, a["project"], a["branch"], a["id"]))
    return found


def usage(now: float | None = None) -> dict:
    """プランの使用率。値が無い窓と、リセットを過ぎた窓は None (不明)。"""
    now = time.time() if now is None else now
    try:
        raw = json.loads(usage_file().read_text())
    except (OSError, ValueError):
        raw = {}
    if not isinstance(raw, dict):
        raw = {}

    def window(name: str) -> dict | None:
        w = raw.get(name)
        if not isinstance(w, dict):
            return None
        used, resets = w.get("used_percentage"), w.get("resets_at")
        if not isinstance(used, (int, float)) or not isinstance(resets, (int, float)) or resets <= now:
            return None
        return {"used": int(used), "resets_at": int(resets)}

    return {"five_hour": window("five_hour"), "seven_day": window("seven_day"), "at": raw.get("at")}


def public_project(info: dict, gh: dict | None) -> dict:
    """画面に送る形。ホームの絶対パスは出さず、worktree はディレクトリの名前だけにする。"""
    return {
        "name": info["name"],
        "git": info["git"],
        "error": info["error"],
        "commits": info["commits"],
        "worktrees": [
            {
                "name": os.path.basename(w["path"]),
                "branch": w["branch"],
                "dirty": w["dirty"],
                "verify": w["verify"],
                "preview": w["preview"],
            }
            for w in info["worktrees"]
        ],
        "github": gh,
    }
