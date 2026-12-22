# discord-devbridge

スマホの Discord から、サーバ上に常駐する AI コーディングエージェント（[Antigravity CLI](https://antigravity.google/) / `agy`）へ
開発・運用を指示するための **Discord 開発制御ブリッジ** です。

- チャンネル = プロジェクト、スレッド = ブランチ として **複数の会話セッションを並列** に走らせる
- 重い作業は `bg-task` で **裏ジョブ化** し、完了するとエージェント自身が **自然な日本語で完了報告**
- 会話が肥大化したら **自動でコンテキストを引き継いで新セッションへハンドオフ**
- 利用枠（クォータ）を監視し、**省エネモード → Claude Code CLI へのフォールバック** を自律的に切り替え
- `agy` の PreToolUse フック（`agy_hook.py`）で **サブエージェント禁止・省エネ時のツール制限** をガード

> 依存は `httpx` と `websockets` のみ。discord.py などの大きなフレームワークは使っていません。

---

## アーキテクチャ

```mermaid
flowchart LR
    subgraph Phone["スマホ（Discord アプリ）"]
        U["オーナー"]
    end

    subgraph Discord["Discord 個人サーバー"]
        M["#main / #sandbox<br/>(既定プロジェクト)"]
        G["#global<br/>(サーバ全体)"]
        P["プロジェクト別チャンネル<br/>(!p add で追加)"]
        T["スレッド<br/>(!b で分岐)"]
        S["#status / #logs<br/>(ダッシュボード)"]
    end

    subgraph Host["常駐サーバ（systemd）"]
        B["devbridge.bridge<br/>serve"]
        GW["gateway.py<br/>(即時 wake)"]
        Q["quota_guard.py<br/>(モード判定・ローテーション)"]
        A["agy_runner.py<br/>(stream-json)"]
        H["agy_hook.py<br/>(PreToolUse ガード)"]
        J["bg_jobs.py<br/>(bg-task)"]
        W["ai-worker<br/>(他 AI CLI)"]
        C["Claude Code CLI<br/>(フォールバック)"]
        ST[(".state/<br/>セッション・ジョブ・キャッシュ")]
    end

    U -->|メッセージ / 添付| M & G & P & T
    GW -->|MESSAGE_CREATE| B
    B -->|REST ポーリング| Discord
    B --> Q --> A -->|agy --print| H
    Q -->|枠切れ時| C
    A -->|bg-task run| J --> W
    J -->|完了| B
    B -->|返信・進捗・添付| Discord
    B --> S
    B <--> ST
```

| モジュール | 役割 |
| --- | --- |
| `devbridge/bridge.py` | 本体デーモン。ルーム（チャンネル/スレッド）収集、組み込みコマンド、セッション管理、ハンドオフ、自己リロード |
| `devbridge/agy_runner.py` | `agy --output-format stream-json` の実行・進捗パース・中間応答ストリーミング・利用枠取得 |
| `devbridge/quota_guard.py` | 利用枠からモード（通常 / 省エネ / 枠切れ）を判定、会話ローテーション判定、Claude CLI フォールバック |
| `devbridge/agy_hook.py` | `agy` の PreToolUse フック（標準ライブラリのみ）。サブエージェント禁止・省エネ時の読み取り/委任限定 |
| `devbridge/bg_jobs.py` | `bg-task` CLI。裏ジョブの起動・一覧・ログ・停止、完了時のチャンネル通知とコンテキスト注入 |
| `devbridge/layout.py` | Discord サーバのカテゴリ/チャンネル整備、ピン留めダッシュボード、デプロイログ投稿 |
| `devbridge/discord_api.py` | 最小限の Discord REST クライアント（レート制限リトライ・2000 字分割・添付送受信） |
| `devbridge/gateway.py` | Gateway 接続（プレゼンス表示と新着メッセージでの即時 wake） |
| `devbridge/common.py` | `.env` 読み込み、状態ディレクトリ、アトミック書き込み、ログ |

---

## 主要機能

- **マルチプロジェクト**: `#main`（既定プロジェクト）、`#global`（サーバ全体）、`!p add` で追加したプロジェクト専用チャンネルごとに作業ディレクトリを切り替え
- **ブランチ型スレッド**: `!b <名前> <指示>` で親の直近文脈を引き継いだスレッドを作成し並列作業、`!merge` で要約を親へ合流してアーカイブ
- **セッション永続化**: チャンネル/スレッドごとに `agy` の conversation ID を保持し、続きから会話
- **進捗表示**: 「Working — 1m20s · 5 steps / > コマンド実行: pytest -q」形式のステータスを随時更新、途中の応答も逐次投稿
- **添付ファイル送受信**: Discord の添付は自動ダウンロードしてパスをエージェントに渡す。返答中の `[ATTACH: path]` は作業ディレクトリ内のファイルだけを添付（`.env` とディレクトリ外は拒否）
- **裏ジョブ（`bg-task`）**: 長時間タスクをデタッチ実行。実行中/完了ジョブは次の会話に自動注入され、完了時はエージェントが自然言語で報告
- **自動ハンドオフ**: 1 回の読込トークン数・往復数・モデル系統変更を閾値に新セッションへ切り替え、直近会話と Git 履歴を引き継ぎ
- **クォータガード**: 残量に応じて「通常 → 省エネ（応答のみ・推論強度を下げる）→ 枠切れ（Claude Code CLI で代行）」を自動切替
- **ガードレール**: オーナー ID 以外の発言は無視、`AGENTS.md` と安全ルールをシステムプロンプトに注入、`agy_hook.py` でツールを制限
- **自己リロード**: エージェントが `devbridge/` を編集すると構文チェック後に自動再起動（exit 42 → systemd が再起動）

---

## クイックスタート

前提: Linux（systemd）/ Python 3.12+ / [uv](https://docs.astral.sh/uv/) / `agy` CLI（ログイン済み）/ Discord Bot。

```bash
git clone <this-repo-url> discord-devbridge
cd discord-devbridge
uv sync --extra dev            # .venv を作成（テスト込み）
cp .env.example .env && chmod 600 .env
$EDITOR .env                   # DISCORD_* の 4 項目と DEVBRIDGE_WORKSPACE_ROOT などを設定

uv run devbridge check         # .env / agy / Discord 疎通確認
uv run devbridge setup         # カテゴリ・チャンネル・ダッシュボードを作成
uv run devbridge serve         # 起動（常駐化は docs/deploy-guide.md 参照）
```

Discord の `#main` で `!status` → 返信が来れば OK。続けて「このリポジトリの構成を説明して」と送ってみてください。

`bg-task` をエージェントから使えるよう PATH に通しておきます:

```bash
sudo ln -s "$(pwd)/bin/bg-task" /usr/local/bin/bg-task
```

テスト:

```bash
uv run pytest
```

---

## コマンド一覧

### CLI

| コマンド | 説明 |
| --- | --- |
| `devbridge check` | `.env` 必須項目・`agy` のバージョン/ログイン・Discord 疎通を確認 |
| `devbridge setup` | Discord のカテゴリ/チャンネル/ダッシュボードを冪等に整備 |
| `devbridge serve` | 常駐デーモンとして起動 |
| `devbridge once` | 未処理メッセージを 1 回だけ処理して終了 |
| `devbridge usage` | `agy` の利用枠を表示 |
| `devbridge reset` | 保存済みの全 conversation ID をリセット |
| `bg-task run --title T -- CMD...` | 任意コマンドを裏ジョブとして起動 |
| `bg-task run --title T --worker auto --prompt P` | `DEVBRIDGE_BG_WORKER_CMD`（既定 `ai-worker`）に委任 |
| `bg-task list [--all]` / `log <id>` / `kill <id>` | 一覧・ログ末尾・停止 |

（`uv run python -m devbridge.bridge <cmd>` / `python -m devbridge.bg_jobs <cmd>` でも同じです）

### Discord（オーナーのみ）

| コマンド | 説明 |
| --- | --- |
| `!help` | コマンド一覧 |
| `!p list` / `!p add <名前> [パス \| git URL]` / `!p rm <名前>` | プロジェクト用チャンネルの管理 |
| `!b <名前> [指示]` | スレッドを作って分岐（並列実行） |
| `!branches` | 開いているスレッド一覧 |
| `!merge [メモ]` / `!archive` | 要約を親チャンネルへ合流してアーカイブ / アーカイブのみ |
| `!jobs [all]` | 裏ジョブ一覧 |
| `!peek [room]` | 処理中セッションの経過・直近ツール |
| `!abort <room \| job_id>` | 処理中セッション / 裏ジョブを停止 |
| `!status` / `!usage` / `!mode` | 稼働状況・利用枠・クォータモード |
| `!model [name]` | モデルの確認・変更 |
| `!reset` | このチャンネルのセッションをリセット |
| `!deploy` | `DEVBRIDGE_DEPLOY_CMD` を実行（未設定なら無効） |
| `!logs [bridge\|<name>] [n]` | ログ末尾を表示 |
| `!restart` / `!stop` | 構文チェック後に再起動 / 停止（停止ファイル作成） |

---

## 設定

すべての設定は `.env`（または環境変数）で行います。全項目とコメントは [`.env.example`](.env.example) を参照してください。

| 変数 | 必須 | 説明 |
| --- | --- | --- |
| `DISCORD_BOT_TOKEN` / `DISCORD_GUILD_ID` / `DISCORD_DEV_CHANNEL_ID` / `DISCORD_OWNER_ID` | ✅ | Discord 接続とオーナー認可 |
| `DEVBRIDGE_DEFAULT_PROJECT` / `DEVBRIDGE_WORKSPACE_ROOT` | | `#main` が扱うプロジェクト名と作業ディレクトリ |
| `DEVBRIDGE_SERVER_LABEL` / `DEVBRIDGE_SAFETY_RULES` | | システムプロンプトに埋め込むサーバ名・安全ルール |
| `DEVBRIDGE_BG_WORKER_CMD` | | `bg-task --worker` の委任先コマンド |
| `DEVBRIDGE_CLAUDE_BACKENDS` | | 枠切れ時に使う Claude Code CLI ログイン（順に試行） |
| `DEVBRIDGE_ECO_*` / `DEVBRIDGE_EXHAUSTED_PCT` / `DEVBRIDGE_ROTATE_*` | | クォータガード・ローテーション閾値 |

---

## ドキュメント

- [完全デプロイガイド](docs/deploy-guide.md) — Discord Bot 作成から systemd 常駐化・トラブルシューティングまで
- [ループエンジニアリング実践ガイド](docs/loop-engineering.md) — スマホ × 常駐 AI エージェントで非同期に開発を回す考え方と運用のコツ
- [AGENTS.md テンプレート](AGENTS.md.example) — エージェントに守らせるサーバ安全ルール・委任ルール
- [ai-worker サンプル](scripts/ai-worker.example.sh) — 複数 AI CLI の自動フォールバック付きディスパッチャ
- [systemd ユニット例](deploy/devbridge.service.example)

## セキュリティ上の注意

このブリッジは **Discord のメッセージでサーバ上のコマンドを最大権限で実行できる** 仕組みです。

- Bot は自分専用のプライベートサーバーにだけ招待し、`DISCORD_OWNER_ID` を必ず自分の ID にしてください
- Bot トークンが漏れるとサーバを乗っ取られるのと同義です。`.env` は `chmod 600`、リポジトリにコミットしないこと
- 専用ユーザーで動かし、権限（sudo・本番データへのアクセス）を必要最小限にしてください

## License

[MIT](LICENSE)
