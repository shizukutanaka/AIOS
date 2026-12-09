# REPORT-wave5-aios33 — AIOS `window_usage()` per-event 値検証

## 対象と種

- 作業ツリー: `~/workspace/tmp-work/wave5-aios33`, branch `lane/wave5-aios33`, base `main` `006c881`。
- 事前に読んだもの: `~/workspace/github-rsi/state.json` の AIOS `next_focus` と `patterns.md` P-13。
- 種: aios32 の申し送りどおり、`window_usage()` が timestamp/token 値をほぼ無検証で `float()` / `int()` へ通し、壊れた 1 値で read 全体が落ちる経路と、NaN timestamp が比較をすり抜ける経路があるという仮説。
- 対象は `aictl/core/metering.py::TokenMeter.window_usage()` と呼び出し側（proxy fair-share gate / `tco fairshare`）。`RELEASE.md` の公開約束自体は変更していない。`RELEASE.md` を含む 4 ファイルの test count だけ、`aictl gate` の既存 docsync フェーズが導出値として更新した。

## 修正前の complete の扱い（現行コード確認）

aios32 取り込み後の実装では:

1. JSON decode 失敗・非 dict 行は `continue` で skip され、`events_scanned` にも入らず、`complete` は変わらなかった。
2. dict event だけ `scanned += 1` 後に、
   - `timestamp = float(event.get("timestamp", 0.0))`
   - `entity = str(event.get("entity_id", ""))`
   - `int(event.get("prompt_tokens", 0) or 0)`
   - `int(event.get("completion_tokens", 0) or 0)`
   をほぼ無検証で実行していた。
3. timestamp が cutoff より古い／未来の event は、時刻比較で window 外と確定できるため skip しても `complete=True` のままだった。これは aios30/31 の意図的な境界処理。
4. byte cap / event cap / tail truncation だけが `complete=False` にする明示経路だった。
5. 値が例外を出した場合は `WindowedUsage` が返らず read 全体が落ちた。proxy gate は広い `except Exception` で fail-open するため、壊れた event 1 件が fair-share guard を開く側に倒していた。

## 再現プローブ

`now=1000`、`window=60`、1 件だけ壊した JSONL event を書いて `window_usage()` を呼ぶプローブを使った。

### 修正前

| probe | 修正前の結果 |
|---|---|
| `timestamp="bad"` | **ValueError** で read 全体が失敗 |
| `timestamp="1000"` | 数値文字列へ黙って変換され、`complete=True` で計上 |
| `timestamp=NaN` | 比較をすり抜け、`complete=True` で計上 |
| `timestamp=+Infinity` | window 外扱い、`complete=True` |
| `prompt_tokens="bad"` | **ValueError** で read 全体が失敗 |
| `prompt_tokens=NaN` | **ValueError** で read 全体が失敗 |
| `prompt_tokens=-1000` | 負値をそのまま集計し、entity total が `-999` に歪む |
| `prompt_tokens=1.9` | `1` へ黙って切り捨て |
| `prompt_tokens=+Infinity` | **OverflowError** で read 全体が失敗 |
| `prompt_tokens=10**100` | 巨大整数をそのまま集計 |
| `entity_id=12` | 文字列 `"12"` へ黙って変換 |

欠陥は実在した。特に `ValueError` / `OverflowError` は P-13(a)、文字列・小数・負値の変換は P-13(b)、proxy での例外 fail-open は P-13(c) に相当する。

### 修正後

同じ probe では、いずれも例外を返さず、壊れた event は集計されず、結果は `complete=False, scanned=1, buckets={}` になった。対象は上表の全ケース（非数値・数値文字列・NaN/Infinity・負値・小数・`10**100`・非文字列 entity）。

crash recovery 形状（有効 event + newline 化された torn line）も別途確認した:

```text
torn_line_after: complete=False scanned=2 buckets=['good'] good_total=7
```

## complete に関する決定

「skip したものを complete にどう反映するか」は次のように決めた。

- **window 内と分かる event の値が不正**、または **timestamp が不正で window 内外へ置けない**場合は、その event を集計から外し、`complete=False` にする。
- **非空行が JSON として読めない**場合も `complete=False` にする。`record()` は log append の前に cumulative bucket を保存するため、crash-torn line は実際の usage を表す可能性がある。それを黙って `complete=True` にすると過小計上を「完全な測定」と偽る。
- **JSON にはなるが object ではない行**も timestamp を持たず window 内外を判定できないので `complete=False`。
- **有効な timestamp により window 外と確定できる event**は、その window の測定に関係しないので、payload の token 値が壊れていても `complete` を変えない。古い破損が永久に現在の window を poison するのを避けるため。
- byte/event cap と tail truncation の既存 semantics は変えない。

この `complete=False` は呼び出し側にそのまま使われる。proxy gate は既存 contract どおり incomplete window を admission に使わず cumulative usage へ fallback し、`tco fairshare` は advisory として partial を明示する。呼び出し側コードの変更は不要だったが、proxy については実ログを使う回帰テストを追加した。

## 修正内容

- `window_usage()` で conversion 前に per-event validation を追加。
  - timestamp: bool/文字列/null/NaN/Infinity を拒否し、有限数値のみ受理。
  - entity: 非空文字列のみ受理。数値の `str()` 化はしない。
  - prompt/completion tokens: 有限・非負・整数値・`METERING_EVENT_TOKENS_MAX` 以下のみ受理。`2.0` のような整数値の JSON number は値を変えず `2` として扱い、`1.5` は拒否する。数値文字列・bool・NaN/Infinity・負値・int64 超過を拒否。
- `METERING_EVENT_TOKENS_MAX = 2**63 - 1` を constants に追加。モデル/context policy ではなく、壊れた 1 件を signed 64-bit integer accounting の範囲に限定する corruption boundary。
- JSON decode error / non-object でも read 全体は継続し、正常 event は partial bucket に残す。ただし `complete=False` にする。
- `events_scanned` は非空の検査済み行を数えるようにした。cap は実際に行った scan work に対応する。

## テスト

追加/変更:

- 新規 `tests/test_metering_window_event_validation.py`: 9 tests。
  - 非数値 timestamp が read 全体を落とさない
  - 数値文字列 timestamp / NaN / null / bool timestamp を拒否
  - token の文字列・NaN・Infinity・負値・小数・bool・int64 超過を両 field で拒否
  - 整数値 numeric token は継続して受理
  - token 上限は inclusive
  - entity 欠落/非文字列/空文字は incomplete
  - window 外 event の不正 token は現在 window の completeness に影響しない
  - non-object JSON record は coverage unknown
  - torn frame は good events を隠さないが incomplete
- `tests/test_metering_window_caller_fallback.py` に 1 test 追加。
  - `prompt_tokens="bad"` の in-window event があっても proxy gate が exception fail-open せず、incomplete fallback として cumulative usage を使う。

実行結果:

- 対象 5 ファイル: `29 passed`
- 本体全件（最終コード）: `/home/hatch/tmp-swe21/mojika-venv/bin/python -m pytest tests/ --basetemp=/home/hatch/tmp-swe21/pytest-aios33-full-run2 -q`
  - **4352 passed, 3 skipped**（合計 4355）。現行基準 4342 passed / 3 skipped から **+10 tests、減少なし**。
- docsync 関連: `60 passed`
- `python3 -m aictl gate`: **GATE PASSED (103.8s)**
  - Tests: `4355/4355 passed`（unittest runner 表記）
  - Ruff/MyPy はこの環境では未インストールのため gate 既存仕様どおり skipped、Go toolchain も未インストールで非 gating report。

`aictl gate` の既存 docsync が test count を更新したため、`CLAUDE.md` / `README.md` / `Makefile` / `RELEASE.md` の件数表記が 4304→4355、test files が 315→316 になっている。行動・公開約束の文言変更ではない。

## 性能影響の実測

計測条件: 20,000 件の valid event（全件 in-window、実 scan cap いっぱい）を同一ファイルから読み、`git show HEAD:aictl/core/metering.py` から読んだ旧実装と新実装を同一プロセスで 30 回交互に実行。shared CPU のためばらつきは大きいが、pair 化して比較した。

- median paired delta: **+22.295 ms**（pair mean 比 **+12.34%**）
- best-case min: old **97.8 ms** → new **113.0 ms**（+15.2 ms, +15.5%）
- 30 pair 中 22 pair で new が slow、8 pair では new が fast（noise が残る）
- 概算では worst-case full scan 当たり +1.1 µs/event 程度

これは scan cap 一杯の worst-case valid-input 計測であり、通常の小さい log では絶対値はもっと小さい。validation コストは無視できないが、admission gate の fail-open/過小計上を防ぐ代償として実測値を残す。

## ループへの還元

### (1) 分類

P-13 の複合:

- **(a) 壊れた 1 値で全体停止**: token/timestamp の非数値・非有限値が `ValueError` / `OverflowError` で window read 全体を止めた。
- **(b) 黙って別の値に化ける**: 数値文字列 timestamp の受理、小数 token の切り捨て、非文字列 entity の `str()` 化、負値 token の集計。
- **(c) fail-open**: read 例外を proxy の broad exception handler が飲み、fair-share gate が開く側に倒れた。

### (2) 再発点検

- `float(event.get...` / `int(event.get...` の同型変換を検索した。`window_usage()` 内には残っていない。
- ただし同一ファイルの `_reconstruct_minute_windows()` には `max(0, int(value))` が残り、legacy minute quota reconstruction では負値 clamp・小数 truncation が起こり得る。
- 書き込み側 `TokenMeter.record()` も `max(0, prompt_tokens)` / `max(0, completion_tokens)` で silent clamp する。今回の対象境界（`window_usage()` とその callers）外なので変えていない。
- proxy と `tco fairshare` の incomplete window semantics は aios32 の実装をそのまま利用できた。proxy については corrupted event を含む実ログで fallback を回帰固定した。

### (3) 次の種

`TokenMeter.record()`（write-side）と `_reconstruct_minute_windows()`（legacy read-side）の validation を `window_usage()` と同じ規則へ揃えるかどうかを決める。特に upstream usage が小数・文字列・負値・非有限値を返した場合、書き込み時に reject/normalize/quarantine のどれにするか、既存 legacy log との互換性をどうするかを probe 先にするとよい。
