#!/usr/bin/env bash
# hooks/hud-event、bin/hud、bin/statusline のテスト (設計書 §6.3 の状態の決め方を、作り物の hook の入力で確かめる)
#   bash tests/hud.sh     (jq、git、gawk、flock が PATH に要る)
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
W=$(mktemp -d)
trap 'kill $(jobs -p) 2>/dev/null || true; rm -rf "$W"' EXIT

export HOME="$W/home" XDG_RUNTIME_DIR="$W/run" XDG_CONFIG_HOME="$W/config"
unset TMUX TMUX_PANE
mkdir -p "$HOME" "$XDG_RUNTIME_DIR" "$W/bin"
S="$XDG_RUNTIME_DIR/agent-devkit/sessions"
export GIT_AUTHOR_NAME=t GIT_AUTHOR_EMAIL=t@example.invalid GIT_COMMITTER_NAME=t GIT_COMMITTER_EMAIL=t@example.invalid
R="$W/proj"; mkdir -p "$R"; git -C "$R" init -q -b feat; git -C "$R" commit -q --allow-empty -m init

# writeShellApplication と同じ前置きで動かす
sh_() { bash -o errexit -o nounset -o pipefail "$@"; }
# hook の親が claude というプロセス名になるよう、claude という名前のスクリプトから呼ぶ (HOLD 秒だけ生き残る)
# (#!/usr/bin/env だとプロセス名が bash になるので、bash の絶対パスを書く)
cat >"$W/bin/claude" <<EOF
#!$(command -v bash)
bash -o errexit -o nounset -o pipefail "$HERE/hooks/hud-event"
sleep "\${HOLD:-0}"
EOF
chmod +x "$W/bin/claude"

ev() { # ev <session> <event> [追加の JSON]
  local x=${3:-}
  [[ -n $x ]] || x='{}'
  jq -n --arg s "$1" --arg e "$2" --arg c "$R" --argjson x "$x" \
    '{session_id: $s, hook_event_name: $e, cwd: $c} + $x' | sh_ "$HERE/hooks/hud-event"
}
st() { jq -r ".${2:-state}" "$S/$1.json"; }
view() { sh_ "$HERE/bin/hud" json | jq -r --arg s "$1" '.[] | select(.session_id == $s) | .view'; }

pass=0
fail=0
eq() { # eq <説明> <期待> <実際>
  if [[ $2 == "$3" ]]; then pass=$((pass + 1)); echo "ok   $1"
  else fail=$((fail + 1)); echo "NG   $1 (期待 '$2'、実際 '$3')"; fi
}

# モデルとエフォート
ev m1 SessionStart
eq "モデルがわかるまでは何も書かない" null "$(st m1 model)"
ev m1 PreToolUse '{"tool_name":"Bash","model":"claude-opus-5-5","effort":{"level":"high"}}'
eq "モデルとエフォートを残す" "claude-opus-5-5 high" "$(st m1 model) $(st m1 effort)"
ev m1 UserPromptSubmit
ev m1 PreToolUse '{"tool_name":"Read","agent_id":"a1","model":"claude-haiku-5-5","effort":{"level":"low"}}'
ev m1 SubagentStop '{"agent_id":"a1","model":"claude-haiku-5-5","effort":{"level":"low"}}'
eq "値の無いイベントとサブエージェントでは変えない" "claude-opus-5-5 high" "$(st m1 model) $(st m1 effort)"
eq "hud の出力にも入る" "claude-opus-5-5" "$(sh_ "$HERE/bin/hud" json | jq -r '.[] | select(.session_id == "m1") | .model')"
ev m1 Stop '{"model":"claude-haiku-5-5"}'
eq "途中で変えたら追従する" "claude-haiku-5-5 " "$(st m1 model) $(st m1 effort)"
ev m1 SessionStart '{"source":"compact"}'
eq "compact では残す" "claude-haiku-5-5" "$(st m1 model)"
jq -c '.mono += 1000' "$S/m1.json" >"$S/m1.tmp" && mv "$S/m1.tmp" "$S/m1.json"
ev m1 Stop '{"model":"claude-opus-5-5"}'
eq "記録より古いイベントでは変えない" "claude-haiku-5-5" "$(st m1 model)"
jq -c '.mono -= 1000' "$S/m1.json" >"$S/m1.tmp" && mv "$S/m1.tmp" "$S/m1.json"
ev m1 SessionStart '{"source":"resume"}'
eq "再開したら、わかるまで書かない" null "$(st m1 model)"
ev m1 SessionEnd

# 状態の遷移
out=$(ev s1 SessionStart)
eq "hook は何も出力しない" "" "$out"
eq "SessionStart で待機" idle "$(st s1)"
eq "プロジェクト名" proj "$(st s1 project)"
eq "ブランチ" feat "$(st s1 branch)"
ev s1 UserPromptSubmit '{"prompt":"秘密のプロンプト"}'
eq "UserPromptSubmit で作業中" working "$(st s1)"
eq "プロンプトの中身は保存しない" 0 "$(grep -c '秘密' "$S/s1.json" || true)"
ev s1 PreToolUse '{"tool_name":"Bash"}'
eq "ツール名を残す" Bash "$(st s1 tool)"
out=$(ev s1 PermissionRequest '{"tool_name":"Bash"}')
eq "PermissionRequest で許可待ち" permission "$(st s1)"
eq "PermissionRequest で何も出力しない (決定に影響させない)" "" "$out"
ev s1 PostToolUse
eq "PostToolUse で作業中に戻る" working "$(st s1)"
ev s1 Notification '{"notification_type":"permission_prompt","message":"秘密のメッセージ"}'
eq "permission_prompt で許可待ち" permission "$(st s1)"
eq "Notification の message は保存しない" 0 "$(grep -c '秘密' "$S/s1.json" || true)"
ev s1 Notification '{"notification_type":"auth_success"}'
eq "関係の無い Notification では変えない" permission "$(st s1)"
ev s1 Stop
eq "Stop で待機" idle "$(st s1)"

# サブエージェント
ev s1 SubagentStart '{"agent_id":"a1"}'
ev s1 SubagentStart '{"agent_id":"a2"}'
ev s1 SubagentStart '{"agent_id":"a1"}'
eq "サブエージェントを agent_id で数える (二重に数えない)" 2 "$(jq '.subagents | length' "$S/s1.json")"
eq "SubagentStart では状態を変えない" idle "$(st s1)"
ev s1 SubagentStop '{"agent_id":"a1"}'
eq "SubagentStop で減る" 1 "$(jq '.subagents | length' "$S/s1.json")"

# 順番の入れ替わり: 記録より古い時刻のイベントでは状態を変えない
jq '.mono = 99999999' "$S/s1.json" >"$W/t" && mv "$W/t" "$S/s1.json"
ev s1 UserPromptSubmit
eq "古いイベントでは状態を変えない" idle "$(st s1)"
ev s1 SubagentStop '{"agent_id":"a2"}'
eq "古いイベントでもサブエージェントの数は反映する" 0 "$(jq '.subagents | length' "$S/s1.json")"

# 表示用の状態 (時間の経過)
age() { # age <session> <秒前>
  local m
  m=$(awk -v a="$2" '{print $1 - a}' /proc/uptime)
  jq --argjson m "$m" '.mono = $m' "$S/$1.json" >"$W/t" && mv "$W/t" "$S/$1.json"
}
ev s2 UserPromptSubmit
eq "作業中" working "$(view s2)"
age s2 400
eq "作業中のまま 5 分で無応答" stalled "$(view s2)"
age s2 1300
eq "ツールの実行中でなければ 20 分で待機 (推定)" idle "$(view s2)"
ev s2 PreToolUse
age s2 1300
eq "ツールの実行中なら 20 分たっても無応答のまま" stalled "$(view s2)"
ev s2 PermissionRequest
eq "許可待ち" permission "$(view s2)"
age s2 15
eq "permission_prompt が来なければ 10 秒で作業中 (許可済みと推定)" working "$(view s2)"
ev s2 Notification '{"notification_type":"permission_prompt"}'
age s2 15
eq "permission_prompt が来ていれば許可待ちのまま" permission "$(view s2)"

# サブエージェントのツールのイベント
ev s3 Stop
ev s3 SubagentStart '{"agent_id":"bg"}'
ev s3 PreToolUse '{"agent_id":"bg","tool_name":"Bash"}'
eq "サブエージェントのツールでは親の状態を変えない" idle "$(st s3)"
eq "サブエージェントは数える" 1 "$(jq '.subagents | length' "$S/s3.json")"

# SessionEnd
ev s2 SessionEnd
eq "SessionEnd で一覧から外す" "" "$(view s2)"
eq "SessionEnd の後も cwd は残す (後から届くトークン量のため)" "$R" "$(st s2 cwd)"
# 遅れて着いたイベントは、hook を始めた時刻が終わりの印より古い。印の時刻を先にずらしてまねる
jq '.mono = 99999999' "$S/s2.json" >"$W/t" && mv "$W/t" "$S/s2.json"
ev s2 Stop
eq "SessionEnd の後に遅れて着いたイベントで作り直さない" ended "$(st s2)"
ev s4 SessionStart
ev s4 SessionEnd
ev s4 SessionStart '{"source":"resume"}'
ev s4 UserPromptSubmit
eq "同じ session_id で再開したら、また一覧に出す" working "$(view s4)"
jq '.at = 0' "$S/s2.json" >"$W/t" && mv "$W/t" "$S/s2.json"
sh_ "$HERE/bin/hud" json >/dev/null
eq "古い終わりの印は消す" no "$([[ -e $S/s2.json ]] && echo yes || echo no)"

# 不正な session_id
ev '../x' SessionStart
eq "session_id にパスを含めない" no "$([[ -e $XDG_RUNTIME_DIR/agent-devkit/x.json ]] && echo yes || echo no)"
eq "壊れた入力でも 0 で終わる" 0 "$(echo 'not json' | sh_ "$HERE/hooks/hud-event"; echo $?)"

# プロセスの生存の確認
jq -n --arg c "$R" '{session_id: "live", hook_event_name: "SessionStart", cwd: $c}' | HOLD=30 "$W/bin/claude" &
claude_pid=$!
for _ in $(seq 50); do [[ -s $S/live.json ]] && break; sleep 0.1; done
eq "claude の PID を記録する" "$claude_pid" "$(st live pid)"
eq "生きている間は一覧に出る" idle "$(view live)"
kill "$claude_pid"; wait "$claude_pid" 2>/dev/null || true
eq "プロセスが無ければ一覧から消す" "" "$(view live)"
eq "ファイルも消す" no "$([[ -e $S/live.json ]] && echo yes || echo no)"

# prefix f: セッションの名前 (専用の tmux サーバーで、tmux の外から使う)
export TMUX_TMPDIR="$W/tmux"
mkdir -p "$TMUX_TMPDIR" "$W/ws1/foo" "$W/ws2/foo"
fzf_pick() { # fzf の代わりに、指定したパスを選ぶ
  printf '#!/bin/sh\ncat >/dev/null\necho "%s"\n' "$1" >"$W/bin/fzf"
  chmod +x "$W/bin/fzf"
}
open_() { PATH="$W/bin:$PATH" AGENT_DEVKIT_WORKSPACES="$W/ws1 $W/ws2" sh_ "$HERE/bin/hud" open </dev/null >/dev/null 2>&1 || true; }
# open は tmux の外では attach しようとするので、tmux new-session -d だけ確かめられるよう attach を差し替える
printf '#!/bin/sh\ncase "$1" in attach) exit 0;; esac\nexec %s "$@"\n' "$(command -v tmux)" >"$W/bin/tmux"
chmod +x "$W/bin/tmux"
if command -v tmux >/dev/null; then
  tmux new-session -d -s keep
  fzf_pick "$W/ws1/foo"; open_
  fzf_pick "$W/ws1/foo"; open_
  eq "同じフォルダを 2 回選んでもセッションは 1 つ" 1 "$(tmux ls -F '#S' | grep -c '^foo$')"
  fzf_pick "$W/ws2/foo"; open_
  eq "別の workspace の同じ名前は、workspace の名前を付ける" 1 "$(tmux ls -F '#S' | grep -c '^ws2_foo$')"
  eq "セッションのパス" "$W/ws2/foo" "$(tmux display-message -p -t '=ws2_foo:' '#{session_path}')"
  tmux kill-server
fi
rm -f "$W/bin/fzf" "$W/bin/tmux"
unset TMUX_TMPDIR

# tmux の status-right の 1 行
rm -f "$S"/*.json
ev a UserPromptSubmit
ev b Stop
ev c PermissionRequest
line=$(sh_ "$HERE/bin/hud" status)
eq "作業中の数" 1 "$(grep -c '作業 1' <<<"$line")"
eq "許可待ちの数" 1 "$(grep -c '許可待ち 1' <<<"$line")"
eq "待機の数" 1 "$(grep -c '待機 1' <<<"$line")"
eq "使用率が無ければ ?" 1 "$(grep -c '5h ? 7d ?' <<<"$line")"

# statusline: 使用率を記録し、元の statusLine を続けて呼ぶ
now=$(date +%s)
input=$(jq -n --arg c "$R" --argjson r $((now + 4000)) '{model: {display_name: "M"}, workspace: {current_dir: $c},
  context_window: {used_percentage: 12.3},
  rate_limits: {five_hour: {used_percentage: 42.7, resets_at: $r}, seven_day: {used_percentage: 91, resets_at: ($r + 86400)}}}')
out=$(sh_ "$HERE/bin/statusline" <<<"$input")
eq "statusline の 1 行" "[M] proj (feat) | ctx 12% | 5h 42%" "$out"
eq "使用率を記録する" 42.7 "$(jq -r '.five_hour.used_percentage' "$XDG_RUNTIME_DIR/agent-devkit/usage.json")"
line=$(sh_ "$HERE/bin/hud" status)
eq "HUD に 5 時間の使用率とリセットまでの時間" 1 "$(grep -c '5h 42%#\[default\](1h06m)' <<<"$line")"
eq "90% 以上は赤" 1 "$(grep -c 'fg=red\]7d 91%' <<<"$line")"
mkdir -p "$XDG_CONFIG_HOME/agent-devkit"
echo 'cat >/dev/null; echo other' >"$XDG_CONFIG_HOME/agent-devkit/statusline-chain"
eq "元の statusLine の出力を後ろに付ける" "[M] proj (feat) | ctx 12% | 5h 42% | other" "$(sh_ "$HERE/bin/statusline" <<<"$input")"
base="[M] proj (feat) | ctx 12% | 5h 42%"
echo 'cat >/dev/null; echo other; exit 1' >"$XDG_CONFIG_HOME/agent-devkit/statusline-chain"
eq "連鎖先が失敗しても自分の 1 行と出力は出す" "$base | other" "$(sh_ "$HERE/bin/statusline" <<<"$input")"
echo 'seq 100000' >"$XDG_CONFIG_HOME/agent-devkit/statusline-chain"
eq "連鎖先の出力が長くても 3 行までで、自分の 1 行は出す" 1 "$(sh_ "$HERE/bin/statusline" <<<"$input" | grep -cFx "$base | 1")"
echo '[[ 1 == 1 ]] && { cat >/dev/null; echo bashism; }' >"$XDG_CONFIG_HOME/agent-devkit/statusline-chain"
eq "連鎖先は bash で動かす" "$base | bashism" "$(sh_ "$HERE/bin/statusline" <<<"$input")"
echo 'agent-devkit-statusline' >"$XDG_CONFIG_HOME/agent-devkit/statusline-chain"
eq "連鎖先が自分自身なら呼ばない" "[M] proj (feat) | ctx 12% | 5h 42%" "$(sh_ "$HERE/bin/statusline" <<<"$input")"
eq "rate_limits が無くても動く" "[M] proj (feat)" "$(jq 'del(.rate_limits, .context_window)' <<<"$input" | sh_ "$HERE/bin/statusline")"
age_usage=$(jq -r '.five_hour.used_percentage' "$XDG_RUNTIME_DIR/agent-devkit/usage.json")
eq "rate_limits が無い入力では記録を消さない" 42.7 "$age_usage"

# 時系列のためのイベント
E="$XDG_RUNTIME_DIR/agent-devkit/events.jsonl"
rm -f "$E"
ev t1 PreToolUse '{"tool_name":"Bash","tool_use_id":"u1","agent_id":"a1","agent_type":"Explore","tool_input":{"command":"秘密のコマンド"}}'
ev t1 PostToolUseFailure '{"tool_name":"Bash","tool_use_id":"u1","duration_ms":12,"is_interrupt":true,"error":"秘密のエラー"}'
ev t1 Notification '{"notification_type":"idle_prompt"}'
eq "イベントを順に残す (サブエージェントのものも。Notification は除く)" "PreToolUse u1 a1 Explore|PostToolUseFailure u1 12 true" \
  "$(jq -rs '[(.[0] | "\(.event) \(.tool_use) \(.agent) \(.agent_type)"), (.[1] | "\(.event) \(.tool_use) \(.dur) \(.interrupted)")] + (.[2:] | map(.event)) | join("|")' "$E")"
ev t2 SessionStart '{"source":"resume"}'
eq "再開かどうかを残す" resume "$(jq -r 'select(.session == "t2") | .source' "$E")"
eq "コマンドとエラーの中身は残さない" 0 "$(grep -c '秘密' "$E" || true)"
eq "時刻は小数の秒" true "$(jq -s --argjson now "$(date +%s)" '.[0].at | . > $now - 60 and . < $now + 60' "$E")"
size=$(stat -c %s "$E")
AGENT_DEVKIT_EVENTS_MAX=10 ev t1 Stop
eq "溜まりすぎたら足さない" "$size" "$(stat -c %s "$E")"
eq "足さなくても状態は変える" idle "$(st t1)"

# 受け口のトークンを渡すヘッダー (ファイルの末尾に改行が無くても動く)
mkdir -p "$HOME/.secrets"
printf 'abc' >"$HOME/.secrets/dashboard-ingest"
eq "otelHeadersHelper" '{"Authorization":"Bearer abc"}' "$(sh_ "$HERE/bin/otel-headers" | jq -c .)"

# install.sh の、トークン量の設定を足す部分
otel_install() { # otel_install <settings.json の中身> → 設定した後の中身
  echo "$1" >"$W/settings.json"
  { echo "backed_up=false bin=/B settings='$W/settings.json'"; sed -n '/^otel=/,/^fi$/p' "$HERE/install.sh"; } >"$W/otel.sh"
  sh_ "$W/otel.sh" >"$W/otel.out"
  jq -c . "$W/settings.json"
}
one=$(otel_install '{"env":{"FOO":"1"},"model":"m"}')
eq "ほかの設定を残して足す" '["1","m","otlp","/B/agent-devkit-otel-headers"]' \
  "$(jq -c '[.env.FOO, .model, .env.OTEL_METRICS_EXPORTER, .otelHeadersHelper]' <<<"$one")"
eq "変える前の設定を退避する" 1 "$(find "$W" -name 'settings.json.bak-*' | wc -l)"
eq "2 回目は変えない" "$one" "$(otel_install "$one")"
eq "2 回目は設定済みと出す" 1 "$(grep -c '設定済み' "$W/otel.out")"
for other in '{"env":{"OTEL_METRICS_EXPORTER":"console"}}' '{"otelHeadersHelper":"/x"}'; do
  eq "別の OpenTelemetry の設定には触らない" "$other" "$(otel_install "$other")"
done

echo "---"
echo "ok: $pass, NG: $fail"
((fail == 0))
