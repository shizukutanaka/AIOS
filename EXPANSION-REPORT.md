# AIOS Expansion Report — 2026-11-28

## 1. 対象・再開状態

- worktree: `/home/hatch/workspace/tmp-work/aios-exp-work`
- baseline commit: `cd6e72c2cfac0487858b804bdc25b09ba5ed5785`
- `HEAD`, `origin/main`, `merge-base` はすべて同じ commit だった。
- 再開時の `git status` は未コミット変更なし。ただし detached HEAD で、`exp/aios` branch は local/remote ともに存在しなかった。baseline 取得後に `exp/aios` を作成した。
- 実測環境: Python 3.12.3。`go` 実行ファイルは PATH 上に存在しなかった。

## 2. baseline の標準テスト

実行コマンド:

```bash
python3 -m unittest discover -s tests
```

結果:

```text
Ran 4183 tests in 347.994s
FAILED (failures=4, skipped=3)
```

失敗はすべて `tests/test_new_features_211.py` の `TestFailureClassification` だった:

- `test_successful_build_is_reported`
- `test_checksum_mismatch_is_its_own_category`
- `test_genuine_compile_error_is_reported_as_a_failure`
- `test_timeout_does_not_hang_the_gate`

単体再現でも同じ 4 件だった:

```text
Ran 16 tests in 0.214s
FAILED (failures=4)
```

失敗時の実測 detail は、mock した compiler output ではなく `go toolchain not installed — Go port unverified` だった。つまり `subprocess.run` だけを mock していても、`shutil.which("go")` が実環境で None を返すと `check_go_port` は subprocess mock に到達せず早期 return していた。

## 3. 反復で得た視点

### マスク思考法

- 要件を疑う: Go compiler 分類の unit test が、実環境の Go toolchain 有無に依存する必要はあるか。ない。`check_go_port` は toolchain 不在を「broken」ではなく「unverified」と分類する仕様をすでに持ち、その仕様を確認する別テストもある。
- 削除: 失敗している test や assertion を削除する選択肢は採らなかった。これは禁止された「テストを弱めて緑にする」に当たる。
- 簡素化: Go toolchain を実行環境へ新規導入するより、既存 mock を完全にすることが小さい。新規 runtime dependency は追加しない。
- 速く: 製品コードの実行経路は変えていない。unit test 16 件は 0.2s 前後で終わる。
- 自動化は最後: test 自体はすでに自動化されている。問題は自動化の有無ではなく、環境依存を遮断できていなかったことだった。

### ソクラテス問答

- なぜ test 側が間違っていると言えるのか: mock 対象の `subprocess.run` が toolchain 不在環境では呼ばれないことを、失敗 detail が直接示しているため。
- 反証は何か: 「Go は必須 toolchain で、Go-less 環境はそもそも無効」という反証があり得る。しかし `test_missing_toolchain_is_reported_as_unverified_not_broken` が Go-less 環境を valid な状態として明示しており、gate も Go port を report-only で fail させない設計なので、この反証は成立しない。
- 直さないと何が起きるか: Go-less 環境では常に 4 件が赤くなり、本当の regression が埋もれる。さらに `test_unreachable_proxy_is_unverified_not_broken` は subprocess mock に到達せずとも `unverified` という語だけで偶然 pass し得るため、緑の意味も環境依存だった。

### 欠陥チェックリストを当てた観察

今回の実装対象は baseline 赤の解消なので、以下は次の候補として記録するに留め、実装しなかった。

- (a) 守りの欠落候補: aiosd は任意の `Host`/`Origin` を受け入れ、JSON response に `Access-Control-Allow-Origin: *` を返す。実測では `Host: evil.example` と `Origin: https://evil.example` を付けた GET `/v1/health` が 200、POST `/v1/stacks/down` も 200 で、`stopped` response を返した。loopback bind は CSRF/DNS-rebinding 対策にならないので、次回の最有力候補。
- (c) 記録と実態のずれ: baseline の実測は 4183 tests だが、 tracked docs は 4162 tests と記載していた。これは `aictl gate` の docsync によって機械的に同期された。手作業での別項目実装とはしていない。
- (b) 無言の失敗、(d) データ消失リスク: 今回の 1 件 scope を超えるため、実装判断には進まなかった。

## 4. 着手前の不変条件確認

- `tests/test_new_features_207.py` / docsync は test file 数と test 件数を tracked docs と比較する。今回は新規 test file を追加せず、test 件数も増減させない。
- `tests/test_new_features_228.py` は全 markdown の relative link を走査する。この report には relative markdown link を置いていない。
- `tests/test_new_features_224.py` は全 markdown の fenced json block を parse する。この report には json fence を置いていない。
- required root files を固定する既存 test は、今回変更した file の削除・rename を要求しない。削除・rename はしていない。

## 5. 最優先項目と根拠

選んだ最優先項目: baseline を赤くしていた Go port failure-classification tests の環境依存を除去し、suite を緑に戻す。

根拠:

- 指示書の順序では、baseline が赤い場合「緑に戻すこと」が最優先項目。
- 実装側の仕様は toolchain 不在を valid な unverified 状態として扱うもので、少なくとも今回の失敗については test 側の環境依存が原因だと実測で確認できた。
- assertion の削除、skip、mock による製品欠陥の隠蔽はしていない。逆に、compiler subprocess mock へ確実に到達するようにしたので、timeout や unexpected exception の test は Go-less 環境でも意図した branch を実際に検査するようになった。

## 6. 変更内容

主変更:

- `tests/test_new_features_211.py`
  - `TestFailureClassification._with_stderr` で `aictl.core.goport.shutil.which` も mock し、toolchain 存在時の branch に入ることを test 内で明示。
  - timeout test と unexpected exception test でも同じ toolchain mock を追加。
  - 既存 assertion は残した。追加したのは環境遮断だけ。

gate 実行で生成された機械的な同期:

- `CLAUDE.md`, `RELEASE.md`, `README.md`, `Makefile`
  - `aictl gate` の Counts phase が、pre-existing だった `4162` と実測 `4183` のずれを `4183` へ同期した。
  - gate 出力では `Counts updated 6 stale count(s)`。これは手作業で別改善項目を実装したものではなく、必須 verification command の generated artifact として残した。

追加:

- `EXPANSION-REPORT.md` — この report。

## 7. 変更後のテスト結果

対象 file の単体 test:

```text
Ran 16 tests in 0.201s
OK
```

標準テスト:

```bash
python3 -m unittest discover -s tests
```

結果:

```text
Ran 4183 tests in 508.877s
OK (skipped=3)
```

gate:

```bash
python3 -m aictl gate
```

結果:

```text
✓ Compile      0 errors
✓ Import       0 errors
✓ Version      1.7.0 == pyproject.toml == go-port == openapi
✓ Tests        4183/4183 passed
✓ Counts       updated 6 stale count(s)
✓ Go port      go toolchain not installed — Go port unverified
✓ Demo         engine + daemon + completion
✓ Docs         80 commands: help text ok, 33 in topics, 0 ghosts, v1.7.0 in CHANGELOG
✓ MCP          19 tools registered and dispatched
✓ Security     scanner ran 10 checks cleanly (score 70/100)
✓ Ruff         ruff not installed (skipped)
✓ MyPy         mypy not installed (skipped)
✓ GATE PASSED (122.5s)
```

この report 追加後にも同じ gate を再実行した。docsync が書き換えるべき pre-existing のずれは既に同期済みで、今回の report を含む最終状態でも全件緑だった:

```text
✓ Tests        4183/4183 passed
✓ Counts       CLAUDE.md in sync
✓ Go port      go toolchain not installed — Go port unverified
✓ Demo         engine + daemon + completion
✓ Docs         80 commands: help text ok, 33 in topics, 0 ghosts, v1.7.0 in CHANGELOG
✓ MCP          19 tools registered and dispatched
✓ Security     scanner ran 10 checks cleanly (score 70/100)
✓ Ruff         ruff not installed (skipped)
✓ MyPy         mypy not installed (skipped)
✓ GATE PASSED (180.2s)
```

追加 smoke:

```text
AIOS_STATE_DIR=<temporary> python3 -m aictl doctor
doctor rc=0
```

## 8. 未検証項目・残課題

- Go toolchain がこの環境にないため、実際の `go build ./...` は未検証。gate も `Go port unverified` と報告した。go.sum の静的 lint は通っているが、実 build ではない。
- ruff と mypy は環境に未インストールで、gate では skip 扱いだった。
- aiosd の Host/Origin validation と wildcard CORS は実測済みの次候補だが、baseline 赤の解消が今回の最優先項目だったため未修正。
- container runtime / Ollama がないという doctor の host findings は、repository code の failure ではなくこの実行環境の状態として記録された。
- 3回ルールには抵触しなかった。
