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

## tmux の HUD

tmux の下の帯に、Claude Code のエージェントの数（作業中、許可待ち、待機）と、プランの使用率（5 時間 / 7 日）、リセットまでの時間が出る。

| キー | 動き |
|---|---|
| `prefix f` | `~/src` と `~/work` の中のフォルダを選び、その tmux セッションへ移る（無ければ作る） |
| `prefix a` | エージェントの一覧から選び、その Claude の画面へ移る |

`install.sh` が Claude Code の hook と statusLine を足す。元の statusLine は `~/.config/agent-devkit/statusline-chain` に退避し、続けて呼ぶ。使用率は、どれかのセッションが応答したときに更新される。workspace は `AGENT_DEVKIT_WORKSPACES`（空白区切り）で変えられる。

## 管制ダッシュボード

全エージェントの状態、プランの使用率、プロジェクトごとの worktree・PR・Issue・CI・`just verify` の結果を 1 画面で見る（設計書 §6）。見るだけで、操作はできない。

`install.sh` を実行すると、systemd のユーザーサービス `agent-devkit-dashboard` が `http://127.0.0.1:8790` で動く。iPhone から見るには、dev ホストで 1 回だけ次を実行し、表示された URL を開く。

```bash
sudo tailscale serve --bg --https=8790 http://127.0.0.1:8790
```

- **出すプロジェクト:** `~/.config/agent-devkit/projects.toml` の `[[project]]`（`name` と `path`）。出したくないものには `dashboard = false` を書く。
- **`tailscale serve` の前に見直す:** 一覧は Discord の機能と共用で、登録済みのものは既定で全部出る。仕事の案件など、見えて困るものを先に外す。
- **リストに無いプロジェクト:** セッションだけを「その他」として出す。名前、ブランチ、ツール名は出さない。
- **見える範囲:** tailnet の全端末から見える。ブランチ名、commit・Issue・PR の題名が出る。
- **トークンとコスト:** `install.sh` の後に起動したセッションから記録する。金額は API の定価での換算で、定額プランの請求額ではない。記録は dev ホストの `~/.local/state/agent-devkit/dashboard/usage.db` だけに置く。受け口は `127.0.0.1:8791` なので、`tailscale serve` で出さない。
- **最近のセッション:** 開くと、ツールの順番、かかった時間、許可待ち、失敗、サブエージェントの動きが出る。コマンドやプロンプトの中身は記録しない。14 日で消える。
- **GitHub の情報:** `gh` のログインを使い、画面を開いている間だけ 5 分おきに取る。

## Web アプリのプレビュー

開発中の Web アプリを起動し、tailnet の中の PC とスマホのブラウザで開けるようにする。Claude に「画面を見せて」と頼むか、worktree の中で打つ。

```bash
agent-devkit-preview up      # 起動して URL を出す
agent-devkit-preview down    # 止める (--volumes でデータも消す)
agent-devkit-preview list
agent-devkit-preview logs
```

- **準備:** `tailscale serve` を sudo なしで使えるように、1 回だけ `sudo tailscale set --operator=$USER` を実行する。
- **Docker Compose:** `compose.yaml` があれば使う。worktree ごとに別のコンテナ、ネットワーク、データになるので、同時に開いて見比べられる。普段の `docker compose up` ともぶつからない。画面以外のポート（データベースなど）はホストに出さない。
- **分かれないもの:** ホストのディレクトリを直接使う指定（bind mount）は、元の場所のまま。ソースの編集がすぐ反映される代わりに、アプリがそこへ書いたファイルは普段の起動と共有する。データベースの既知の置き場所（`/var/lib/mysql` など。イメージをそのまま使うサービスでは `/data` も）だけは、プレビュー専用の空のデータに替え、起動のときに知らせる。
- **起動しない構成:** `external` のネットワークとボリューム、外のコンテナへの参照、場所を固定したボリューム、`network_mode: host`、`macvlan`。ほかの環境に触るか、ポートを閉じられないため。`subnet` を固定したネットワークは、普段の起動と同時には使えない。
- **データが消えるとき:** worktree を消すか `git worktree move` で移すと、プレビューのデータも自動で消える。
- **見せるポート:** 1 つに決められないときは `--service web:8000` を付けるか、`projects.toml` の `[[project]]` に `preview_service = "web:8000"` と書く。
- **Compose を使わないもの:** `preview_command = "npx vite --host 127.0.0.1 --port $PORT --strictPort"` のように書く。
- **`localhost` に見せる:** アプリからは `localhost` で開いているように見えるので、`ALLOWED_HOSTS` などを変えなくてよい。画面の中から `http://localhost:別のポート` を直接呼ぶアプリは動かないので、開発サーバーのプロキシを使う。
- **Cookie:** URL はポートだけが違うので、2 つのプレビューで同じ名前の Cookie を共有する。片方のログインでもう片方が切れるときは、プライベートタブで開く。
- **つなぎ先:** 本番や共有の環境につながる設定のまま起動しない。プレビューは tailnet の全端末から触れる。
- **止まったとき:** アプリが止まると、2 分以内に公開をやめる。PC の再起動の後も止まったままになる。もう一度 `up` すると、同じ URL で開ける。

## スマホの Discord から話しかける

Claude Code の Channels（research preview）の公式 Discord プラグインを使い、dev ホストの Claude Code に Discord の DM で話しかける。進み具合を聞いたり、次の作業を言葉で頼んだりするためのもので、コマンドは PC から打つ。dev ホストから Discord へ外向きにつなぐだけなので、ポートは開けない。

1. **ボットを作る**（[Discord Developer Portal](https://discord.com/developers/applications)）
   - **アプリとトークン:** New Application を作り、Bot の画面で Reset Token を押してトークンを控える。
   - **Public Bot をオフにする:** 既定ではオンで、他人も自分のサーバーにボットを入れられる。
   - **Message Content Intent をオンにする:** Privileged Gateway Intents の中にある。
   - **権限を選ぶ:** OAuth2 → URL Generator で `bot` を選び、権限は View Channels、Send Messages、Send Messages in Threads、Read Message History、Attach Files、Add Reactions にする。
   - **サーバーに入れる:** 生成された URL を開き、自分だけのサーバーにボットを入れる。DM を送るには、ボットとサーバーを共有している必要がある。
2. **dev ホストで `agent-devkit-chat setup`**
   - プラグインを入れ、トークンを聞いて `~/.claude/channels/discord/.env`（600）に保存し、サービスを起動する。
   - プラグインは専用の作業ディレクトリ（`~/.local/state/agent-devkit/chat/workspace`）だけで有効にする。user scope で入れると、普段のセッションでも毎回ボットが Discord に接続してしまう。
   - トークンは秘密情報なので、チャットや repo に貼らない。
3. **最初の 1 回だけ:** `agent-devkit-chat attach` で中に入り、ディレクトリの信頼を承認する。
   - 抜けるときは `Ctrl-b d`。
   - tmux の中から入ったときは `Ctrl-b Ctrl-b d`。`Ctrl-b d` だと外側の tmux が抜けてしまう。
4. **ペアリング**
   - スマホからボットに DM を送ると、コードが返ってくる。
   - `agent-devkit-chat attach` で中に入り、`/discord:access pair <コード>` を実行する。
   - 続けて `/discord:access policy allowlist` を実行し、自分以外からのメッセージを受け付けないようにする。

### プロジェクトごとのチャンネル

DM は全体の窓口になる。これとは別に、プロジェクトごとのチャンネルを作り、そのプロジェクトのディレクトリで動く Claude と話せる。会話の文脈は、プロジェクトの間で混ざらない。

1. **プロジェクトを足す:** `agent-devkit-chat add ~/src/<プロジェクト>`。一覧は `~/.config/agent-devkit/projects.toml` にあり、`discord = true` のものが対象になる。
2. **チャンネルを作る:** `agent-devkit-chat sync`。
   - Discord の `projects` カテゴリの下にチャンネルを作り、プロジェクトごとに Claude を起動する。
   - ボットに「チャンネルの管理」の権限が要る。無ければ、招待し直すための URL が出る。
3. **最初の 1 回だけ:** `agent-devkit-chat attach <プロジェクト>` で中に入り、ディレクトリの信頼を承認する。
4. チャンネルで、ふつうに話しかける（メンションは要らない）。

- **外す:** 一覧の `discord` を `false` にして `sync` する。Claude は止まり、チャンネルは履歴ごと `archive` カテゴリへ移る。
- **会話をやり直す:** `~/.local/state/agent-devkit/chat/projects/<名前>/session` を消し、サービスを起動し直す。`/clear` でもその場では消えるが、起動し直すと前の会話に戻る。
- **話しかけてよい人を変えたとき:** `/discord:access` で変えると、1 分ほどでプロジェクトのチャンネルにも反映される（すぐ反映するなら `sync`）。
- **許可の確認:** プロジェクトの Claude が許可を求めたときは、Discord には出ない（公式プラグインの許可のボタンは DM にしか送られず、DM は全体の窓口だけが受けるため）。返事が来ないときは `agent-devkit-chat attach <プロジェクト>` で確かめる。
- **全体の窓口の許可のボタン:** プロジェクトの Claude も同じボットで接続しているので、DM のボタンを押すと「Not authorized.」と出て、「See more」の詳細が見られないことがある。Allow / Deny は全体の窓口に届く。詳細が見られないときは、`agent-devkit-chat attach` で内容を見てから答える。
- **チャンネルを見られる人:** サーバーに他の人がいれば、その人もチャンネルの会話を読める（話しかけても受け付けない）。自分だけのサーバーで使う。

#### リポジトリや worktree を足したら、自動でチャンネルを作る

`projects.toml` の先頭（最初の `[[project]]` より前）に、探す場所を書く。

```toml
discord_auto = ["~/src"]
# discord_max = 10   # 同時に動かす数の上限 (既定 10)

# 自動でも対象にしないもの (worktree も含む)
[[project]]
name = "client-work"
path = "~/src/client-work"
discord = false
```

1 分おきに調べ（`agent-devkit-chat-watch.timer`）、増減があったときだけ反映する。

- **対象:** 書いた場所の直下にある git リポジトリと、その `git worktree`（置き場所はホームディレクトリの中ならどこでもよい）。worktree のチャンネル名は `<リポジトリ>-<ブランチ>`。ブランチを切り替えても、最初に決めた名前のまま。
- **対象にしないもの:** 隠しディレクトリの中（`.claude/worktrees/` など）、ホームディレクトリの外（`/tmp` など）、ブランチの無い（detached の）worktree。エージェントが一時的に作る worktree のたびに Claude が増えるのを防ぐ。
- **会話を Discord に通したくないもの:** 探す場所に置く前に `discord = false` を書く。仕事や他の人のリポジトリは、探さない場所に置くほうが確実。
- **最初の承認:** 待っている間は、そのチャンネルに知らせが出る。承認は PC で行う。
  - **新しいリポジトリ:** フォルダの信頼の承認が 1 回要る（`agent-devkit-chat attach <名前>`）。
  - **worktree:** 元のリポジトリの信頼を引き継ぐ。最初に Claude を動かすときに、コミットがすべてリポジトリの本体（今のブランチか `origin` の既定のブランチ）に含まれていれば、そのまま動く。含まれないコミットがあれば、`agent-devkit-chat allow <名前>` まで動かさない。Claude を動かすと、そのブランチの設定（hook など）が確認なしに動くため。見るのはコミットだけで、未コミットの変更は見ない。
  - **他の人のブランチを見るとき:** 一度 Claude を動かした worktree で、他の人のブランチに切り替えたり取り込んだりしても、もう確かめない。`.claude/worktrees/` の下など、対象にならない場所で開く。
- **消したとき:** Claude が止まり、チャンネルは `archive` カテゴリへ移る。同じ名前で作り直すと、チャンネルも会話も戻る（別のリポジトリでも名前が同じなら、前の会話の続きになる）。
- **上限:** Claude を 1 つずつ常駐させるので、数に上限を付けている。超えた分は動かさず、`agent-devkit-chat status` に出る。
- **うまく反映されないとき:** 理由は `journalctl --user -u agent-devkit-chat-watch` に出る。一覧の読み取りに失敗したとき、探す場所が空に見えるときは、何も止めずに待つ。git が失敗するリポジトリは、その worktree も含めて前回のまま続け、ほかのリポジトリはふつうに反映する。worktree のコミットを確かめられないとき（git の失敗、まだコミットが無い）は、動かさずに理由だけを出す。Discord の API の失敗は 5 分おきにやり直す。すぐやり直すなら `agent-devkit-chat sync`。

**動き**
- **起動と再起動:** systemd のユーザーサービス `agent-devkit-chat` が、専用の tmux サーバーの中で `claude --channels plugin:discord@claude-plugins-official` を動かす。claude が終わったら起動し直す。5 分もたずに終わるのが続くときは、待ち時間を最大 30 分まで延ばす（journal に `agent-devkit-chat` として出る）。
- **会話の続き:** 前の会話があれば `--continue` で続ける。
- **ネットワーク:** 電源を入れた直後は、`discord.com` が引けるまで待ってから起動する。
- **電源を入れたときの自動起動:** linger が要る（`loginctl enable-linger`）。linger が無いと、ログインするまで起動せず、ログアウトすると止まる。
- **触れられる範囲:**
  - Claude が確認なしで読み書きできるのは、作業ディレクトリと `AGENT_DEVKIT_CHAT_ADD_DIRS`（既定は `~/src`、空白区切り）。起動のたびに、作業ディレクトリの `.claude/settings.local.json` の `permissions.additionalDirectories` に書く（`--add-dir` だと、起動のたびに確認が出て止まるため）。
  - これは境界ではない。Bash などを Discord のボタンで許可すれば、その外（`~/work` や `~/.secrets`）にも届く。外のパスに触れる許可は、内容を見てから押す。
  - 範囲を変えるときは、`systemctl --user edit agent-devkit-chat` で `[Service]` に `Environment=AGENT_DEVKIT_CHAT_ADD_DIRS=...` を足す。シェルで export しても、サービスには届かない。
- **home-manager switch:** 動いている会話を切らない。新しい版は次に起動したときから使う（すぐ使うなら `systemctl --user restart agent-devkit-chat`）。
- **止める:** `systemctl --user stop agent-devkit-chat`、無効にするなら `disable`。

**注意**
- **許可を出せる人:** Bash やファイルの編集の許可は、Discord のボタンで返せる。allowlist に入れた人は誰でも許可を出せるので、自分以外を入れない。
- **ファイルの添付:** プロジェクトの Claude は、チャンネルへの返事とファイルの添付を確認なしで行う。届くのは自分のチャンネルだけだが、鍵などの中身を送らせないよう、秘密を扱う作業は頼まない。
- **ボットのトークン:** トークンが漏れると、ボットになりすまされる。漏れたら Developer Portal で Reset Token を押し、`.env` を消して `agent-devkit-chat setup` をやり直す。
- **会話の扱い:** 会話と Claude の返事（コードの断片を含む）は Discord を通る。仕事の機密は触れられる範囲に入れない。
