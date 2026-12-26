# アーキテクチャ

discord-devbridge は、1 台のサーバ上で複数プロジェクトを並行して AI エージェントに任せるための
**マルチプロジェクト・エージェントハーネス**です。Discord をコントロールプレーンとして使い、

- 誰がどのディレクトリを編集してよいかを強制する **Rust 風所有権モデル（borrow checker）**
- 並列タスクを「目標達成まで」維持し続ける **Persistent Work Loop**
- 破壊的操作を人間の承認なしには実行させない **承認ゲート（Human-in-the-Loop）**
- エージェント自身の「できました」を信用しない **事後検証ゲート（Deterministic Verification）**
- すべてのガバナンスイベントを記録する **構造化監査ログ**
- 契約プランの違いをコード変更なしに吸収する **プラガブル AI プロバイダ（`harness.toml`）**

を土台として組み合わせています。本書は実装（`devbridge/*.py`）に忠実な構成説明です。
運用手順は [デプロイガイド](deploy-guide.md)、作業ループの設計思想は
[ループエンジニアリング実践ガイド](loop-engineering.md) を参照してください。

---

## 1. 全体構成

```mermaid
flowchart LR
    subgraph Discord["Discord"]
        U["オーナー"]
        CH["プロジェクト別チャンネル / スレッド"]
    end

    subgraph Bridge["devbridge（常駐プロセス）"]
        B["bridge.py<br/>ルーム収集・コマンド処理・セッション管理"]
        CFG["config.py<br/>harness.toml ローダ"]
        PV["providers.py<br/>AI プロバイダ抽象化"]
        QG["quota_guard.py<br/>モード判定・フォールバック"]
        OWN["ownership.py<br/>borrow checker"]
        APR["approval.py<br/>承認ゲート"]
        AUD["audit.py<br/>監査ログ"]
        VER["verifier.py<br/>事後検証"]
        LOOP["loop_engine.py<br/>Persistent Work Loop"]
        WT["worktree.py<br/>git worktree 隔離"]
        BGJ["bg_jobs.py<br/>裏ジョブ (bg-task)"]
        RQ["requests_queue.py<br/>ops-req"]
        LK["locks.py<br/>ops-lock"]
        HOOK["agy_hook.py<br/>PreToolUse フック"]
    end

    subgraph Agent["エージェント実行"]
        A["agy / Claude CLI / 任意コマンド"]
    end

    U -->|"!p !b !loop !approve ..."| CH --> B
    B --> CFG --> PV --> QG
    B --> OWN
    B --> LOOP --> BGJ --> WT
    LOOP -->|dispatch| A
    A -->|PreToolUse| HOOK --> OWN
    HOOK --> APR
    HOOK --> AUD
    B --> VER -->|検証 PASS/FAIL| B
    B --> RQ
    B --> LK
    APR --> AUD
    RQ --> AUD
    LK --> AUD
    B -->|状況・通知| CH
```

`agy_hook.py` だけは agy の `python3`（ブリッジの venv 外）から呼ばれるため、
`devbridge/ownership.py` / `approval.py` / `audit.py` は **標準ライブラリのみ** で動作します
（`httpx` / `websockets` に依存しません）。
同じ判定を静的バイナリにした任意導入の Rust ガード（`rust/devbridge-guard`）もあります（§9）。

## 2. モジュールマップ

| モジュール | 役割 |
| --- | --- |
| `devbridge/bridge.py` | 本体デーモン。ルーム（チャンネル/スレッド）収集、組み込みコマンド、セッション管理、ハンドオフ、自己リロード |
| `devbridge/config.py` | `harness.toml` ローダ。`.env` + 汎用デフォルトへの後方互換フォールバック付き |
| `devbridge/providers.py` | `harness.toml` の `[[providers]]` を `AgentAdapter` に解決（`agy` / `claude_oauth` / `api_key` / `command`） |
| `devbridge/quota_guard.py` | 利用枠からモード（通常 / 省エネ / 枠切れ）を判定、会話ローテーション、フォールバック先選定 |
| `devbridge/ownership.py` | 所有権モデル（borrow checker）。ドメイン・所有パス・`ops-lock` を突き合わせて書き込み可否を判定 |
| `devbridge/approval.py` | 承認ゲート。`ApprovalGrant` の発行・取消・消費 |
| `devbridge/audit.py` | 構造化監査ログ（`.state/audit.jsonl`）。秘密情報マスキング込み |
| `devbridge/verifier.py` | 事後検証ゲート。プロジェクトの検証コマンドを実行し PASS/FAIL を判定 |
| `devbridge/loop_engine.py` | Persistent Work Loop。目標達成まで N 並列を維持する制御ループ |
| `devbridge/worktree.py` | タスク単位の git worktree 隔離・チェックポイント・ロールバック |
| `devbridge/bg_jobs.py` | 裏ジョブ（`bg-task`）の起動・生存監視・リトライ・Discord 通知 |
| `devbridge/requests_queue.py` | `ops-req`（ドメイン間の変更依頼＝通達） |
| `devbridge/locks.py` | `ops-lock`（TTL 付き排他ロック） |
| `devbridge/agy_hook.py` | agy の PreToolUse フック。上記モジュールを呼び出して実際に許可/拒否する実行点 |
| `rust/devbridge-guard/` | （任意）`agy_hook.py` と完全互換の Rust 製静的バイナリ版フック（§9） |
| `devbridge/discord_api.py` | 最小限の Discord REST クライアント |
| `devbridge/gateway.py` | Gateway 接続（新着メッセージでの即時 wake） |
| `devbridge/layout.py` | Discord サーバのカテゴリ/チャンネル整備、ダッシュボード投稿 |
| `devbridge/common.py` | `.env` 読み込み、状態ディレクトリ、アトミック書き込み、ログ |

---

## 3. 所有権モデル（Rust 風 borrow checker）

正本は **`ownership.json`**（`ownership.example.json` をコピーして作成）。
`devbridge/ownership.py` がこれを読み、各書き込み要求を次の規則で判定します（`check_write_access`）。

- **domain**: Discord チャンネルが属する論理ドメイン。スレッドは親チャンネルのドメインを継承
  （`DEVBRIDGE_PARENT_CHANNEL_ID`）。`domains.<name>.channels` に channel_id を列挙するか、
  `!p add` 実行時に `register_project()` が自動登録する
- **owned_paths**: そのドメインが `&mut`（書き込み）できるパス。自分の所有パスへの書き込みは常に許可
- **can_borrow_mut**: 通常は制御ドメイン（既定 `global`）だけが持つ特権。true のドメインは
  **他ドメインの owned_paths も書き込める**（ただし生きている `ops-lock` が競合する場合は拒否）
- **owner_only.protected_paths**: 制御ドメイン以外は常に拒否（本番サービスなど）。
  制御ドメインからは **警告つきで許可**（監査ログに記録）
- **scratch_paths**（既定 `/tmp/` と agy のブレイン領域）: どのドメインからも常に書き込み可
- **未登録パス**: 所有者不在のため、`can_borrow_mut` のドメイン以外は拒否

`ownership.json` が存在しない/壊れている場合は `minimal_ownership()` が使われ、
`global` ドメインのみ・書き込み権なしの最小構成にフォールバックします（安全側に倒す）。

拒否されたエージェントへの返信には、依頼先ドメインへ通達する手順が自動で添えられます:

```text
ops-req submit --to <owner> --title "<件名>" --body "<詳細>"
```

`!p add` / `!p rm` は `register_project()` / `unregister_project()` 経由で `ownership.json` を
アトミックに書き換えます（`!p add` 時に所有パスの包含関係もチェックし、他ドメインを包含する
パスなら書き込み権なしの新規ドメインとして登録）。`!owner` で現在のマップを表示します。

### 3-1. ops-lock（排他ロック）

同じパス・リソースへの同時書き込みを避けるための TTL 付きロック（`devbridge/locks.py`）。
`can_borrow_mut` のドメインであっても、生きている ops-lock が競合する場合は書き込みが拒否されます。

```text
ops-lock acquire <path|resource> --reason "<理由>" [--ttl 900]
ops-lock release <lock-id|path> [--force]
ops-lock list
```

既定 TTL は 900 秒。クラッシュしたエージェントがロックを永久に握り続けないよう自動失効します。

### 3-2. ops-req（ドメイン間の通達）

所有していないパスを変更したいドメインは、直接編集せず `devbridge/requests_queue.py` の
`ops-req` で依頼を起票します。宛先ドメインの代表チャンネルと `#logs` に通知され、
宛先ドメインの次の agy ターンには未処理一覧が軽量コンテキストとして自動注入されます
（`format_pending_for_prompt`）。

```text
ops-req submit --to <domain> --title "<件名>" --body "<詳細>" [--path <path> ...] [--action write|protected_write|exec|deploy ...]
ops-req list [--all] [--to <domain>]
ops-req show <REQ-ID>
ops-req resolve <REQ-ID> --note "<対応結果>"
ops-req reject  <REQ-ID> --note "<理由>"
```

`--path` / `--action` を付けて提出すると、承認スコープ付きの依頼になり、
オーナーは `!approve <REQ-ID>` でそのスコープのまま一時的な権限（ApprovalGrant）を発行できます。

---

## 4. 承認ゲート（Human-in-the-Loop Approval）

所有権モデルが拒否した操作でも、**人間のオーナーが明示的に一時許可**すれば実行できます。
これが `devbridge/approval.py` の `ApprovalGrant`（`.state/approvals.json`）です。

```text
grant_id       AP-NNN
domain         許可する対象ドメイン（完全一致）
scope_paths    realpath 正規化済みの対象パス（複数可）
scope_actions  write | protected_write | exec | deploy
               （protected_write は write も内包）
expires_at     created_at + ttl（既定 1800 秒、最大 24 時間）
max_uses       任意。到達すると status が consumed になる
```

典型的な流れ:

```mermaid
sequenceDiagram
    participant Agent as エージェント（所有外ドメイン）
    participant Req as ops-req
    participant Owner as オーナー（Discord）
    participant Approval as approval.py
    participant Hook as agy_hook.py

    Agent->>Req: ops-req submit --to global --path /srv/app --action protected_write
    Req-->>Owner: 通知カード（承認/却下コマンド付き）
    Owner->>Approval: !approve REQ-007 [ttl=30m] [uses=1]
    Approval-->>Req: close_request(resolved)
    Note over Approval: ApprovalGrant 発行（domain / scope_paths / scope_actions）
    Agent->>Hook: write_file(/srv/app/config.yml)
    Hook->>Approval: use_approval(domain, path, action)
    Approval-->>Hook: grant 消費（used_count += 1）
    Hook-->>Agent: allow（監査ログに grant 使用を記録）
```

- `!approve <req_id> [ttl=30m] [uses=1]` → `approve_request()`。ops-req の `scope_paths` /
  `scope_actions` を引き継いでグラントを発行し、依頼を `resolved` にクローズする
- `!deny <req_id> [reason]` → `deny_request()`。依頼を `rejected` にし、紐づく有効なグラントも取消
- `!revoke <approval_id>` → `revoke_approval()`。グラントを即座に `revoked` にする
- `!approvals` → `format_approvals_summary()`。有効なグラント一覧（残り時間・使用回数・対象パス）
- CLI フォールバック（オーナーシェル専用。`DEVBRIDGE_CHANNEL_ID` が立っている＝エージェント実行中は拒否）:
  `python -m devbridge.approval {grant,revoke,list,approve,deny}`

### 4-1. 自己承認の防止

- グラントの **発行・取消・消費のミューテーションはオーナー側専用** です。
  `approval.py` の CLI は `DEVBRIDGE_CHANNEL_ID`（＝devbridge 経由のエージェント実行）が
  設定されている間は `grant` / `revoke` / `approve` / `deny` を拒否します
- `agy_hook.py` はエージェントが `devbridge/approval.py` や `devbridge-approval` CLI を
  承認系サブコマンド（`grant|revoke|approve|deny|consume`）付きで呼び出すこと自体を拒否します
  （`APPROVAL_CLI_RE` + `APPROVAL_MUTATE_RE`）
- `.state/approvals.json` / `.state/audit.jsonl`（とそのロックファイル）は **どのドメインからも
  編集不可**（`is_governance_path`）。読み取り専用の状態ファイルとして扱われます
- グラントは常に **依頼元ドメイン**（ops-req の `from_domain`）に対して発行され、
  承認した本人のドメインに対してではありません

### 4-2. 承認が効かないケース

- 対象パスに **他チャンネルが保持する ops-lock が生きている** 場合、グラントがあっても拒否されます
  （「誰かが今まさに編集中」を承認で上書きしない設計）
- ガバナンス状態ファイル（承認・監査）はそもそも承認の対象外（常に拒否）

---

## 5. 事後検証ゲート（Deterministic Verification Loop）

`devbridge/verifier.py` は、エージェントが「完了しました」と報告しても **その自己申告を信用せず**、
プロジェクトの検証コマンド（テスト・lint・型チェック・ビルド等）をブリッジ自身が実行して確認します。

```python
res = run_verification(cwd, ["pytest -q", "ruff check ."], timeout_sec=180)
fb = format_verification_feedback(res)
fb.agent_prompt      # -> 失敗コマンド・出力抜粋つきでエージェントへ差し戻す再プロンプト
fb.discord_summary   # -> ≤48 桁、Markdown 101 準拠のオーナー向け要約
```

- コマンドは `cwd` で **逐次実行**、全体のタイムアウト予算を共有（各コマンドは残り予算分だけ実行）
- タイムアウト時はプロセスグループごと kill（`SIGTERM` → `SIGKILL`）
- 標準出力+標準エラーを結合し、ANSI 除去・秘密情報マスキング（`audit.mask_secrets` 共用）・
  先頭+末尾トリムした抜粋のみを保持
- `stop_on_first_failure=True`（既定）で最初の失敗で止まる。`False` なら全コマンドを実行して
  `failures` に集約
- `DETERMINISTIC_ENV`（`CI=1` / `NO_COLOR=1` / `PYTHONHASHSEED=0` 等）に加え、
  ブリッジ自身の資格情報（`DISCORD_*` / `ANTHROPIC_*` / `OPENAI_*` / `GEMINI_*`）は
  **プロジェクトのテスト実行には渡さない**
- 検証コマンドは project/domain ごとに `harness.toml` の `[verification.commands]` で定義
  （`devbridge/config.py` の `VerificationConfig`）
- 結果は `audit_verification()` で監査ログに記録（`event_type="verification"`, `decision="pass"/"fail"`）

失敗時はテストの削除・skip 化・期待値改ざんで通すことを明示的に禁止する文面が
エージェントへの再プロンプトに含まれます。`loop_engine.py` は検証失敗を
「自動再修正（refix）」として扱い、同じタスクを修正コンテキスト付きで再投入します（§6 参照）。

---

## 6. Persistent Work Loop（概要）

`bg-task` 単体は「投げて完了通知したら終わり」の fire-and-forget です。並列タスクが全部終わると
誰も次の一手を要求せず、ループが無言で止まってしまいます。`devbridge/loop_engine.py` の
`LoopEngine` は「目標達成まで N 並列を維持する」ことを明示的な決定論的制御ループにします。

```text
reconcile():
 (a) 生存/stall 確認   bg_jobs が /proc で PID 指紋・ゾンビ・無出力を検知
 (b) 回収+検証         done / 検証NG→自動再修正(refix) / 失敗→別バックエンドで再試行
 (c) 空きスロット      available = effective_concurrency - active
                       normal=目標, eco=半分, exhausted=0（回復で自動再開）
 (d) 補充              backlog から依存順(DAG)に投入 / 空なら司令塔へ補充要求
                       連続失敗・反復上限・補充空振り上限で tripped→エスカレーション
```

- 状態は `.state/loops.json`（`fcntl.flock` 保護、スレッド/プロセス横断で安全）
- `reconcile()` は枠の確保（`dispatched` + `dispatch_token`）とスロット計算を同一ロック内で行うため、
  2 つの reconcile が同じスロット/タスクを二重に払い出すことはない
- `execute()` は払い出し済みトークンをロック下で再検証してから起動するため、クラッシュ時も
  トークン照合で二重起動を防止し、起動されなかった払い出しは `dispatch_grace_sec` 後に再キュー
- タスクは `depends_on` で DAG を構成（`validate_dag` が循環・未知依存を検出）
- 利用枠モードに応じた実効並列数の調整は `effective_concurrency()`（`full|halve|single|pause`）
- 並列タスクの隔離が必要な場合は `isolate_worktree=True`（`devbridge/worktree.py` が
  タスクごとに `wt/<task_id>` ブランチの git worktree を作成。非 git ディレクトリは
  自動的に共有ディレクトリへフォールバック）

Discord / CLI コマンド構文は `parse_loop_command()` / `handle_loop_command()`
（`devbridge/loop_engine.py`）に一意に定義されています:

| コマンド | 説明 |
| --- | --- |
| `!loop new <並列数> <目標>` | 新規ループを作成（`auto_replenish=True`） |
| `!loop add <id> <指示>` | タスク追加。`after:<tid>` で依存、`id:<task_id>` で ID 指定可 |
| `!loop status [id]` | 状態表示（省略時はそのチャンネルの全ループ） |
| `!loop pause <id>` / `!loop resume <id>` | 一時停止（実行中タスクは継続）/ 再開 |
| `!loop stop <id>` | 停止し、実行中タスクも kill |
| `!loop done <id>` | 目標達成として完了にする |
| `!loop target <id> <並列数>` | 目標並列数を変更 |
| `!loop auto <id> on\|off` | 自動補充（backlog が空になった時の補充要求）の切替 |
| `!loop help` | コマンド一覧 |

CLI フォールバック（オーナーシェル / cron・タイマーから）:

```text
python -m devbridge.loop_engine tick [--channel <id>] [--force]   # reconcile + dispatch を 1 回
python -m devbridge.loop_engine run --interval 30                 # 常駐して定期 reconcile
python -m devbridge.loop_engine status [--channel <id>]
python -m devbridge.loop_engine cmd "<!loop ... のテキスト>"
python -m devbridge.loop_engine outbox [--channel <id>]           # 補充要求/エスカレーション/完了通知の取り出し
```

`reconcile` が生成した **補充要求 / サーキットブレーカー発動 / 完了** は `claim_outbox()` で
取り出し、`format_outbox_prompt()` が司令塔エージェントへの内部プロンプトに整形します。
運用上の設計思想（1 ループ 1 目的、並列数の決め方、アンチパターン等）は
[ループエンジニアリング実践ガイド](loop-engineering.md) を参照してください。

---

## 7. 監査ログ（Audit Log）

`devbridge/audit.py` は、ガバナンスに関わるすべてのイベントを `.state/audit.jsonl` に
1 行 1 JSON で追記します（`fcntl.flock` 保護、サイズ上限超過で 1 世代ローテート）。

```json
{"ts": 1767000000.0, "event_type": "access", "domain": "proj-a",
 "channel_id": "...", "actor": "agy", "action": "write", "target": "/srv/x.py",
 "decision": "deny", "reason": "...", "meta": {}}
```

| event_type | 発生元 | decision の例 |
| --- | --- | --- |
| `access` | `agy_hook.py`（borrow check の結果） | allow / deny / warn |
| `approval` | `approval.py` | grant / revoke / consume / approve / deny |
| `verification` | `verifier.py` | pass / fail |
| `loop` | `loop_engine.py`（状態遷移） | `meta.from` → `meta.to` |
| `request` | `requests_queue.py`（ops-req） | pending / resolved / rejected |
| `lock` | `locks.py`（ops-lock） | acquire / renew / conflict / release |

- 書き込みは `safe_log_event()` 経由で、**ロギングの失敗がエージェント実行を壊すことは絶対にない**
  （例外は握りつぶして None を返す）
- 書き込み前に `mask_secrets()` が値を正規表現でマスクする。対象はトークン/パスワード/APIキー形状
  の文字列（`KEY=value` 形式、`Authorization: Bearer ...`、`sk-...` / `gh_...` / Discord トークン /
  JWT 等）に加え、キー名が secret っぽい（`*token*` / `*secret*` / `*password*` 等）場合は値ごと
  `***` に置換
- `query_audit()` で時間範囲・種別・ドメイン・判定でフィルタ、`summarize_audit()` で集計
- `!audit [24h]` → `format_audit_summary()`。許可/拒否/警告件数、承認の発行/使用/却下/取消、
  検証 PASS/FAIL 率、ループ遷移トップ3、拒否の多いドメイントップ3をスマホ向け 48 桁以内で表示
- CLI フォールバック: `python -m devbridge.audit {summary,query}`
  （`query` は `--hours` / `--type` / `--domain` / `--decision` / `--limit` でフィルタ）

---

## 8. プラガブル AI プロバイダ（`harness.toml`）

人によって契約している AI プランの組み合わせ（Antigravity のみ / Claude のみ / 複数プラン併用）は
まちまちです。`devbridge/config.py` と `devbridge/providers.py` は、この差分を
**ソースコードの変更なし** に吸収するための抽象化レイヤです。

```mermaid
flowchart LR
    T["harness.toml<br/>[[providers]] ..."] -->|"DEVBRIDGE_CONFIG_PATH<br/>既定: <repo>/harness.toml"| C["config.py<br/>load_config()"]
    E[".env / .env.example<br/>(harness.toml が無い場合のフォールバック)"] --> C
    C --> H["HarnessConfig"]
    H --> P["providers.py"]
    P --> AG["AgyAdapter<br/>kind=agy"]
    P --> CL["ClaudeCliAdapter<br/>kind=claude_oauth"]
    P --> CM["CommandAdapter<br/>kind=command / api_key"]
```

- `harness.toml` が存在すれば `_from_toml()` で読み込み、無ければ `.env` + 汎用デフォルトへ
  自動フォールバック（`_from_env()`）。**既存の `.env` だけの構成は変更なく動き続けます**
- 各プロバイダは `kind` で 1 つのアダプタに解決されます（`build_adapter()`）
  - `agy`: ローカルログイン済みの Antigravity CLI（`shutil.which("agy")`）
  - `claude_oauth`: `config_dir` 配下の `.credentials.json` で判定する Claude Code CLI ログイン
  - `api_key`: 単一の環境変数（`env_key`）の有無で判定
  - `command`: 任意の CLI コマンドの存在で判定
- 未設定・`enabled=false`・資格情報なしのプロバイダは **自動的にスキップ** されるため、
  同じコードで単一プラン構成も複数プラン構成もそのまま動きます（`ready_providers()`）
- `quota_capable=true` のプロバイダはダッシュボードの利用枠表示対象、
  `fallback_capable=true` のプロバイダは `runtime.fallback_order`（なければ `priority` 昇順）で
  フォールバック先として試行されます（`fallback_providers()`）
- `[runtime]` の `primary_adapter` / `eco_5h_pct` / `eco_1w_pct` / `exhausted_pct` が
  `quota_guard.py` の `Thresholds.from_env()` に渡り、通常/省エネ/枠切れモードの閾値になります
- `[loop]` / `[verification]` セクションがそれぞれ `loop_engine.py` の既定並列・サーキットブレーカー
  閾値、`verifier.py` の検証コマンド・タイムアウトの既定値を提供します
- `validate_config()` が設定の整合性（重複 ID・未知 kind・範囲外のパーセンテージ等）を検査します

設定ファイルの正本と優先順位は次のとおりです:

| ファイル | 役割 | Git管理 |
| --- | --- | --- |
| `harness.toml`（`harness.example.toml` をコピー） | AI プロバイダ・実行時閾値・検証コマンドの正本 | `.gitignore` 対象（秘密情報は含まないが個人設定のため） |
| `ownership.json`（`ownership.example.json` をコピー） | 所有権モデルの正本 | `.gitignore` 対象 |
| `.env`（`.env.example` をコピー） | Discord 認証情報 + `harness.toml` 不在時のフォールバック設定 | `.gitignore` 対象・必須 |

いずれも `*.example.*` のテンプレートだけがリポジトリにコミットされ、実体は各環境で個別に作成します。

---

## 9. オプショナル Rust ガード（`rust/devbridge-guard`）

`agy_hook.py` はツール呼び出しのたびに `python3` を起動するため 1 回あたり約 45 ms かかります。
`devbridge-guard` はフック判定部（`agy_hook.py` と、`ownership.py` / `approval.py` / `audit.py`
のうちフックが使う部分）を Rust に移植した静的バイナリで、約 0.5〜2.5 ms で同じ結果を返します。
導入は任意で、Python 版はそのまま正本として残ります。

- **互換性**: stdin/stdout の形式、環境変数（`DEVBRIDGE_ROOT` / `DEVBRIDGE_OWNERSHIP_FILE` /
  `DEVBRIDGE_STATE_DIR` / `DEVBRIDGE_LOCKS_FILE` / `DEVBRIDGE_APPROVALS_FILE` / `DEVBRIDGE_AUDIT_FILE` /
  `DEVBRIDGE_AUDIT_MAX_BYTES` / `DEVBRIDGE_GLOBAL_CHANNEL_ID` / `DEVBRIDGE_CHANNEL_ID` /
  `DEVBRIDGE_PARENT_CHANNEL_ID` / `DEVBRIDGE_CHANNEL_NAME` / `DEVBRIDGE_DOMAIN`）、判定順序、
  拒否メッセージ、状態ファイルの書式（`approvals.json` は `flock` + `0600` 原子的置換、
  `audit.jsonl` は `flock` + ローテーション + マスキング）まで Python 版と一致させています
- **Python 意味論の再現**: `os.path.realpath`（存在しないパス・symlink ループ含む）、`shlex.split`、
  `str()` / `float()` / `int()` 変換、`json.dumps` の出力書式、`re.IGNORECASE` の `ı`/`ſ`/`K` の扱い、
  `regex` クレートに無い先読み `crontab\s+(?!-l\b)` は個別ロジックで再現
- **パリティ QA**: `tests/test_guard_parity.py` が全シナリオ（所有権・トラバーサル・symlink・ロック・
  高位権限・eco・承認の消費/期限切れ/取消/all-or-nothing・ガバナンス・マスキング・壊れた状態）と
  ランダム生成したコマンド/パスを両実装で実行し、stdout と状態ファイルの完全一致を検証します
  （バイナリ未ビルド時は skip）
- **意図的な差分**: Python 版が例外で落ちる入力（パスに NUL 文字、`toolCall` が object 以外、
  `neon-mode.json` が object 以外）では、Rust 版は落ちずに安全側（NUL は拒否、それ以外は
  `{}` / normal モード）で応答します。`~user` は NSS を使わず `/etc/passwd` から解決します

ビルドと切り替え:

```bash
cd rust/devbridge-guard && cargo build --release
# hooks.json の command を target/release/devbridge-guard に差し替える（戻すときは python3 ... に戻す）
python3 scripts/bench_guard.py -n 50   # Python 版とのレイテンシ比較
```

---

## 10. まとめ

- **書き込み可否**は `ownership.json` が正本の所有権モデルで判定（§3）
- **拒否を一時的に解除**したい場合は、依頼元ドメインが `ops-req` で依頼し、
  オーナーが `!approve` で時限グラントを発行（§4）。自己承認は構造的に不可能
- **完了報告は信用せず**、`verifier.py` が決定論的に再検証してから完了扱いにする（§5）
- **並列作業は Persistent Work Loop** が目標達成まで維持し、枠切れでも自動再開する（§6）
- **すべてのガバナンスイベント**は秘密情報マスキング付きで監査ログに残る（§7）
- フック判定は任意で **Rust 製静的バイナリ**（`devbridge-guard`）に置き換え可能（§9）
- **AI プランの違い**は `harness.toml` のプロバイダ定義だけで吸収し、コードは変更しない（§8）
