#!/usr/bin/env bash
# agent-devkit を入れる (一般ユーザー、冪等)
#   bash install.sh
# 1. home-manager の設定をビルドして有効にする (既存のファイルとぶつかったら *.hm-bak に退避)
# 2. ~/.bashrc に、生成した bashrc を読み込む 1 行を足す
# 3. ~/.claude/settings.json に Notification hook を足す (他のツールの hook は残す)
set -euo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
step() { printf '\n== %s\n' "$*"; }

command -v nix >/dev/null || { echo "nix がありません"; exit 1; }

# ダッシュボードの受け口のトークン。サービスが起動の条件にしているので、先に作る
mkdir -p "$HOME/.secrets" && chmod 700 "$HOME/.secrets"
if [[ ! -s $HOME/.secrets/dashboard-ingest ]]; then
  (umask 077 && head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n' >"$HOME/.secrets/dashboard-ingest")
fi

step "1. home-manager"
out=$(nix build --extra-experimental-features 'nix-command flakes' --no-link --print-out-paths --impure "$REPO#homeConfigurations.default.activationPackage")
HOME_MANAGER_BACKUP_EXT=hm-bak "$out/activate"

step "2. ~/.bashrc"
line='[ -f "$HOME/.config/agent-devkit/bashrc" ] && . "$HOME/.config/agent-devkit/bashrc"  # agent-devkit'
if grep -qF '# agent-devkit' "$HOME/.bashrc" 2>/dev/null; then
  echo "設定済み"
else
  printf '\n%s\n' "$line" >>"$HOME/.bashrc"
  echo "1 行足しました"
fi

step "3. Claude Code の hook"
settings="$HOME/.claude/settings.json"
mkdir -p "$HOME/.claude"
[[ -s $settings ]] || echo '{}' >"$settings"
jq empty "$settings" 2>/dev/null || { echo "$settings が JSON として読めません。直してから再実行してください"; exit 1; }
backed_up=false

# add_hook <イベント> <コマンド> <hook の JSON>: 同じコマンドが無ければ足す (他のツールの hook は残す)
add_hook() {
  local event=$1 cmd=$2 hook=$3 tmp
  if jq -e --arg e "$event" --arg c "$cmd" '[.hooks[$e][]?.hooks[]?.command] | index($c)' "$settings" >/dev/null; then
    if jq -e --arg e "$event" --argjson h "$hook" '[.hooks[$e][]?.hooks[]? | select(.command == $h.command)] | all(. == $h)' "$settings" >/dev/null; then
      echo "$event: 設定済み"
      return
    fi
    # 同じコマンドで設定 (timeout など) が古ければ置き換える
    if ! $backed_up; then cp "$settings" "$settings.bak-$(date +%Y%m%d%H%M%S)"; backed_up=true; fi
    tmp=$(mktemp "$settings.XXXXXX")
    jq --arg e "$event" --argjson h "$hook" '.hooks[$e] |= map(.hooks |= map(if .command == $h.command then $h else . end))' "$settings" >"$tmp"
    cat "$tmp" >"$settings" && rm -f "$tmp"
    echo "$event: 更新しました"
    return
  fi
  if ! $backed_up; then
    cp "$settings" "$settings.bak-$(date +%Y%m%d%H%M%S)"
    backed_up=true
  fi
  tmp=$(mktemp "$settings.XXXXXX")
  jq --arg e "$event" --argjson h "$hook" '.hooks[$e] = ((.hooks[$e] // []) + [{hooks: [$h]}])' "$settings" >"$tmp"
  cat "$tmp" >"$settings" && rm -f "$tmp"  # シンボリックリンクでもリンク先に書く
  echo "$event: 足しました"
}

bin="$HOME/.nix-profile/bin"
add_hook Notification "$bin/agent-devkit-notify" \
  "$(jq -n --arg c "$bin/agent-devkit-notify" '{type: "command", command: $c, async: true, timeout: 10}')"
# verify は同期で待つ (block を返すため)。上限は verify 自体のタイムアウト (600 秒 + kill までの 10 秒) と木のハッシュの時間より長くする
add_hook Stop "$bin/agent-devkit-verify-gate" \
  "$(jq -n --arg c "$bin/agent-devkit-verify-gate" '{type: "command", command: $c, timeout: 700}')"

# tmux の HUD とダッシュボードのための状態の記録 (設計書 §6.2、§6.3)。async なので Claude Code を待たせない
hud_hook=$(jq -n --arg c "$bin/agent-devkit-hud-event" '{type: "command", command: $c, async: true, timeout: 5}')
for ev in SessionStart UserPromptSubmit PreToolUse PostToolUse PostToolUseFailure PermissionRequest \
  Notification Stop StopFailure SubagentStart SubagentStop SessionEnd; do
  add_hook "$ev" "$bin/agent-devkit-hud-event" "$hud_hook"
done

# statusLine: 1 つしか置けないので、元のコマンドを退避して agent-devkit のものから続けて呼ぶ (§6.2)
statusline="$bin/agent-devkit-statusline"
chain="${XDG_CONFIG_HOME:-$HOME/.config}/agent-devkit/statusline-chain"
current=$(jq -r '.statusLine.command // ""' "$settings")
if [[ $current == *agent-devkit-statusline* ]]; then
  echo "statusLine: 設定済み"
else
  mkdir -p "${chain%/*}"
  if [[ -n $current ]]; then  # 上の条件で、agent-devkit 自身は退避しない
    printf '%s\n' "$current" >"$chain"
    echo "statusLine: 元のコマンドを $chain に退避しました"
  fi
  if ! $backed_up; then cp "$settings" "$settings.bak-$(date +%Y%m%d%H%M%S)"; backed_up=true; fi
  tmp=$(mktemp "$settings.XXXXXX")
  jq --arg c "$statusline" '.statusLine = ((.statusLine // {}) + {type: "command", command: $c})' "$settings" >"$tmp"
  cat "$tmp" >"$settings" && rm -f "$tmp"
  echo "statusLine: 替えました"
fi

# トークン量を受け口に送る (§6.2)。ほかの送り先に送る設定がすでにあれば、触らない
otel=$(jq -n '{CLAUDE_CODE_ENABLE_TELEMETRY: "1", OTEL_METRICS_EXPORTER: "otlp", OTEL_EXPORTER_OTLP_METRICS_PROTOCOL: "http/json",
  OTEL_EXPORTER_OTLP_METRICS_ENDPOINT: "http://127.0.0.1:8791/v1/metrics", OTEL_METRIC_EXPORT_INTERVAL: "10000"}')
headers="$bin/agent-devkit-otel-headers"
if jq -e --argjson o "$otel" --arg h "$headers" '(.env // {}) as $e | .otelHeadersHelper == $h and ($o | to_entries | all($e[.key] == .value))' "$settings" >/dev/null; then
  echo "トークン量: 設定済み"
elif jq -e --argjson o "$otel" --arg h "$headers" '(.otelHeadersHelper // $h) != $h
    or (.env // {} | to_entries | any((.key | test("^OTEL_|^CLAUDE_CODE_ENABLE_TELEMETRY$")) and $o[.key] != .value))' "$settings" >/dev/null; then
  echo "トークン量: 別の OpenTelemetry の設定があるので、変えませんでした"
else
  if ! $backed_up; then cp "$settings" "$settings.bak-$(date +%Y%m%d%H%M%S)"; backed_up=true; fi
  tmp=$(mktemp "$settings.XXXXXX")
  jq --argjson o "$otel" --arg h "$headers" '.env = ((.env // {}) + $o) | .otelHeadersHelper = $h' "$settings" >"$tmp"
  cat "$tmp" >"$settings" && rm -f "$tmp"
  echo "トークン量: 足しました (次に起動したセッションから記録します)"
fi

[[ -r $HOME/.secrets/discord.env ]] || echo "メモ: 通知を使うには ~/.secrets/discord.env に DISCORD_WEBHOOK_URL=... を書く (chmod 600)"
