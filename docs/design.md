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
| mosh の注意点 | ポートは UDP 60000–60010 に絞る（ホスト側の ufw で `tailscale0` からだけ許可）。クライアントは `mosh -p 60000:60010 --server=<home-manager のプロファイル>/bin/mosh-server`（非対話の ssh では home-manager の PATH が通らないため）。UTF-8 のロケールが必須。home-manager の環境変数は非対話の ssh では読まれないので、`LOCALE_ARCHIVE` を設定するラッパー（`bin/mosh-server`）を `--server` に指定する（nixpkgs の mosh で不要なら省く） |
| ツールと dotfiles | **Nix の home-manager を単独で使う**（`home/`）。`targets.genericLinux.enable = true`。tmux、mosh、Neovim、direnv + nix-direnv、just、lazygit、ripgrep、fd、jq、awscli2、diff のレビュー用 TUI（候補: tuicr、revdiff） |
| プロジェクトの環境 | 各プロジェクトに `flake.nix`（devShell）と `.envrc`（`use flake`）を置き、`cd` しただけでツールがそろうようにする。Python は uv、Node は devShell の Node を使う |
| セッション | プロジェクトごとに tmux のセッションを分ける。夜の電源オフに備えて、tmux-resurrect / continuum で配置を復元し、Claude Code は `claude --resume` で再開する |
| 並列作業 | 1 タスク = 1 git worktree = 1 tmux ウィンドウ。開発サーバーやテスト用 DB のポートはブランチ名から決める（`just port`）。並列で動かしてもぶつからない |
| 通知 | Claude Code の hook（入力待ち・完了・verify の打ち切り）から Discord の webhook に送る。席を離れていても、待たせていることに気づける |
| アプリの公開 | アプリは `127.0.0.1` だけで待ち受け、**`tailscale serve` で tailnet に HTTPS で出す**。iPhone の Safari でも secure context になり、Service Worker やカメラなどを実機で試せる。ufw にポートの範囲を開ける必要もない。worktree ごとに **HTTPS のポートを分ける**（path で分けると、ルートのパスを前提にしたアプリが壊れるため）。使えるポートの制限は、実装のときに今のバージョンで確かめる。worktree を消すときは serve の設定も消す（`just preview-stop`）。前提として、一般ユーザーが serve を実行できるよう operator の設定と、tailnet の MagicDNS・HTTPS 証明書の有効化が要る（home-infra で行う）。HTTPS の証明書を発行すると、tailnet のホスト名が Certificate Transparency のログに載る |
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
   - Claude が作業を終えようとするたびに、`justfile` があれば `just verify` を実行する。`justfile` が無いリポジトリでは何もしない
   - 省略してよいのは「最後に verify が通ったときと、作業ツリーの**内容**がまったく同じ」場合だけ。内容のハッシュは、一時的な index に `git add -A` してから `git write-tree` で得る（追跡していないファイルも含み、HEAD やコミットの有無に左右されない）。「変更があるか」や `git status` の出力で判断すると、コミットしてから止まったときや、同じファイルをもう一度書き換えたときに素通りする
   - 失敗したら `{"decision": "block", "reason": <失敗の要約>}` を返して、完了させずに直させる
   - **`stop_hook_active` で処理を飛ばさない**。飛ばすと、2 回目以降の失敗が素通りする。毎回 verify を実行する
   - 無限ループは、セッションごとの連続失敗の回数で防ぐ。5 回続けて失敗したら完了を許し、「verify が失敗したまま止まった」と Discord に通知する（Claude Code 自体にも連続 continuation の上限がある）
   - これで保証できるのは「検証を実行して通った」ことまで。正しさは 2〜4 で確かめる
2. **証拠の収集**（`just evidence`）
   - 共通: diff の要約、実行したコマンドとその出力、テストの結果
   - Web: Playwright の HTML レポート。主な画面について、デスクトップ（Chromium）とモバイル（WebKit の iPhone 相当のエミュレーション）のスクリーンショット・動画・trace、コンソールのエラーを集める。エミュレーションは Safari そのものではないので、最後は実機（5）で確かめる
   - ML: 小さいデータでの短い学習と、指標の JSON・グラフ
   - CLI・自動化: 代表的な入力に対する出力のスナップショット（golden file）。外部 API はモックでのテストと、本物に対する dry-run を分ける
   - 配信: `.evidence/` を `tailscale serve` で HTTPS で出し、Mac や iPhone で開く
3. **独立したレビュー**: 実装の文脈を持たないサブエージェントに、diff・設計書・証拠だけを渡してレビューさせる
4. **人のレビュー**: 証拠のページを見てから、tmux の中のレビュー用 TUI で diff に行ごとのコメントを付け、そのまま Claude に返す
5. **実機での確認**（Web）: `just preview` で worktree ごとにアプリを起動し、URL を Discord に通知する。iPhone で実際に触って確かめる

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
| 3 | 検証のゲート（`just verify` と Stop hook） | わざとテストを壊すと Stop hook が block し、Claude が直して通る / **2 回目の失敗でも block される** / 壊したうえでコミットして止まろうとしても block される / verify が通った後に、同じファイルをもう一度壊しても block される / 5 回続けて失敗すると止まって Discord に通知が届く / `justfile` の無いリポジトリでは何もしない |
| 4 | 証拠とプレビュー、Web の雛形 | 雛形から作った Web アプリで、`just evidence` のページにデスクトップとモバイルのスクリーンショットがそろい、iPhone から HTTPS で開ける / `just preview` の URL が Discord に届き、iPhone で触れる / CI で `just verify-full` が通る |
| 5 | 管制ダッシュボード（§6） | 2 つのプロジェクトで Claude Code を同時に動かすと、画面に 2 つが「作業中」と出る。片方が許可を待つと「入力待ち」に変わり、終わると消える / サブエージェントを起動すると、親のセッションの下に数が出る / 1 日のトークン量が、プロジェクトとモデルごとに出る。OTel の値と、テスト用のセッションで送った量が合う / 5 時間と 7 日の使用率が、statusline の表示と同じ値で出る / プロジェクトごとに、開いている Issue と PR、CI の状態、作業中の worktree、最後の verify の結果が出る / ダッシュボードを止めても Claude Code の動作は変わらない（hook はすぐ戻る）/ iPhone から HTTPS で開ける / 集計の部分には、作り物のデータを使ったテストがある |

ホスト側の準備（ufw で mosh のポートを開ける、tailnet の外から届かないことの確認）は home-infra で行う。Phase 1 の前提になる。

## 6. 管制ダッシュボード

複数のプロジェクトを AI エージェントで並行に進めるとき、**全体の状況を 1 画面で見る**ためのもの。tmux のウィンドウを順に覗いて回らなくても、どこが進んでいて、どこが人を待っていて、トークンをどれだけ使っているかがわかるようにする。

### 6.1 見るもの

| 区分 | 内容 |
|---|---|
| エージェント | 今動いている Claude Code のセッションの一覧。プロジェクト、worktree（ブランチ）、状態（**作業中 / 入力待ち / 待機**）、最後の動きからの経過時間、動いているサブエージェントの数。全体の「作業中」と「入力待ち」の数を一番上に出す |
| 使用量 | プランの上限に対する使用率（5 時間と 7 日）と、リセットまでの時間。トークン量（input / output / キャッシュ）を、日・プロジェクト・モデル・メインかサブエージェントか、で集計する |
| プロジェクト | 開いている Issue と PR、CI の状態、作業中の worktree、最後の `just verify` の結果と時刻。最近の commit |
| 通知の履歴 | 入力待ち・verify の打ち切りなど、Discord に送ったものと同じ出来事 |

v1 は**見るだけ**にする。画面から Claude に指示したり、許可を出したりはしない（ダッシュボードが乗っ取られたときの被害を小さくするため）。

### 6.2 データの集め方

すべて**公式に文書化された口**から取る。セッションの記録（`~/.claude/projects/` の jsonl）の中身は内部の形式で、版によって変わるとされているので、集計には使わない（セッションの一覧と、画面からのリンク先にだけ使う）。

| 何を | どこから |
|---|---|
| セッションの状態 | Claude Code の **hook**（`hooks/dash-event`）。`SessionStart`、`UserPromptSubmit`、`PreToolUse`（作業中に戻ったことを知るため）、`Notification`（`permission_prompt`、`idle_prompt` などで入力待ち）、`Stop` / `StopFailure`、`SubagentStart` / `SubagentStop`、`SessionEnd`。共通の項目 `session_id`、`cwd`、`hook_event_name`、`agent_id` を送る |
| 生きているか | hook の届かない終わり方（kill、電源オフ）に備え、プロセスを定期的に確かめる。一定時間動きがなく、プロセスもないセッションは「終了」にする |
| トークン量 | Claude Code の **OpenTelemetry** の出力（`CLAUDE_CODE_ENABLE_TELEMETRY=1`、`OTEL_METRICS_EXPORTER=otlp`、送り先は `127.0.0.1` のダッシュボード）。`claude_code.token.usage`（`type` = input / output / cacheRead / cacheCreation、属性に `model`、`query_source`）と `claude_code.cost.usage` |
| プランの使用率 | **statusline** の入力の `rate_limits.five_hour` / `seven_day`（`used_percentage`、`resets_at`）。statusline のスクリプトが、表示のついでに最新の値をダッシュボードに送る（または一時ファイルに書く）。Pro / Max の契約で、最初の応答の後にだけ入る。無ければ「不明」と出す |
| プロジェクト | ローカルの git（worktree、commit）と、GitHub の API（`gh`。Issue・PR・CI）。GitHub は数分おきにまとめて取り、レート制限に気をつける |
| verify の結果 | Phase 3 の Stop hook が残す結果（成否、時刻、木のハッシュ） |

hook と statusline からの送信は、**短いタイムアウトで投げっぱなしにし、失敗しても何も出さずに終える**。ダッシュボードが止まっていても、Claude Code の動きを遅くしたり止めたりしない。

### 6.3 構成

- dev ホストで動く 1 つのサーバー（Python、FastAPI、SQLite）。hook と statusline からのイベント、OTLP（HTTP）を受け取り、SQLite に貯める。画面は Server-Sent Events で更新する
- `127.0.0.1` だけで待ち受け、`tailscale serve` で tailnet に HTTPS で出す（§1 のアプリの公開と同じ）。iPhone でも見やすい画面にする
- home-manager の systemd ユーザー unit で常駐させる。夜の電源オフの後も、朝の起動で戻る
- イベントを受け取る口には、ローカルのトークン（`~/.secrets/` に置く）を付ける。同じホストの別のプロセスから偽のイベントを入れられないようにする
- 古いイベントは一定期間で消す。集計した数字は残す

### 6.4 プライバシーとテスト

- ダッシュボードのデータ（プロジェクト名、ブランチ名、プロンプトの一部など）は dev ホストの中だけに置き、git に入れない。画面は tailnet の中だけで見える
- OTel のログ（プロンプトの中身を含みうる）は使わない。メトリクスだけを受ける。`OTEL_LOG_USER_PROMPTS` は有効にしない
- テストには作り物のイベントと OTLP のデータを使う。集計（状態の遷移、トークンの合計、プロセスが消えたときの扱い）を単体テストで確かめる。画面は Phase 4 の仕組み（Playwright のスクリーンショット）で確かめる

## 7. 未決事項
- [ ] 仕事の案件で Claude Code を使ってよいか（案件ごと）。守秘の条件があれば、別の Unix ユーザーに分ける
- [ ] CI の場所。個人のリポジトリは GitHub Actions、仕事の案件は案件のルールに従う。CI で Nix を入れる手順
- [ ] diff のレビュー用 TUI をどれにするか（tuicr / revdiff を実際に試して決める）
- [ ] ダッシュボードから操作できるようにするか（入力待ちの tmux ペインを開くリンク、許可の承認など）。v1 は見るだけ
