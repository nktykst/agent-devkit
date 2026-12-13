# agent-devkit 設計書 v1

最終更新: 2026-12-07

AI コーディングエージェント（Claude Code）と開発するための、**持ち運べる開発環境**と**検証基盤**。開発用のマシン（以下 **dev ホスト**。今は自宅の Ubuntu 機）に SSH で入り、開発をすべてそこで行う。手元の Mac は画面とキーボードだけにする。

ホスト側の設定（ufw、tailscale、Docker の基盤など）は別のリポジトリ（[home-infra](https://github.com/nktykst/home-infra)）で管理する。このリポジトリには、ユーザー権限だけで済み、特定の機械に依存しないものを置く。

## 0. 前提と要件

| 項目 | 内容 |
|---|---|
| 対象 | Web アプリ、ML、CLI・スクリプト、仕事の Docker 案件、自動化（AWS、LMS などの API） |
| 必須 | **テスト**。Web アプリでは画面のスクリーンショットと、実機（iPhone）での確認 |
| ボトルネック | AI の出力を人が確かめるところ。ここの手間を減らすのが一番の目的 |
| dev ホスト | Ubuntu（NixOS ではない）+ Nix。毎晩決まった時刻に電源が切れ、朝に自動で起動する |
| ネットワーク | Tailscale。外部に公開するポートは作らない |

## 1. リモート開発環境

| 項目 | 方針 |
|---|---|
| 接続 | **mosh + tmux**。回線の切り替えや Mac のスリープでも切れない。認証は既存の OpenSSH（鍵認証のみ）を使う |
| mosh の注意点 | ポートは UDP 60000–60010 に絞る（ホスト側の ufw で `tailscale0` からだけ許可）。クライアントは `mosh -p 60000:60010 --server=<home-manager のプロファイル>/bin/mosh-server`（非対話の ssh では home-manager の PATH が通らないため）。UTF-8 のロケールが必須。home-manager の環境変数は非対話の ssh では読まれないので、`LOCALE_ARCHIVE` を設定するラッパー（home-manager が入れる `mosh-server-devkit`）を `--server` に指定する。Mac が送ってくる `LC_CTYPE=UTF-8` は Linux では無効なので、ラッパーで消す |
| ツールと dotfiles | **Nix の home-manager を単独で使う**（`home/`）。`targets.genericLinux.enable = true`。tmux、mosh、Neovim、direnv + nix-direnv、just、lazygit、ripgrep、fd、jq、awscli2、diff のレビュー用 TUI（候補: tuicr、revdiff） |
| プロジェクトの環境 | 各プロジェクトに `flake.nix`（devShell）と `.envrc`（`use flake`）を置き、`cd` しただけでツールがそろうようにする。Python は uv、Node は devShell の Node を使う |
| セッション | プロジェクトごとに tmux のセッションを分ける。夜の電源オフに備えて、tmux-resurrect / continuum で配置を復元し、Claude Code は `claude --resume` で再開する |
| 並列作業 | 1 タスク = 1 git worktree = 1 tmux ウィンドウ。開発サーバーやテスト用 DB のポートはブランチ名から決める（`just port`）。並列で動かしてもぶつからない |
| スマホから | **Discord の DM で Claude Code に話しかける**（Channels の公式 Discord プラグイン、research preview）。進み具合を聞く、次の作業を言葉で頼む、許可をボタンで返す、ためのもので、コマンドは PC から ssh / mosh で打つ。dev ホストから Discord へ外向きにつなぐだけで、ポートは開けない。受け付けるのはペアリングした自分のアカウント（allowlist）からだけ。allowlist の人は許可も出せるので、自分以外は入れない。プラグインは専用の作業ディレクトリだけで有効にする（user scope だと普段のセッションでもボットが接続する）。確認なしで読み書きできるのは `~/src` など指定したディレクトリだけで、仕事の repo は入れない（境界ではなく、Bash などを許可すれば外にも届く）。専用の tmux サーバー（resurrect / continuum を読まない）の中で動かし、systemd のユーザーサービス（linger が前提）が電源を入れたときに起動する。起動の前に `discord.com` が引けるまで待つ（プラグインは起動時に接続できないと終了するため）。すぐ終わるのが続くときは待ち時間を延ばす。トークン（`~/.claude/channels/discord/.env`）が無ければ動かない。電源を切る前の会話は `--continue` で続ける。会話は Discord を通るので、仕事の機密は送らない |
| スマホから（プロジェクトごと） | **Discord のチャンネル 1 つに、Claude のセッションを 1 つ割り当てる**。プロジェクトのディレクトリで動かし、文脈を混ぜない。対象は `projects.toml`（§6.4 と同じ一覧）に `discord = true` と書いたものだけ。全部のセッションが同じボットで接続するので、Discord のイベントは全部に届く。プラグインの状態（`DISCORD_STATE_DIR`）をセッションごとに分け、`access.json` でチャンネルと送信者を絞る。プロジェクトのセッションは DM を受けない（受けると、1 通の DM で全部が動く）。その代わり、許可のボタンも届かない（公式プラグインは DM にしか送らない）。プラグインは user scope に入れたうえで無効にしておき、`--settings` でその起動だけ有効にする（普段のセッションではボットを動かさない）。プロジェクトの中には何も置かない。会話は専用の ID で続け（`--session-id` / `--resume`）、手で開いたセッションを拾わない。同じ作業ツリーを手元のセッションと取り合わないよう、変更は git worktree で行うよう指示する（強制はしない） |
| スマホから（自動） | `projects.toml` の `discord_auto` に書いた場所の直下を 1 分おきに調べ（systemd の timer）、git リポジトリと worktree の増減をチャンネルに反映する。名前はパスごとに最初の 1 回で決め、ブランチを切り替えても変えない。対象から外れたチャンネルは、消さずに `archive` カテゴリへ移す。隠しディレクトリの中、ホームの外、detached の worktree は、エージェントの一時的なものとみなして除く（チャンネルの Claude が worktree を作るたびに、次の Claude が起動するのを防ぐ）。探す場所が見えない、空に見えるときは、消えたとみなさずに失敗させる。git が失敗するリポジトリは、前回見つけたものをそのまま使い、ほかのリポジトリを巻き込まない。フォルダの信頼は自動で承認しない。中身を見ずに clone したリポジトリの設定や hook を、そのまま動かさないため。worktree は元のリポジトリの信頼を引き継ぎ、Claude Code は確認を出さない（実機で確認）。そこで、本体に無いコミットを含む worktree は、本人が `allow` するまで動かさない。確かめるのは最初に動かす直前までで、その後に取り込んだコミットは守らない |
| 通知 | Claude Code の hook（入力待ち・完了・verify の打ち切り）から Discord の webhook に送る。席を離れていても、待たせていることに気づける |
| アプリの公開 | アプリは `127.0.0.1` だけで待ち受け、**`tailscale serve` で tailnet に HTTPS で出す**。iPhone の Safari でも secure context になり、Service Worker やカメラなどを実機で試せる。ufw にポートの範囲を開ける必要もない。worktree ごとに **HTTPS のポートを分ける**（path で分けると、ルートのパスを前提にしたアプリが壊れるため）。使えるポートの制限は、実装のときに今のバージョンで確かめる。worktree を消すときは serve の設定も消す（自動の片付け）。前提として、一般ユーザーが serve を実行できるよう operator の設定と、tailnet の MagicDNS・HTTPS 証明書の有効化が要る（home-infra で行う）。HTTPS の証明書を発行すると、tailnet のホスト名が Certificate Transparency のログに載る |
| Docker | `ports:` は必ず `127.0.0.1:` に bind する。Docker が公開したポートは ufw を通らず、LAN 全体に出てしまうため。雛形と検査（`just verify` の lint）で守る。書き換えられない仕事の案件や `docker run -p` に備えて、ホスト側でも dockerd の既定の bind 先を `127.0.0.1` にする（home-infra） |

## 2. 認証情報

### 2.1 脅威モデル
**Claude は認証情報を使える、という前提に立つ。** Claude Code の `permissions.deny` で止められるのは、組み込みのファイルツールと、解析できる Bash コマンドだけ。`grep -r` やスクリプトの中からは読めてしまう。direnv が読み込んだ環境変数は、Claude が起動する子プロセスにすべて渡る（`env` で見える）。そのため、「Claude に読ませない」ことでは守らない。**Claude は人と同じ権限を使える前提に立ち、取り返しのつかない操作だけを確認で止め、残りのリスクは受け入れる**（下の「受け入れたリスク」）。

| 守りたいこと | 方法 |
|---|---|
| AWS で取り返しのつかない操作をしない | **Claude は、人が `aws login` したユーザーと同じ権限で動く**（2026-12-06 決定。普段の使い方を変えない）。そのうえで、壊す操作と権限を変える操作だけを、Claude Code の permission ルールの `ask` で毎回人に確認させる（§2.3） |
| 長く使える鍵を漏らさない | AWS は `aws login` の短命な認証情報（15 分ごとに更新、セッションは最大 12 時間）だけを使う。長期のアクセスキーは作らず、`~/.aws/credentials` に置かない |
| 値を会話やログに出さない | CLAUDE.md で、秘密の値を表示しないと決める。`permissions.deny` は「うっかり読む」のを減らす程度の補助として使う（`Read(~/.secrets/**)`、`Bash(direnv allow *)` など）。これを守りの本体だとは考えない |
| git に入れない | 秘密は `~/.secrets/<project>.env`（パーミッション 600）に置き、プロジェクトの `.envrc`（gitignore）から読む。リポジトリに置くのは `.env.example` だけ。pre-commit で混入を検査する |

**受け入れたリスク**（この方式で守るのは「壊す」ことだけで、「漏らす」ことは守らない）:
- **確認を通らない呼び出し方がある**。確認は Claude が実行するコマンドの文字列に対して効く。Python（boto3）や Node の SDK、シェルスクリプト、`sh -c '…'`、`python -m awscli` の中から AWS を呼ぶと、確認されずに実行される。Claude が悪意なく、スクリプトを書いて実行する形で削除することはありうる。`aws login` したユーザーが管理者なら、被害の範囲はアカウント全体になる
- **同じ Unix ユーザーで動くものすべてに、認証情報が渡る**。`~/.aws/login/cache` には一時的な認証情報と更新に必要な情報が入っていて、npm や pip の依存パッケージ（postinstall など）からも読める。持ち出されると、最大 12 時間、同じ権限で使われる。Claude を介さない経路なので、確認はまったく効かない
- **読み取りは確認しないので、データを持ち出される**。`secretsmanager get-secret-value`、`ssm get-parameter --with-decryption`、`s3 cp` などは確認なしで通る。Web ページ、Issue、API の応答、依存パッケージの文書などに仕込まれた指示（プロンプトインジェクション）で Claude が誘導されると、秘密を読んで外に送れる
- **作成は確認しない**。高い GPU インスタンスなどを作られても止まらない。AWS Budgets のアラートは数時間遅れて届くので、その分の課金は受け入れる
- **前提**: dev ホストでは、確認を飛ばすモード（bypassPermissions）を使わない。root ユーザーで `aws login` しない

**強化したくなったときの選択肢**（今は採らない）:
- 実験用の sandbox アカウントを AWS Organizations で分け、dev ホストではそこにだけ `aws login` する
- IAM の変更を禁止した Claude 用の IAM ユーザーを作り、dev ホストではそのユーザーで `aws login` する
- Claude Code の sandbox で `~/.aws` を拒否し、人が実行するコマンドだけが AWS に触れるようにする

### 2.2 具体的な扱い
- **AWS**: dev ホストには SSH で入っていてブラウザが無いので、`aws login --remote` を使う（表示された URL を Mac のブラウザで開き、コードを貼り付ける）。AWS CLI 2.32.0 以上が要り、IAM ユーザーには `SignInLocalDevelopmentAccess` のポリシーが要る。古い SDK が `aws login` の認証情報を読めない場合は、`credential_process` で渡す。仕事の AWS アカウントで同じ方式（人と同じ権限で Claude を動かす）にしてよいかも、下の「案件ごとに確認する」に含める。アカウントやプロファイルを使い分けるときは、`.envrc` の `AWS_PROFILE` で選ぶ。予算のアラート（AWS Budgets）を設定して、想定外の課金に早く気づけるようにする
- **API トークン**（LMS などの自動化）: 同じく `~/.secrets/<project>.env` から読み込む。トークンは、できるだけ読み取り専用や対象を絞ったものを発行する
- **Discord の webhook の URL** も秘密として `~/.secrets/` に置く
- **仕事用**: コードは `~/work/`、秘密は `~/.secrets/work/` に置く。ただし、**同じ Unix ユーザーなので強制力はない**（趣味のプロジェクトで動く Claude や依存パッケージからも読める）。案件に守秘の条件がある場合は、別の Unix ユーザーに分ける。仕事のコードに Claude Code を使ってよいかは、案件ごとに確認する

### 2.3 確認（取り返しのつかない操作の前に人に聞く）
次の種類のコマンドは、Claude が実行する前に毎回人に確認する。

**仕組み**: Claude Code の **PreToolUse hook**（`hooks/aws-guard`）で、Bash のコマンド全体に正規表現を当て、一致したら `ask` を返す。permission ルールの `ask` は書き方の一致で判定するので、よく使う呼び出し方を取りこぼす（`npx cdk deploy`、`npm run deploy`、`terraform -chdir=infra apply`、`aws s3 sync --delete` など）。また、ルールは deny → ask → allow の順に評価され、ask に一致すると allow で例外を作れない。hook なら、ラッパーや引数の位置に関係なく判定でき、例外も書ける。permission ルールは補助として併用する。

| 種類 | 対象の例 |
|---|---|
| 削除・停止 | `delete`、`terminate`、`remove`、`stop`、`schedule-key-deletion`、`batch-delete-*`、`s3 rm`、`s3 rb`、`s3 sync --delete`、`cloudformation delete-stack` |
| 権限の変更 | `iam` と `organizations` の書き込み（`create`、`attach`、`put`、`update`、`delete`、`add`）、`sts assume-role` |
| 公開範囲の変更 | `put-*-policy`、`put-bucket-acl`、`put-public-access-block`、`authorize-security-group-ingress`、`modify-*-attribute`（スナップショットや AMI の公開）、`lambda add-permission` |
| IaC の反映 | `terraform` / `tofu` の `apply` / `destroy`、`cdk deploy` / `destroy`（`npx`・`pnpm` 経由も）、`sam deploy`、`pulumi up` / `destroy`、`cloudformation deploy`、`deploy` という名前の npm script や just のレシピ |

読み取り（`describe`、`list`、`get`。IAM の読み取りも含む）と、作業用のリソースの作成は確認しない。止めすぎると、確認に慣れて中身を見ずに許可してしまうため。どちらのルールも、「セキュリティの境界ではない」（公式ドキュメント）ことを前提にする。

## 3. 検証基盤

**原則: AI の「できました」は信じない。証拠を出させ、人はコードより先に証拠を見る。** テストは必須とする。

### 3.1 約束（すべてのプロジェクト共通）
リポジトリのルートに `justfile` を置き、次のレシピをそろえる。言語が違っても、入口の名前は同じにする。

| レシピ | 中身 | いつ実行するか |
|---|---|---|
| `just verify` | lint、型チェック、ユニットテスト。**速いこと**（目安 1 分以内） | Stop hook で毎回 |
| `just verify-full` | `verify` + E2E（Web）・スモーク学習（ML）など、重いもの | PR を作る前と CI |
| `just evidence` | 人が見るための証拠を `.evidence/<branch>/` に作る | PR を作る前 |
| `just preview` | アプリを起動し、`tailscale serve` で URL を出して通知する（Web のみ） | 人が確かめたいとき |

### 3.2 層
1. **自動のゲート（Stop hook）**
   - Claude が作業を終えようとするたびに、`justfile` に `verify` のレシピがあれば `just verify` を実行する。レシピが無いリポジトリでは何もしない
   - 省略してよいのは「最後に verify が通ったときと、作業ツリーの**内容**がまったく同じ」場合だけ。内容のハッシュは、一時的な index に `git add -A` してから `git write-tree` で得る（追跡していないファイルも含み、HEAD やコミットの有無に左右されない）。「変更があるか」や `git status` の出力で判断すると、コミットしてから止まったときや、同じファイルをもう一度書き換えたときに素通りする
   - 失敗したら `{"decision": "block", "reason": <失敗の要約>}` を返して、完了させずに直させる
   - **`stop_hook_active` で処理を飛ばさない**。飛ばすと、2 回目以降の失敗が素通りする。毎回 verify を実行する
   - 無限ループは、セッションごとの連続失敗の回数で防ぐ。5 回続けて失敗したら完了を許し、「verify が失敗したまま止まった」と Discord に通知する（Claude Code 自体にも連続 continuation の上限がある）
   - 木のハッシュの限界: `git add -A` は gitignore されていないファイルを毎回 blob としてリポジトリに書く（大きなデータは gitignore する）。サブモジュールの中の未コミットの変更と、gitignore されたファイル（`.env`、生成物）の変化は見ない。verify がファイルを書き換える（整形など）と毎回やり直しになるので、verify は書き換えない検査だけにする
   - 5 回続けて失敗して止まったときは「諦めた」と記録し、そこから数え直す（次の Stop からはまた block する）。Discord に送るのは要約だけで、verify の出力は送らない（秘密が含まれうる）。Claude に返す出力は区切りで囲み、指示ではないと書く
   - 結果は、worktree ごとに記録する（成否、時刻、セッション、木のハッシュ、連続失敗の回数）。置き場所は `$XDG_STATE_HOME/agent-devkit/verify/` で、1 回ごとに 1 行を JSON Lines で足していく（履歴を残す）。§6 のダッシュボードもこれを読む
   - これで保証できるのは「検証を実行して通った」ことまで。正しさは 2〜4 で確かめる
2. **証拠の収集**（`just evidence`）
   - 共通: diff の要約、実行したコマンドとその出力、テストの結果
   - Web: Playwright の HTML レポート。主な画面について、デスクトップ（Chromium）とモバイル（WebKit の iPhone 相当のエミュレーション）のスクリーンショット・動画・trace、コンソールのエラーを集める。エミュレーションは Safari そのものではないので、最後は実機（5）で確かめる
   - ML: 小さいデータでの短い学習と、指標の JSON・グラフ
   - CLI・自動化: 代表的な入力に対する出力のスナップショット（golden file）。外部 API はモックでのテストと、本物に対する dry-run を分ける
   - 配信: **管制ダッシュボード（§6）の worktree の画面で見る**。証拠のための別の画面は作らない。`.evidence/<branch>/` には `manifest.json`（作った時刻、commit、木のハッシュ、項目の一覧）を置き、ダッシュボードはそれを読んで並べる。`.evidence/` は雛形の `.gitignore` に入れる（入れないと、証拠を書くだけで木のハッシュが変わる）
3. **独立したレビュー**: 実装の文脈を持たないサブエージェントに、diff・設計書・証拠だけを渡してレビューさせる
4. **人のレビュー**: ダッシュボードの worktree の画面で証拠を見てから、tmux の中のレビュー用 TUI で diff に行ごとのコメントを付け、そのまま Claude に返す
5. **実機での確認**（Web）: `just preview` で worktree ごとにアプリを起動し、URL を出す。Discord から頼まれたときは、頼まれたチャンネルに Claude が URL を返す。URL は `$XDG_STATE_HOME/agent-devkit/preview/` に worktree ごとに記録し、ダッシュボードの worktree の画面にも出す。止めたら公開もやめる（データも消すときは `agent-devkit-preview down --volumes`）。iPhone で実際に触って確かめる

**プレビューの作り（`agent-devkit-preview`）:**
- 経路は、ブラウザ → `tailscale serve`（HTTPS）→ Caddy（`127.0.0.1`）→ アプリ（`127.0.0.1`）。ポートは 9100〜9199 から worktree ごとに割り当て、次も同じものを使う。
- Caddy が `Host`、`Origin`、`Referer`、`Location` を書き換え、アプリからは `localhost` で開いているように見せる。`Origin` は、そのプレビュー自身の URL のときだけ書き換えるので、よそのページからの要求を断るアプリの守りは残る。
- Compose は `docker compose config` の結果を書き換えて使う。コンテナ名、ネットワーク名、ボリューム名、イメージ名を worktree ごとに分け、見せるもの以外の `ports` を外す。`network_mode: host`、`external` のネットワークとボリューム、外のコンテナへの参照、場所を固定したボリュームがあれば起動しない。bind mount は分かれないが、データベースの既知の置き場所だけは専用のボリュームに替える。
- `justfile` が無くても使えるよう、独立したコマンドにする。`justfile` を置くプロジェクトでは、`just preview` からこれを呼ぶ。
- 2 分おきの片付けで、止まったアプリの公開をやめる。アプリのポートは OS が一時的に配る範囲の外（19100〜19199）にし、空いたポートを別のものが使って公開されるのを防ぐ。
- データを消すのは、元のリポジトリの `git worktree list` から消えたときか、14 日続けて見えないときだけ。移動の途中やディスクが見えないだけのときは、止めるだけにする。
- 操作は worktree ごとに 1 つずつ。途中で止められたら、動きかけのものを片付ける。

### 3.3 Playwright の固定
dev ホストの Ubuntu は Playwright の公式サポートの範囲外になることがあるので、ブラウザは npm で入れず、**nixpkgs の `playwright-driver.browsers` を使う**。npm の `@playwright/test` は、それと同じバージョンに固定する。雛形でこの組み合わせを決めておく。

### 3.4 雛形
まず **Web の雛形**だけを `templates/web/` に作る。中身は `justfile`、`flake.nix`、`.envrc`、`.env.example`、Playwright の設定、CI、CLAUDE.md（テスト必須・証拠を出す・秘密を表示しない）。ML と CLI の雛形は、実際のプロジェクトで必要になってから足す。

後回しにするもの: 変更前のブランチとの見た目の差分、PR へのスクリーンショットの自動コメント。

## 4. リポジトリ構成（予定）

```
agent-devkit/
├─ docs/design.md
├─ home/          # home-manager の設定（ツール、dotfiles、tmux、Claude Code のユーザー設定）
├─ hooks/         # Claude Code の hook（verify のゲート、AWS の確認、通知）
├─ bin/           # just port / preview / evidence から呼ぶ小さなスクリプト
├─ templates/web/ # 新規プロジェクトの雛形
├─ dashboard/     # 複数プロジェクトの管制ダッシュボード（§6）
└─ local.example/ # 個人の値の雛形（実物は local/、gitignore）
```

## 5. フェーズ

| Phase | 内容 | 完了条件（確かめ方） |
|---|---|---|
| 1 | リモート開発環境（home-manager、mosh、tmux、通知） | Mac から mosh で入れる。Wi-Fi を切り替えても Mac をスリープさせても切れない / home-manager で入れたツールがそろう / 再起動の後、tmux の配置が戻る / Claude の入力待ちが Discord に届く |
| 2 | 認証情報（`~/.secrets/`、`aws login --remote`、確認の hook） | dev ホストで `aws login --remote` が通り、Claude から `aws sts get-caller-identity` が成功する / 次のコマンドを Claude に頼むと、実行の前に確認が出る（**試すときは、存在しない名前や空の Terraform など、実行されても困らない対象を使う**）: `aws s3 rb s3://<存在しない名前>`、`aws --profile x s3 sync . s3://<存在しない名前> --delete`、`aws iam create-user --user-name <存在しない名前>`、`npx cdk deploy`、`cd infra && terraform apply`（空の構成）/ `aws iam list-users` や `describe` は確認なしで通る / `~/.secrets/*.env` のパーミッションが 600 / わざとトークンを含めたコミットが pre-commit で止まる |
| 3 | 検証のゲート（`just verify` と Stop hook） | わざとテストを壊すと Stop hook が block し、Claude が直して通る / **2 回目の失敗でも block される** / 壊したうえでコミットして止まろうとしても block される / verify が通った後に、同じファイルをもう一度壊しても block される / 5 回続けて失敗すると止まって Discord に通知が届く / `verify` のレシピの無いリポジトリでは何もしない / verify を実行するたびに、記録（§3.2 の JSON Lines）に 1 行が足される |
| 4 | 管制ダッシュボード（§6。エージェント、使用量、プロジェクト、verify の結果と履歴まで） | 2 つのプロジェクトで Claude Code を同時に動かすと、両方が「作業中」と出る / 片方に許可を求めさせると「入力待ち（許可）」になり、すぐ終わるコマンドを許可すると「作業中」に戻る。長いコマンドをすぐに許可すると、10 秒ほどで「作業中（許可済みと推定）」になる / 応答が終わると「待機」になる / Esc で中断すると 5 分以内に「作業中（応答なし 5 分）」になり、ツールの実行中でなければ 20 分以内に「待機（推定）」になる / kill したセッションが 1 分以内に「終了」になる（`claude -p` の終わりでは実行中の `async` の hook が kill されるので、`Stop` や `SessionEnd` が届かなくても、プロセスの確認で「終了」になればよい） / dev ホストを再起動した後に、古いセッションが残っていない / サブエージェントを起動すると数が増え、終わると減る / `claude -p` を 1 回だけ、OTel の console exporter も有効にして実行し、出力されたトークン量とダッシュボードの集計が一致し、そのプロジェクトに結びついている / 5 時間と 7 日の使用率が、statusline の入力と同じ値で出る / プロジェクトごとに、開いている Issue と PR、CI の状態、作業中の worktree、最後の verify の結果が出る / ダッシュボードを止めても Claude Code の動きと応答の速さが変わらない / 受け口のポートに tailnet の別の端末から届かない / iPhone から HTTPS で画面を開ける / 単体テストがある / verify を通したり壊したりすると、worktree の画面に結果と履歴が出る |
| 5 | 証拠とプレビュー、Web の雛形（ダッシュボードの中に出す） | 雛形から作った Web アプリで `just evidence` を実行すると、ダッシュボードの worktree の画面に、デスクトップとモバイルのスクリーンショットと Playwright のレポートが出て、iPhone から開ける / コードを変えると、その証拠が「古い」と出る / `.evidence/` の外（`../`、`%2e%2e/`、絶対パス、外を指すシンボリックリンク）とリストに無いプロジェクトは配信されないことを単体テストで確かめる / 証拠のページは画面と別の origin で開き、証拠の中のスクリプトからダッシュボードの API を読めない / `~/work/` の案件は既定で証拠が配信されない / 画面の Playwright のテストがある / `just preview` の URL が Discord に届き、ダッシュボードにも出て、iPhone で触れる / CI で `just verify-full` が通る |

ホスト側の準備（ufw で mosh のポートを開ける、tailnet の外から届かないことの確認）は home-infra で行う。Phase 1 の前提になる。

## 6. 管制ダッシュボード

複数のプロジェクトを AI エージェントで並行に進めるとき、**全体の状況を 1 画面で見る**ためのもの。**検証の証拠（§3.2）もここで見る**。管理と検証を 1 つの画面にまとめ、「どこが終わったか」から「それが本当に動くか」まで、画面を移らずに確かめられるようにする。tmux のウィンドウを順に覗いて回らなくても、どこが進んでいて、どこが人を待っていて、トークンをどれだけ使っているかがわかるようにする。

### 6.1 見るもの

| 区分 | 内容 |
|---|---|
| エージェント | 今あるセッションの一覧。プロジェクト、worktree（ブランチ）、状態（6.3）、最後のイベントからの経過時間、動いているサブエージェントの数。全体の「作業中」と「入力待ち」の数を一番上に出す |
| 使用量 | プランの上限に対する使用率（5 時間と 7 日）、リセットまでの時間、値を取得した時刻。トークン量（input / output / キャッシュの読み書き）を、日・プロジェクト・モデル・メインかサブエージェントか、で集計する |
| プロジェクト | 開いている Issue と PR、CI の状態、作業中の worktree、最後の `just verify` の結果と時刻、最近の commit |
| 検証（worktree ごと） | verify の結果と履歴（連続失敗の回数を含む）、証拠（スクリーンショット、動画、Playwright のレポート、テスト結果、diff の要約、ML の指標とグラフ）、プレビューの URL。証拠の木のハッシュが今の作業ツリーと違えば「古い」と出す。PR があればそのリンク |

v1 は**見るだけ**にする。画面から Claude に指示したり、許可を出したりはしない（ダッシュボードが乗っ取られたときの被害を小さくするため）。

### 6.2 データの集め方

すべて**公式に文書化された口**から取る。セッションの記録（`~/.claude/projects/` の jsonl）の中身は内部の形式で、版によって変わるとされているので、集計には使わない。

| 何を | どこから |
|---|---|
| セッションの状態 | Claude Code の **hook**（`hooks/dash-event`）。受けるイベントは 6.3 の表のとおり。送る項目は、共通の `session_id`、`cwd`、`hook_event_name`、`agent_id`、`agent_type`、`notification_type`（Notification のとき）と、hook のプロセスから親をたどって見つけた **claude の PID とその起動時刻**（PID の再利用に備える） |
| トークン量 | Claude Code の **OpenTelemetry のメトリクス**。`claude_code.token.usage`（`type` = input / output / cacheRead / cacheCreation）と `claude_code.cost.usage`。属性の `model`、`query_source` と `agent.name` でメインとサブエージェントを分ける |
| プランの使用率 | **statusline** の入力の `rate_limits.five_hour` / `seven_day`（`used_percentage`、`resets_at`）。statusline のスクリプトが、表示のついでに投げっぱなしで送る。statusline は 1 つしか設定できないので、`install.sh` が `~/.claude/settings.json` の `statusLine` を agent-devkit のものに替えるとき、元のコマンドを `~/.config/agent-devkit/statusline-chain` に退避する。agent-devkit の statusline は、ダッシュボードへの送信を投げっぱなしで済ませてから、退避したコマンドに入力をそのまま渡し、その出力を表示する（取り合いにしない。送信を待たない）。今の `statusLine` がすでに agent-devkit のものなら退避しない（`install.sh` を何度実行しても変わらない）。連鎖先が agent-devkit の statusline 自身なら呼ばない。値はアカウント全体のものなので、どのセッションから来ても、一番新しいものを使う。Pro / Max の契約で、最初の応答の後にだけ入り、窓ごとに無いこともある。無いときと、`resets_at` を過ぎたときは「不明」と出す。どのセッションも動いていないと更新されないので、取得した時刻を画面に出す |
| プロジェクト | ローカルの git（worktree、commit）と、GitHub の API（`gh`。Issue・PR・CI）。GitHub は数分おきにまとめて取る |
| verify の結果と履歴 | Phase 3 の Stop hook が残す記録（§3.2 の JSON Lines） |
| 証拠 | 各 worktree の `.evidence/<branch>/manifest.json`（§3.2） |
| プレビューの URL | `just preview` が残す記録（§3.2 の 5） |
| PR | GitHub の API（ブランチから PR を引く） |
| 対象のプロジェクト | 明示したリスト（6.4） |

**トークン量をプロジェクトに結びつける方法**: OTel のメトリクスには作業ディレクトリが付かない（公式に、workspace の属性はメトリクスに付けないとされている）。そこで、メトリクスに既定で付く `session.id` を、hook で受けた `session_id` → `cwd` の対応と突き合わせる。`/clear` や `/resume` で `session_id` が変わっても、新しい id の `SessionStart` が同じ `cwd` で来るので、それを使う。対応の取れない分は「不明」にまとめる。`OTEL_METRICS_INCLUDE_REPOSITORY=true` で付くリポジトリ名は、worktree やサブディレクトリを区別できないので使わない。

**OTel の設定**:
- `CLAUDE_CODE_ENABLE_TELEMETRY=1`、`OTEL_METRICS_EXPORTER=otlp`、`OTEL_EXPORTER_OTLP_METRICS_PROTOCOL=http/json`（サーバーで protobuf を解かずに済む）、送り先は 6.4 の受け口
- 集計の仕方は既定の **delta** のまま受けて、足し合わせる。ダッシュボードが止まっている間に送られた分は失われる（画面に欠けた時間帯を出す）
- 送る間隔は `OTEL_METRIC_EXPORT_INTERVAL=10000`（10 秒）。既定の 60 秒だと、kill や夜の電源オフで最後の最大 60 秒分が失われる
- OTel のログ（`OTEL_LOGS_EXPORTER`）は使わない。プロンプトの中身を含みうるため。`OTEL_LOG_USER_PROMPTS` も有効にしない
- これらは `~/.claude/settings.json` の `env` に置く（リポジトリの `.claude/settings.json` に書いた exporter の変数は無視される）。`~/.claude/settings.json` は home-manager では生成せず、`install.sh` が既存の設定に足す（Claude Code 自身や他のツールも書き込むため。hook、statusline、`env` も同じ）。それでも**秘密の値は入れない**。受け口のトークンは `otelHeadersHelper` で `~/.secrets/` から読む

**hook の設定**: `dash-event` は `"async": true` の command hook にし、Claude Code を待たせない。中では短いタイムアウトで送り、失敗しても何も出さずに 0 で終える。`PermissionRequest` は決定を返せる hook なので、**何も出力しない**（許可にも拒否にも影響させない）。`SessionEnd` の hook は持ち時間が短いので、送るだけにする。ダッシュボードが止まっていても、Claude Code の動きは変わらない。

### 6.3 状態の決め方

セッションの状態は、最後のイベントで決める。`async` の hook はイベントごとに別のプロセスが送るので、着く順が入れ替わりうる。hook の中で最初に時刻（`CLOCK_MONOTONIC` と OS の起動 ID の組）を取って送り、サーバーは受けた順ではなく、その時刻の順で並べる。

| 状態 | 入るきっかけ |
|---|---|
| 作業中 | `UserPromptSubmit`、`PreToolUse`、`PostToolUse`、`PostToolUseFailure`（許可や拒否の後に作業へ戻ったことは、これでわかる） |
| 入力待ち（許可） | `PermissionRequest`（確認を出す直前に来る）、`Notification` の `permission_prompt`、`elicitation_dialog`、`elicitation_url_dialog` |
| 待機（次の指示待ち） | `SessionStart`、`Stop`、`StopFailure`、`Notification` の `idle_prompt` |
| 終了 | `SessionEnd`。または「プロセスが無い」とわかったとき |

- **画面では「入力待ち（許可）」と「待機」を分ける**。待機は人の次の指示を待っているが、許可待ちのように作業が止まっているわけではない
- **Esc での中断には `Stop` が来ない**。作業中のまま 5 分イベントが無ければ、「作業中（応答なし 5 分）」と表示を変える。長いテストや長い思考でもイベントは来ないので、待機には落とさない。ただし最後のイベントが `PreToolUse`（ツールの実行中）でなければ、さらに 15 分（最後のイベントから合計 20 分）で「待機（推定）」に落とす
- **既知の制限: 許可した瞬間はわからない**。許可を知らせる公式のイベントは無く、許可した後に来るのはツールが終わった後の `PostToolUse` なので、許可した長いコマンドの間は「入力待ち（許可）」と出続ける。補うために、`PermissionRequest` の後 6 秒以内に許可されると `Notification` の `permission_prompt` が来ないことを使い、10 秒たっても `permission_prompt` が来なければ（通知は約 6 秒後に来るので、hook の送信の遅れを見込む。値は実装のときに実測して決める）「作業中（許可済みと推定）」にする
- **生きているかの確認**: 30 秒ごとに、記録した PID と起動時刻でプロセスを確かめ、無ければ「終了」にする。kill や電源オフでは `SessionEnd` が来ないため。ダッシュボードの起動時に、OS の起動時刻より前のセッションはすべて「終了」にする
- **サブエージェントの数**: `SubagentStart` で 1 増やし、`SubagentStop` で 1 減らす（`agent_id` で数え、二重に数えない）。セッションを「終了」にするときに 0 に戻す。バックグラウンドのサブエージェントが動いている間に親の `Stop` が来ることがあるので、親が待機でもサブエージェントが 1 以上、という表示はありうる（仕様）
- `agent_needs_input` と `agent_completed` は、特定の画面を開いているときにしか来ないので頼らない

### 6.4 構成

- dev ホストで動く 1 つのサーバー（Python、FastAPI、SQLite）。画面は Server-Sent Events で更新し、iPhone でも見やすくする
- **受け口と画面のポートを分ける**。受け口（hook・statusline のイベント、OTLP）は `127.0.0.1` で待ち受けて **serve しない**。画面（読み取り専用）は別のポートで待ち受け、`tailscale serve` で tailnet に HTTPS で出す（§1 のアプリの公開と同じ）
- 受け口にはトークンを付ける（`~/.secrets/` に置く）。守れるのは、別の Unix ユーザー、コンテナ、tailnet からの書き込みまで。§2.1 のとおり、同じユーザーのプロセス（Claude 自身を含む）はトークンを読めるので、偽のイベントは防げない
- home-manager の systemd ユーザー unit で常駐させる。夜の電源オフの後も、朝の起動で戻る
- トークン量は日ごとに集計した数字だけを残し、送られてきた生の記録は残さない（§6.7）
- **証拠は、画面とは別のポート（別の origin）から配信する**。Playwright の HTML レポートや trace は、プロジェクト側（Claude や依存パッケージ）が作ったもので信頼できない。画面と同じ origin で動くと、そのスクリプトがダッシュボードの API を読めてしまう。証拠のポートも `127.0.0.1` で待ち受け、`tailscale serve` で別の HTTPS のポートとして出す。画面からは、そのポートへのリンクで開く。証拠の応答には `X-Content-Type-Options: nosniff` を付け、ダッシュボードの API は CORS を許さない
- 配信してよいのは、**明示したプロジェクトのリスト**（`~/.config/agent-devkit/projects.toml`。repo には入れない）にあるリポジトリと、その worktree の `.evidence/` の中だけにする。hook の `cwd` から自動で広げない（同じユーザーのプロセスは偽のイベントを送れるため）。パスは正規化してから確かめ、シンボリックリンクは実体のパスで判定する
- 既知の制限: 証拠の origin は 1 つなので、あるプロジェクトの証拠の中のスクリプトから、別のプロジェクトの証拠は読める（ダッシュボードの API は読めない）
- リストに無いプロジェクトのセッションも、エージェントと使用量の画面には出す（プロジェクト名は「その他」にまとめる）。証拠の配信、git と GitHub の情報の取得はしない
- 仕事の案件（`~/work/`）は、リストに入れても**既定では証拠を配信しない**（`evidence = false`）。tailnet の全端末から見えるので、守秘の条件を確かめてから案件ごとに有効にする。Playwright の trace や動画には画面の中身がそのまま入るので、雛形の CLAUDE.md の「秘密を表示しない」を守る
- **「古い」の判定**: 今の作業ツリーの木のハッシュを §3.2 と同じ方法（一時的な index に `git add -A` して `git write-tree`）で計算し、`manifest.json` の値と比べる。プロジェクトの object DB に書き込まないよう、`GIT_OBJECT_DIRECTORY` を一時ディレクトリにし、元の object DB は `GIT_ALTERNATE_OBJECT_DIRECTORIES` で読むだけにする。計算は worktree の画面を開いたときと、画面を開いている worktree について 1 分ごとに行う。毎回すべてのファイルを hash し直すので、HEAD と `git status --porcelain` の出力が前回と同じなら計算を省く

### 6.5 プライバシーとテスト

- 保存するのは、プロジェクト名、ブランチ名、状態、トークン量など、表示に要るものだけ。**プロンプトの中身と、Notification の `message` は保存しない**。画面は tailnet の全端末から見える（home-infra で ACL を入れないと決めた）ので、見えて困るものを置かない
- データは dev ホストの中だけに置き、git に入れない
- テストには作り物のイベントと OTLP のデータを使う。状態の遷移（6.3 の表、中断、kill、再起動）、トークンの集計と突き合わせを単体テストで確かめる。画面のテスト（Playwright）は、Playwright の固定（§3.3）と証拠の仕組みができる Phase 5 で足し、自分の証拠を自分の画面に出す。証拠の配信の範囲（`../`、URL エンコードした `%2e%2e/`、絶対パス、`.evidence/` の中から外を指すシンボリックリンク、リストに無いプロジェクト）は単体テストで確かめる

### 6.6 tmux の HUD（ダッシュボードの前に）

**目的:** ダッシュボードのサーバーより先に、6.2 の hook と statusline でデータを集める部分を作り、最初の表示先を tmux にする。ターミナルを見ているだけで全体がわかり、移動も 1 キーで済むようにする。

**状態の置き場所:** `$XDG_RUNTIME_DIR/agent-devkit/` に置く。電源を切ると消えるので、夜の電源オフで状態が古いまま残らない。
- **セッションごとの状態:** `hooks/hud-event` が `sessions/<session_id>.json` に書く。
  - 中身は、状態、イベント、ツール名、プロジェクト、ブランチ、時刻（monotonic と epoch）、claude の PID と起動時刻、tmux の pane、サブエージェントの `agent_id`、モデルとエフォート。
  - モデルとエフォートは、ツールの前後と `Stop` の hook の入力にだけ入る。無いイベントでは前の値を残す。ただし `compact` 以外の `SessionStart` では、別のモデルで再開したかもしれないので消す。サブエージェントのイベントの値は使わない。
  - プロンプトの中身と、Notification の `message` は書かない。
  - 書き込みは `flock` で順にし、記録より古い時刻のイベントでは状態を変えない。
- **プランの使用率:** statusline が `usage.json` に書く。

**表示（`agent-devkit-hud`）:**
- **status-right:** 作業中・無応答・許可待ち・待機の数と、サブエージェントの数、5 時間 / 7 日の使用率、リセットまでの時間を、5 秒ごとに出す。
- **状態の決め方:** 6.3 の時間の規則（5 分で無応答、20 分で待機（推定）、許可の 10 秒の推定）を、読むときに当てはめる。
- **後片付け:** PID と起動時刻が合わないセッションは、読むときに消す。

**移動:**
- **`prefix f`:** `AGENT_DEVKIT_WORKSPACES`（既定は `~/src ~/work`）の中のフォルダ（2 階層まで）を fzf で選ぶ。workspace からの相対パスを名前にした tmux セッションを作るか、あればそこへ切り替える。
- **`prefix a`:** エージェントの一覧から選び、その Claude の pane へ移る。別の tmux サーバー（Discord 用の `agent-devkit-chat` など）の中にいる場合は、入り方を出す。

**tmux の設定:** continuum は `status-right` に保存の処理を足して動くので、HUD の `status-right` は continuum を読み込む前に設定する。

**ダッシュボードとの関係:** ダッシュボード（Phase 4）は同じファイルを読むか、同じ hook から送る形にして、集め方を二重にしない。

### 6.7 実装の段階

Phase 4 は 2 つに分けて作る。

- **4a（画面が先）:** エージェント、使用率、プロジェクト、verify の結果と履歴。§6.6 のファイルと `agent-devkit-hud json` を読むだけなので、受け口、トークン、SQLite は要らない。状態の決め方（6.3）は `agent-devkit-hud` だけが持つ。
  - 画面を開いている間だけ集める（エージェントは 3 秒、git は 15 秒、GitHub は 5 分おき）。
  - `Host` が `localhost`、`127.0.0.1`、`*.ts.net` 以外の要求は断る（DNS rebinding で、よそのページから読まれないように）。
  - 出したくないプロジェクトは、`projects.toml` に `dashboard = false` と書く。その中のセッションは「その他」になる。
- **4b（トークン量）:** OpenTelemetry の受け口と、SQLite での集計。
  - 受け口（`agent-devkit-ingest`）は画面と別のプロセスにする。画面の側はデータベースを読むだけで開く。
  - メトリクスにはメールアドレスなども付いてくるので、生の記録は残さない。日、セッション、リポジトリ、モデル、出どころ、種類ごとに足した値だけを残す。
  - 同じ中身の再送は、本文のハッシュ（1 日だけ残す）で見分けて 1 回だけ足す。
  - 着いた時点のセッションの `cwd` から、`projects.toml` に登録されたパス（出さないものを含む。一番深いもの）を引き、無ければ元のリポジトリを引いて、一緒に残す。worktree を消した後や、セッションが別のリポジトリへ移った後も正しく分かれる。hook より先に着いた分は、後から結びつける。
  - 受け口が止まっていた時間帯を画面に出す。電源が切れていた間は除く。止まったまま再起動すると、再起動より前の欠けは出ない（既知の制限）。
  - 金額は API の定価での換算なので、画面にそう書く。

- **4c（時系列）:** セッションごとに、何をどの順で行い、どこで待ち、どこで失敗したかを見る。
  - `hud-event` が `$XDG_RUNTIME_DIR/agent-devkit/events.jsonl` に 1 行足し、受け口のプロセスが数秒おきにデータベースへ移す。受け口が止まっていても hook は待たない（20MB を超えたら足さない）。
  - 残すのは、イベント名、時刻、ツール名、`tool_use_id`、サブエージェントの ID と種類、実行時間、中断かどうか、`SessionStart` の種類、場所まで。プロンプト、コマンド、ツールの入力と出力は残さない。14 日で消す。
  - 許可を待った時間は、`PreToolUse` から結果までの時間と `duration_ms` の差から出す。`PermissionRequest` の来たツールだけに付ける。
  - hook はイベントごとに別のプロセスなので、ほぼ同時のイベントは時刻の順が入れ替わる。始まりと結果は `tool_use_id` で組にし、`PermissionRequest` は 1 秒以内に続く同じ名前のツールにも結びつける。
  - `PermissionRequest` には `tool_use_id` が無いので、同じ名前のツールが並行すると、許可待ちが別のほうに付くことがある（既知の制限）。
  - 結果の来なかったツール（拒否、中断、kill）は「結果なし」とする。hook からは見分けられない。
  - 見せないプロジェクトのセッションは「その他」とし、ツールとサブエージェントの名前を出さない。途中で場所を移ったセッションは、一度でも見せない場所にいれば同じ扱いにする。名前を出すのは、残した場所が登録済みのパスと完全に一致するときだけ（中にあった未登録のリポジトリを消した後に、親の名前で出さないため）。取り込む前（普段は 5〜10 秒）に消したものは見分けられない（既知の制限）。
  - 時系列の中身は、画面で開いたときにだけ送る。

§5 の Phase 4 の完了条件のうち、トークン量の一致と、受け口のポートの条件は 4b で、残りは 4a で確かめる。

## 7. 未決事項
- [ ] 仕事の案件で Claude Code を使ってよいか（案件ごと）。守秘の条件があれば、別の Unix ユーザーに分ける
- [ ] CI の場所。個人のリポジトリは GitHub Actions、仕事の案件は案件のルールに従う。CI で Nix を入れる手順
- [ ] diff のレビュー用 TUI をどれにするか（tuicr / revdiff を実際に試して決める）
- [ ] ダッシュボードから操作できるようにするか（入力待ちの tmux ペインを開くリンク、許可の承認など）。v1 は見るだけ
