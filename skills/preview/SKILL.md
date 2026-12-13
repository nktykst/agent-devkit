---
name: preview
description: 開発中の Web アプリを起動し、PC とスマホのブラウザで開ける URL を出す。「画面を見せて」「触って確かめたい」「プレビューして」「スマホで見たい」と言われたときや、画面の変更を人に確かめてもらうときに使う。
---

worktree の中で `agent-devkit-preview` を使う。

- `agent-devkit-preview up` — 起動して URL を出す。その URL をそのまま相手に伝える。イメージを作るので、初回は数分かかる。バックグラウンドで動かして待つ
- `agent-devkit-preview logs` — アプリのログ
- `agent-devkit-preview list` / `down` — 一覧 / 止める。`down --volumes` はプレビューのデータも消すので、頼まれたときだけ使う

守ること:
- 初めて起動するプロジェクトでは、先に `compose.yaml` と設定を読み、本番や共有の環境 (データベース、API、メール送信) につながらないことと、外に公開するサービス (cloudflared、ngrok など) が無いことを確かめる。つながるなら、起動の前に相手に確認する
- 「見せるポートを決められません」と出たら、画面のサービスを選んで `--service サービス:ポート` を付ける。毎回要るなら `~/.config/agent-devkit/projects.toml` の `preview_service` に書くことを提案する
- URL は tailnet の中でだけ開ける。`tailscale funnel` は使わない
