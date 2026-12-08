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

mosh を使わない場合は `ssh -t <dev ホスト> tmux new -A -s main`。tmux の中で動かしているので、切れても入り直せば続きから使える。

## スマホの Discord から話しかける

Claude Code の Channels（research preview）の公式 Discord プラグインを使い、dev ホストの Claude Code に Discord の DM で話しかける。進み具合を聞いたり、次の作業を言葉で頼んだりするためのもので、コマンドは PC から打つ。dev ホストから Discord へ外向きにつなぐだけなので、ポートは開けない。

1. **ボットを作る**（[Discord Developer Portal](https://discord.com/developers/applications)）
   - New Application を作り、Bot の画面で Reset Token を押してトークンを控える。Privileged Gateway Intents の **Message Content Intent** をオンにする
   - OAuth2 → URL Generator で `bot` を選ぶ。権限は View Channels、Send Messages、Send Messages in Threads、Read Message History、Attach Files、Add Reactions
   - 生成された URL を開き、自分だけのサーバーにボットを入れる（DM を送るには、サーバーを共有している必要がある）
2. **プラグインを入れる**: `claude plugin install discord@claude-plugins-official --scope user`
3. **トークンを置く**: Claude Code の中で `/discord:configure <トークン>` を実行する。`~/.claude/channels/discord/.env` に保存される。トークンは秘密情報なので、チャットや repo に貼らない
4. **起動する**: `systemctl --user start agent-devkit-chat`。このファイルがあれば、次からは電源を入れたときに自動で起動する
5. **最初の 1 回だけ**: `agent-devkit-chat attach` で中に入り、作業ディレクトリ（既定は `~/src`、`AGENT_DEVKIT_CHAT_DIR` で変えられる）を信頼する。抜けるときは `Ctrl-b d`
6. **ペアリング**
   - スマホからボットに DM を送ると、コードが返ってくる
   - `agent-devkit-chat attach` で中に入り、`/discord:access pair <コード>` を実行する
   - 続けて `/discord:access policy allowlist` を実行し、自分以外からのメッセージを受け付けないようにする

**注意**
- **許可を出せる人:** Bash やファイルの編集の許可は、Discord のボタンで返せる。allowlist に入れた人は誰でも許可を出せるので、自分以外を入れない。
- **ボットのトークン:** トークンが漏れると、ボットになりすまされる。漏れたら Developer Portal で Reset Token を押し、`/discord:configure` で設定し直す。
- **会話の扱い:** 会話は Discord を通る。仕事の機密は Discord で送らない。
- **セッションの動き:** `agent-devkit-chat` は専用の tmux サーバーの中で `claude --channels plugin:discord@claude-plugins-official --continue` を動かし、claude が終わったら起動し直す。止めるときは `systemctl --user stop agent-devkit-chat` を使う。
