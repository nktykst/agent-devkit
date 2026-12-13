#!/usr/bin/env bash
# 公開してよい状態か検査する: git に入る (追跡中 + staged) ファイルから個人情報らしい文字列を探す。
#   scripts/check-public.sh            # 作業ツリーの追跡ファイルを検査
#   scripts/check-public.sh --staged   # コミットしようとしている内容を検査 (pre-commit フック用)
# パターン: 共通 (下記) + local/private-patterns.txt (個人の名前・ホスト名など。git 管理外)
#   git worktree には local/ が無いので、リポジトリの本体のものも使う
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"

patterns=(
  '\b100\.(6[4-9]|[7-9][0-9]|1[01][0-9]|12[0-7])\.[0-9]{1,3}\.[0-9]{1,3}\b'  # Tailscale の IP
  '\btail[0-9a-f]{6}\b'                                                       # tailnet ID
  '/home/[a-z_][a-z0-9_-]*(/|\b)'                                              # ホームの絶対パス (Linux)
  '/Users/[A-Za-z0-9_.-]+(/|\b)'                                              # ホームの絶対パス (macOS)
  '\bfd7a:115c:a1e0:'                                                          # Tailscale の IPv6
  '-----BEGIN [A-Z ]*PRIVATE KEY-----'
  'discord(app)?\.com/api/webhooks/'
  '^(export +)?[A-Z_]*(TOKEN|SECRET|PASSWORD)=[^$ ].+'                         # shell / .env
  '(^|[^a-z0-9])[a-z_]*(token|secret|password) *[:=] *"?[A-Za-z0-9_\-]{16,}'                    # YAML / TOML
)
main=$(git rev-parse --path-format=absolute --git-common-dir)
main=${main%/*}
private=()
common=${#patterns[@]}
for f in "$PWD/local/private-patterns.txt" "$main/local/private-patterns.txt"; do
  if [[ -f $f && $f != "${private[0]:-}" ]]; then private+=("$f"); fi
done
for f in "${private[@]}"; do
  while IFS= read -r line || [[ -n $line ]]; do
    line=${line%$'\r'}
    [[ -z $line || $line == \#* ]] || patterns+=("$line")
  done <"$f"
done
if ((${#patterns[@]} == common)); then
  echo "注意: local/private-patterns.txt が無いか空なので共通パターンだけで検査します" >&2
fi

args=(-n -I -i -E)
for p in "${patterns[@]}"; do args+=(-e "$p"); done
scope=()
[[ ${1:-} == --staged ]] && scope=(--cached)
# 終了コード: 0 = ヒットあり、1 = ヒットなし、それ以外 = 異常 (不正な正規表現など)。異常は失敗にする
rc=0
hits=$(git grep "${scope[@]}" "${args[@]}" -- . ':!*.lock') || rc=$?
if (( rc > 1 )); then
  echo "check-public: git grep が異常終了しました (rc=$rc)。local/private-patterns.txt の正規表現を確認してください" >&2
  exit 2
fi
if (( rc == 0 )); then
  # 秘密を CI のログに再掲しないよう、ファイル名と行番号だけ出す
  echo "個人情報らしい文字列が見つかりました (local/ か CLAUDE.local.md に移してください):" >&2
  cut -d: -f1,2 <<<"$hits" >&2
  exit 1
fi
echo "check-public: OK"
