#!/usr/bin/env bash
# bin/chat のテスト (設計書 §1)。Discord の API と claude を偽物に替え、専用の tmux サーバーで動かす
#   bash tests/chat.sh     (jq、yq-go、tmux、gawk が PATH に要る)
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
W=$(mktemp -d)
export HOME="$W/home" XDG_RUNTIME_DIR="$W/run" TMUX_TMPDIR="$W/run"
unset TMUX XDG_STATE_HOME XDG_CONFIG_HOME DISCORD_STATE_DIR
BIN="$HOME/.local/bin"
mkdir -p "$BIN" "$XDG_RUNTIME_DIR" "$HOME/src/alpha" "$HOME/src/beta" "$HOME/.claude/channels/discord" "$HOME/.claude/plugins" "$HOME/.claude/projects/x"
export AGENT_DEVKIT_CHAT_TMUX_CONF="$W/tmux.conf"
: >"$W/tmux.conf"
CHAT="$W/chat"
{ printf '#!%s\nset -o errexit -o nounset -o pipefail\n' "$(command -v bash)"; cat "$HERE/bin/chat"; } >"$CHAT"
chmod +x "$CHAT"
trap '"$CHAT" stop >/dev/null 2>&1 || true; rm -rf "$W"' EXIT

ST="$HOME/.local/state/agent-devkit/chat"
TOML="$HOME/.config/agent-devkit/projects.toml"
HUB="$HOME/.claude/channels/discord"
echo 'DISCORD_BOT_TOKEN=secret-token' >"$HUB/.env"
echo '{"plugins":{"discord@claude-plugins-official":[{"scope":"user"}]}}' >"$HOME/.claude/plugins/installed_plugins.json"

fake() { printf '#!%s\n' "$(command -v bash)" >"$BIN/$1"; cat >>"$BIN/$1"; chmod +x "$BIN/$1"; }
# 呼ばれた引数と環境を残して、動き続ける
fake claude <<'EOF'
jq -nc --arg s "${DISCORD_STATE_DIR:-}" --arg d "$PWD" '{state: $s, cwd: $d, args: $ARGS.positional}' --args -- "$@" >>"$HOME/claude.jsonl"
exec sleep 300
EOF
: >"$HOME/claude.jsonl"
fake getent <<<'exit 0'
fake sleep <<'EOF'
[[ $1 == 300 ]] && exec tail -f /dev/null
exit 0
EOF
# 偽の API: チャンネルの一覧を $HOME/remote.json に持つ
echo '[]' >"$HOME/remote.json"
echo '[{"id":"900","name":"srv"}]' >"$HOME/guilds.json"
fake curl <<'EOF'
echo "$*" >>"$HOME/curl.args"
method="" body="" url=""
while (($#)); do
  case "$1" in
    -X) method=$2; shift ;;
    --data) body=$2; shift ;;
    --config) grep -q 'Bot secret-token' "$2" || { printf '{"message":"no auth"}\n401'; exit 0; }; shift ;;
    https://*) url=$1 ;;
  esac
  shift
done
case "$method $url" in
  "GET "*/users/@me/guilds) cat "$HOME/guilds.json"; printf '\n200' ;;
  "GET "*/oauth2/applications/@me) printf '{"id":"777"}\n200' ;;
  "GET "*/guilds/900/channels) cat "$HOME/remote.json"; printf '\n200' ;;
  "POST "*/guilds/900/channels)
    if [[ -e $HOME/deny ]]; then printf '{"message":"Missing Permissions"}\n403'; exit 0; fi
    id=$((100 + $(jq length "$HOME/remote.json")))
    jq -c --argjson b "$body" --arg i "$id" '. + [$b + {id: $i}]' "$HOME/remote.json" >"$HOME/r.tmp"
    mv "$HOME/r.tmp" "$HOME/remote.json"
    jq -c '.[-1]' "$HOME/remote.json"; printf '\n201' ;;
  *) printf '{"message":"unexpected"}\n404' ;;
esac
EOF

pass=0 fail=0
eq() { # eq <説明> <期待> <実際>
  if [[ $2 == "$3" ]]; then pass=$((pass + 1)); echo "ok   $1"
  else fail=$((fail + 1)); echo "NG   $1 (期待 '$2'、実際 '$3')"; fi
}
rc() { "$@" >"$W/out" 2>&1 && echo 0 || echo $?; }
wins() { tmux -L agent-devkit-chat list-windows -t chat -F '#{@project}' | grep . | sort | paste -sd, || true; }
calls() { jq -rs "$1" "$HOME/claude.jsonl"; }
wait_calls() { local _; for _ in $(seq 100); do [[ $(wc -l <"$HOME/claude.jsonl" 2>/dev/null || echo 0) -ge $1 ]] && return 0; command sleep 0.1; done; }
start() { AGENT_DEVKIT_CHAT_UNIT=1 "$CHAT" start; }

# 一覧
eq "一覧が空なら sync は失敗する" 1 "$(rc "$CHAT" sync)"
"$CHAT" add "$HOME/src/alpha" >/dev/null
"$CHAT" add "$HOME/src/alpha" >/dev/null
eq "同じプロジェクトは 2 回足さない" 1 "$(grep -c '^name' "$TOML")"
eq "使えない名前は断る" 1 "$(rc "$CHAT" add "$HOME/src/beta" '../x')"
printf '\n[[project]]\nname = "beta"\npath = "~/src/beta"\ndiscord = true\n\n[[project]]\nname = "off"\npath = "~/src/off"\n' >>"$TOML"

# ペアリングの前
echo '{"dmPolicy":"pairing","allowFrom":[]}' >"$HUB/access.json"
eq "送信者が登録されていなければ sync しない (全員を受け付けてしまうため)" 1 "$(rc "$CHAT" sync)"
eq "チャンネルも作らない" 0 "$(jq length "$HOME/remote.json")"
echo '{"dmPolicy":"allowlist","allowFrom":["42"]}' >"$HUB/access.json"

# 権限とサーバー
touch "$HOME/deny"
eq "権限が無ければ失敗する" yes "$([[ $(rc "$CHAT" sync) != 0 ]] && echo yes)"
eq "招待し直す URL を出す" 1 "$(grep -c 'client_id=777' "$W/out")"
rm "$HOME/deny"
echo '[{"id":"900","name":"a"},{"id":"901","name":"b"}]' >"$HOME/guilds.json"
eq "サーバーが 2 つなら選ばせる" 1 "$(rc "$CHAT" sync)"
echo '[{"id":"900","name":"srv"}]' >"$HOME/guilds.json"

# チャンネルの作成
eq "sync" 0 "$(rc "$CHAT" sync)"
eq "カテゴリとチャンネルを作る (discord = true のものだけ)" "projects alpha beta" "$(jq -r '[.[].name] | join(" ")' "$HOME/remote.json")"
eq "チャンネルはカテゴリの下" "100 100" "$(jq -r '[.[1:][].parent_id] | join(" ")' "$HOME/remote.json")"
"$CHAT" sync >/dev/null
eq "2 回目の sync では作らない" 3 "$(jq length "$HOME/remote.json")"
jq '.[1].name = "renamed"' "$HOME/remote.json" >"$W/t" && mv "$W/t" "$HOME/remote.json"
"$CHAT" sync >/dev/null
eq "名前を変えたチャンネルも ID で追う" 3 "$(jq length "$HOME/remote.json")"
A="$ST/projects/alpha/discord/access.json"
eq "受けるのは、そのチャンネルの本人だけ" '{"101":{"requireMention":false,"allowFrom":["42"]}}' "$(jq -c .groups "$A")"
eq "DM は受けない" 'allowlist 0' "$(jq -r '"\(.dmPolicy) \(.allowFrom | length)"' "$A")"
eq "トークンを curl の引数に出さない" 0 "$(grep -c secret-token "$HOME/curl.args" || true)"

# 起動
start
wait_calls 3
eq "プロジェクトごとにウィンドウを作る" alpha,beta "$(wins)"
eq "全体の窓口は既定の状態を使う" "" "$(calls 'map(select(.cwd | endswith("/workspace")))[0].state')"
eq "プロジェクトは分けた状態を使う" "$ST/projects/alpha/discord" "$(calls 'map(select(.cwd | endswith("/alpha")))[0].state')"
eq "プラグインはその起動だけで有効にする" true "$(calls 'map(select(.cwd | endswith("/alpha")))[0].args as $a | $a[($a | index("--settings")) + 1] | fromjson | .enabledPlugins["discord@claude-plugins-official"]')"
eq "プロジェクトの中に何も置かない" "" "$(ls -A "$HOME/src/alpha")"
sid=$(cat "$ST/projects/alpha/session")
eq "初めては --session-id" "$sid" "$(calls 'map(select(.cwd | endswith("/alpha")))[0].args as $a | $a[($a | index("--session-id")) + 1]')"
eq "トークンの複製は 600" 600 "$(stat -c %a "$ST/projects/alpha/discord/.env")"

# 起動し直し
"$CHAT" stop
: >"$HOME/claude.jsonl"
touch "$HOME/.claude/projects/x/$sid.jsonl"
start
wait_calls 3
eq "2 回目からは --resume で同じ会話を続ける" "$sid" "$(calls 'map(select(.cwd | endswith("/alpha")))[0].args as $a | $a[($a | index("--resume")) + 1]')"

# 動いている間の追加と削除
mkdir -p "$HOME/src/gamma"
"$CHAT" add "$HOME/src/gamma" >/dev/null
"$CHAT" sync >/dev/null
eq "足したものだけ起動する" alpha,beta,gamma "$(wins)"
wait_calls 4
eq "動いているものは起動し直さない" 4 "$(wc -l <"$HOME/claude.jsonl")"
sed -i '/"beta"/,/discord/ s/discord = true/discord = false/' "$TOML"
"$CHAT" sync >/dev/null
eq "外したものは閉じる" alpha,gamma "$(wins)"
eq "全体の窓口は閉じない" 3 "$(tmux -L agent-devkit-chat list-windows -t chat | wc -l)"
"$CHAT" stop

# 一覧が壊れているとき
echo '[[[broken' >"$TOML"
start
eq "一覧が壊れていても全体の窓口は動く" 0 "$(rc "$CHAT" status)"

echo "---"
echo "ok: $pass, NG: $fail"
((fail == 0))
