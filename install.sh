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
cmd="$HOME/.nix-profile/bin/agent-devkit-notify"
mkdir -p "$HOME/.claude"
[[ -s $settings ]] || echo '{}' >"$settings"
jq empty "$settings" 2>/dev/null || { echo "$settings が JSON として読めません。直してから再実行してください"; exit 1; }
if jq -e --arg c "$cmd" '[.hooks.Notification[]?.hooks[]?.command] | index($c)' "$settings" >/dev/null; then
  echo "設定済み"
else
  cp "$settings" "$settings.bak-$(date +%Y%m%d%H%M%S)"
  tmp=$(mktemp "$settings.XXXXXX")
  jq --arg c "$cmd" '.hooks.Notification = ((.hooks.Notification // []) + [{hooks: [{type: "command", command: $c, async: true, timeout: 10}]}])' \
    "$settings" >"$tmp"
  cat "$tmp" >"$settings" && rm -f "$tmp"  # シンボリックリンクでもリンク先に書く
  echo "Notification hook を足しました"
fi

mkdir -p "$HOME/.secrets" && chmod 700 "$HOME/.secrets"
[[ -r $HOME/.secrets/discord.env ]] || echo "メモ: 通知を使うには ~/.secrets/discord.env に DISCORD_WEBHOOK_URL=... を書く (chmod 600)"
