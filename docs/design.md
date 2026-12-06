# agent-devkit 設計書 v1

最終更新: 2026-12-06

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
**Claude は認証情報を使える、という前提に立つ。** Claude Code の `permissions.deny` で止められるのは、組み込みのファイルツールと、解析できる Bash コマンドだけ。`grep -r` やスクリプトの中からは読めてしまう。direnv が読み込んだ環境変数は、Claude が起動する子プロセスにすべて渡る（`env` で見える）。そのため、「Claude に読ませない」ことでは守らず、**読まれても被害が小さい権限にしておく**ことで守る。

| 守りたいこと | 方法 |
|---|---|
| AWS で取り返しのつかない操作をしない | **Claude は、人が `aws login` したユーザーと同じ権限で動く**（2026-12-06 決定。普段の使い方を変えない）。そのうえで、壊す操作と権限を変える操作だけを、Claude Code の permission ルールの `ask` で毎回人に確認させる（§2.3） |
| 長く使える鍵を漏らさない | AWS は `aws login` の短命な認証情報（15 分ごとに更新、セッションは最大 12 時間）だけを使う。長期のアクセスキーは作らず、`~/.aws/credentials` に置かない |
| 値を会話やログに出さない | CLAUDE.md で、秘密の値を表示しないと決める。`permissions.deny` は「うっかり読む」のを減らす程度の補助として使う（`Read(~/.secrets/**)`、`Bash(direnv allow *)` など）。これを守りの本体だとは考えない |
| git に入れない | 秘密は `~/.secrets/<project>.env`（パーミッション 600）に置き、プロジェクトの `.envrc`（gitignore）から読む。リポジトリに置くのは `.env.example` だけ。pre-commit で混入を検査する |

**この方式の限界（受け入れたリスク）**: 確認ルールは Claude が実行する Bash のコマンドの文字列に対して効く。Python（boto3）や Node の SDK、シェルスクリプトの中から AWS を呼ぶと、ルールを通らずに実行される。Claude が悪意なく、スクリプトを書いてそれを実行する形で削除することはありうる。`aws login` したユーザーが管理者なら、その被害の範囲はアカウント全体になる。

**強化したくなったときの選択肢**（今は採らない）:
- 実験用の sandbox アカウントを AWS Organizations で分け、dev ホストではそこにだけ `aws login` する
- IAM の変更を禁止した Claude 用の IAM ユーザーを作り、dev ホストではそのユーザーで `aws login` する
- Claude Code の sandbox で `~/.aws` を拒否し、人が実行するコマンドだけが AWS に触れるようにする

### 2.2 具体的な扱い
- **AWS**: dev ホストには SSH で入っていてブラウザが無いので、`aws login --remote` を使う（表示された URL を Mac のブラウザで開き、コードを貼り付ける）。アカウントやプロファイルを使い分けるときは、`.envrc` の `AWS_PROFILE` で選ぶ。予算のアラート（AWS Budgets）を設定して、想定外の課金に早く気づけるようにする
- **API トークン**（LMS などの自動化）: 同じく `~/.secrets/<project>.env` から読み込む。トークンは、できるだけ読み取り専用や対象を絞ったものを発行する
- **Discord の webhook の URL** も秘密として `~/.secrets/` に置く
- **仕事用**: コードは `~/work/`、秘密は `~/.secrets/work/` に置く。ただし、**同じ Unix ユーザーなので強制力はない**（趣味のプロジェクトで動く Claude や依存パッケージからも読める）。案件に守秘の条件がある場合は、別の Unix ユーザーに分ける。仕事のコードに Claude Code を使ってよいかは、案件ごとに確認する

### 2.3 確認ルール（Claude Code の permissions.ask）
ユーザー設定（home-manager で配布）に入れる。次の種類のコマンドは、Claude が実行する前に毎回人に確認する。具体的なパターンは実装のときに、今の Claude Code の書き方に合わせて決め、テストする。

| 種類 | 例 |
|---|---|
| 削除・停止 | `aws * delete*`、`aws * terminate*`、`aws * remove*`、`aws s3 rm`、`aws s3 rb`、`aws cloudformation delete-stack` |
| 権限・公開範囲の変更 | `aws iam *`、`aws organizations *`、`aws * put-*-policy`、`aws * put-bucket-acl`、`aws sts assume-role` |
| IaC の反映 | `terraform apply` / `destroy`、`cdk deploy` / `destroy`、`sam deploy`、`pulumi up` / `destroy`、`aws cloudformation deploy` |

読み取り（`describe`、`list`、`get`）と、作業用のリソースの作成は確認しない。止めすぎると、確認に慣れて中身を見ずに許可してしまうため。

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
├─ hooks/         # Claude Code の hook（verify のゲート、通知）
├─ bin/           # just port / preview / evidence から呼ぶ小さなスクリプト
├─ templates/web/ # 新規プロジェクトの雛形
└─ local.example/ # 個人の値の雛形（実物は local/、gitignore）
```

## 5. フェーズ

| Phase | 内容 | 完了条件（確かめ方） |
|---|---|---|
| 1 | リモート開発環境（home-manager、mosh、tmux、通知） | Mac から mosh で入れる。Wi-Fi を切り替えても Mac をスリープさせても切れない / home-manager で入れたツールがそろう / 再起動の後、tmux の配置が戻る / Claude の入力待ちが Discord に届く |
| 2 | 認証情報（`~/.secrets/`、`aws login --remote`、確認ルール） | dev ホストで `aws login --remote` が通り、Claude から `aws sts get-caller-identity` が成功する / Claude に `aws s3 rb`、`aws iam create-user`、`terraform apply` を頼むと、実行の前に確認が出る / `describe` や `list` は確認なしで通る / `~/.secrets/*.env` のパーミッションが 600 / わざとトークンを含めたコミットが pre-commit で止まる |
| 3 | 検証のゲート（`just verify` と Stop hook） | わざとテストを壊すと Stop hook が block し、Claude が直して通る / **2 回目の失敗でも block される** / 壊したうえでコミットして止まろうとしても block される / verify が通った後に、同じファイルをもう一度壊しても block される / 5 回続けて失敗すると止まって Discord に通知が届く / `justfile` の無いリポジトリでは何もしない |
| 4 | 証拠とプレビュー、Web の雛形 | 雛形から作った Web アプリで、`just evidence` のページにデスクトップとモバイルのスクリーンショットがそろい、iPhone から HTTPS で開ける / `just preview` の URL が Discord に届き、iPhone で触れる / CI で `just verify-full` が通る |

ホスト側の準備（ufw で mosh のポートを開ける、tailnet の外から届かないことの確認）は home-infra で行う。Phase 1 の前提になる。

## 6. 未決事項
- [ ] 仕事の案件で Claude Code を使ってよいか（案件ごと）。守秘の条件があれば、別の Unix ユーザーに分ける
- [ ] CI の場所。個人のリポジトリは GitHub Actions、仕事の案件は案件のルールに従う。CI で Nix を入れる手順
- [ ] diff のレビュー用 TUI をどれにするか（tuicr / revdiff を実際に試して決める）
