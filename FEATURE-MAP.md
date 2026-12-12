# 機能地図 — aictl（AIOS）

この文書は aictl の全機能と、その入口・識別子・上限を現行コードから起こした地図である。
曖昧なバグ報告から該当箇所へ辿り着くために使う。値はすべて実測か、定義箇所を明記した設計値で、
実機・実配備でしか測れないものは「未検証」と書く。

## 0. 全体像

| 層 | 入口 | 実体 |
|---|---|---|
| Python CLI | `python3 -m aictl` / `aictl` | `aictl/__main__.py` の `build_parser()` が登録する80コマンド |
| Python SDK | `import aictl` → `aictl.ai` | `aictl/sdk.py` の `_AI` クラス（公開面は `aictl/__init__.py` の `ai` と `__version__`） |
| デーモン | `aictl serve` | `aictl/daemon/aiosd.py`（REST + WebUI、既定ポート7700） |
| 推論プロキシ | デーモン配下 | `aictl/daemon/proxy.py`（既定ポート8080、ブローカールーティング） |
| MCP サーバー | `aictl/mcp_server.py` | MCP クライアント向け19ツール（同梱設定は `claude_desktop_config.json`） |
| Go ポート | `go-port/cmd/aictl` | cobra 製 CLI、29トップレベルコマンド（Python 版の移植＋検証系） |

- 版数: `1.7.0`。正本は `aictl/core/constants.py` の `AICTL_VERSION` で、`pyproject.toml` と Go ポートの
  `version` の3箇所を `aictl gate` が照合する。
- 状態ディレクトリ: 既定 `~/.aios`（`aictl/core/state.py` の `DEFAULT_STATE_DIR`、権限 `0o700`）。
  環境変数 `AIOS_STATE_DIR`（`STATE_DIR_ENV`）か全コマンド共通フラグ `--state-dir` で変更できる。
- Python モジュール数: `aictl/` 配下の `.py` は186ファイル（`find aictl -name "*.py"` で実測、2026-12-12）。

## 1. 機能一覧

### 1.1 Python CLI（80コマンド）

入口は全て `aictl/__main__.py` の `build_parser()`。実体モジュールは原則 `aictl/cmd/<コマンド名>.py` で、
例外は `cache`→`aictl/cmd/cache_cmd.py`、`import`→`aictl/cmd/import_cmd.py`、`log`→`aictl/cmd/log.py`。
コマンド一覧は `aictl.core.cli_surface.registered_commands()` が実行時に導出する（手書き一覧は正本ではない）。
全コマンド共通フラグ: `--json`、`--state-dir`（位置を問わず受理される）。引数なしで起動すると
`aictl/core/welcome.py` のウェルカム画面が出る。

| 区分 | コマンド（識別子） | サブコマンド / 備考 |
|---|---|---|
| 開始・診断 | `init` `doctor` `setup` `troubleshoot` `help` `demo` `selftest` | `troubleshoot` は `auto cant-start high-cost oom slow wrong-output` の症状別。`demo --auto` はモックエンジンでフルスタック検証 |
| 状態・監視 | `ps` `status` `top` `watch` `health` `info` `dash` `events` `logs` `log` | `health` は `history snapshot trends`、`events` は `clear list types watch`、`log` は `debug error info warn` |
| モデル | `model` `recommend` `fit` `quant` `diff` `convert` `lora` | `model` は `cache cleanup inspect list ps pull register verify`、`recommend` は用途別 `chat code embedding reasoning stt vision`、`lora` は `activate add auto-tune budget deactivate delete inspect list route vllm-args` |
| 推論・運用 | `serve` `chat` `route` `guided` `prompt` `batch` `scheduler` `warmup` `cache` `proxy` `engines` | `route` は `ask batch cascade config show stats test`（複雑さで振り分け）、`cache` は `clear disable status warm`（意味キャッシュ）、`engines` は `conform health list models` |
| RAG・ガード | `rag` `guard` | `rag` は `ask index reset search status`、`guard` は `mcp-scan scan stats test`（PII・ガードレール、ローカル処理） |
| デプロイ | `deploy` `apply` `down` `cluster` `node` `scale` `recipe` `image` `upgrade` | `deploy` は `disagg dry-run dynamo kvbm manifest modelservice optimize plan strategy`（K8s 形式生成）、`cluster export` は7形式、`recipe` は `export list run test validate` |
| 構成・保管 | `config` `snapshot` `context` `export` `import` `completion` `update` | `config` は `diff export get import reset set show validate`、`snapshot` は `create delete diff export import list purge restore validate` |
| 費用・制限 | `cost` `tco` `meter` `quota` `tenant` `capacity` | `cost` は `budget compare estimate forecast providers`、`meter` は `quota report usage` |
| 安全・信頼 | `security` `audit` `apikey` `trust` `isolation` `mig` `net` `fabric` | `trust` は `baseline check list`（イメージ検証）、`fabric` は `damon detect migrate monitor policy` |
| 観測・連携 | `otel` `trace` `alert` `hooks` `plugin` `perf` `report` `eval` `spec` `gate` `daemon` | `alert` は `history rules silence test`、`eval` は `compare create report run`（LLM 回帰テスト）、`gate` は出荷前検証（§1.6）、`daemon` は `logs restart status stop` |

### 1.2 Python SDK（`aictl.ai`）

| 機能 | 識別子（`aictl/sdk.py`） | 備考 |
|---|---|---|
| 質問 | `ai.ask(prompt, context=...)` | 戻り値は `_Response`（文字列互換）。`.cost` で呼び出し単価、`cached` で意味キャッシュ命中が分かる |
| 分類 | `ai.classify(text, categories=[...])` | 戻り値は `Classification` |
| 構造化出力 | `ai.structured(...)` | スキーマ付き応答 |
| 会話 | `ai.chat(...)` | |
| 埋め込み | `ai.embed(text \| list[str])` | |
| 設定 | `ai.configure(...)` | |
| 状態 | `ai.status()` | エンジン・モデルの現在状態を辞書で返す |

ハードウェア検出・モデル選択・エンジン起動は `_AmbientContext` が初回利用時に自動で行う（設定不要が看板）。

### 1.3 デーモン（aiosd）の REST と WebUI

入口は `aictl serve`（`aictl/cmd/serve.py` → `aictl/daemon/aiosd.py`）。既定は `127.0.0.1:7700`
（`DAEMON_HOST` / `DAEMON_PORT`）。経路は `aiosd.py` の `do_GET` / `do_POST` の routes 表が正本で、実測は GET 27件・POST 8件。

| 種別 | 経路（識別子） |
|---|---|
| WebUI | `GET ""`、`GET /ui`（ハンドラ `_webui`）、`GET /favicon.ico` |
| 参照 (GET) | `/v1/health` `/v1/node` `/v1/runtime` `/v1/stacks` `/v1/services` `/v1/models` `/v1/recipes` `/v1/metrics/slo` `/v1/metrics/psi` `/v1/upgrade/plan` `/v1/broker/engines` `/v1/broker/governor` `/v1/scheduler` `/v1/cluster` `/metrics` `/v1/events` `/v1/fabric` `/v1/context` `/v1/recommend` `/v1/apikeys` `/v1/audit` `/v1/dynamo` `/v1/metering` |
| 操作 (POST) | `/v1/stacks/apply` `/v1/stacks/down` `/v1/recipes/run` `/v1/models/register` `/v1/broker/route` `/v1/broker/failover` `/v1/broker/drain` `/v1/node/join` |

推論プロキシは `aictl/daemon/proxy.py`（既定ポート8080、`PROXY_PORT`）が担い、テナント別レート制限と
監査記録のうえで `aictl/runtime/router.py` の `BrokerRouter` へ渡す。モックエンジンは
`aictl/daemon/mock_engine.py`（ポート9999、`MOCK_ENGINE_PORT`）で、実 GPU なしの検証に使う。

### 1.4 MCP サーバー（19ツール）

`aictl/mcp_server.py` の `TOOLS` が正本。ツール名（識別子）:
`aictl_health` `aictl_recommend` `aictl_cost` `aictl_optimize` `aictl_security` `aictl_status`
`aictl_recipes` `aictl_meter` `aictl_lora` `aictl_fabric` `aictl_eval` `aictl_spec_recommend`
`aictl_fit` `aictl_quant` `aictl_guard_scan` `aictl_rag_ask` `aictl_troubleshoot` `aictl_tco` `aictl_guided`。
`tools/list` のキャッシュ目安は `TOOLS_LIST_TTL_MS = 300_000`（5分）。

### 1.5 Go ポート（`go-port/`）

入口は `go-port/cmd/aictl/main.go` の cobra ルート。トップレベル29コマンド（実測）:
`init doctor ps serve status recommend recipe apply down model config net fabric upgrade deploy
cost security tenant context scale demo chat health info report meter lora gate bench`。
Python 版に無い検証系は `security` と `report` の配下に置かれる（Yagura 由来、`go-port/cmd/aictl/watch.go`）:
`security secrets`（秘密情報走査、`internal/secretscan`）、`security gha`（`internal/ghaaudit`）、
`security sbom`（`internal/sbom`）、`security chain verify|append|list`（`internal/audit`）、
`report plan`（`internal/plantracker`）、`report sessions`（`internal/sessionsummary`）。
内部パッケージは10件: `agentevent audit daemon ghaaudit plantracker runtime sbom secretscan
sessionsummary state`。Go 側 `info` コマンドの自己申告は「29 Go + 80 Python、REST 30、レシピ10」で、
REST 件数は Python デーモンの実測（§1.3）と数え方が違う。

### 1.6 レシピと gate

- 組み込みレシピ10件（`aictl/stack/manifest.py` の `list_recipes()` で実測）:
  `local-chat` `team-rag` `image-gen` `code-assist` `whisper-stt` `embedding-only`
  `local-gpu-chat` `bank-convert` `multi-model` `translate`。
- `aictl gate`（`aictl/cmd/gate.py`）の検証フェーズ: `Compile` `Import` `Version` `Tests`
  `Counts` `Go port` `Demo` `Docs` `MCP`。Docs フェーズはコマンド面を `build_parser()` から
  導出して照合し、扱うコマンド数の下限は `DOCS_MIN_TOPIC_COMMANDS = 25`。

## 2. 核の流れ（最初の成功まで）

最初の成功は「実 GPU なしで、フルスタックが一通り動くことを確認できる」こと。
実測できた段には（実測）と付け、コードと README から数えただけの段は（設計上の値）とする。

| # | 操作 | 識別子 | 種別 |
|---|---|---|---|
| 1 | 導入して版数を確認 | `python3 -m aictl --version` → `aictl 1.7.0` | 実測（この地図の作成時に実行） |
| 2 | ハードウェア自動検出で初期化 | `aictl init`（状態は `~/.aios` に作られる） | 実測（CPU-only 機で実行） |
| 3 | 健全性確認と推薦 | `aictl doctor` → `aictl recommend` | 実測（同上） |
| 4 | モックエンジンでフルスタック検証 | `aictl demo --auto` → 8段（Models / Chat / Streaming / Daemon / Fabric / Recommend / Metrics / Dynamo・KVBM）全て passed、終了コード0 | 実測（同上） |
| 5 | 実エンジンで使う | `aictl serve <model>` で起動し、`aictl chat` か SDK の `aictl.ai.ask(...)` で呼び出す | 設計上の値（実 GPU・実エンジンでの確認は未検証） |

CLI の操作数で数えると、 clone から第4段までが4コマンド（設計上の値。実測は各段の実行可否まで）。

## 3. 上限と定数

正本は `aictl/core/constants.py`。他のモジュールに固有の上限はその定義箇所を併記する。

| 項目 | 値 | 定義 |
|---|---|---|
| 版数 | `1.7.0` | `AICTL_VERSION`（pyproject・Go と3箇所照合） |
| デーモン | `127.0.0.1:7700` | `DAEMON_HOST` / `DAEMON_PORT` |
| 推論プロキシ | ポート `8080` | `PROXY_PORT` |
| モックエンジン | ポート `9999` | `MOCK_ENGINE_PORT` |
| エンジン既定ポート | vLLM `8000` / SGLang `30000` / Ollama `11434` | `VLLM_DEFAULT_PORT` ほか。LMDeploy `23333`・TRT-LLM `8000`・LM Studio `1234` は明示設定時のみ探査 |
| タイムアウト | エンジン健全性 `5s` / プロキシ上流 `120s` / 埋め込み `60s` / クラウド代替 `30s` | `ENGINE_HEALTH_TIMEOUT` ほか |
| デーモン POST 本文上限 | 1 MiB | `MAX_REQUEST_BODY` |
| API キー | 接頭辞 `aios-` + 32字 | `API_KEY_PREFIX` / `API_KEY_LENGTH` |
| 状態ディレクトリ権限 | `0o700` | `STATE_DIR_PERMISSIONS` |
| モデル既定 | 最大長 `32768` / 生成上限 `1000` トークン / GPU メモリ利用率 `0.9` | `DEFAULT_MAX_MODEL_LEN` / `DEFAULT_MAX_TOKENS` / `DEFAULT_GPU_MEMORY_UTIL` |
| LoRA 同時アダプタ | 64 | `MAX_LORA_ADAPTERS` |
| SLO 既定 | TTFT `500ms` / TPS `50` / 確認間隔 `15s` | `SLO_TTFT_MS` / `SLO_TPS` / `SLO_CHECK_INTERVAL` |
| スケジュール最小間隔 | 60s | `MIN_SCHEDULE_INTERVAL_SECS` |
| 公平配分の窓 | 既定 `3600s`（0で累積方式） / 遡及は末尾4 MiB・最大20,000件まで | `FAIR_SHARE_WINDOW_SECONDS` / `METERING_WINDOW_TAIL_BYTES` / `METERING_WINDOW_MAX_EVENTS` |
| 計量トークン上限 | 2^63 − 1 | `METERING_EVENT_TOKENS_MAX` |
| KV オフロード（ホスト RAM） | 上限は RAM の25% / 空き8 GiB を割る割当はしない / 最小4 GiB / ブロック64 | `KV_OFFLOAD_*` |
| プレフィックス再利用の記録 | 書き出し100検索ごと / 保持2,000件 / 有効24時間 / 圧縮1時間 | `PREFIX_REUSE_*` |
| ガードのモデル判定キャッシュ | 256件 | `GUARD_MODEL_CHECK_CACHE_MAX_ENTRIES` |
| 単価の目安 | 入力 $0.15 / 出力 $0.60（100万トークンあたり） | `PRICE_PER_MILLION_INPUT` / `PRICE_PER_MILLION_OUTPUT` |
| エンジンイメージ | vLLM `vllm/vllm-openai:v0.19.0` / SGLang `lmsysorg/sglang:v0.5.9` / Ollama `ollama/ollama:0.20.0`（固定。trt-llm のみ未固定で、その理由が定数コメントに明記） | `VLLM_IMAGE` ほか `RUNTIME_IMAGES` |
| テスト用ポート | `19960` / `19961` / `19977` | `TEST_ENGINE_PORT` / `TEST_DAEMON_PORT` / `TEST_BENCH_PORT` |

## 4. 確かめ方

- CLI コマンド面: `aictl.core.cli_surface.registered_commands()` を呼ぶと登録済みコマンドと
  ヘルプの一覧が返る。サブコマンドは `registered_subcommands()`。手書き一覧と比べないこと。
- REST 件数: `aictl.core.cli_surface.rest_endpoint_count()`、または `aictl/daemon/aiosd.py` の
  `do_GET` / `do_POST` の routes 表を数える。
- MCP ツール: `aictl.mcp_server.TOOLS` の要素数と `name` を数える。宣言と実装の一致は
  `mcp_declared_tools()` と `mcp_dispatched_tools()` の比較でも確認できる。
- レシピ: `aictl.stack.manifest.list_recipes()`。
- 定数: `aictl/core/constants.py` を直接読む（この地図の §3 はそこからの転記）。
- 全体検証: `aictl gate`（§1.6 のフェーズ一式）。
- テスト全走: リポジトリ root で `/home/hatch/tmp-swe21/mojika-venv/bin/python -m pytest`、
  Go 側は `go-port/` で `go test ./...`。
