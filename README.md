# discord-devbridge

スマホの Discord から、サーバ上に常駐する AI コーディングエージェントへ複数プロジェクトの
開発・運用を指示するための **マルチプロジェクト・エージェントハーネス（Discord コントロールプレーン）** です。

- **Rust 所有権モデル**: `ownership.json` を正本に、どのチャンネル（ドメイン）がどのパスを
  書き換えてよいかを borrow checker 方式で強制。所有外への書き込みは拒否され、代わりに
  `ops-req` で所有ドメインへ依頼できる
- **Persistent Work Loop**: 「目標達成まで N 並列を維持する」を明示的な制御ループにし、
  並列タスクが終わっても次の一手を要求し続ける（`bg-task` 単体の fire-and-forget を解消）
- **承認ゲート & 事後検証ゲート**: 破壊的操作はオーナーの `!approve` による時限グラントがなければ
  実行できず、エージェントの「完了しました」はブリッジ自身が検証コマンドを実行して確認するまで
  信用しない
- **プラガブル AI プロバイダ（`harness.toml`）**: Antigravity のみ・Claude のみ・複数プラン併用など、
  人ごとに違う契約プランの組み合わせを **ソース編集ゼロ** で吸収
- 重い作業は `bg-task` で **裏ジョブ化** し、完了するとエージェント自身が **自然な日本語で完了報告**
- 会話が肥大化したら **自動でコンテキストを引き継いで新セッションへハンドオフ**
- 利用枠（クォータ）を監視し、**省エネモード → フォールバックプロバイダへの切替** を自律的に実施
- すべてのガバナンスイベント（アクセス許否・承認・検証・ロック・通達）を秘密情報マスキング付きで
  **構造化監査ログ**に記録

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
        G["#global<br/>(サーバ全体 / 制御ドメイン)"]
        P["プロジェクト別チャンネル<br/>(!p add で追加)"]
        T["スレッド<br/>(!b で分岐)"]
        S["#status / #logs<br/>(ダッシュボード)"]
    end

    subgraph Host["常駐サーバ（systemd）"]
        B["devbridge.bridge<br/>serve"]
        GW["gateway.py<br/>(即時 wake)"]
        CFG["config.py<br/>(harness.toml)"]
        OWN["ownership.py<br/>(borrow checker)"]
        APR["approval.py / audit.py"]
        LOOP["loop_engine.py<br/>(Persistent Work Loop)"]
        VER["verifier.py<br/>(事後検証)"]
        Q["quota_guard.py<br/>(モード判定)"]
        J["bg_jobs.py<br/>(bg-task)"]
        W["ai-worker<br/>(他 AI CLI)"]
        ST[(".state/<br/>セッション・ジョブ・承認・監査")]
    end

    U -->|メッセージ / 添付| M & G & P & T
    GW -->|MESSAGE_CREATE| B
    B -->|REST ポーリング| Discord
    B --> CFG --> Q
    B --> OWN --> APR
    B --> LOOP --> J --> W
    LOOP --> VER
    J -->|完了| B
    B -->|返信・進捗・添付| Discord
    B --> S
    B <--> ST
```

| モジュール | 役割 |
| --- | --- |
| `devbridge/bridge.py` | 本体デーモン。ルーム（チャンネル/スレッド）収集、組み込みコマンド、セッション管理、ハンドオフ、自己リロード |
| `devbridge/config.py` | `harness.toml` ローダ（`.env` フォールバック付き） |
| `devbridge/providers.py` | AI プロバイダ抽象化（`agy` / `claude_oauth` / `api_key` / `command`） |
| `devbridge/ownership.py` | Rust 風所有権モデル（borrow checker） |
| `devbridge/approval.py` | 人間の承認ゲート（ApprovalGrant） |
| `devbridge/audit.py` | 構造化監査ログ（秘密情報マスキング付き） |
| `devbridge/verifier.py` | 事後検証ゲート（Deterministic Verification Loop） |
| `devbridge/loop_engine.py` | Persistent Work Loop（目標達成まで N 並列を維持） |
| `devbridge/worktree.py` | タスク単位の git worktree 隔離・チェックポイント |
| `devbridge/requests_queue.py` | `ops-req`（ドメイン間の通達） |
| `devbridge/locks.py` | `ops-lock`（TTL 付き排他ロック） |
| `devbridge/quota_guard.py` | 利用枠からモード判定、会話ローテーション、フォールバック先選定 |
| `devbridge/agy_hook.py` | agy の PreToolUse フック（上記モジュールを呼び出す実行点） |
| `devbridge/bg_jobs.py` | `bg-task` CLI。裏ジョブの起動・一覧・ログ・停止、完了通知とコンテキスト注入 |
| `devbridge/layout.py` | Discord サーバのカテゴリ/チャンネル整備、ピン留めダッシュボード |
| `devbridge/discord_api.py` | 最小限の Discord REST クライアント |
| `devbridge/gateway.py` | Gateway 接続（新着メッセージでの即時 wake） |
| `devbridge/common.py` | `.env` 読み込み、状態ディレクトリ、アトミック書き込み、ログ |

詳しい設計は [アーキテクチャ](docs/architecture.md) を参照してください。

---

## 主要機能

- **マルチプロジェクト**: `#main`（既定プロジェクト）、`#global`（サーバ全体 / 制御ドメイン）、
  `!p add` で追加したプロジェクト専用チャンネルごとに作業ディレクトリ・所有ドメインを切り替え
- **所有権モデル**: `ownership.json` を正本に、ドメインごとの `owned_paths` 外への書き込み・
  本番専用領域（`owner_only`）・高位権限コマンドを拒否。`ops-req` で依頼、オーナーが `!approve`
  すれば時限グラントで一時的に許可（詳細は [アーキテクチャ §3/§4](docs/architecture.md)）
- **Persistent Work Loop**: `!loop new <並列数> <目標>` でループを作り `!loop add` でタスク投入。
  生存監視・自動リトライ・検証失敗時の自動再修正・サーキットブレーカー・backlog 枯渇時の
  補充要求を `devbridge/loop_engine.py` が制御（詳細は [アーキテクチャ §6](docs/architecture.md) /
  [ループエンジニアリング実践ガイド](docs/loop-engineering.md)）
- **事後検証ゲート**: 完了報告の前に `harness.toml` の `[verification.commands]` を実行し、
  失敗時はテスト改ざん禁止の指示つきでエージェントへ差し戻す
- **監査ログ**: アクセス許否・承認・検証・ループ遷移・通達・ロックを `.state/audit.jsonl` に記録。
  `!audit` でスマホ向け要約
- **プラガブル AI プロバイダ**: `harness.toml` の `[[providers]]` だけで、Antigravity 単体 /
  Claude 単体 / 複数プラン併用のどの構成にも対応（コード変更不要）
- **ブランチ型スレッド**: `!b <名前> <指示>` で親の直近文脈を引き継いだスレッドを作成し並列作業、
  `!merge` で要約を親へ合流してアーカイブ
- **セッション永続化**: チャンネル/スレッドごとに会話 ID を保持し、続きから会話
- **添付ファイル送受信**: Discord の添付は自動ダウンロードしてパスをエージェントに渡す
- **自動ハンドオフ**: トークン数・往復数・モデル系統変更を閾値に新セッションへ切り替え、
  直近会話と Git 履歴を引き継ぎ
- **クォータガード**: 残量に応じて「通常 → 省エネ（応答のみ）→ フォールバックプロバイダへ代行」
  を自動切替
- **ガードレール**: オーナー ID 以外の発言は無視、`AGENTS.md` と安全ルールをシステムプロンプトに
  注入、`agy_hook.py` で所有権・承認・高位権限コマンドをハードに制限
- **オプショナル Rust ガード**: 同じフック判定を静的バイナリ `devbridge-guard` に置き換え可能
  （Python 版と判定・メッセージ・状態ファイルが完全一致、起動レイテンシ 1/18〜1/90）
- **自己リロード**: エージェントが `devbridge/` を編集すると構文チェック後に自動再起動

---

## クイックスタート（5 分）

前提: Linux（systemd）/ Python 3.12+ / [uv](https://docs.astral.sh/uv/) / Discord Bot。
AI 側は Antigravity CLI（`agy`）か Claude Code CLI のどちらか一方があれば動きます（両方でも可）。

```bash
git clone <this-repo-url> discord-devbridge
cd discord-devbridge
uv sync --extra dev                 # .venv を作成（テスト込み）

cp .env.example .env && chmod 600 .env
$EDITOR .env                        # DISCORD_* の 4 項目を設定（最低限これだけでよい）

cp harness.example.toml harness.toml  # 任意: 複数 AI プランを使う/所有ドメインを分けるなら編集
cp ownership.example.json ownership.json  # 任意: 所有権モデルを使うなら channel_id を埋める

uv run devbridge check               # .env / harness.toml / agy / Discord 疎通確認
uv run devbridge setup               # カテゴリ・チャンネル・ダッシュボードを作成
uv run devbridge serve               # 起動（常駐化は docs/deploy-guide.md 参照）
```

`harness.toml` / `ownership.json` を作らなくても、`.env` だけで単一プロジェクト・単一 AI プランの
構成として動作します（所有権チェックは「書き込み常に許可」の最小構成にフォールバック）。
複数プロジェクト・複数 AI プラン・承認ゲートを使うなら作成してください。

Discord の `#main` で `!status` → 返信が来れば OK。続けて「このリポジトリの構成を説明して」と
送ってみてください。

`bg-task` をエージェントから使えるよう PATH に通しておきます:

```bash
sudo ln -s "$(pwd)/bin/bg-task" /usr/local/bin/bg-task
```

テスト:

```bash
uv run pytest
```

---

## オプション: Rust 製ガード（`devbridge-guard`）

`rust/devbridge-guard` は `agy_hook.py`（＋ `ownership` / `approval` / `audit` のフック判定部）を
移植した **任意導入** の静的バイナリです。Python 版はそのまま残り、使わない場合は何も変わりません。

- 判定順序・拒否メッセージ・`approvals.json` の消費（`flock` + 原子的置換）・`audit.jsonl`
  （マスキング・ローテーション）・`agy-hook.log` まで Python 版と一致
  （`tests/test_guard_parity.py` が両方を同じ状態で実行して突き合わせ）
- 1 回あたり約 0.5〜2.5 ms（Python 版は約 45 ms）。依存は `serde_json` / `regex` / `libc` のみ

```bash
# Rust が無ければ: curl --proto '=https' --tlsv1.2 -sSf https://sh.rustup.rs | sh -s -- -y --profile minimal
cd rust/devbridge-guard && cargo build --release   # -> target/release/devbridge-guard
cd ../.. && uv run pytest tests/test_guard_parity.py
```

`agy` の hooks 設定のコマンドを差し替えるだけで切り替わります（戻すときは元の `python3 ...` に戻す）:

```json
{ "type": "command", "command": "/opt/discord-devbridge/rust/devbridge-guard/target/release/devbridge-guard", "timeout": 10 }
```

状態ファイルの場所は Python 版と同じ環境変数（`DEVBRIDGE_STATE_DIR` など）で決まります。
バイナリをリポジトリ外へコピーする場合は `DEVBRIDGE_ROOT=<repo>` も渡してください
（未指定時は実行ファイルの上位から `devbridge/agy_hook.py` / `ownership.json` / `.state/` を探し、
見つからなければカレントディレクトリ）。

---

## コマンド一覧

### CLI

| コマンド | 説明 |
| --- | --- |
| `devbridge check` | `.env` / `harness.toml` 必須項目・AI CLI のログイン・Discord 疎通を確認 |
| `devbridge setup` | Discord のカテゴリ/チャンネル/ダッシュボードを冪等に整備 |
| `devbridge serve` | 常駐デーモンとして起動 |
| `devbridge once` | 未処理メッセージを 1 回だけ処理して終了 |
| `devbridge usage` | 利用枠を表示 |
| `devbridge reset` | 保存済みの全 conversation ID をリセット |
| `bg-task run --title T -- CMD...` | 任意コマンドを裏ジョブとして起動 |
| `bg-task run --title T --worker auto --prompt P` | `DEVBRIDGE_BG_WORKER_CMD`（既定 `ai-worker`）に委任 |
| `bg-task list [--all]` / `log <id>` / `kill <id>` | 一覧・ログ末尾・停止 |
| `python -m devbridge.loop_engine tick\|run\|status\|cmd\|outbox` | Persistent Work Loop の CLI フォールバック |
| `python -m devbridge.approval {grant,revoke,list,approve,deny}` | 承認ゲートの CLI フォールバック（オーナーシェル専用） |
| `python -m devbridge.audit {summary,query}` | 監査ログの CLI フォールバック |
| `ops-req submit\|list\|show\|resolve\|reject` | ドメイン間の通達（`python -m devbridge.requests_queue`） |
| `ops-lock acquire\|release\|list` | TTL 付き排他ロック（`python -m devbridge.locks`） |

（`devbridge <cmd>` は `uv run python -m devbridge.bridge <cmd>` のショートカットです）

### Discord（オーナーのみ）

| コマンド | 説明 |
| --- | --- |
| `!help` | コマンド一覧 |
| `!p list` / `!p add <名前> [パス \| git URL]` / `!p rm <名前>` | プロジェクト用チャンネルの管理（所有ドメイン自動登録） |
| `!b <名前> [指示]` | スレッドを作って分岐（並列実行） |
| `!branches` | 開いているスレッド一覧 |
| `!merge [メモ]` / `!archive` | 要約を親チャンネルへ合流してアーカイブ / アーカイブのみ |
| `!loop new <並列数> <目標>` | Persistent Work Loop を新規作成 |
| `!loop add <id> <指示>` | タスク追加（`after:<tid>` で依存） |
| `!loop status [id]` / `!loop pause\|resume\|stop\|done <id>` / `!loop target <id> <並列数>` / `!loop auto <id> on\|off` | ループの状態確認・制御 |
| `!approve <req_id> [ttl=30m] [uses=1]` | ops-req を承認し、スコープ付きの時限グラントを発行 |
| `!deny <req_id> [reason]` | ops-req を却下（紐づくグラントも取消） |
| `!revoke <approval_id>` | 承認グラントを即時取消 |
| `!approvals` | 有効な承認グラント一覧 |
| `!audit [24h]` | 監査ログ要約（既定 24 時間） |
| `!req [all]` | 未処理の通達（ops-req）一覧 |
| `!owner` | 所有権マップ（どのチャンネルが何を書けるか） |
| `!locks` | 有効な ops-lock 一覧 |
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

設定は 3 層です。優先度順に:

1. **`harness.toml`**（`harness.example.toml` をコピー）— AI プロバイダ・実行時閾値・検証コマンドの正本。
   人ごとに違う契約プランの組み合わせはここだけで吸収し、ソース変更は不要
2. **`ownership.json`**（`ownership.example.json` をコピー）— 所有権モデルの正本。
   省略時は `global` のみ・書き込み常に許可の最小構成にフォールバック
3. **`.env`**（`.env.example` をコピー）— Discord 認証情報（常に必須）、および上記 2 ファイルが
   無い場合のフォールバック設定

全項目とコメントは [`.env.example`](.env.example) / [`harness.example.toml`](harness.example.toml) /
[`ownership.example.json`](ownership.example.json) を参照してください。

| 変数 | 必須 | 説明 |
| --- | --- | --- |
| `DISCORD_BOT_TOKEN` / `DISCORD_GUILD_ID` / `DISCORD_DEV_CHANNEL_ID` / `DISCORD_OWNER_ID` | ✅ | Discord 接続とオーナー認可 |
| `DEVBRIDGE_CONFIG_PATH` | | `harness.toml` の場所（既定: `<repo>/harness.toml`） |
| `DEVBRIDGE_OWNERSHIP_FILE` | | `ownership.json` の場所（既定: `<repo>/ownership.json`） |
| `DEVBRIDGE_DEFAULT_PROJECT` / `DEVBRIDGE_WORKSPACE_ROOT` | | `#main` が扱うプロジェクト名と作業ディレクトリ（`harness.toml` 未使用時） |
| `DEVBRIDGE_SERVER_LABEL` / `DEVBRIDGE_SAFETY_RULES` | | システムプロンプトに埋め込むサーバ名・安全ルール |
| `DEVBRIDGE_BG_WORKER_CMD` | | `bg-task --worker` の委任先コマンド |
| `DEVBRIDGE_CLAUDE_BACKENDS` | | `harness.toml` 未使用時のフォールバック用 Claude CLI ログイン一覧 |
| `DEVBRIDGE_ECO_*` / `DEVBRIDGE_EXHAUSTED_PCT` / `DEVBRIDGE_ROTATE_*` | | クォータガード・ローテーション閾値（`harness.toml` の `[runtime]` が優先） |

---

## ドキュメント

- [アーキテクチャ](docs/architecture.md) — 所有権モデル・承認ゲート・事後検証・監査ログ・Persistent Work Loop・プラガブル AI プロバイダの設計
- [完全デプロイガイド](docs/deploy-guide.md) — Discord Bot 作成から systemd 常駐化・トラブルシューティングまで
- [ループエンジニアリング実践ガイド](docs/loop-engineering.md) — スマホ × 常駐 AI エージェントで非同期に開発を回す考え方と運用のコツ
- [AGENTS.md テンプレート](AGENTS.md.example) — エージェントに守らせる安全ルール・所有権・承認・委任ルール
- [ai-worker サンプル](scripts/ai-worker.example.sh) — 複数 AI CLI の自動フォールバック付きディスパッチャ
- [systemd ユニット例](deploy/devbridge.service.example)

## セキュリティ上の注意

このブリッジは **Discord のメッセージでサーバ上のコマンドを最大権限で実行できる** 仕組みです。
所有権モデル・承認ゲート・監査ログはエージェントの事故を抑えるための多層防御であり、
Discord Bot トークンの管理やオーナー認可の代わりにはなりません。

- Bot は自分専用のプライベートサーバーにだけ招待し、`DISCORD_OWNER_ID` を必ず自分の ID にしてください
- Bot トークンが漏れるとサーバを乗っ取られるのと同義です。`.env` / `harness.toml` / `ownership.json`
  は `chmod 600`、リポジトリにコミットしないこと（`.gitignore` 済み。コミットされるのは
  `*.example.*` テンプレートのみ）
- 専用ユーザーで動かし、権限（sudo・本番データへのアクセス）を必要最小限にしてください。
  本番領域は `ownership.json` の `owner_only.protected_paths` に登録し、承認なしの書き込みを拒否する
- 監査ログ（`.state/audit.jsonl`）は秘密情報をマスキングしますが、`.state/` ディレクトリ自体も
  リポジトリ外に保ち、バックアップ・共有時は内容を確認してください

## License

[MIT](LICENSE)
