#!/usr/bin/env bash
# scripts/check-public.sh のテスト。git worktree の中でも、リポジトリの本体の個人のパターンで止まるか
#   bash tests/check-public.sh
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
W=$(mktemp -d)
trap 'rm -rf "$W"' EXIT
export HOME="$W" GIT_CONFIG_NOSYSTEM=1
# フックの中から動かしても、呼び出し元のリポジトリに触らない
unset GIT_DIR GIT_INDEX_FILE GIT_WORK_TREE GIT_COMMON_DIR GIT_PREFIX GIT_CONFIG_GLOBAL XDG_CONFIG_HOME
git config --global user.name t
git config --global user.email t@example.com
git config --global init.defaultBranch main

pass=0 fail=0
eq() { # eq <説明> <期待> <実際>
  if [[ $2 == "$3" ]]; then pass=$((pass + 1)); echo "ok   $1"
  else fail=$((fail + 1)); echo "NG   $1 (期待 '$2'、実際 '$3')"; fi
}
rc() { "$@" >"$W/out" 2>&1 && echo 0 || echo $?; }
has() { if [[ $(<"$W/out") == *"$1"* ]]; then echo yes; else echo no; fi; }

R="$W/my repo"
git init -q "$R"
cd "$R"
mkdir scripts .githooks
# Nix の store の bash でも動くよう、shebang を今の bash にする
for f in scripts/check-public.sh .githooks/pre-commit; do
  { printf '#!%s\n' "$(command -v bash)"; tail -n +2 "$HERE/$f"; } >"$f"
  chmod +x "$f"
done
echo /local/ >.gitignore
git add -A
git commit -qm init
git config core.hooksPath .githooks
git worktree add -q -b wt "$W/wt"

eq "個人のパターンが無ければ、そのことを知らせて共通だけで検査する" "0 yes" "$(rc scripts/check-public.sh) $(has 共通パターンだけ)"
mkdir local
echo '# コメントだけ' >local/private-patterns.txt
eq "パターンが 1 つも無いときも、そのことを知らせる" "0 yes" "$(rc scripts/check-public.sh) $(has 共通パターンだけ)"
printf 'crlf-host\r\n' >local/private-patterns.txt
echo crlf-host >note.txt
git add note.txt
eq "改行が CRLF でも効く" 1 "$(rc scripts/check-public.sh --staged)"
echo clean >note.txt
eq "作業ツリーで消しても、commit しようとしている内容で止まる" 1 "$(rc git commit -qm note)"
git reset -q --hard
printf '# コメント\n\nhimitsu-host\nlast-line' >local/private-patterns.txt # 最後の行に改行が無い

commit() { # commit <場所> <内容>
  echo "$2" >"$1/note.txt"
  git -C "$1" add note.txt
  rc git -C "$1" commit -qm note
  git -C "$1" reset -q --hard
}
eq "本体で止まる" 1 "$(commit "$R" 'ssh himitsu-host')"
eq "worktree でも、本体のパターンで止まる" 1 "$(commit "$W/wt" 'ssh Himitsu-Host')"
eq "見つかった文字列は出さない" "yes no" "$(has note.txt:1) $(has Himitsu)"
eq "最後の行のパターンも使う" 1 "$(commit "$W/wt" last-line)"
eq "関係ない内容は通る" 0 "$(commit "$W/wt" hello)"
eq "共通だけの検査とは言わない" no "$(has 共通パターンだけ)"
mkdir "$W/wt/local"
echo only-here >"$W/wt/local/private-patterns.txt"
eq "worktree に自分のパターンがあれば、それも使い" 1 "$(commit "$W/wt" only-here)"
eq "本体のものも使う" 1 "$(commit "$W/wt" himitsu-host)"
mkdir -p "$W/wt/sub"
echo himitsu-host >"$W/wt/sub/a"
git -C "$W/wt" add sub/a
cd "$W/wt/sub"
eq "フックでなく、下のディレクトリから動かしても見つける" 1 "$(rc ../scripts/check-public.sh)"

echo "---"
echo "ok: $pass, NG: $fail"
((fail == 0))
