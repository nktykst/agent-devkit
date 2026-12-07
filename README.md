# agent-devkit

AI コーディングエージェント（Claude Code）と開発するための、持ち運べる開発環境と検証基盤です。

- **リモート開発環境**: SSH（mosh + tmux）で入った先のマシンで、すべての開発を行う。ツールと dotfiles は Nix の home-manager で宣言的に管理する
- **検証基盤**: AI の「できました」を信じず、証拠を出させる。`just verify` による自動のゲート、スクリーンショット・動画・テスト結果をまとめた証拠のページ、ブランチごとのプレビュー URL で、人が確かめる手間を減らす
- **雛形**: テストと検証の仕組みがそろった状態からプロジェクトを始められる（まず Web。ML と CLI は必要になってから）

設計は [`docs/design.md`](docs/design.md) にあります。

## 入れ方（dev ホスト）

```bash
git clone https://github.com/nktykst/agent-devkit ~/src/agent-devkit
bash ~/src/agent-devkit/install.sh   # 一般ユーザーで実行。冪等
```

- home-manager でツール（tmux、mosh、Neovim、direnv、just、lazygit、ripgrep、fd、jq、awscli2）を入れる。既存の `.bashrc` と `.gitconfig` は管理せず、`.bashrc` には読み込みの 1 行だけを足す
- tmux は resurrect / continuum で 15 分ごとに配置を保存し、起動時に復元する
- Claude Code が作業を終えようとするたびに、リポジトリに `justfile` があれば `just verify` を実行し、通るまで終わらせない（Stop hook。結果は `~/.local/state/agent-devkit/verify/` に残る）
- Claude Code が入力を待つと Discord に通知する（`~/.secrets/discord.env` に `DISCORD_WEBHOOK_URL=...`）。他のツールの hook は残す
- 戻すときは `home-manager generations` で前の世代の `activate` を実行する

## 接続（Mac）

```bash
mosh -p 60000:60010 --server='~/.nix-profile/bin/mosh-server-devkit' <dev ホスト> -- tmux new -A -s main
```

UDP 60000–60010 は、dev ホスト側で tailnet からだけ許可しておく（[home-infra](https://github.com/nktykst/home-infra) の `host/devkit-root.sh`）。Mac には `brew install mosh`。
