#!/usr/bin/env bash
# bin/chat のテスト (設計書 §1)。Discord の API と claude を偽物に替え、専用の tmux サーバーで動かす
#   bash tests/chat.sh     (jq、yq-go、tmux、gawk、git が PATH に要る)
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
W=$(mktemp -d)
export HOME="$W/home" XDG_RUNTIME_DIR="$W/run" TMUX_TMPDIR="$W/run"
unset TMUX XDG_STATE_HOME XDG_CONFIG_HOME DISCORD_STATE_DIR
BIN="$HOME/.local/bin"
REAL_SLEEP=$(type -P sleep)
export REAL_SLEEP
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
echo '{"plugins":{"discord@claude-plugins-official":[{"scope":"local"}]}}' >"$HOME/.claude/plugins/installed_plugins.json"
echo '{"keep":1}' >"$HOME/.claude/settings.json"

fake() { printf '#!%s\n' "$(command -v bash)" >"$BIN/$1"; cat >>"$BIN/$1"; chmod +x "$BIN/$1"; }
# 呼ばれた引数と環境を残して、動き続ける
fake claude <<'EOF'
if [[ $1 == plugin ]]; then # 本物と同じく、入れると普段のセッションでも有効になる
  echo "$*" >>"$HOME/plugin.calls"
  on=true
  [[ $2 == disable ]] && on=false
  echo '{"plugins":{"discord@claude-plugins-official":[{"scope":"user"}]}}' >"$HOME/.claude/plugins/installed_plugins.json"
  echo "{\"enabledPlugins\":{\"discord@claude-plugins-official\":$on}}" >"$HOME/.claude/settings.json"
  exit 0
fi
jq -nc --arg s "${DISCORD_STATE_DIR:-}" --arg d "$PWD" '{state: $s, cwd: $d, args: $ARGS.positional}' --args -- "$@" >>"$HOME/claude.jsonl"
if [[ $PWD == "$(cat "$HOME/untrusted" 2>/dev/null)" ]]; then
  printf 'Accessing workspace:\n%s\n> No, exit\n  Yes, I trust this folder\n' "$PWD"
fi
exec sleep 300
EOF
: >"$HOME/claude.jsonl"
fake getent <<<'exit 0'
fake sleep <<'EOF'
[[ $1 == 300 ]] && exec tail -f /dev/null
echo "$1" >>"$HOME/sleeps"
if [[ -e $HOME/on-sleep ]]; then . "$HOME/on-sleep"; fi # ウィンドウを作ってから claude を起動するまでの間に起きること
exit 0
EOF
# 偽の API: チャンネルの一覧を $HOME/remote.json に持つ
echo '[]' >"$HOME/remote.json"
: >"$HOME/messages"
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
    "$REAL_SLEEP" 0.3 # ロックが無ければ、同時の sync がここで重なる
    exec 8>"$HOME/api.lock" # 偽の API の書き込みは 1 つずつ
    flock 8
    id=$((100 + $(jq length "$HOME/remote.json")))
    jq -c --argjson b "$body" --arg i "$id" '. + [$b + {id: $i}]' "$HOME/remote.json" >"$HOME/r.tmp"
    mv "$HOME/r.tmp" "$HOME/remote.json"
    jq -c '.[-1]' "$HOME/remote.json"; printf '\n201' ;;
  "PATCH "*/channels/*)
    jq -c --argjson b "$body" --arg i "${url##*/}" 'map(if .id == $i then . + $b else . end)' "$HOME/remote.json" >"$HOME/r.tmp"
    mv "$HOME/r.tmp" "$HOME/remote.json"
    printf '{}\n200' ;;
  "POST "*/messages) echo "$url $body" >>"$HOME/messages"; printf '{}\n200' ;;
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
launched() { calls "map(select(.cwd | endswith(\"/$1\"))) | length"; }
wait_launched() { local _; for _ in $(seq 100); do [[ $(launched "$1") -ge 1 ]] && return 0; command sleep 0.1; done; }
wait_calls() { local _; for _ in $(seq 100); do [[ $(wc -l <"$HOME/claude.jsonl" 2>/dev/null || echo 0) -ge $1 ]] && return 0; command sleep 0.1; done; }
under() { # カテゴリの中のチャンネル
  jq -r --arg c "$1" '(map(select(.type == 4 and .name == $c))[0].id) as $i | [.[] | select(.parent_id == $i) | .name] | sort | join(" ")' "$HOME/remote.json"
}
start() { AGENT_DEVKIT_CHAT_UNIT=1 "$CHAT" start; }

# 一覧
eq "一覧が空なら sync は何もしない" 0 "$(rc "$CHAT" sync)"
eq "全体の窓口の名前は使えない" 1 "$(rc "$CHAT" add "$HOME/src/beta" hub)"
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
eq "プラグインを user scope に入れる" "plugin install discord@claude-plugins-official --scope user" "$(head -n1 "$HOME/plugin.calls")"
enabled() { jq '.enabledPlugins["discord@claude-plugins-official"]' "$HOME/.claude/settings.json"; }
eq "普段のセッションでは有効にしない" false "$(enabled)"
echo '{"enabledPlugins":{"discord@claude-plugins-official":true}}' >"$HOME/.claude/settings.json" # 入れた直後に中断した
eq "カテゴリとチャンネルを作る (discord = true のものだけ)" "projects alpha beta" "$(jq -r '[.[].name] | join(" ")' "$HOME/remote.json")"
eq "チャンネルはカテゴリの下" "100 100" "$(jq -r '[.[1:][].parent_id] | join(" ")' "$HOME/remote.json")"
"$CHAT" sync >/dev/null
eq "有効なまま残っていれば、次の sync で無効にする" false "$(enabled)"
eq "2 回目の sync では入れ直さない" 1 "$(grep -c install "$HOME/plugin.calls")"
eq "2 回目の sync では作らない" 3 "$(jq length "$HOME/remote.json")"
jq '.[1].name = "renamed"' "$HOME/remote.json" >"$W/t" && mv "$W/t" "$HOME/remote.json"
"$CHAT" sync >/dev/null
eq "名前を変えたチャンネルも ID で追う" 3 "$(jq length "$HOME/remote.json")"
jq '.[1].name = "alpha"' "$HOME/remote.json" >"$W/t" && mv "$W/t" "$HOME/remote.json"
eq "トークンを curl の引数に出さない" 0 "$(grep -c secret-token "$HOME/curl.args" || true)"

# 起動
start
wait_calls 3
eq "全体の窓口と、プロジェクトごとのウィンドウを作る" alpha,beta,hub "$(wins)"
eq "どのセッションも Discord のチャンネルを受ける" 3 "$(calls 'map(select(.args[:2] == ["--channels", "plugin:discord@claude-plugins-official"])) | length')"
eq "接続の時間をずらす" "0 14 7" "$(sort "$HOME/sleeps" | paste -sd' ')"
eq "Discord への返事は許可なしでできる" 1 "$(calls 'map(select(.cwd | endswith("/alpha")))[0].args as $a | $a[($a | index("--allowedTools")) + 1]' | grep -c 'mcp__plugin_discord_discord__reply,')"
A="$ST/projects/alpha/discord/access.json"
eq "受けるのは、そのチャンネルの本人だけ" '{"101":{"requireMention":false,"allowFrom":["42"]}}' "$(jq -c .groups "$A")"
eq "DM は受けない" 'allowlist 0' "$(jq -r '"\(.dmPolicy) \(.allowFrom | length)"' "$A")"
eq "状態のディレクトリは 700" 700 "$(stat -c %a "$ST/projects/alpha/discord")"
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
eq "足したものだけ起動する" alpha,beta,gamma,hub "$(wins)"
wait_calls 4
eq "動いているものは起動し直さない" 4 "$(wc -l <"$HOME/claude.jsonl")"
sed -i '/"beta"/,/discord/ s/discord = true/discord = false/' "$TOML"
"$CHAT" sync >/dev/null
eq "外したものは閉じる (全体の窓口は閉じない)" alpha,gamma,hub "$(wins)"
eq "外したもののトークンの複製は消す" no "$([[ -e $ST/projects/beta/discord/.env ]] && echo yes || echo no)"
"$CHAT" add "$HOME/src/beta" >/dev/null
eq "false にしたものを add しても二重に書かない" 1 "$(grep -c '"beta"' "$TOML")"
echo '{"dmPolicy":"allowlist","allowFrom":[]}' >"$HUB/access.json"
eq "本人の登録を外すと sync は失敗し" 1 "$(rc "$CHAT" sync)"
eq "プロジェクトは止まる" hub "$(wins)"
"$CHAT" stop
start
eq "起動し直しても、外した人を受け付けない" hub "$(wins)"
: >"$HUB/access.json"
eq "登録のファイルが空でも同じ" 1 "$(rc "$CHAT" sync)"
echo '{"dmPolicy":"allowlist","allowFrom":["43"]}' >"$HUB/access.json"
"$CHAT" stop
start
eq "人を替えると、起動し直したときに反映する" '["43"]' "$(jq -c '.groups[].allowFrom' "$A")"
echo '{"dmPolicy":"allowlist","allowFrom":["42"]}' >"$HUB/access.json"
"$CHAT" sync >/dev/null
eq "動いている間でも sync で反映する" '["42"]' "$(jq -c '.groups[].allowFrom' "$A")"
eq "登録し直せば戻る" alpha,gamma,hub "$(wins)"
sed -i 's/discord = true/discord = false/' "$TOML"
eq "最後の 1 つを外しても sync は成功し" 0 "$(rc "$CHAT" sync)"
eq "全部止まる" hub "$(wins)"

eq "外したチャンネルは消さずに archive へ移す" "alpha beta gamma" "$(under archive)"

# 自動で見つける
g() { git -c user.name=t -c user.email=t@example.com -c init.defaultBranch=main -c commit.gpgsign=false "$@"; }
repo() { g init -q "$1" && g -C "$1" commit -q --allow-empty -m x; }
repo "$HOME/src/My App"
repo "$HOME/src/secret"
g -C "$HOME/src/secret" worktree add -q -b s "$HOME/src/secret-s"
mkdir -p "$HOME/src/plain"
{
  printf 'discord_auto = ["~/src"]\n'
  cat "$TOML"
  printf '\n[[project]]\nname = "secret"\npath = "~/src/secret"\ndiscord = false\n'
} >"$W/t" && mv "$W/t" "$TOML"
eq "watch" 0 "$(rc "$CHAT" watch)"
eq "リポジトリを見つける (git でないもの、false のものとその worktree は除く)" hub,my-app "$(wins)"
eq "チャンネルもできる" my-app "$(under projects)"
n=$(wc -l <"$HOME/curl.args")
"$CHAT" watch >/dev/null
eq "増減が無ければ API を呼ばない" "$n" "$(wc -l <"$HOME/curl.args")"

M="$HOME/src/My App"
g -C "$M" worktree add -q -b feat/Login "$HOME/src/login"
g -C "$M" worktree add -q -b agent "$M/.claude/worktrees/agent"
g -C "$M" worktree add -q -b tmp "$W/outside"
g -C "$M" worktree add -q --detach "$HOME/src/detached"
"$CHAT" watch >/dev/null
eq "worktree は <リポジトリ>-<ブランチ>。一時的なものは除く" hub,my-app,my-app-feat-login "$(wins)"
wait_calls 1
g -C "$HOME/src/login" switch -q -c other
"$CHAT" watch >/dev/null
eq "ブランチを切り替えても名前を変えない" hub,my-app,my-app-feat-login "$(wins)"
g -C "$HOME/src/login" switch -q --detach
"$CHAT" watch >/dev/null
eq "rebase などでブランチが外れても止めない" hub,my-app,my-app-feat-login "$(wins)"

# 同じ名前になるもの
repo "$HOME/src/my-app"
"$CHAT" watch >/dev/null
eq "名前が重なれば別の名前にする" 1 "$(wins | grep -cE '^hub,my-app,my-app-[0-9a-f]{6},my-app-feat-login$')"
rm -rf "$HOME/src/my-app"
"$CHAT" watch >/dev/null

# 消したとき
g -C "$M" worktree remove --force "$HOME/src/login"
"$CHAT" watch >/dev/null
eq "worktree を消すと止まる" hub,my-app "$(wins)"
eq "チャンネルは archive へ移る" 1 "$(under archive | grep -c my-app-feat-login)"
g -C "$M" worktree add -q "$HOME/src/login2" feat/Login
"$CHAT" watch >/dev/null
eq "作り直すと、前のチャンネルが戻る" "my-app my-app-feat-login" "$(under projects)"
eq "その場所で動く" "$HOME/src/login2" "$(tmux -L agent-devkit-chat show-options -wqv -t chat:my-app-feat-login @path)"

# 上限。前から動いているものを残す
sed -i '1i discord_max = 2' "$TOML"
repo "$HOME/src/aaa"
"$CHAT" watch >/dev/null
eq "上限を超えた分は動かさず、前からのものを残す" hub,my-app,my-app-feat-login "$(wins)"
eq "status に出す" 1 "$("$CHAT" status | grep -c '上限.*aaa')"

# 閉じたウィンドウ
tmux -L agent-devkit-chat kill-window -t chat:my-app
"$CHAT" watch >/dev/null
eq "閉じたウィンドウは開き直す" hub,my-app,my-app-feat-login "$(wins)"

# git が一時的に失敗したとき
g -C "$HOME/src/login2" switch -q -c renamed
cp "$M/.git/config" "$W/config"
echo '[broken' >"$M/.git/config"
eq "git の失敗で止めない" "0 hub,my-app,my-app-feat-login" "$(rc "$CHAT" watch) $(wins)"
sed -i 's/^discord_max = 2/discord_max = 9/' "$TOML"
repo "$HOME/src/later"
"$CHAT" watch >/dev/null 2>&1
eq "壊れたリポジトリがあっても、ほかは増減を反映する" aaa,hub,later,my-app,my-app-feat-login "$(wins)"
"$CHAT" stop
: >"$HOME/claude.jsonl"
start 2>/dev/null
eq "起動し直しても、どれも動く" aaa,hub,later,my-app,my-app-feat-login "$(wins)"
wait_launched later
wait_launched login2
eq "claude も起動する" yes "$([[ $(launched later) -ge 1 && $(launched login2) -ge 1 ]] && echo yes)"
rm -rf "$HOME/src/later"
sed -i 's/^discord_max = 9/discord_max = 2/' "$TOML"
"$CHAT" watch >/dev/null 2>&1
cp "$W/config" "$M/.git/config"
"$CHAT" watch >/dev/null
eq "直れば、前の名前のまま続く" hub,my-app,my-app-feat-login "$(wins)"

# git は成功を返すが、項目が欠ける壊れ方 (電源断で ref が空になったときなど)
B=$(g -C "$M" symbolic-ref HEAD)
g -C "$M" worktree add -q -b orp "$HOME/src/orp"
cp "$M/.git/$B" "$W/ref"
: >"$M/.git/$B"
"$CHAT" watch >/dev/null 2>&1
eq "本体の ref が壊れても、動いている worktree を止めない" hub,my-app,my-app-feat-login "$(wins)"
sed -i 's/^discord_max = 2/discord_max = 9/' "$TOML"
eq "本体を確かめられなければ、動かさず、理由を出す" "0 1 0" "$(rc "$CHAT" watch) $(grep -c 'my-app-orp: コミットを確かめられない' "$W/out") $(wins | grep -c orp)"
"$CHAT" watch >/dev/null 2>&1
eq "そのとき allow は勧めない" 0 "$(grep -c 'allow my-app-orp' "$HOME/messages" || true)"
cp "$W/ref" "$M/.git/$B"
g -C "$M" worktree remove --force "$HOME/src/orp"
sed -i 's/^discord_max = 9/discord_max = 2/' "$TOML"
"$CHAT" watch >/dev/null
L="$M/.git/refs/heads/renamed"
cp "$L" "$W/ref"
: >"$L"
"$CHAT" watch >/dev/null 2>&1
eq "worktree の ref が壊れても止めない" hub,my-app,my-app-feat-login "$(wins)"
cp "$W/ref" "$L"
g init -q "$HOME" # 上の階層もリポジトリ
cp "$M/.git/HEAD" "$W/ref"
: >"$M/.git/HEAD"
eq "上の階層のリポジトリと取り違えない" "0 1 hub,my-app,my-app-feat-login" "$(rc "$CHAT" watch) $(grep -c 'git が失敗しました.*My App' "$W/out") $(wins)"
cp "$W/ref" "$M/.git/HEAD"
rm -rf "$HOME/.git"

cp "$ST/auto.json" "$W/auto"
mv "$M/.git/worktrees/login2" "$W/admin"
"$CHAT" watch >/dev/null 2>&1
eq "管理情報の消えた worktree は外す" 0 "$(wins | grep -c feat-login)"
mv "$W/admin" "$M/.git/worktrees/login2"
cp "$W/auto" "$ST/auto.json" # 名前と順番を元に戻す
"$CHAT" watch >/dev/null

# 一覧が空に見えるとき
cp "$TOML" "$W/toml"
: >"$TOML"
eq "一覧が空になっても、watch は止めない" "1 hub,my-app,my-app-feat-login" "$(rc "$CHAT" watch) $(wins)"
cp "$W/toml" "$TOML"

# 場所ごと見えないとき
mv "$HOME/src" "$HOME/src.gone"
eq "ディレクトリごと見えなければ失敗し" 1 "$(rc "$CHAT" watch)"
eq "何も止めない" hub,my-app,my-app-feat-login "$(wins)"
mkdir "$HOME/src"
eq "空のマウントポイントでも止めない" "1 hub,my-app,my-app-feat-login" "$(rc "$CHAT" watch) $(wins)"
rmdir "$HOME/src"
mv "$HOME/src.gone" "$HOME/src"

# 名前に仕込まれたコマンド
repo "$HOME/src/z#(touch \$HOME-PWN)" # 実行されると $W/home-PWN ができる
sed -i 's/^discord_max = 2/discord_max = 9/' "$TOML"
"$CHAT" watch >/dev/null
command sleep 1
eq "ディレクトリ名のコマンドを実行しない" 0 "$(find "$W" -maxdepth 1 -name '*PWN*' | wc -l)"
eq "(準備) そのリポジトリも動いている" 1 "$(wins | grep -c 'z-touch')"
rm -rf "$HOME/src/z#"*
"$CHAT" watch >/dev/null

# 本体に無いコミットを含む worktree
g -C "$M" worktree add -q -b pr-1 "$HOME/src/pr-1"
g -C "$HOME/src/pr-1" commit -q --allow-empty -m theirs
"$CHAT" watch >/dev/null
"$CHAT" watch >/dev/null
eq "本体に無いコミットがあれば、動かさない" 0 "$(wins | grep -c pr-1)"
eq "そのことを、チャンネルに 1 回だけ知らせる" 1 "$(grep -c 'allow my-app-pr-1' "$HOME/messages")"
"$CHAT" allow my-app-pr-1 >/dev/null
"$CHAT" watch >/dev/null
eq "allow すると動く" 1 "$(wins | grep -c my-app-pr-1)"
g -C "$HOME/src/login2" commit -q --allow-empty -m mine
"$CHAT" watch >/dev/null
eq "動き始めた後のコミットでは止めない" 1 "$(wins | grep -c my-app-feat-login)"
g -C "$M" worktree remove --force "$HOME/src/pr-1"
g -C "$M" worktree add -q "$HOME/src/pr-1" pr-1
"$CHAT" watch >/dev/null
tmux -L agent-devkit-chat kill-window -t chat:my-app-pr-1 2>/dev/null || true
"$CHAT" watch >/dev/null
eq "作り直した worktree は、もう一度確かめる" 0 "$(wins | grep -c pr-1)"
g -C "$M" worktree remove --force "$HOME/src/pr-1"
"$CHAT" watch >/dev/null
: >"$HOME/messages"

# 確かめてから起動するまでの間に変わったとき
closed() { local _; for _ in $(seq 50); do wins | grep -q "$1" || return 0; command sleep 0.1; done; }
late() { # late <名前> <間に起きること>: worktree を作り、起動の直前に割り込む
  g -C "$M" worktree add -q -b "$1" "$HOME/src/$1"
  printf '[[ $PWD == */%s ]] || exit 0\nrm "$HOME/on-sleep"\ngit -c user.name=t -c user.email=t@example.com commit -q --allow-empty -m theirs\n%s\n' "$1" "$2" >"$HOME/on-sleep"
  "$CHAT" watch >/dev/null
  closed "my-app-$1"
}
late late1 ''
eq "起動の直前にもう一度確かめる" "0 no" "$(launched late1) $([[ -e $HOME/on-sleep ]] && echo yes || echo no)"
"$CHAT" watch >/dev/null
eq "トークンの複製も残さない" no "$([[ -e $ST/projects/my-app-late1/discord/.env ]] && echo yes || echo no)"
eq "止めたことは、次の watch が知らせる" 1 "$(grep -c 'allow my-app-late1' "$HOME/messages")"
late late2 "echo broken >'$ST/auto.json'"
eq "auto.json が読めなければ、確かめる側にする" "0 no" "$(launched late2) $([[ -e $HOME/on-sleep ]] && echo yes || echo no)"
"$CHAT" watch >/dev/null 2>&1
eq "auto.json は作り直す" 1 "$(jq --arg p "$HOME/src/late2" 'has($p)' "$ST/auto.json" | grep -c true)"
g -C "$M" worktree add -q -b late3 "$HOME/src/late3"
"$CHAT" watch >/dev/null
wait_launched late3
eq "変わらなければ起動する" 1 "$(launched late3)"
cp "$M/.git/config" "$W/config"
g -C "$M" worktree add -q -b late4 "$HOME/src/late4"
: >"$HOME/messages"
touch "$HOME/deny" # チャンネルを作る前に止めて、見つけただけの状態にする
"$CHAT" watch >/dev/null 2>&1 || true
rm "$HOME/deny"
echo '[broken' >"$M/.git/config"
"$CHAT" sync >/dev/null 2>&1
"$CHAT" watch >/dev/null 2>&1
eq "git が失敗して確かめられなければ、動かさず、allow も勧めない" "0 0" "$(wins | grep -c late4) $(grep -c 'allow' "$HOME/messages")"
cp "$W/config" "$M/.git/config"
"$CHAT" watch >/dev/null
eq "直れば動く" 1 "$(wins | grep -c late4)"
for n in 1 2 3 4; do g -C "$M" worktree remove --force "$HOME/src/late$n"; done
"$CHAT" watch >/dev/null
: >"$HOME/messages"

# bare の .git
repo "$W/seed"
mkdir "$HOME/src/bb" && g clone -q --bare "$W/seed" "$HOME/src/bb/.git"
g -C "$HOME/src/bb" worktree add -q "$HOME/src/bb/main" main
"$CHAT" watch >/dev/null
eq "bare なら worktree だけを対象にする" bb-main "$(wins | tr , '\n' | grep '^bb')"
cp "$HOME/src/bb/.git/config" "$W/config"
echo '[broken' >"$HOME/src/bb/.git/config"
eq "bare でも、git の失敗で止めない" "0 bb-main" "$(rc "$CHAT" watch) $(wins | tr , '\n' | grep '^bb')"
cp "$W/config" "$HOME/src/bb/.git/config"
rm -rf "$HOME/src/bb"
"$CHAT" watch >/dev/null

# ほかのプロジェクトのチャンネルを、名前で取らない
jq 'map(if .name == "my-app" then .name = "zed" else . end)' "$HOME/remote.json" >"$W/t" && mv "$W/t" "$HOME/remote.json"
repo "$HOME/src/zed"
for _ in 1 2 3; do ("$CHAT" sync >/dev/null 2>&1 && echo ok >>"$W/synced") & done
wait
eq "同時に sync しても、どれも失敗しない" 3 "$(wc -l <"$W/synced")"
eq "同じチャンネルを 2 つのプロジェクトで使わない" 0 "$(jq '[.[]] | length - (unique | length)' "$ST/channels.json")"
eq "同時に sync しても、チャンネルを二重に作らない" 2 "$(jq 'map(select(.name == "zed")) | length' "$HOME/remote.json")"
eq "ウィンドウも二重に作らない" 1 "$(wins | tr , '\n' | grep -c '^zed$')"

# Discord の API が失敗しているとき
touch "$HOME/deny"
repo "$HOME/src/new"
rm -rf "$HOME/src/zed"
echo '{"dmPolicy":"allowlist","allowFrom":["99"]}' >"$HUB/access.json"
eq "API の失敗は知らせる" 43 "$(rc "$CHAT" watch)"
eq "話しかけてよい人の変更は反映する" '["99"]' "$(jq -c '.groups[].allowFrom' "$ST/projects/my-app/discord/access.json")"
eq "消えたものは止める" 0 "$(wins | tr , '\n' | grep -c '^zed$')"
n=$(wc -l <"$HOME/curl.args")
"$CHAT" watch >/dev/null
eq "同じ失敗を毎分は繰り返さない" "$n" "$(wc -l <"$HOME/curl.args")"
rm "$HOME/deny"
"$CHAT" sync >/dev/null
eq "直ったら sync で反映する" 1 "$(wins | tr , '\n' | grep -c '^new$')"
echo '{"dmPolicy":"allowlist","allowFrom":["42"]}' >"$HUB/access.json"

# 信頼の確認で止まっているとき
printf '\n[[project]]\nname = "back"\npath = "~/src/b\\\\s"\ndiscord = false\n' >>"$TOML"
repo "$HOME/src/b\\s"
echo "$HOME/src/aaa" >"$HOME/untrusted"
tmux -L agent-devkit-chat kill-window -t chat:aaa # 開き直して、確認の画面を出す
"$CHAT" watch >/dev/null
for _ in $(seq 50); do tmux -L agent-devkit-chat capture-pane -p -t chat:aaa | grep -q 'trust this' && break; command sleep 0.1; done
"$CHAT" watch >/dev/null
"$CHAT" watch >/dev/null
eq "承認を待っていることを、そのチャンネルに 1 回だけ知らせる" 1 "$(grep -c 'attach aaa' "$HOME/messages")"
eq "\\ を含むパスでも false が効く" 0 "$(wins | grep -c 'b-s')"
eq "ほかのチャンネルには出さない" 1 "$(grep -c "/messages" "$HOME/messages")"

# 話しかけてよい人の変更は、watch が反映する
echo '{"dmPolicy":"allowlist","allowFrom":["44"]}' >"$HUB/access.json"
"$CHAT" watch >/dev/null
eq "登録の変更も watch が反映する" '["44"]' "$(jq -c '.groups[].allowFrom' "$ST/projects/my-app/discord/access.json")"
echo '{"allowFrom":{"a":1}}' >"$HUB/access.json"
eq "登録の形が壊れていれば止める" "0 hub" "$(rc "$CHAT" watch) $(wins)"
echo '{"dmPolicy":"allowlist","allowFrom":["42"]}' >"$HUB/access.json"
sed -i '/^discord_auto/d; /^discord_max/d; /"secret"/,$d' "$TOML"
sed -i '$d' "$TOML" # 最後に残る [[project]]

# 一覧の書き間違い
cp "$TOML" "$W/toml"
printf '\n[[project]]\nname = ""\npath = "~/src/beta"\ndiscord = true\n' >>"$TOML"
eq "名前が空なら、場所の分かるエラーにする" "yes 1" "$([[ $(rc "$CHAT" sync) != 0 ]] && echo yes) $(grep -c 'name と path を確かめて.*src/beta' "$W/out")"
cp "$W/toml" "$TOML"

# 全体の窓口だけが終わったとき
sed -i 's/discord = false/discord = true/' "$TOML"
"$CHAT" sync >/dev/null
eq "(準備) プロジェクトが動いている" alpha,beta,gamma,hub "$(wins)"
tmux -L agent-devkit-chat kill-window -t chat:hub
for _ in $(seq 50); do "$CHAT" status >/dev/null || break; command sleep 0.1; done
eq "サーバーごと終わる (systemd が起動し直す)" stopped "$("$CHAT" status || true)"

# 一覧が壊れているとき
echo '[[[broken' >"$TOML"
start
eq "一覧が壊れていても全体の窓口は動く" 0 "$(rc "$CHAT" status)"
eq "watch は失敗し、何も変えない" "1 hub" "$(rc "$CHAT" watch) $(wins)"

echo "---"
echo "ok: $pass, NG: $fail"
((fail == 0))
