# 完全デプロイガイド

このガイドでは、まっさらな Linux サーバに discord-devbridge を導入し、スマホの Discord から
AI エージェント（`agy`）へ開発を指示できる状態にして、`systemd` で常駐させるところまでを説明します。

所要時間の目安: 30〜45 分（Discord / agy のアカウント準備込み）

---

## 目次

1. [前提環境](#1-前提環境)
2. [Discord Developer Portal の設定](#2-discord-developer-portal-の設定)
3. [個人サーバーの用意と ID の取得](#3-個人サーバーの用意と-id-の取得)
4. [リポジトリの配置と Python 環境](#4-リポジトリの配置と-python-環境)
5. [agy CLI のインストール・認証・フック設定](#5-agy-cli-のインストール認証フック設定)
6. [`.env` の設定](#6-env-の設定)
7. [`check` で疎通確認・`setup` でレイアウト作成](#7-check-で疎通確認setup-でレイアウト作成)
8. [裏ジョブとワーカーの準備（任意）](#8-裏ジョブとワーカーの準備任意)
9. [systemd で常駐化](#9-systemd-で常駐化)
10. [ログ監視・アップデート・停止](#10-ログ監視アップデート停止)
11. [セキュリティ注意事項](#11-セキュリティ注意事項)
12. [トラブルシューティング](#12-トラブルシューティング)

---

## 1. 前提環境

| 項目 | 要件 |
| --- | --- |
| OS | Linux（systemd 環境を推奨）。`bg-task` は `fcntl` / プロセスグループを使うため POSIX 専用 |
| Python | 3.12 以上 |
| パッケージ管理 | [uv](https://docs.astral.sh/uv/)（推奨）。`pip` + `venv` でも可 |
| AI エージェント | Antigravity CLI（`agy`）。ブリッジを動かすユーザーでログイン済みであること |
| 任意 | Claude Code CLI（`claude`）: 枠切れ時のフォールバック / `ai-worker` の実行先 |
| 任意 | `git`: ハンドオフ時の履歴引き継ぎ・ダッシュボード表示に使用 |
| ネットワーク | `discord.com` / `gateway.discord.gg` への HTTPS / WSS 外向き通信（受信ポートの開放は不要） |

ブリッジ専用の Linux ユーザー（例: `devbot`）を作って動かすことを強く推奨します。
エージェントはこのユーザーの権限でコマンドを実行します。

```bash
sudo useradd -m -s /bin/bash devbot
sudo -iu devbot
curl -LsSf https://astral.sh/uv/install.sh | sh   # uv（公式インストーラ）
```

---

## 2. Discord Developer Portal の設定

### 2-1. アプリケーションと Bot の作成

1. <https://discord.com/developers/applications> を開き **New Application** → 名前（例: `dev-agent`）を付けて作成
2. 左メニュー **Bot** を開く
   - **Reset Token** → 表示されたトークンをコピー（これが `DISCORD_BOT_TOKEN`。再表示できないので安全な場所に保管）
   - **Public Bot** は **OFF** を推奨（他人に招待されないようにする）

### 2-2. Privileged Gateway Intents

同じ **Bot** ページの下部 **Privileged Gateway Intents** で:

| Intent | 設定 | 理由 |
| --- | --- | --- |
| **Message Content Intent** | **ON（必須）** | メッセージ本文は REST で取得していますが、この Intent がないと Discord は本文を空で返します |
| Server Members Intent | OFF | 不要 |
| Presence Intent | OFF | 不要 |

> Gateway 接続自体は非特権の `GUILD_MESSAGES` だけを購読し、新着の「起床シグナル」として使います。

### 2-3. 招待 URL の生成と Bot の招待

左メニュー **OAuth2 → URL Generator** で:

- **SCOPES**: `bot`
- **BOT PERMISSIONS**:

| 権限 | 用途 |
| --- | --- |
| View Channels | チャンネル・スレッドの閲覧 |
| Send Messages / Send Messages in Threads | 返信・進捗表示 |
| Read Message History | 新着メッセージの取得 |
| Attach Files | `[ATTACH: ...]` による添付送信 |
| Create Public Threads | `!b` によるスレッド分岐 |
| Manage Threads | `!merge` / `!archive` でのアーカイブ |
| Manage Messages | ダッシュボード・案内メッセージのピン留め |
| Manage Channels | `setup` でのカテゴリ/チャンネル作成、`!p add` でのチャンネル作成 |

生成された URL をブラウザで開き、次の手順で作る **自分専用サーバー** に招待します。

> 権限をまとめて付けたい場合は `Administrator` でも動きますが、最小権限を推奨します。

---

## 3. 個人サーバーの用意と ID の取得

1. Discord アプリで **サーバーを追加 → オリジナルの作成 → 自分と友達のため** で新しいサーバーを作成（既存の個人サーバーでも可）
2. テキストチャンネル（例: `#main`）を 1 つ作成。これがメインの開発チャンネルになります
3. **ユーザー設定 → 詳細設定 → 開発者モード** を ON
4. 右クリック（スマホは長押し）で ID をコピー:

| 変数 | 取得方法 |
| --- | --- |
| `DISCORD_GUILD_ID` | サーバーアイコン → **サーバー ID をコピー** |
| `DISCORD_DEV_CHANNEL_ID` | `#main` → **チャンネル ID をコピー** |
| `DISCORD_OWNER_ID` | 自分のアイコン → **ユーザー ID をコピー** |

> **`DISCORD_OWNER_ID` のユーザーの発言だけ** がエージェントに渡されます。他のメンバーや Bot の発言は無視されます。

---

## 4. リポジトリの配置と Python 環境

ここでは `/opt/discord-devbridge` に置く例で説明します（任意の場所で構いません）。

```bash
sudo mkdir -p /opt/discord-devbridge && sudo chown devbot: /opt/discord-devbridge
git clone <this-repo-url> /opt/discord-devbridge
cd /opt/discord-devbridge
uv sync --extra dev        # .venv を作成
uv run pytest              # すべて PASS することを確認
```

`bg-task` をエージェントから呼べるよう PATH に通します:

```bash
sudo ln -s /opt/discord-devbridge/bin/bg-task /usr/local/bin/bg-task
bg-task --help
```

---

## 5. agy CLI のインストール・認証・フック設定

### 5-1. インストール

Antigravity CLI の **公式ドキュメントの手順** に従って、ブリッジを動かすユーザーでインストールします。
インストール後、PATH が通っていることを確認します。

```bash
agy --version
agy models          # 利用可能なモデル一覧（AGY_MODEL に指定する名前）
```

PATH 外にインストールした場合は `.env` の `AGY_EXE` にフルパスを指定してください。

### 5-2. 認証

```bash
agy login                 # ブラウザが使える環境
agy login --no-browser    # SSH 越しなど。表示された URL をブラウザで開き、コードを貼り付ける
agy login --status        # 確認
```

> SSH 越しに対話ログインする場合は `ssh -t <host> agy login --no-browser` のように **TTY を割り当てて** 実行します。

### 5-3. PreToolUse フックの登録（`agy_hook.py`）

`devbridge/agy_hook.py` は `agy` がツールを使う直前に呼ばれ、次のガードを行います。

- **常に**: サブエージェント / スウォーム系ツールを拒否（利用枠を大量消費するため）
- **省エネ / 枠切れモード時**: 読み取り系ツールと `bg-task` / ワーカーへの委任、読み取り専用コマンドだけを許可

フックは環境変数 `DEVBRIDGE_CHANNEL_ID` が設定されている（＝devbridge から起動された）実行にだけ作用し、
手元で対話的に使う `agy` には影響しません。標準ライブラリのみで動くので venv は不要です。

`agy` の hooks 設定ファイル（例: `~/.gemini/config/hooks.json`）に次のように登録します:

```json
{
  "devbridge-guard": {
    "PreToolUse": [
      {
        "matcher": "*",
        "hooks": [
          { "type": "command", "command": "python3 /opt/discord-devbridge/devbridge/agy_hook.py", "timeout": 10 }
        ]
      }
    ]
  }
}
```

> フックの設定ファイルの場所・書式は `agy` のバージョンにより異なる可能性があります。公式ドキュメントで確認してください。
> 拒否されたツール呼び出しは `<state>/agy-hook.log` に記録され、`!mode` で当日の件数を確認できます。

---

## 6. `.env` の設定

```bash
cp .env.example .env
chmod 600 .env
$EDITOR .env
```

最低限必要なのは次の 4 つです。

```dotenv
DISCORD_BOT_TOKEN=<手順 2-1 のトークン>
DISCORD_GUILD_ID=<サーバー ID>
DISCORD_DEV_CHANNEL_ID=<#main のチャンネル ID>
DISCORD_OWNER_ID=<自分のユーザー ID>
```

よく使う任意設定:

```dotenv
# #main / #sandbox で扱うプロジェクト
DEVBRIDGE_DEFAULT_PROJECT=my-app
DEVBRIDGE_WORKSPACE_ROOT=~/src/my-app

# システムプロンプトに埋め込まれる情報
DEVBRIDGE_SERVER_LABEL=dev-server
DEVBRIDGE_SAFETY_RULES=本番サービス（my-app.service）を無断で停止・再起動しないこと。.env や顧客データを外部に出さないこと。

# モデル・タイムアウト
AGY_MODEL=gemini-4-neon-high
AGY_TIMEOUT_MIN=40

# !deploy で実行するコマンド（未設定なら !deploy は無効）
DEVBRIDGE_DEPLOY_CMD=make deploy
# !status に状態を表示するサービス
DEVBRIDGE_SERVICE_NAME=my-app.service
```

全項目の説明は [`.env.example`](../.env.example) を参照してください。

> `DEVBRIDGE_*` の値は起動時に環境変数として子プロセス（`agy`・フック・`bg-task`）へも引き継がれます。
> `DISCORD_BOT_TOKEN` などの秘密情報は引き継がれません。

### 6-3. `harness.toml` と `ownership.json`（複数プロジェクト・複数 AI プラン・所有権モデルを使うなら）

単一プロジェクト・単一 AI プランだけなら、ここまでの `.env` 設定だけで動きます。
以下は任意ですが、**プロジェクトを増やす・AI プランを複数使う・書き込み権限をドメインごとに分けたい**
場合に設定してください（詳細は [アーキテクチャ](architecture.md) 参照）。

```bash
cp harness.example.toml harness.toml
$EDITOR harness.toml   # [[providers]] に自分の契約プランを並べる（agy / claude_oauth / api_key / command）

cp ownership.example.json ownership.json
$EDITOR ownership.json # domains.<name>.channels に Discord チャンネル ID を設定
```

- `harness.toml` が存在すれば `.env` の `DEVBRIDGE_*` 設定より優先されます（`DEVBRIDGE_CONFIG_PATH`
  で場所を変更可）。存在しなければ自動的に `.env` + 汎用デフォルトにフォールバックするため、
  後から追加しても既存の `.env` 運用は壊れません
- `ownership.json` が存在しなければ、`global` ドメインのみ・書き込み常に許可の最小構成になります
  （所有権チェックを使わない場合は作成不要）
- どちらのファイルも **秘密情報は含みません** が、環境ごとの個人設定のため `.gitignore` 対象です。
  リポジトリにコミットされるのは `harness.example.toml` / `ownership.example.json` のテンプレートのみです
- `!p add` でプロジェクトチャンネルを追加すると、所有ドメインが `ownership.json` に自動登録されます
  （手で書いた場合はそのドメインを編集・削除しません）

---

## 7. `check` で疎通確認・`setup` でレイアウト作成

```bash
uv run devbridge check
```

期待される出力の例:

```text
=== Environment Check ===
  DISCORD_BOT_TOKEN: SET
  DISCORD_GUILD_ID: SET
  DISCORD_DEV_CHANNEL_ID: SET
  DISCORD_OWNER_ID: SET
  DEVBRIDGE_WORKSPACE_ROOT: /home/devbot/src/my-app
  State dir: /opt/discord-devbridge/.state
  agy CLI: /home/devbot/.local/bin/agy
  agy --version (rc=0): x.y.z
  agy login --status (rc=0): Signed in as ...
  Discord Bot: OK (dev-agent#0000, id=...)
  Dev Channel: OK (#main, id=...)
```

`MISSING` や `ERROR` があれば [トラブルシューティング](#12-トラブルシューティング) を参照してください。

続いてサーバーのレイアウトを作成します（何度実行しても安全です。既存チャンネルは削除しません）。

```bash
uv run devbridge setup
```

作成されるもの:

| カテゴリ | チャンネル | 用途 |
| --- | --- | --- |
| `SYSTEM` | `#status` | ピン留めダッシュボード（稼働状況・利用枠・スレッド一覧） |
| | `#logs` | デプロイ・モード切替・再起動などの通知 |
| `DEV` | `#main`（既存を移動） | 既定プロジェクトの司令塔 |
| | `#sandbox` | 気軽な実験用（既定プロジェクトと同じ作業ディレクトリ） |
| `WORKSPACE` | `#global` | サーバ全体（`DEVBRIDGE_GLOBAL_ROOT`）を対象にした作業 |
| | `#<project>` | `!p add` で追加したプロジェクト専用チャンネル |

カテゴリ名は `DEVBRIDGE_CATEGORY_*` で変更できます。

手動で試運転:

```bash
uv run devbridge serve
```

Discord の `#main` で `!status` を送り、返信があれば成功です。`Ctrl+C` で止めます。

---

## 8. 裏ジョブとワーカーの準備（任意）

### 8-1. bg-task とワーカー

エージェントは長い作業を `bg-task` で裏ジョブ化できます。

```bash
bg-task run --title "テスト一式" -- uv run pytest -q
bg-task run --title "リファクタ" --worker auto --prompt "src/ の重複コードを整理してテストを通す"
bg-task list
```

`--worker` を使う場合は、`DEVBRIDGE_BG_WORKER_CMD`（既定 `ai-worker`）が
`--backend <name> --cwd <dir> <prompt>` を受け付けるコマンドである必要があります。
[`scripts/ai-worker.example.sh`](../scripts/ai-worker.example.sh) をベースに用意してください。

```bash
cp scripts/ai-worker.example.sh ~/.local/bin/ai-worker
chmod +x ~/.local/bin/ai-worker
ai-worker --status
```

枠切れ時に Claude Code CLI で代行させる場合は、使うログインの設定ディレクトリを登録します:

```dotenv
# name=CLAUDE_CONFIG_DIR[:Label] をカンマ区切りで。先頭から順に試行
DEVBRIDGE_CLAUDE_BACKENDS=primary=~/.claude-primary:Claude Primary,secondary=~/.claude-secondary
```

各ディレクトリには `CLAUDE_CONFIG_DIR=<dir> claude` で事前にログインしておきます。
未設定の場合は既定の `~/.claude` を 1 つだけ使います。

`harness.toml` を使う場合は、各 Claude ログインを `[[providers]]` に `kind = "claude_oauth"` で
1 プランずつ並べてください（`harness.example.toml` の例 3 を参照）。

### 8-2. 承認ゲート・監査ログ・Persistent Work Loop（任意・推奨）

`ownership.json` を設定した場合、所有外への書き込みや高位権限コマンドはエージェントから拒否
されます。拒否を一時的に解除する・何が起きたかを追跡する・並列タスクを維持し続ける、の 3 つは
追加設定なしでそのまま使えます（状態ファイルは起動時に自動作成）。

```bash
# 承認: ops-req が届いたら Discord で
!approve REQ-007 ttl=30m uses=1     # 時限グラントを発行
!deny REQ-007 理由                  # 却下
!approvals                          # 有効なグラント一覧
!revoke AP-003                      # 即時取消

# 監査ログ
!audit 24h                          # 直近24時間の要約（省略時も既定24h）
python -m devbridge.audit query --hours 24 --type access --decision deny   # CLI から生ログ確認

# Persistent Work Loop（並列タスクを目標達成まで維持）
!loop new 3 "決済モジュールのテストを全部直す"
!loop add L1a2b3 "pytest -q を通す" after:L1a2b2
!loop status
```

- 承認の発行・取消はオーナー専用です。`python -m devbridge.approval ...` を
  `DEVBRIDGE_CHANNEL_ID` が設定された（＝エージェント実行中の）シェルから呼んでも拒否されます
- `!loop` の reconcile（生存監視・リトライ・補充要求）はブリッジのポーリングサイクルに統合されています。
  ブリッジを起動せずループ単体を回したい場合は `python -m devbridge.loop_engine run --interval 30`
  を別プロセスとして常駐させてください
- 状態ファイル（`.state/approvals.json` / `.state/audit.jsonl` / `.state/loops.json`）は
  エージェントから編集できません（`agy_hook.py` がガバナンスパスとして常に拒否）

---

## 9. systemd で常駐化

```bash
sudo cp deploy/devbridge.service.example /etc/systemd/system/devbridge.service
sudoedit /etc/systemd/system/devbridge.service   # <user>/<group>/パスを書き換え
sudo systemctl daemon-reload
sudo systemctl enable --now devbridge
systemctl status devbridge
```

ポイント:

- `Environment=PATH=...` に `agy`・`uv`・`claude`・`bg-task`・`ai-worker` の場所を含める（systemd はログインシェルの PATH を引き継がない）
- `ExecStart` は `.venv/bin/python -m devbridge.bridge serve` を直接起動し、`KillMode=process` を指定してください。これにより `devbridge` の再起動（exit 42 による自動リロード含む）時に、稼働中の `bg-task` ワーカーが cgroup ごと道連れ終了するのを防ぎます
- `Restart=always` が必須です。devbridge は自分のコードが更新されると **exit 42** で終了し、systemd に再起動してもらいます
- `NoNewPrivileges=true` はエージェントの `sudo` も封じます。必要な場合のみ外してください

---

## 10. ログ監視・アップデート・停止

### ログ

```bash
journalctl -u devbridge -f                    # サービスの標準出力
tail -f /opt/discord-devbridge/.state/bridge.log
tail -f /opt/discord-devbridge/.state/usage_log.jsonl   # agy 呼び出しごとの使用量
```

Discord からは `!logs`（ブリッジログ末尾）、`!status`、`!usage`、`!mode`、`!jobs` で確認できます。

### 状態ファイル（`.state/`、`DEVBRIDGE_STATE_DIR` で変更可）

| ファイル | 内容 |
| --- | --- |
| `bridge.json` | チャンネルごとの既読位置・conversation ID・モデル・会話メタ |
| `projects.json` | `!p add` で登録したプロジェクト |
| `layout.json` | 作成したカテゴリ/チャンネル ID |
| `bg_jobs.json` / `bg_logs/` | 裏ジョブの台帳とログ |
| `loops.json` | Persistent Work Loop の状態（ループ・タスク・補充要求） |
| `approvals.json` | 承認ゲートの時限グラント（エージェントからは編集不可） |
| `audit.jsonl` | 構造化監査ログ（エージェントからは編集不可） |
| `requests.json` | ops-req（ドメイン間の通達） |
| `locks.json` | ops-lock（TTL 付き排他ロック） |
| `agy-mode.json` | 現在のクォータモード（フックと共有） |
| `usage-*.json` | 利用枠キャッシュ |
| `attachments/` | Discord から受信した添付ファイル |

### アップデート

```bash
cd /opt/discord-devbridge
git pull
uv sync
sudo systemctl restart devbridge
```

Discord からエージェントに devbridge 自身を修正させた場合は、返答後に構文チェックのうえ自動で再読み込みされます。
`!restart` で手動再起動もできます（構文エラーがあれば中止されます）。

### 停止

- 一時停止: `sudo systemctl stop devbridge`
- Discord から: `!stop` → `<state>/bridge.stop` が作られ、以後は起動してもすぐ終了します。再開するにはこのファイルを削除して `systemctl restart devbridge`

---

## 11. セキュリティ注意事項

- **Bot トークン = サーバのシェル** です。漏れたら即座に Developer Portal で Reset Token してください
- `.env` / `harness.toml` / `ownership.json` は `chmod 600`、`.state/` もリポジトリ外に出さない
  （いずれも `.gitignore` 済み。コミットされるのは `*.example.*` テンプレートのみ）
- Bot は **自分だけがいるプライベートサーバー** に招待し、Public Bot を OFF に
- `DISCORD_OWNER_ID` を必ず自分の ID に。複数人で使う設計にはなっていません
- ブリッジ専用ユーザーで動かし、本番データ・`sudo` へのアクセスは最小限に。必要なら sudoers で特定コマンドだけ許可
- 各プロジェクトに [`AGENTS.md`](../AGENTS.md.example) を置き、触ってはいけないサービス・ポート・データを明文化。
  本番領域は `ownership.json` の `owner_only.protected_paths` にも登録し、所有権モデルでハードに拒否する
- `DEVBRIDGE_SAFETY_RULES`（または `harness.toml` の `instance.safety_rules` / `safety_rules_file`）は
  すべてのシステムプロンプトに入ります。最重要ルールを 1 行で
- 承認グラント（`!approve`）の発行・取消は常にオーナー側専用です。エージェント実行中
  （`DEVBRIDGE_CHANNEL_ID` が設定された状態）からの承認 CLI 呼び出しは `agy_hook.py` が拒否します
- `.state/approvals.json` / `.state/audit.jsonl` はエージェントから編集できません。バックアップ時も
  この 2 ファイルが改ざんされていないことを確認してください
- `[ATTACH: ...]` は作業ディレクトリ配下のファイルのみ・`.env` は常に拒否されますが、機密ファイルを作業ディレクトリに置かないこと
- 添付ファイルは `.state/attachments/` に保存されます。定期的に掃除してください
- Claude の利用量表示（`DEVBRIDGE_CLAUDE_USAGE_PROBE=1`）は、ローカルの Claude Code 認証情報を使って利用状況 API に問い合わせます。不要なら `0` に

---

## 12. トラブルシューティング

| 症状 | 確認・対処 |
| --- | --- |
| `check` で `DISCORD_*: MISSING` | `.env` の場所（リポジトリ直下、または `DEVBRIDGE_ENV_FILE`）とキー名を確認 |
| `Discord API: ERROR (401)` | トークンが誤り / リセット済み。再発行して `.env` を更新 |
| `Dev Channel: ERROR (403/404)` | Bot がサーバーに招待されていない、またはチャンネルの閲覧権限がない |
| Bot はオンラインだが反応しない | ① 発言者が `DISCORD_OWNER_ID` か ② **Message Content Intent** が ON か ③ `bridge.log` にエラーがないか |
| 返信が来るがメッセージ本文が空扱い | Message Content Intent が OFF。Developer Portal で ON にして再起動 |
| `agy CLI が見つかりません` | systemd の `PATH` に `agy` の場所を追加するか `AGY_EXE` にフルパスを指定 |
| `agy のログインが切れています` | サービスと同じユーザーで `agy login`（SSH なら `--no-browser`） |
| `setup` が 403 | Bot に Manage Channels 権限がない |
| `!b` でスレッドが作れない | Create Public Threads / Send Messages in Threads 権限を確認 |
| ダッシュボードがピン留めされない | Manage Messages 権限を確認 |
| 省エネモードから戻らない | `!usage` で利用枠を更新。閾値は `DEVBRIDGE_ECO_*` で調整 |
| 枠切れ時に「利用可能な Claude CLI がありません」 | `DEVBRIDGE_CLAUDE_BACKENDS` のディレクトリが存在し、`claude` が PATH にあり、ログイン済みか |
| `bg-task` が見つからない | `/usr/local/bin/bg-task` へのシンボリックリンク、または systemd の PATH を確認 |
| `--worker` のジョブがすぐ失敗 | `bg-task log <job_id>` で確認。`DEVBRIDGE_BG_WORKER_CMD` のコマンドが PATH にあるか |
| 自動再起動されない | systemd ユニットが `Restart=always` か。`<state>/bridge.stop` が残っていないか |
| `devbridge/` 編集後に「構文エラーのため再起動を保留」 | エージェントに修正させるか、手で直して `!restart` |
| 1 つのチャンネルだけ応答がおかしい | そのチャンネルで `!reset`（会話セッションを作り直す） |
| 書き込みが `devbridge borrow-check: ... はどのドメインにも属さない領域` で拒否される | `ownership.json` に該当パスを `owned_paths` として登録するか、`!p add` でチャンネルごと登録 |
| `!approve` してもまだ拒否される | 対象パスに別チャンネルの `ops-lock` が生きていないか `!locks` で確認（ロック競合は承認より優先） |
| `ERROR: 承認操作はオーナー側専用です` | `python -m devbridge.approval ...` をエージェント実行中のシェル（`DEVBRIDGE_CHANNEL_ID` 設定済み）から呼んでいないか確認 |
| `!loop` のタスクが積まれたまま進まない | `!loop status <id>` で `quota mode`／`effective_concurrency` を確認。枠切れ(`exhausted`)なら枠回復待ちで自動再開 |
