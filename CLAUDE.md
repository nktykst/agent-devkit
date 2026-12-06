# agent-devkit

AI エージェントと開発するための、持ち運べる開発環境（home-manager）と検証基盤。設計の正本は `docs/design.md`。

## 約束
- **このリポジトリは公開する**。個人情報（ユーザー名・ホスト名・IP・個人や仕事の事情）は `local/`（gitignore）か `CLAUDE.local.md` に置く
- コミット前に `scripts/check-public.sh` が通ること（pre-commit フック: `git config core.hooksPath .githooks`）
- 秘密情報（鍵・トークン・`.env`）はコミットしない
- 特定の機械に依存する設定は入れない。機械ごとの違いは `local/` かホスト側の repo に置く
