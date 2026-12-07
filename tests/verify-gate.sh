#!/usr/bin/env bash
# hooks/verify-gate のテスト (設計書 §5 の Phase 3 の完了条件を、作り物のリポジトリで確かめる)
#   bash tests/verify-gate.sh     (jq、git、just が PATH に要る)
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
GATE="$HERE/hooks/verify-gate"
W=$(mktemp -d)
trap 'rm -rf "$W"' EXIT

export XDG_STATE_HOME="$W/state" HOME="$W/home"
mkdir -p "$HOME" "$W/bin"
# Discord への送信は差し替えて、送った内容をファイルに残す
printf '#!/bin/sh\ncat >> %s/sent\n' "$W" >"$W/bin/agent-devkit-discord-send"
chmod +x "$W/bin/agent-devkit-discord-send"
export PATH="$W/bin:$PATH"
git config --global user.email t@example.invalid 2>/dev/null || true
export GIT_AUTHOR_NAME=t GIT_AUTHOR_EMAIL=t@example.invalid GIT_COMMITTER_NAME=t GIT_COMMITTER_EMAIL=t@example.invalid

pass=0
fail=0
check() { # check <説明> <期待: block|pass|message> <実際の出力>
  local got=pass
  if jq -e '.decision == "block"' <<<"$3" >/dev/null 2>&1; then got=block
  elif jq -e '.systemMessage' <<<"$3" >/dev/null 2>&1; then got=message
  elif [[ -n $3 ]]; then got="unexpected: $3"; fi
  if [[ $got == "$2" ]]; then pass=$((pass + 1)); echo "ok   $1"
  else fail=$((fail + 1)); echo "NG   $1 (期待 $2、実際 $got)"; fi
}
run() { # run <repo> [stop_hook_active] [session]
  jq -n --arg c "$1" --argjson a "${2:-false}" --arg s "${3:-s1}" \
    '{cwd: $c, session_id: $s, hook_event_name: "Stop", stop_hook_active: $a}' |
    bash -o errexit -o nounset -o pipefail "$GATE" # writeShellApplication と同じ前置きで動かす
}
logfile() { ls "$XDG_STATE_HOME"/agent-devkit/verify/*.jsonl | head -n1; }
lines() { cat "$XDG_STATE_HOME"/agent-devkit/verify/*.jsonl 2>/dev/null | wc -l; }

# justfile の無いリポジトリ
R0="$W/nojust"; mkdir -p "$R0"; git -C "$R0" init -q
check "justfile が無ければ何もしない" pass "$(run "$R0")"
printf 'build:\n\tfalse\n' >"$R0/justfile"
check "verify のレシピが無ければ何もしない" pass "$(run "$R0")"
printf 'verify:\n\tfalse\n' >"$W/justfile"
rm "$R0/justfile"
check "親のディレクトリの justfile は見ない" pass "$(run "$R0")"
rm "$W/justfile"
printf 'verify:\n\ttrue\n\nbroken syntax ((\n' >"$R0/justfile"
check "構文の壊れた justfile は block" block "$(run "$R0")"
rm "$R0/justfile"; rm -rf "$XDG_STATE_HOME"
[[ $(lines) -eq 0 ]] && check "justfile が無ければ記録もしない" pass "" || check "justfile が無ければ記録もしない" pass "x"

# verify = value.txt が ok であること
R="$W/proj"; mkdir -p "$R/sub"; git -C "$R" init -q
printf 'verify:\n\tgrep -qx ok sub/value.txt\n' >"$R/justfile"
echo ok >"$R/sub/value.txt"
git -C "$R" add -A && git -C "$R" commit -qm init

idx_before=$(sha256sum "$R/.git/index")
check "通る状態では止まれる" pass "$(run "$R")"
n=$(lines)
check "同じ内容なら省く" pass "$(run "$R")"
[[ $(lines) -eq $n ]] && check "省いたときは記録しない" pass "" || check "省いたときは記録しない" pass "x"

echo broken >"$R/sub/value.txt"
check "壊すと block" block "$(run "$R")"
check "2 回目の失敗でも block (stop_hook_active)" block "$(run "$R" true)"
git -C "$R" commit -qam broken
check "壊してコミットしても block" block "$(run "$R" true)"

echo ok >"$R/sub/value.txt"
check "直すと通る" pass "$(run "$R")"
tail -n1 "$(ls "$XDG_STATE_HOME"/agent-devkit/verify/*.jsonl)" | jq -e '.ok and .skipped and .consecutive_fails == 0' >/dev/null &&
  check "通った内容に戻ると連続失敗を数え直す" pass "" || check "通った内容に戻ると連続失敗を数え直す" pass "x"
echo broken >"$R/sub/value.txt"
check "通った後に同じファイルをもう一度壊すと block" block "$(run "$R")"
echo ok >"$R/sub/value.txt"
check "戻すと通る (追跡していないファイルを足す前)" pass "$(run "$R")"
echo broken >"$R/sub/new.txt"
printf 'verify:\n\tgrep -qx ok sub/value.txt\n\t! test -e sub/new.txt\n' >"$R/justfile"
check "追跡していないファイルの変化も検出する" block "$(run "$R")"
rm "$R/sub/new.txt"; printf 'verify:\n\tgrep -qx ok sub/value.txt\n' >"$R/justfile"
check "片付けると通る" pass "$(run "$R")"

before=$(lines)
echo broken >"$R/sub/value.txt"
for i in 1 2 3 4; do check "${i} 回目は block" block "$(run "$R" true s2)"; done
check "5 回続けて失敗すると止まれる" message "$(run "$R" true s2)"
grep -q '5 回続けて失敗' "$W/sent" 2>/dev/null && check "Discord に送る" pass "" || check "Discord に送る" pass "x"
grep -q 'grep' "$W/sent" && check "Discord に verify の出力を送らない" pass "x" || check "Discord に verify の出力を送らない" pass ""
check "諦めた後の失敗はまた block する" block "$(run "$R" true s2)"
check "別のセッションの失敗は数えない" block "$(run "$R" true s3)"
[[ $(lines) -eq $((before + 7)) ]] && check "実行するたびに 1 行足す" pass "" || check "実行するたびに 1 行足す" pass "x"
jq -r 'select(.session == "s3") | .consecutive_fails' "$(logfile)" | grep -qx 1 && check "別のセッションは 1 回目から" pass "" || check "別のセッションは 1 回目から" pass "x"
jq -e 'has("tree") and has("ok") and has("consecutive_fails") and has("session")' \
  <"$(ls "$XDG_STATE_HOME"/agent-devkit/verify/*.jsonl)" >/dev/null && check "記録の項目" pass "" || check "記録の項目" pass "x"
git -C "$R" checkout -q -- sub/value.txt 2>/dev/null || true
git -C "$R" reset -q --soft HEAD 2>/dev/null
[[ -z $(git -C "$R" status --porcelain) ]] && check "作業ツリーを変えない" pass "" || check "作業ツリーを変えない" pass "x"

# 壊れた行が混ざっても、上限と省略が働く
echo ok >"$R/sub/value.txt"; git -C "$R" commit -qam fix
idx_before=$(sha256sum "$R/.git/index")
run "$R" >/dev/null
[[ $(sha256sum "$R/.git/index") == "$idx_before" ]] && check "実際の index のファイルを変えない" pass "" || check "実際の index のファイルを変えない" pass "x"
printf '{"session":"s4","ok":fal' >>"$(logfile)"
echo broken >"$R/sub/value.txt"
for i in 1 2 3 4; do run "$R" true s4 >/dev/null; done
check "壊れた行があっても 5 回目で止まれる" message "$(run "$R" true s4)"
echo ok >"$R/sub/value.txt"
check "壊れた行があっても同じ内容なら省く" pass "$(run "$R" false s4)"

# index がまだ無いリポジトリ
rm -rf "$XDG_STATE_HOME"
R2="$W/fresh"; mkdir -p "$R2"; git -C "$R2" init -q
printf 'verify:\n\ttrue\n' >"$R2/justfile"
check "index の無いリポジトリでも通る" pass "$(run "$R2")"
jq -e '.tree != ""' "$(logfile)" >/dev/null && check "index の無いリポジトリでも木のハッシュを取れる" pass "" || check "index の無いリポジトリでも木のハッシュを取れる" pass "x"
n=$(lines)
run "$R2" >/dev/null
[[ $(lines) -eq $n ]] && check "index の無いリポジトリでも省ける" pass "" || check "index の無いリポジトリでも省ける" pass "x"

# git worktree で作った作業ツリー
git -C "$R" worktree add -q "$W/wt" -b wt 2>/dev/null
echo broken >"$W/wt/sub/value.txt"
check "worktree でも block" block "$(run "$W/wt")"
echo ok >"$W/wt/sub/value.txt"
check "worktree で直すと通る" pass "$(run "$W/wt")"

# タイムアウト
R3="$W/slow"; mkdir -p "$R3"; git -C "$R3" init -q
printf 'verify:\n\tsleep 30\n' >"$R3/justfile"
out=$(AGENT_DEVKIT_VERIFY_TIMEOUT=1 run "$R3")
check "タイムアウトは block" block "$out"
jq -r .reason <<<"$out" | grep -q '秒で終わりませんでした' && check "タイムアウトの理由" pass "" || check "タイムアウトの理由" pass "x"

echo "--- ${pass} ok, ${fail} NG"
((fail == 0))
