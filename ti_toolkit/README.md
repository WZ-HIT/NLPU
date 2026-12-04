# ti-toolkit

Reusable, zero-LLM Python toolkit for **static test case structuring**, **10-field BM25 parameter fitting**, and **token-/time-saving bounded Agent reading**.

Extracted as a completely self-contained package (Python 3.10+ standard library only; optional `numpy` acceleration for fast batch fitting).

---

## Why This Saves Tokens & Time

| Bottleneck in Naive Agent Localization | Reusable Mechanism in `ti-toolkit` | Savings |
| --- | --- | --- |
| Calling LLMs to summarize every test case | Pure AST static extraction (`PortableSourceIndex`, `MaintenanceExtractor`, `StaticTIExtractor`) — **0 model calls, 0 test executions** | Eliminates offline LLM token cost & generation latency |
| Slow recursive context expansion during batch fitting | **`fast10` mode** (`max_depth=0, max_context_chars=0`) proven equivalent for the 10 core fields, plus `fixture_cache` | Cuts multi-repo corpus build time dramatically |
| Re-parsing the same base commit across PRs/runs | Content-addressed per-base corpus cache (`.json.gz` + SHA-256 `.meta.json`) + `ProcessPoolExecutor` parallel builder | Avoids repeated AST parsing across shared bases |
| Re-scanning documents during parameter search | Label-free 10-dim BM25 + exact-bonus feature matrix cache (`X` + `eligible`) where `X @ w == score_document(...)` | Enables thousands of weight evaluations per second |
| Dumping huge JSON/files into Agent context | Read-only SQLite bundle + **compact search** (120-char snippet + hit fields), **Page 1 / Page 2 split**, **JSON Pointer `match`**, **6 KB/12 KB byte-capped non-lossy fragment paging**, `.rgignore` | Prevents rollout budget exhaustion & cuts input tokens |
| Rebuilding indexes to try new field weights | Query-time `--preset` / `--weights-file` injection without rebuilding `.ti.sqlite3` | Instant A/B weight switching |

---

## Package Layout

```text
ti_toolkit/
├── pyproject.toml                 # Zero hard dependencies; optional [fast] numpy
├── .gitignore
├── README.md
├── src/ti_toolkit/
│   ├── constants.py               # 10 core + 5 maintenance + 3 static TI fields & weight presets
│   ├── ast_index.py               # PortableSourceIndex (nested tests, src/lib aliases, fixture cache) + fast10
│   ├── maintenance.py             # 5 maintenance categories (annotations, inheritance, context_calls, imports, guards)
│   ├── static_ti.py               # Full 18-field AST TI (adds inputs, operations, environment_mock)
│   ├── query.py                   # CamelCase/Unicode tokenizer + top-16 literal query clause extractor
│   ├── scoring.py                 # Field-weighted BM25 (k1=1.2, b=0.75) + exact-value bonus + TF-IDF
│   ├── fitting.py                 # B2 coordinate ascent joint fitter + G single-field Recall@100 calibrator
│   ├── caching.py                 # Per-base SHA-256 corpus cache + multi-process builder
│   ├── bundle.py                  # Offline frozen SQLite bundle builder (`fast10` / `full18`) + SHA-256 validator
│   ├── reader.py                  # Standalone zero-dependency bounded Agent reader (copied into bundles as read.py)
│   └── cli.py                     # Unified CLI (`python -m ti_toolkit ...`)
└── tests/
    ├── test_structuring.py
    ├── test_scoring_fitting.py
    └── test_bundle_reader.py
```

---

## Built-in 10-Field Weight Presets

| Field | `uniform` | `b0_manual` | `g_four_repo_recall100` | `b2_unified_4repo` | `b2_leave_scrapy_out` |
| --- | ---: | ---: | ---: | ---: | ---: |
| `identity` | 1.0 | 8.0 | 7.0 | 1.3601 | 1.7167 |
| `path` | 1.0 | 5.0 | 4.0 | 0.6093 | 0.0000 |
| `owner` | 1.0 | 5.0 | 2.0 | 0.3357 | 1.0730 |
| `dependencies` | 1.0 | 2.0 | 5.0 | 0.0000 | 0.4292 |
| `facts.assertions` | 1.0 | 3.0 | 4.0 | 1.0471 | 0.6438 |
| `facts.assignments` | 1.0 | 2.0 | 4.0 | 0.1550 | 0.4292 |
| `facts.calls` | 1.0 | 4.0 | 8.0 | 1.1919 | 1.7167 |
| `facts.conditions` | 1.0 | 1.0 | 2.0 | 0.6555 | 0.2146 |
| `facts.mock` | 1.0 | 4.0 | 1.0 | 2.8571 | 0.8584 |
| `facts.parameters` | 1.0 | 1.0 | 2.0 | 1.7882 | 2.9185 |

Uncalibrated extended fields (`inputs`, `operations`, `environment_mock`, `maintenance.*`) default to `1.0`.

---

## Quickstart

### Install (Editable or Standalone)

```bash
cd ti_toolkit
pip install -e .          # stdlib only (works everywhere)
pip install -e ".[fast]"  # optional NumPy acceleration for large-scale fitting
```

Or run directly without installing by setting `PYTHONPATH=ti_toolkit/src`.

### 1. Build a Frozen Test-Intention Bundle

```bash
# Fast 10-field mode (zero context expansion, minimal build time & size)
python3 -m ti_toolkit build \
  --repository /path/to/target-repo \
  --output /path/outside/repo/ti-bundle-fast10 \
  --mode fast10 \
  --preset b2_unified_4repo

# Full 18-field static TI mode (supports Page 1 / Page 2 logical split)
python3 -m ti_toolkit build \
  --repository /path/to/target-repo \
  --output /path/outside/repo/ti-bundle-full18 \
  --mode full18 \
  --preset g_four_repo_recall100

# Verify SHA-256 bundle integrity
python3 -m ti_toolkit validate /path/outside/repo/ti-bundle-fast10
```

### 2. Query Using the Standalone Bounded Reader

Every generated bundle embeds a zero-dependency `read.py` so Agents can query it directly inside sandboxes without installing `ti-toolkit`:

```bash
# Compact search (120-char snippet + matched field list, byte-capped)
python3 /path/to/bundle/read.py search --query timeout --query retry --bounded --max-bytes 6000

# Continue via fingerprint-bound cursor
python3 /path/to/bundle/read.py search --query timeout --cursor <NEXT_CURSOR>

# Switch weights at query time without rebuilding SQLite
python3 /path/to/bundle/read.py search --query timeout --preset g_four_repo_recall100
python3 /path/to/bundle/read.py search --query timeout --weights-file /path/to/fitted-weights.json

# On-demand progressive disclosure (minimal tokens)
python3 /path/to/bundle/read.py menu 'tests/test_client.py::TestClient.test_timeout'
python3 /path/to/bundle/read.py show 'tests/test_client.py::TestClient.test_timeout' --page 1
python3 /path/to/bundle/read.py show 'tests/test_client.py::TestClient.test_timeout' --page 2
python3 /path/to/bundle/read.py match 'tests/test_client.py::TestClient.test_timeout' --ref /facts/calls
python3 /path/to/bundle/read.py source 'tests/test_client.py::TestClient.test_timeout' --repository /path/to/target-repo
```

### 3. Fit 10-Field Parameters on Your Own Repositories

Prepare a `tasks.json` (or `.jsonl`) file with historical tasks:

```json
[
  {
    "task_id": "myorg__myrepo__pr123",
    "repo": "myorg/myrepo",
    "base_sha": "0123456789abcdef0123456789abcdef01234567",
    "repository": "/path/to/checked-out-base",
    "title": "Fix timeout handling in HttpClient",
    "body": "Ensure retry respects configured connect_timeout.",
    "gold_testcases": [
      "tests/test_client.py::TestClient.test_timeout"
    ]
  }
]
```

Run either fitting pipeline (both reuse the per-base corpus cache and make **0 LLM calls**):

```bash
# Method A: B2 Coordinate Ascent Joint Weight Fitting (unified or leave-one-repo-out)
python3 -m ti_toolkit fit-joint \
  --tasks tasks.json \
  --cache-dir ./ti-cache \
  --output ./fitted-b2.json \
  --strategy unified

# Method B: G Single-Field Recall@100 Calibration (integer weights 1..8)
python3 -m ti_toolkit fit-recall \
  --tasks tasks.json \
  --cache-dir ./ti-cache \
  --output ./calibrated-g.json \
  --cutoff 100
```

Then plug the fitted JSON directly into `build --weights-file` or `read.py search --weights-file`.

---

## Running Unit Tests

```bash
PYTHONPATH=ti_toolkit/src python3 -m unittest discover -s ti_toolkit/tests -v
```

---

## Uploading Only `ti_toolkit/` Without Touching Existing Experimental Files

To publish `ti_toolkit/` as its own clean Git repository while leaving the parent repository completely untouched:

```bash
# 1. Copy the standalone folder to a clean staging directory outside the parent repo
cp -r /path/to/NLPU/ti_toolkit /tmp/ti-toolkit-release
cd /tmp/ti-toolkit-release

# 2. Verify tests pass in complete isolation
PYTHONPATH=src python3 -m unittest discover -s tests -v

# 3. Initialize an independent Git repo and push to your new remote
git init -b main
git add .
git commit -m "Initial release of reusable ti-toolkit"
git remote add origin <YOUR_NEW_GITHUB_REPO_URL>
git push -u origin main
```
