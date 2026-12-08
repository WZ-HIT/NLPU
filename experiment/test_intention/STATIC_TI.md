# Static TI and reading comparison

Experiment labels confirmed by the user: **E = paged**, **F = full/unpaged**.
Both groups share the same static TI, search and reused two-layer shared coverage.
The internal reading_mode values remain paged/full. Group names are recorded in
the current release index; existing frozen material manifests remain intact.

Authorized on 2026-11-17 after the grill-me design discussion. This implementation
uses only the task-pre base source. It does not call a model, execute tests, read
labels, publish remotely, or alter historical experiment bundles.

The canonical record has identity/path/owner/dependencies, six facts categories,
inputs/operations/environment_mock, five maintenance categories, and provenance,
uncertainty and extraction limits. The three new sections are AST-derived records,
not reused model text. Associated definitions are labelled separately from the
test body. Source order is not execution order. Unknown values remain expressions.

Paged reading: page 1 contains exactly identity/path/owner/dependencies/facts
(calls, assignments, assertions, conditions, mock, parameters). Page 2 contains
the other sections. Logical field pages are complete; they are not subject to the
old 6 KB/8-item reader truncation. Large tool responses may still be truncated by
the Agent's client, so consumers must distinguish client truncation from TI pages.
Unpaged reading: complete per-test, per-file and all-test JSONL can be read directly.
Both modes use identical canonical content and search. Search matches the full
static representation. As requested on 2026-11-18, the current search uses B/C's
unchanged field-weighted BM25 engine, tokenizer, DF/field-length statistics,
exact-value bonuses and weight table. The three new static fields take the B/C
default weight of 1. Fields now contribute independently; source-key score merging
is disabled. Optional tfidf/id sorting is retained from B/C. New manifests identify
this as `static-ti-bc-bm25-v1` and bind the engine code hash.

The completed 2026-11-17 E/F run used the old source-key sum. Its material, logs
and results remain frozen and cannot be presented as BM25 results. The 2026-11-18
request authorizes implementation and offline publication, not another model run.
The current publication and validation references are maintained in
`experiment-artifacts/analysis/static-ti-bm25-20261118-v1/current-release.json`.

The user's subsequent request on 2026-11-18, "请重新开始E2，F2实验", explicitly
authorizes a fresh E2/F2 run with these BM25 materials. Its independent root is
`/data2/wangzuohit/NLPU-experiments/test-intention/static-ti-ef2-experiment-20261118-v1`.
E2 is paged and F2 is full; both retain the original 30 PR x 3 SDD scope and
100000-token/2700-second per-target budget. The controller prepares and verifies
inputs before dispatch and scores only after all 180 targets terminate. Read its
`live-status.json`, `execution-status.json` and journal for current progress;
preparation is not a formal model start. Old E/F materials and results are frozen.

Only existing two-layer shared coverage is provided dynamically. Existing depths,
per-instance paths and full-inventory frequency counts are reused without running
the collector or BFS. Standalone coverage/trace commands and full graph files are
not published. Incomplete evidence remains unknown, not empty coverage. D2
investigation receipts and audit/finalization gates are absent from this new format.

E also has a passive page-2 counter. A successful `show TEST_ID --page 2` output
records one event; repeated expansions count again. Host summaries report total
expansions, distinct tests, repeats, output bytes and per-test counts. Failed IDs,
page 1 and F full reads do not count. This measures reader emissions, not attention
or comprehension. The launcher automatically supplies a separate writable metrics
directory for each task/method/attempt using SDD_TI_USAGE_DIRECTORY. Offline users
can pass --usage-directory PATH. Events stay outside immutable TI material; final
host summaries are saved as ti-page2-usage.json in the execution directory. Missing
measurement is null/MISSING; an initialized empty log is a recorded zero. Counter
write failures do not fail reading or impose any delivery/audit requirement.

Implementation ownership: new static_ti*.py modules and their tests; one additive
format branch in batch/stages.py. Preserve existing dirty files and old formats.
Validation: stdlib unit tests for binding, input provenance, control context,
mock false positives, two-page reconstruction, identical search, dynamic reuse,
standalone readers, manifest checks and all three SDD prompt variants; then one
real base offline publication and comparison report. Model execution is a separate
explicit action; publishing/reindexing does not start SDD.

## Commands

Build a fresh pair (a source checkout and an existing D/D2 material bundle are
inputs; no cached semantic record is opened):

```bash
python3 -m experiment.test_intention.static_ti_bundle \
  --repository /path/to/base-checkout --base-sha FULL_BASE_SHA \
  --dynamic-material /path/to/existing-material \
  --output /path/outside/checkout/new-pair
```

The dynamic argument is optional for repositories without collected evidence;
their shared relation is explicitly unknown. When supplied, all Python source
hashes and the entire test inventory must match. Existing depths, paths, status
and frequencies are copied and filtered to complete shallow evidence; nothing
is recollected. New material contains no original semantic DB, full graph files,
or unrelated host artifacts.

```bash
python3 /path/to/new-pair/paged/read.py show 'TEST_ID'
python3 /path/to/new-pair/paged/read.py show 'TEST_ID' --page 2
python3 /path/to/new-pair/full/read.py show 'TEST_ID'
python3 /path/to/new-pair/full/read.py show --all
python3 /path/to/new-pair/full/read.py show --file tests/example.py
python3 /path/to/new-pair/paged/read.py shared 'TEST_ID'
python3 /path/to/new-pair/paged/read.py shared 'TEST_ID' --with 'OTHER_TEST_ID'
python3 /path/to/new-pair/paged/read.py source 'TEST_ID' --repository /path/to/base-checkout
python3 -m experiment.test_intention.static_ti_verify \
  --pair /path/to/new-pair --dynamic-material /path/to/existing-material \
  --output /path/to/new-acceptance-directory
```

To reuse a frozen pair's exact canonical TI and shared evidence while replacing
only its derived search index and reader, publish to a fresh location:

```bash
python3 -m experiment.test_intention.static_ti_reindex \
  --source-pair /path/to/frozen-pair --output /path/to/new-bm25-pair
```

The migration checks parent hashes, preserves source records/full JSONL/shared
evidence, and records both parent manifests. Historical files are never edited.

Each `paged/manifest.json` and `full/manifest.json` can be pinned through the
existing `test_intention.artifacts[BASE]` configuration, keeping entrypoint
`test-intentions/README.md`. The additive `static-ti-reading-v1` format branch in
`batch/stages.py` supplies the same source-only TI contract to all three SDDs,
with a mode-specific reading instruction. Old formats and experiments are intact.
The new format does not enter the v2 investigation audit/finalization gates.

Search uses literal casefold clauses, optional field selection and OR/AND. As in
B/C, ranking tokenizes the matched material, adds weighted BM25 scores per field,
and adds exact-value bonuses. N includes all tests; DF counts tests containing a
term anywhere in allowed content; field averages include missing fields as zero.
The existing E/F text projection and result shape remain: all hit references,
offset/limit navigation, default 20, and no reader byte cap. Therefore the scoring
algorithm now matches B/C but the added AST fields/content and search output
contract still differ. Both E/F modes use exactly the same search DB.

## Interpretation limits

The extractor does not solve arbitrary Python binding, dispatch or dataflow.
Assignments are tracked locally with conservative branch invalidation and a
bounded origin chain. Nested definitions have separate scopes. Patch import aliases,
usual injected mock parameters and mock constructors have lexical evidence;
unknown receivers stay candidates. Comprehensions, match branches, exception
branches and await/with contexts remain source structures, not inferred execution.
Associated module/fixture/helper definitions can make the complete record much
larger than page 1. Offline byte sizes do not establish model token savings or
localization gains; those require a later authorized paired SDD experiment.
