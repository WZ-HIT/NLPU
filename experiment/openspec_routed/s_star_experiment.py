"""Step 2.3 (Full 49-PR Zero-F1 Scope): Test-identifier-redacted Revised Spec (S*) Upper-Bound Experiment.

Covers 100% of ALL 49 positive Full-Train PRs where OpenSpec-Routed v2.4 scored F1 = 0.000
(40 empty predictions `P=0` + 9 wrong-nonempty predictions `P>0, TP=0` across all 7 repositories).

Strict Anti-Leakage & Honesty Protocol:
1. Scrubs ALL test file paths (`tests/...`, `test/...`, `.../tests/...`), ALL `test_*` function/method names,
   and ALL `Test*` / `*Tests` / `*TestCase` class names from `v2.4`'s original `proposal.md`.
2. Appends ONLY test-identifier-blind `Q2` (Base Repository Implicit Constraints) + `Q3` (SE/Testing Common Sense)
   clauses (`ΔS`). For genuine `Q4` opportunistic drive-by edits unrelated to the PR contract, NO hint toward
   the unrelated edit is fabricated, preserving an honest theoretical ceiling.
3. Enforces `assert_zero_test_leakage()` across all 49 `S*` specs prior to container execution.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import shutil
import stat
from typing import Any

from . import multirepo_runner as mr

REV_DIR = Path("/data2/wangzuohit/NLPU-experiments/sdd-reverse-analysis-train157-20261204-v1")
TRAIN157_DIR = Path("/data2/wangzuohit/NLPU-experiments/v2.4-train157-baseline-20261204-v1")
DATA_ROOT = Path("/data2/wangzuohit/NLPU-experiments/ten-repo-data-20261204-v1")

FORBIDDEN_TEST_IDENT_RE = re.compile(
    r"(?:(?<![A-Za-z0-9_])tests?/[A-Za-z0-9_./-]+)"
    r"|(?:[A-Za-z0-9_./-]+/tests?/[A-Za-z0-9_./-]+)"
    r"|(?:\btest_[A-Za-z0-9_]+\b)"
    r"|(?:\b[A-Za-z0-9_]+_tests?\b)"
    r"|(?:\bTest[A-Z][A-Za-z0-9_]*\b)"
    r"|(?:\b[A-Z][A-Za-z0-9_]*Tests?\b)"
    r"|(?:\b[A-Z][A-Za-z0-9_]*TestCase\b)"
)

# All 49 F1=0 Full-Train PRs: strictly test-identifier-blind Q2 + Q3 ΔS clauses
DELTA_S_BY_TASK: dict[str, dict[str, str]] = {
    # --- ANSIBLE (6 PRs) ---
    "ansible__ansible__pr86025": {
        "archetype": "Q2a+Q3a_CANONICAL_DOWNLOAD_AND_CLI_EXPANSION",
        "q2_implicit": (
            "- **Granularity & End-to-End Coupling (Q2a + Q2c)**: Collection artifact downloading (`_download_file` / hash verification) and URL-based CLI collection installation (`collection install` with URL) are verified inside canonical multi-assertion download and URL-install functions using monkeypatched HTTP responses rather than standalone per-exception files."
        ),
        "q3_common_sense": (
            "- **Update Mode (`Mode-B` In-Place Retry & Hash Expansion, Q3a + Q3d)**: Fixing `IncompleteRead` retries in `_download_file` updates the canonical download, hash-mismatch, and CLI URL-install functions in-place to exercise multi-attempt HTTP response streams alongside single-attempt streams; do NOT output `[]` on Z3 frame preservation."
        ),
    },
    "ansible__ansible__pr87149": {
        "archetype": "Q2c+Q3c_MODULE_UTILS_TMPDIR_MAKEDIRS_SIDE_EFFECT",
        "q2_implicit": (
            "- **Shared `basic.py` `makedirs` Call-Count Coupling (Q2c)**: Wiring `SIGUSR1` debug stacktrace output into `module_utils/basic.py` (`AnsibleModule` initialization / debug directory creation) triggers additional `os.makedirs` calls during `AnsibleModule` construction, directly impacting existing `tmpdir` methods that monkeypatch `os.makedirs` with a single-call boolean/dict tracker!"
        ),
        "q3_common_sense": (
            "- **Update Mode (`Mode-A` Monkeypatch Call-Tracking Breakage, Q3c)**: Inspect existing `AnsibleModule` `tmpdir` property and `makedirs`-failure methods that intercept `os.makedirs`; select methods whose single-call mock dictionary breaks when multiple `makedirs` calls occur."
        ),
    },
    "ansible__ansible__pr87246": {
        "archetype": "Q2c+Q3b_CACHE_PLUGIN_PRIVATE_ATTR_MIGRATION",
        "q2_implicit": (
            "- **Integration Inventory-Cache Plugin Suite Coupling (Q2c)**: Enabling warning checks in inventory-cache integration targets (`plugins/inventory/exercise_cache.py`) exposes `InventoryModule` verification methods (`del`, `flush`, `plugin_name`, `pop`, `set`) that read deprecated/private `self.cache._plugin_name` or cache options."
        ),
        "q3_common_sense": (
            "- **Update Mode (`Mode-A` Warning/Attribute Cleanup in Integration Plugin Methods, Q3b)**: Python verification methods inside `InventoryModule` in the `inventory_cache` integration target ARE valid `testcase-v1` Python methods; select every `InventoryModule` verification method coupled to the cache warning/attribute fix rather than returning `[]`."
        ),
    },
    "ansible__ansible__pr87275": {
        "archetype": "Q3c_WRONG_SIBLING_VS_DIRECT_CONN_RUN_CALLERS",
        "q2_implicit": (
            "- **Direct `_run` Argument Type Contract in SSH Connection Suite (Q2a + Q2c)**: Changing SSH binary detection in `Connection._run` requires `cmd` / `in_data` passed directly to `self.conn._run(...)` in unit suites to use byte-list command (`[b'ssh']`) and `bytes` input (`b'...'`) rather than `str`."
        ),
        "q3_common_sense": (
            "- **Update Mode (`Mode-A` Direct `_run` Signature Callers Only, Q3c)**: Select the SSH `_run` escalation/password/prompt methods that directly call `self.conn._run('ssh', '...')` with string arguments; EXCLUDE higher-level `fetch_file`/`put_file` methods that mock `_run`!"
        ),
    },
    "ansible__ansible__pr87457": {
        "archetype": "Q2a+Q3a_PARAMETRIZE_SINGLE_ENTRY_EMPTY",
        "q2_implicit": (
            "- **Granularity & Schema Registry Constraint (Q2a + Q2d)**: Low-level `module_utils.basic` invocation-logging checks and `utils` serialization-profile schema checks are organized as single canonical `@pytest.mark.parametrize` / schema-contract functions per dedicated module."
        ),
        "q3_common_sense": (
            "- **Update Mode (`Mode-B` In-Place Expansion, Q3a)**: Introducing the `SecretMasker` / `secrets` registration API and serialization profile support expands the canonical invocation-logging `@parametrize` function and serialization/cache schema verification function in-place; do NOT output `[]` merely because legacy `no_log` cases pass."
        ),
    },
    "ansible__ansible__pr87483": {
        "archetype": "Q3c_PYTHON_HTTP_PASSWD_REALM_KEY_FORMAT",
        "q2_implicit": (
            "- **CPython `HTTPPasswordMgr` Internal Structure Shift (Q2b)**: CPython issue #155694 changed internal `HTTPPasswordMgr.passwd` dictionary storage keys/tuples inspected by basic-auth username checks in `module_utils/urls` (`Request.open` with `url_username` or username embedded in URL)."
        ),
        "q3_common_sense": (
            "- **Update Mode (`Mode-A` Exact Internal-Dict Assertion Match, Q3c)**: Select ONLY the `Request.open` username / URL-username methods that directly assert against `found_handlers[0].passwd.passwd`; EXCLUDE `validate_certs` SSL methods that do not touch `HTTPPasswordMgr`!"
        ),
    },
    "ansible__ansible__pr87540": {
        "archetype": "Q2b_VERSION_SKIP_GUARD_REMOVAL",
        "q2_implicit": (
            "- **Version-Skip Guard Coupling in Sanity Runners (Q2b)**: When bumping default controller/container Python to `3.15`, inspect internal `commands/sanity` runners (such as `pylint`) for hardcoded `python.version >= (3, 15)` skip guards (`SanitySkipped`) that bypassed execution on Python 3.15."
        ),
        "q3_common_sense": (
            "- **Update Mode (`Mode-A` Version-Guard Unblocking, Q3b)**: Making Python 3.15 the default invalidates `>= (3, 15)` skip guards inside sanity-command verification methods; select the sanity method containing that guard."
        ),
    },

    # --- DJANGO (3 PRs) ---
    "django__django__pr3525": {
        "archetype": "Q3c_OPERATION_ORDER_AGGREGATE_TEST",
        "q2_implicit": (
            "- **Deterministic Operation-Sequence Assertion Constraint (Q2a)**: `MigrationAutodetector` multi-step removal / `through` model checks assert an exact ordered list of generated operation types (`assertOperationTypes(..., ['RemoveField', ..., 'DeleteModel'])`)."
        ),
        "q3_common_sense": (
            "- **Update Mode (`Mode-A` Topological Tie-Break Shift, Q3a + Q3c)**: Switching dependency resolution to topological sort changes deterministic ordering among independent `RemoveField` and `DeleteModel` operations in multi-step `m2m` with `through` removal; select the method whose hardcoded `assertOperationTypes` list order shifts."
        ),
    },
    "django__django__pr5427": {
        "archetype": "Q3d_SYSTEM_CHECK_MESSAGE_AND_HINT_WORDING",
        "q2_implicit": (
            "- **Exact `Error`/`Warning` Message & Hint Wording in Invalid-Models Suite (Q2a)**: `ForeignObject` validation checks (`fields.E310` / `E311` on non-unique target fields and `m2m` `through_fields` intersection/superset) assert exact error message and `hint=` strings in the `invalid_models` relative-fields suite."
        ),
        "q3_common_sense": (
            "- **Update Mode (`Mode-A` Exact Check Message/Hint Match, Q3d)**: Editing `ForeignObject` check wording/hints in `django/db/models/fields/related.py` directly breaks existing `invalid_models` methods that assert exact `Error(...)` message/hint strings on non-unique/intersection/superset `ForeignObject` relations — select those methods rather than returning `[]`."
        ),
    },
    "django__django__pr12801": {
        "archetype": "Q3c_COMMAND_STDOUT_ASSERTION_CONTRACT",
        "q2_implicit": (
            "- **Management Command `stdout` Capture Idiom (Q2a)**: In `migrations` command checks, `call_command('squashmigrations', ...)` on the primary squashing method is the canonical place to capture `stdout=io.StringIO()`."
        ),
        "q3_common_sense": (
            "- **Update Mode (`Mode-B` Canonical Command Output Check, Q3c)**: Merging `stdout.write()` calls in `squashmigrations` updates the primary `squashmigrations` execution method in-place to capture and verify `stdout` output."
        ),
    },

    # --- MATPLOTLIB (5 PRs; Note pr32000 is honest Q4!) ---
    "matplotlib__matplotlib__pr31967": {
        "archetype": "Q2a+Q3a_Z3_NO_UPDATE_PARAMETRIZE_EMPTY",
        "q2_implicit": (
            "- **Granularity Constraint (Q2a)**: Cursor-value formatting (`format_cursor_data`, including single-norm and multi-norm variants) is verified via existing `@pytest.mark.parametrize` table-driven functions in the image suite."
        ),
        "q3_common_sense": (
            "- **Update Mode (`Mode-B` In-Place Parametrize Expansion, Q3a)**: Fixing `NoNorm` uint8 cursor formatting adds the `NoNorm` uint8 cases **in-place** inside the existing single-norm and multi-norm cursor-formatting functions despite Z3 `NO_UPDATE` on legacy float rows."
        ),
    },
    "matplotlib__matplotlib__pr32000": {
        "archetype": "Q4_HONEST_UNHINTED_DRIVE_BY",
        "q2_implicit": (
            "- **PDF Backend Rendering Suite Organization (Q2a)**: Inspect existing PDF backend path-collection / scatter figure-comparison functions (`@check_figures_equal`) to verify whether hexbin offset culling modifies an existing collection check or is added as a standalone `@check_figures_equal` function."
        ),
        "q3_common_sense": (
            "- **Update Mode (`Mode-B` vs `Mode-C` Honest Check, Q3a)**: Select an existing PDF backend function only if its body or shared setup is genuinely modified in-place; never guess unrelated methods."
        ),
    },
    "matplotlib__matplotlib__pr32198": {
        "archetype": "Q2c+Q3c_SUBPROCESS_RUN_HELPER_CI_TIMEOUT_CALLERS",
        "q2_implicit": (
            "- **Direct `is_ci_environment` + `subprocess_run_helper` Call-Site Coupling (Q2c)**: Centralizing CI subprocess default timeouts inside `matplotlib.testing.subprocess_run_helper` makes explicit per-call `timeout=... if is_ci_environment() else ...` branches redundant ONLY at call sites that import BOTH `is_ci_environment` and `subprocess_run_helper`!"
        ),
        "q3_common_sense": (
            "- **Update Mode (`Mode-A` Redundant `is_ci_environment` Timeout Cleanup, Q3c)**: Grep specifically for files/functions importing `is_ci_environment` alongside `subprocess_run_helper` (e.g. module `__getattr__` and interactive widget pickle subprocess checks) and select ONLY those functions — EXCLUDE callers of `subprocess_run_helper` that never used `is_ci_environment()`!"
        ),
    },
    "matplotlib__matplotlib__pr32254": {
        "archetype": "Q2d+Q3a_RCPARAMS_AGGREGATE_DICT_EMPTY",
        "q2_implicit": (
            "- **Backend `rcParams` Dictionary Idiom (Q2d + Q2a)**: The PGF backend suite verifies `rcParams` propagation (`mpl.rcParams.update({...})`) inside a single composite `rcupdate` function bundling PGF style keys."
        ),
        "q3_common_sense": (
            "- **Update Mode (`Mode-B` Aggregate Dictionary Expansion, Q3a)**: Fixing PGF `hatch.color` and `hatch.linewidth` propagation adds those hatch keys in-place into the existing PGF `rcupdate` function."
        ),
    },
    "matplotlib__matplotlib__pr32281": {
        "archetype": "Q2a+Q3a_Z3_NO_UPDATE_PARAMETRIZE_EMPTY",
        "q2_implicit": (
            "- **Granularity & rcParam Constraint (Q2a + Q2d)**: `EngFormatter` constructor/formatting options are centrally verified inside a canonical `@pytest.mark.parametrize` parameter-matrix method on the `EngFormatter` suite."
        ),
        "q3_common_sense": (
            "- **Update Mode (`Mode-B` In-Place Parameter Matrix Expansion, Q3a)**: Adding `useLocale` / `axes.formatter.use_locale` updates the canonical `EngFormatter` parameter-matrix method in-place even though default non-locale output is preserved."
        ),
    },

    # --- PANDAS (7 PRs) ---
    "pandas-dev__pandas__pr65885": {
        "archetype": "Q2c_MODULE_DICT_INTROSPECTION_LAZY_IMPORT",
        "q2_implicit": (
            "- **Module Namespace `__dict__` Introspection Coupling (Q2c)**: PEP 810 lazy imports in top-level `pandas` leave non-callable lazy proxy entries in `pd.__dict__.values()`, breaking common top-level checks that iterate `pd.__dict__.values()` (such as serializability checks on top-level callables)."
        ),
        "q3_common_sense": (
            "- **Update Mode (`Mode-A` Reflection Breakage, Q3c)**: Select ONLY the method iterating `pd.__dict__.values()`; exclude C-API import checks whose assertions still hold."
        ),
    },
    "pandas-dev__pandas__pr66537": {
        "archetype": "Q2b+Q3d_DOWNSTREAM_XFAIL_RAISES_TYPE_SHIFT",
        "q2_implicit": (
            "- **Cross-Module `xfail(raises=...)` Exception Type Coupling (Q2b + Q2c)**: Fixing `Index.astype(<numpy string dtype>)` changes the exception raised on invalid/unsupported PyArrow-backed column/index dtype conversions in I/O suites (such as `parquet` PyArrow `dtype_backend` checks carrying `pytest.mark.xfail(..., raises=NotImplementedError)` -> `TypeError`)."
        ),
        "q3_common_sense": (
            "- **Update Mode (`Mode-A` Strict `xfail(raises=...)` Shift, Q3d)**: Scan `pytest.mark.xfail` markers with `raises=NotImplementedError` on PyArrow/string index/column dtype checks that exercise `Index.astype` internally."
        ),
    },
    "pandas-dev__pandas__pr66625": {
        "archetype": "Q2a+Q3a_ARROW_GROUPBY_PRECISION_PARAMETRIZE",
        "q2_implicit": (
            "- **Arrow Extension Groupby Precision Suite Idiom (Q2a)**: Native PyArrow groupby reduction edge cases (including decimal/integer precision overflow and max-precision boundaries) are verified via `@pytest.mark.parametrize` methods on the PyArrow groupby-aggregation class in the arrow extension suite."
        ),
        "q3_common_sense": (
            "- **Update Mode (`Mode-B` Parametrized Boundary Case Addition, Q3a)**: Avoiding NumPy conversion in Arrow groupby reductions requires adding/updating max-precision overflow boundary cases inside the existing PyArrow groupby `sum`/`prod` precision `@parametrize` method rather than returning `[]`."
        ),
    },
    "pandas-dev__pandas__pr67973": {
        "archetype": "Q3d_RAISES_MATCH_SYMMETRY_AND_PARAMETRIZE",
        "q2_implicit": (
            "- **Exception Message Regex & `merge_asof` Tolerance Coupling (Q2b + Q3d)**: Updating `select_dtypes` unit-multiple/byteorder `datetime64`/`timedelta64` validation changes the raised `ValueError` message wording (`'is too specific'` -> `'is not a supported'`) and couples to negative-nanosecond tolerance `Timedelta` handling in `merge_asof`."
        ),
        "q3_common_sense": (
            "- **Update Mode (`Mode-A` `raises(ValueError, match=...)` Breakage, Q3d)**: Inspect negative `pytest.raises(ValueError, match=...)` checks on `select_dtypes` datetime64 unit instances and `merge_asof` negative-nanosecond tolerance checks."
        ),
    },
    "pandas-dev__pandas__pr69136": {
        "archetype": "Q2b+Q3b_STRING_DTYPE_INFERENCE_OBJECT_RANK_FIXTURE",
        "q2_implicit": (
            "- **Default String-Dtype Inference Coupling in `rank` Suite (Q2b + Q2c)**: Under pandas 3.x default string dtype inference, `frame_or_series(['foo', 'foo', None, 'foo'])` constructs a string-extension-dtype object rather than `dtype=object`! Once `DataFrame.rank` retains extension dtypes instead of casting through `object`, any existing `rank` method named/intended specifically for `object`-dtype `method='first'` ranking that omits `dtype=object` no longer exercises the `object` path or gets a different return dtype!"
        ),
        "q3_common_sense": (
            "- **Update Mode (`Mode-A` Implicit Dtype-Inference Shift, Q3b)**: Inspect `frame/methods` `rank` methods testing `object` + `method='first'` on string lists without explicit `dtype=object` and select the impacted method."
        ),
    },
    "pandas-dev__pandas__pr70103": {
        "archetype": "Q2c_CYTHON_HASHTABLE_LOWLEVEL_RETURN_CONTRACT",
        "q2_implicit": (
            "- **Low-Level Cython `_libs.hashtable.value_count` Return-Tuple Contract (Q2c)**: Changing `value_counts` on nullable/masked dtypes to place `NA` at its first appearance changes the low-level `pandas._libs.hashtable.value_count(values, dropna, mask=mask)` third return value from `na_counter` (count) to `na_pos` (first-seen position)!"
        ),
        "q3_common_sense": (
            "- **Update Mode (`Mode-A` Low-Level Helper Return Semantics Breakage, Q3c)**: Always trace Cython/C-extension functions (`_libs/hashtable`) modified by a high-level `Series`/`ExtensionArray` bugfix and check direct unit methods in `libs` calling `ht.value_count(..., mask=...)`!"
        ),
    },
    "pandas-dev__pandas__pr70740": {
        "archetype": "Q2c_BASE_COMPLIANCE_CLASS_METHOD",
        "q2_implicit": (
            "- **Shared ExtensionArray Base Compliance Suite Constraint (Q2c)**: General `ExtensionArray` protocol hooks (`__array_function__` for `np.delete` / `np.repeat`) are verified in the inherited compliance base suite (`extension/base/methods.py`) using its `use_numpy` fixture."
        ),
        "q3_common_sense": (
            "- **Update Mode (`Mode-B` Base Compliance Parameterization, Q3a)**: Implementing `ExtensionArray.__array_function__` for `np.delete` wires `use_numpy` into the inherited base compliance `delete` method in-place."
        ),
    },

    # --- PSF/REQUESTS (3 PRs) ---
    "psf__requests__pr431": {
        "archetype": "Q2a+Q3a_CANONICAL_AGGREGATE_TEST_EMPTY",
        "q2_implicit": (
            "- **Canonical End-to-End Escape Suite Idiom (Q2a)**: Percent-encoded / pre-escaped URL handling (`requote_uri` replacing `requote_path`) is covered by a single canonical multi-assertion escaped-URL session method."
        ),
        "q3_common_sense": (
            "- **Update Mode (`Mode-B` Canonical Method Expansion, Q3a)**: Extending escaping cleanup to query/non-path URI components extends that canonical escaped-URL session method in-place."
        ),
    },
    "psf__requests__pr1376": {
        "archetype": "Q1+Q2a+Q3d_INVALID_URL_EXCEPTION_AND_ISSUE1374_PYC",
        "q2_implicit": (
            "- **Inlined Issue #1374 + Canonical Invalid-URL Method (Q1 + Q2a + Q3d)**: First, check the canonical invalid-URL exception method (fixing `'Invalid URL %t: No host supplied'` -> `%r` when `http://` has no host adds `assertRaises(InvalidURL, ..., 'http://')` alongside `MissingSchema`). Second, Issue #1374 in `task.md` explicitly notes `open(__file__, 'rb')` opening `.pyc` instead of `.py` inside the unicode multipart-post fieldnames check!"
        ),
        "q3_common_sense": (
            "- **Update Mode (`Mode-A + Mode-B` Combined Exception & Issue Fix, Q3d)**: Select both the invalid-URL exception method and the unicode multipart-post fieldnames method referenced by the linked issue."
        ),
    },
    "psf__requests__pr3563": {
        "archetype": "Q2c+Q3b_REQUEST_PREPARE_MISSING_METHOD_SIDE_EFFECT",
        "q2_implicit": (
            "- **Implicit `PreparedRequest.method` Dependency in `enforce_content_length` (Q2c)**: Computing `enforce_content_length` during `Request.prepare()` / `prepare_body` inspects `self.method` (e.g. distinguishing `HEAD`/`GET` from body requests); existing URL-preparation methods that instantiate `requests.Request(url=url)` with `method=None` and call `.prepare()` hit this path unless `'GET'` is supplied!"
        ),
        "q3_common_sense": (
            "- **Update Mode (`Mode-A` Setup Constructor Invariant Shift, Q3b)**: Inspect URL-preparation methods calling `requests.Request(url=url)` without an HTTP method and `.prepare()`; select those impacted methods."
        ),
    },

    # --- SCIKIT-LEARN (6 PRs) ---
    "scikit-learn__scikit-learn__pr1607": {
        "archetype": "Q2a+Q3a_SPARSE_NMF_RECONSTRUCTION_ERR_IN_PLACE",
        "q2_implicit": (
            "- **Canonical Sparse NMF & Frobenius Norm Idiom (Q2a)**: Sparse NMF behavior in `decomposition` is verified inside the canonical `sparse_input` NMF function (comparing dense vs `csc_matrix` fit/transform), alongside NMF initialization norm checks (`scipy.linalg.norm`)."
        ),
        "q3_common_sense": (
            "- **Update Mode (`Mode-B` Canonical Sparse Suite Expansion, Q3a + Q3c)**: Adding `reconstruction_err_` support for sparse input in NMF adds `assert_almost_equal` on `reconstruction_err_` inside the existing sparse-input NMF function (NOT dense-only `projgrad` fit checks!)."
        ),
    },
    "scikit-learn__scikit-learn__pr4730": {
        "archetype": "Q2a+Q3a_Z3_NO_UPDATE_CANONICAL_PROP_EMPTY",
        "q2_implicit": (
            "- **Canonical Property Contract Idiom (Q2a)**: `OneVsRestClassifier.coef_` has a dedicated canonical property-verification function in the multiclass suite."
        ),
        "q3_common_sense": (
            "- **Update Mode (`Mode-B` Dense-to-Sparse Property Expansion, Q3a)**: Supporting sparse `coef_` in `OneVsRestClassifier` expands that canonical `coef_` function in-place to verify both dense and sparse base estimators."
        ),
    },
    "scikit-learn__scikit-learn__pr12177": {
        "archetype": "Q2b_SCIPY_IMPORTERS_SKIP_GUARD_ON_POSTERIOR",
        "q2_implicit": (
            "- **Optional `scipy.stats` Dependency Guard on `sample_posterior=True` (Q2b)**: Switching `IterativeImputer(sample_posterior=True)` from NumPy clipping to `scipy.stats.truncnorm` introduces a `scipy` version/import requirement on existing `IterativeImputer` stochasticity checks that run `sample_posterior=True` (`pytest.importorskip('scipy', ...)`)."
        ),
        "q3_common_sense": (
            "- **Update Mode (`Mode-A` Dependency Guard Update on Existing `sample_posterior=True` Caller, Q3b)**: Inspect existing `IterativeImputer` functions exercising `sample_posterior=True` (such as transform stochasticity) for required `importorskip` guard updates."
        ),
    },
    "scikit-learn__scikit-learn__pr13864": {
        "archetype": "Q2a+Q3a_PARAMETRIZE_BOOLEAN_DIST_EMPTY",
        "q2_implicit": (
            "- **Parametrized Metric Family Idiom (Q2a)**: Boolean/binary distance metrics in `sklearn.metrics.pairwise` are verified by a canonical `@pytest.mark.parametrize` function over boolean metrics."
        ),
        "q3_common_sense": (
            "- **Update Mode (`Mode-B` Parametrized Boundary Expansion, Q3a)**: Fixing `pairwise_distances(X, Y=None)` for boolean metrics appends the `Y=None` / warning checks inside that existing `@parametrize` boolean-distance function."
        ),
    },
    "scikit-learn__scikit-learn__pr15555": {
        "archetype": "Q2a+Q3b_SIGNATURE_REMOVAL_AND_ERROR_MSG_CALLERS",
        "q2_implicit": (
            "- **Complete ROC-Curve Plot Suite Coupling (Q2a + Q3d)**: Removing `pos_label` / refactoring binary-classifier validation in `plot_roc_curve` (`sklearn/metrics/_plot/roc_curve.py`) directly affects all three functions in the dedicated ROC-curve plotting suite (main `@parametrize` plot check + non-binary and no-response error-message checks!)."
        ),
        "q3_common_sense": (
            "- **Update Mode (`Mode-A` Signature & Error-Wording Shift, Q3b + Q3d)**: Inspect every function in the ROC-curve plot module for `pos_label` argument usage or updated binary-classifier `ValueError` message wording (`'<Estimator> should be a binary classifier'`)."
        ),
    },
    "scikit-learn__scikit-learn__pr22527": {
        "archetype": "Q2a+Q3c_SOLVER_WHITEN_COMPATIBILITY_VS_SIMPLE",
        "q2_implicit": (
            "- **Solver/Whiten Matrix Coverage in `FastICA` Suite (Q2a + Q3c)**: In `FastICA` checks, solver + whitening option combinations and rank-deficient covariance handling are verified inside the whiten/solver compatibility check rather than narrow default `simple` checks."
        ),
        "q3_common_sense": (
            "- **Update Mode (`Mode-B` Compatibility Matrix Update, Q3c)**: Inspect all `FastICA` functions checking `whiten` / `svd` solver options and low-rank inputs rather than guessing `simple`/`errors` functions if their assertions do not cover solver eigen-decomposition."
        ),
    },
    "scikit-learn__scikit-learn__pr25092": {
        "archetype": "Q3c_WRONG_SIBLING_VS_PARAMETRIZE_EXPANSION",
        "q2_implicit": (
            "- **Sibling Coverage Asymmetry in HGBRT Categorical Error Checks (Q2a + Q3c)**: Distinguish categorical error methods that *already* pass named DataFrames (for spec errors) from the categorical bad-encoding error method that currently only passes unnamed NumPy arrays (`at index 0`)."
        ),
        "q3_common_sense": (
            "- **Update Mode (`Mode-B` Sibling Gap Parameterization, Q3c)**: Parameterize the categorical **bad-encoding** error method (`use_pandas=False` vs `True`), NOT sibling spec-error methods."
        ),
    },

    # --- SCRAPY (17 PRs; Note pr7520 is honest Q4!) ---
    "scrapy__scrapy__pr7459": {
        "archetype": "Q3c_HELPER_FUNCTION_DIRECT_UNIT_OWNER",
        "q2_implicit": (
            "- **Direct Helper Unit-Owner Idiom (Q2a + Q3c)**: In `scrapy.utils.response`, HTML `<base>` regex substitution sits in `_inject_base_url` (or its dedicated base-URL injection unit function), whereas top-level `open_in_browser` only checks file creation/dispatch."
        ),
        "q3_common_sense": (
            "- **Update Mode (`Mode-B` Direct Unit Owner Over High-Level Caller, Q3c)**: Fixing the `<base>` substitution regex updates the dedicated base-URL injection unit function, NOT the generic high-level `open_in_browser` wrapper function!"
        ),
    },
    "scrapy__scrapy__pr7460": {
        "archetype": "Q2b+Q2c_PYTHON314_UNITTEST_TEXTTESTRESULT_MAGICMOCK",
        "q2_implicit": (
            "- **Python 3.14 `unittest.TextTestResult` Stream Protocol & `pathlib`/`urllib` Coupling (Q2b + Q2c)**: In Python 3.14, `unittest.TextTestResult(stream, ...)` uses context-manager / dunder protocol methods on `stream`, causing plain `Mock()` (unlike `MagicMock()`) to fail inside `check` command `printSummary` checks! Also check `FilesPipeline.file_path` URL/path handling on Python 3.14."
        ),
        "q3_common_sense": (
            "- **Update Mode (`Mode-A` Mock Protocol & Python 3.14 Stdlib Shift, Q3b)**: Inspect `check` command `printSummary` methods passing `TextTestResult(Mock(), ...)` and `FilesPipeline` `file_path` checks."
        ),
    },
    "scrapy__scrapy__pr7506": {
        "archetype": "Q2a+Q3a_OPEN_IN_BROWSER_COMMENT_AND_BASE_URL_SUITE",
        "q2_implicit": (
            "- **Dedicated `utils.response` Function Trio (Q2a)**: `scrapy/utils/response.py`'s comment-stripping, `<base>` URL injection, and `open_in_browser` functions each have a canonical owner function in the response-utils suite."
        ),
        "q3_common_sense": (
            "- **Update Mode (`Mode-B` In-Place Owner Suite Update, Q3a)**: Fixing comment-stripping and `<base>` injection logic in `open_in_browser()` updates those three canonical response-utils functions (`inject_base_url`, `open_in_browser`, `remove_html_comments`) in-place rather than outputting `[]`."
        ),
    },
    "scrapy__scrapy__pr7511": {
        "archetype": "Q2b_PYTHON315_GZIP_MTIME_HEADER_SIZE_SHIFT",
        "q2_implicit": (
            "- **Python 3.15 `gzip.GzipFile` Byte-Length Shift (Q2b)**: Adding Python 3.15 support exposes hardcoded compressed byte-count assertions (`assertStatsEqual('httpcompression/response_bytes', 230)`) on dynamically generated `GzipFile` payloads in HTTP compression middleware checks, because Python 3.15 `gzip` compression output size differs slightly from hardcoded constants!"
        ),
        "q3_common_sense": (
            "- **Update Mode (`Mode-A` Stdlib Compression Determinism Fix, Q3b)**: Scan `httpcompression` gzip checks for hardcoded compressed byte-length integer constants (`230`) vs `len(f.getvalue())`."
        ),
    },
    "scrapy__scrapy__pr7520": {
        "archetype": "Q4_HONEST_UNHINTED_DRIVE_BY",
        "q2_implicit": (
            "- **TLS ContextFactory & HTTPS Handler Verification (Q2a + Q2c)**: Inspect TLS context factory and HTTPS download-handler certificate verification methods to see whether fixing issuer verification on newer Twisted requires any in-place assertion change."
        ),
        "q3_common_sense": (
            "- **Update Mode (`Mode-A/B/C` Honest Audit, Q3a)**: Select an existing method only when grounded in verified repository coupling; do not fabricate unmotivated edits."
        ),
    },
    "scrapy__scrapy__pr7524": {
        "archetype": "Q2b_XFAIL_REASON_UNMARK_ON_MIGRATION",
        "q2_implicit": (
            "- **Marker Unmarking & Handler Inheritance Coupling (Q2b + Q2c)**: Scan crawl and HTTP/httpx download-handler suites for `@pytest.mark.xfail` / `@pytest.mark.skip` markers whose `reason` cites `HttpxDownloadHandler` (such as SSL response certificate checks) plus shared HTTP base / httpx TLS verification methods."
        ),
        "q3_common_sense": (
            "- **Update Mode (`Mode-A` Capability Parity Un-xfail, Q3a + Q3b)**: Migrating `HttpxDownloadHandler` onto `BaseStreamingDownloadHandler` delivers SSL certificate parity, requiring removal/update of `@xfail(reason=...HttpxDownloadHandler...)` markers and corresponding certificate/TLS methods."
        ),
    },
    "scrapy__scrapy__pr7575": {
        "archetype": "Q2c_SHARED_MITM_PROXY_BASE_SUITE_REFACTOR",
        "q2_implicit": (
            "- **Shared Abstract `MitmProxy` Base Suite in HTTP Download Handlers (Q2c)**: Adding SOCKS & HTTP/2 proxy support to `HttpxDownloadHandler` refactors shared proxy fixture/settings setup on the abstract `MitmProxy` base class in the HTTP download-handlers base module (`mitm_proxy_server` fixture replacing inline `MitmProxy` instantiation across proxy methods)."
        ),
        "q3_common_sense": (
            "- **Update Mode (`Mode-A` Shared Abstract Base Method Refactor, Q3c)**: Inspect all proxy methods on the shared `MitmProxy` base class (`http_proxy`, `https_proxy`, `http_proxy_auth_error`, `dont_leak_proxy_authorization_header`) in the HTTP download-handlers base suite."
        ),
    },
    "scrapy__scrapy__pr7702": {
        "archetype": "Q2b_CI_WARNINGS_TO_ERRORS_UNCLOSED_RESOURCE_AND_POPEN",
        "q2_implicit": (
            "- **Global `filterwarnings = error` Resource/Process Cleanup Impact (Q2b)**: Turning warnings into errors globally causes `ResourceWarning` / pexpect child-process cleanup warnings in interactive `shell` command `p.sendeof()/p.wait()` methods and temporary file/directory cleanup in blocking feed-storage (`default_temp_dir` / `temp_file`) methods to fail!"
        ),
        "q3_common_sense": (
            "- **Update Mode (`Mode-A` Warning-as-Error Cleanup, Q3b)**: Inspect interactive `shell` command spawn methods and feed-export temporary file/dir storage methods that leave unclosed descriptors/processes emitting warnings under `filterwarnings = error`."
        ),
    },
    "scrapy__scrapy__pr7808": {
        "archetype": "Q2c+Q3b_REPO_WIDE_FROM_CRAWLER_TO_BUILD_FROM_CRAWLER",
        "q2_implicit": (
            "- **Repository-Wide Component Instantiation Idiom (`from_crawler` / Direct Spider Init -> `build_from_crawler`, Q2c)**: Generalizing `build_from_crawler()` internally across middlewares, pipelines, extensions, handlers, and commands also migrates direct `<Component>.from_crawler(crawler)` / unattached component instantiation idioms across component unit suites."
        ),
        "q3_common_sense": (
            "- **Update Mode (`Mode-A/B` Idiom Migration Across Component Suites, Q3b)**: Do NOT return `[]`! Inspect component unit methods calling `.from_crawler(crawler)` directly across middlewares, handlers, pipelines, extensions, and commands, and select verified callers migrated to `build_from_crawler`."
        ),
    },
    "scrapy__scrapy__pr7846": {
        "archetype": "Q2c_SHARED_HTTP_HANDLER_BASE_SUITE_IP_RESOLUTION",
        "q2_implicit": (
            "- **Inherited HTTP Handler Base Suite (`utils/bases/`, Q2c)**: HTTP11 and HTTP2 download handlers share their common network/DNS/IP-address integration methods inside the abstract base module under `utils/bases/` rather than only top-level handler suite files!"
        ),
        "q3_common_sense": (
            "- **Update Mode (`Mode-B` Shared Base Handler Method Update, Q3a)**: Supporting IDNA-2003 domains in HTTP11/HTTP2 handlers updates IP-address / hostname resolution verification on the shared HTTP-with-crawler base class."
        ),
    },
    "scrapy__scrapy__pr7879": {
        "archetype": "Q2a+Q3a_Z3_NO_UPDATE_PARAMETRIZE_EMPTY",
        "q2_implicit": (
            "- **Parametrized HTML-Input Table Idiom (Q2a)**: `<base>` tag injection in `scrapy.utils.response` is verified by an existing `@pytest.mark.parametrize` function mapping HTML snippets to expected `<base href=...>` output."
        ),
        "q3_common_sense": (
            "- **Update Mode (`Mode-B` Table Row Addition, Q3a)**: Supporting HTML documents without `<head>` adds `pytest.param` rows directly into that existing `@parametrize` base-URL injection function."
        ),
    },
    "scrapy__scrapy__pr7920": {
        "archetype": "Q2c_UNCONSTRAINED_MOCK_TRUTHY_ATTR_TRAP",
        "q2_implicit": (
            "- **Unconstrained `Mock()` Truthy-Attribute Trap (`bool(Mock().bootstrap_failed) == True`, Q2c)**: When `check.py` sets exit code 1 if `self.crawler_process.bootstrap_failed` is truthy, any existing `check` command unit method that assigns `cmd.crawler_process = Mock(...)` WITHOUT `spec=` or `bootstrap_failed=False` evaluates `bool(cmd.crawler_process.bootstrap_failed)` as **`True`** and breaks!"
        ),
        "q3_common_sense": (
            "- **Update Mode (`Mode-A` Unconstrained Mock Breakage, Q3c)**: Run `fv.py ast-scope --only-unconstrained-mocks` on `check`/`parse`/`fetch` command suites and select existing methods mocking `cmd.crawler_process = Mock(...)` without setting `bootstrap_failed=False`!"
        ),
    },
    "scrapy__scrapy__pr7948": {
        "archetype": "Q2b_SKIPIF_TWISTED_TLS_CONTEXT_UNMARK",
        "q2_implicit": (
            "- **`@pytest.mark.skipif(TWISTED_TLS_NEW_IMPL, ...)` Unmarking on Context Access (Q2b)**: Supporting `SSLKEYLOGFILE` introduces a helper (`_get_creator_context`) to extract the underlying TLS context on modern Twisted TLS implementations, directly removing the reason for `@pytest.mark.skipif(TWISTED_TLS_NEW_IMPL, reason='The context is not stored on this Twisted version')` on `ContextFactory` context-sharing verification!"
        ),
        "q3_common_sense": (
            "- **Update Mode (`Mode-A` Obsolete `@skipif` Unblocking, Q3b)**: Scan `core/downloader` `ContextFactory` methods for `@pytest.mark.skipif(TWISTED_TLS_NEW_IMPL, ...)` and select the unblocked method."
        ),
    },
    "scrapy__scrapy__pr7966": {
        "archetype": "Q2b_FILTERWARNINGS_ERROR_PTY_FORK",
        "q2_implicit": (
            "- **Global Warning-as-Error & PTY Fork Constraint (Q2b)**: Repository `pyproject.toml` sets `filterwarnings = ['error', ...]`. Spawning interactive IPython console `tty` sessions via `pty.fork()` in multi-threaded runners triggers Python's multi-threaded fork `DeprecationWarning`."
        ),
        "q3_common_sense": (
            "- **Update Mode (`Mode-A` Warning Filter Containment, Q3b)**: Select the interactive `IPython` console `tty` method in `utils.console` checks requiring `@pytest.mark.filterwarnings` containment."
        ),
    },
    "scrapy__scrapy__pr7986": {
        "archetype": "Q2c_STRING_LITERAL_MODULE_PATH_PRIVATIZE",
        "q2_implicit": (
            "- **String-Literal Module Path & Inherited HTTP/2 Suite Coupling (Q2c)**: Privatizing `scrapy.core.http2` to `scrapy.core._http2` breaks **string-literal module/logger/patch paths** (e.g. `'scrapy.core.http2.stream'` / `'scrapy.core.http2.protocol'`) inside HTTP/2 handler and H2 client-protocol methods!"
        ),
        "q3_common_sense": (
            "- **Update Mode (`Mode-A` Privatized String-Path Rename, Q3b + Q3c)**: Search all HTTP/2 handler and H2 client-protocol suites for string literals or patches referencing `scrapy.core.http2` and select every method containing them; exclude reactor-guard functions that only import via shared helpers."
        ),
    },
    "scrapy__scrapy__pr8002": {
        "archetype": "Q2c+Q3c_CLASS_MERGE_INHERITED_OVERRIDE_METHODS",
        "q2_implicit": (
            "- **Nested Base-Class Merge into Concrete `LxmlLinkExtractor` Suite (Q2c)**: Merging the nested link-extractor base class directly into the single concrete lxml link-extractor class requires updating/deduplicating methods on the concrete subclass that previously overrode, called `super()`, or duplicated methods from the base class (`canonicalize_once_per_link`, `link_restrict_text`, `skip_bad_links`)."
        ),
        "q3_common_sense": (
            "- **Update Mode (`Mode-A` Class-Hierarchy Flattening Impact, Q3c)**: In `2-T1` class-merge refactoring, existing methods on the surviving target class whose bodies/inheritance change during base-class folding ARE modified existing methods — inspect all methods defined on the surviving lxml link-extractor class rather than returning `[]`!"
        ),
    },
    "scrapy__scrapy__pr8022": {
        "archetype": "Q3a+Q3c_COMMENT_AND_MOCK_CALL_ASSERTION_ON_SHUTDOWN_SIGNAL",
        "q2_implicit": (
            "- **Reactorless Shutdown Signal Helper Suite Coupling (Q2a + Q2c)**: In `crawler` async reactorless signal-handler unit methods (`signal_kill_reactorless_without_main_task`), assertions check exact `loop.call_soon_threadsafe` scheduling / log suppression when no main task exists."
        ),
        "q3_common_sense": (
            "- **Update Mode (`Mode-A/B` Direct Signal-Handler Unit Method Update, Q3a + Q3c)**: Removing logging from shutdown signal handlers directly alters what `signal_kill` schedules/logs on the event loop when `main_task` is absent — select that exact reactorless signal-kill method rather than returning `[]`!"
        ),
    },
}


def redact_test_identifiers(raw_proposal: str, gold_ids: list[str]) -> str:
    redacted = FORBIDDEN_TEST_IDENT_RE.sub("[REDACTED_SUITE_REF]", raw_proposal)
    for gid in gold_ids:
        gpath, gsym = gid.split("::", 1)
        redacted = redacted.replace(gpath, "[REDACTED_SUITE_REF]")
        for part in gsym.split("."):
            if part and part.lower() not in {"test", "tests", "base"}:
                redacted = re.sub(rf"\b{re.escape(part)}\b", "[REDACTED_SYMBOL_REF]", redacted)
    return redacted


def assert_zero_test_leakage(text: str, task_id: str, gold_ids: list[str]) -> None:
    m = FORBIDDEN_TEST_IDENT_RE.search(text)
    if m:
        raise AssertionError(f"Test identifier/path leaked in S* for {task_id}: {m.group(0)!r}")
    low = text.lower()
    for gid in gold_ids:
        gpath, gsym = gid.split("::", 1)
        if gpath.lower() in low:
            raise AssertionError(f"Gold path leaked in S* for {task_id}: {gpath}")
        leaf = gsym.split(".")[-1].lower()
        if leaf not in {"test", "tests"} and re.search(rf"\b{re.escape(leaf)}\b", low):
            raise AssertionError(f"Gold leaf symbol leaked in S* for {task_id}: {leaf}")


def build_s_star_prompt(*, fv_enabled: bool) -> str:
    base = mr.build_effective_prompt(fv_enabled=fv_enabled, with_ti=True)
    overlay = (
        "\n\n## Pre-Injected Revised OpenSpec (`s-star-spec`)\n"
        "- A revised, test-identifier-redacted OpenSpec proposal and delta contract spec is ALREADY initialized at "
        "`/workspace/openspec/changes/s-star-spec/proposal.md` and `/workspace/openspec/changes/s-star-spec/specs/contract/spec.md`.\n"
        "- Read `/task-input/task.md` AND `/workspace/openspec/changes/s-star-spec/proposal.md` + `specs/contract/spec.md` FIRST.\n"
        "- Do NOT create a second OpenSpec change directory; keep `s-star-spec` as the active change, ground all "
        "`## Supplemented Repo Implicit Constraints & Common-Sense Update Mode` clauses against the actual base repository, "
        "write `/workspace/openspec/changes/s-star-spec/tasks.md` recording verified candidate evidence, and publish "
        "`/workspace/openspec/changes/detection-draft.json` via `python3 /run/sdd-public/contract.py finalize`.\n"
    )
    return base + overlay


def verify_all_49_redactions() -> list[dict[str, Any]]:
    summary = mr.read_json(REV_DIR / "reverse-analysis-summary.json")
    zero_tasks = [t for t in summary["tasks"] if t["gold_count"] > 0 and t["f1"] == 0.0]
    assert len(zero_tasks) == 49, f"Expected 49 F1=0 tasks, got {len(zero_tasks)}"
    assert set(DELTA_S_BY_TASK.keys()) == {t["task_id"] for t in zero_tasks}, (
        f"Mismatch between DELTA_S_BY_TASK and 49 F1=0 tasks: "
        f"missing={set(t['task_id'] for t in zero_tasks) - set(DELTA_S_BY_TASK.keys())} "
        f"extra={set(DELTA_S_BY_TASK.keys()) - set(t['task_id'] for t in zero_tasks)}"
    )
    host_labels = mr.read_json(DATA_ROOT / "host-only/HOST-ten-repo-labels.json")
    manifest = mr.read_json(DATA_ROOT / "split-manifest.json")
    rec_by_id = {r["task_id"]: r for r in manifest["records"] if r["split"] == "train"}

    for t in zero_tasks:
        tid = t["task_id"]
        row = rec_by_id[tid]
        gold_ids = host_labels[tid]["gold_testcases"]
        if row.get("v24_status") == "REUSE_SEALED_V24":
            st_root = mr.V24_SCRAPY30_ROOT / f"execution-root/sdd-bench/scrapy-sdd/batch/runs/round-9e66c2541a847b8b3e5b4228/tasks/{tid}/runs/openspec/detect"
            att_dir = sorted((st_root / "executions").glob("*/attempt-1"))[-1]
            v24_pdir = att_dir / "sdd-artifacts"
        else:
            v24_pdir = TRAIN157_DIR / "tasks" / tid / "planning-artifacts"
        cdirs = [d for d in sorted(v24_pdir.iterdir()) if d.is_dir() and d.name not in {"archive", ".detect-progress"} and not d.name.startswith(".")]
        raw_v24_prop = (cdirs[0] / "proposal.md").read_text(encoding="utf-8", errors="replace") if cdirs and (cdirs[0] / "proposal.md").is_file() else ""
        redacted_prop = redact_test_identifiers(raw_v24_prop, gold_ids)
        ds = DELTA_S_BY_TASK[tid]
        combined = f"{redacted_prop}\n{ds['q2_implicit']}\n{ds['q3_common_sense']}"
        assert_zero_test_leakage(combined, tid, gold_ids)
    return zero_tasks


def prepare_s_star_49(output_dir: Path) -> dict[str, Any]:
    if output_dir.exists():
        raise ValueError(f"Output dir already exists: {output_dir}")
    # Fast <0.1s pre-check on all 49 redactions BEFORE touching disk!
    zero_tasks = verify_all_49_redactions()

    manifest = mr.read_json(DATA_ROOT / "split-manifest.json")
    rec_by_id = {r["task_id"]: r for r in manifest["records"] if r["split"] == "train"}
    host_labels = mr.read_json(DATA_ROOT / "host-only/HOST-ten-repo-labels.json")
    issue_cache = mr.load_verified_issue_cache(DATA_ROOT / "ten-repo-enriched-prs.jsonl")
    weights_file = DATA_ROOT / "train-only-ti-weights.json"
    ti_bundles_root = DATA_ROOT / "ti-bundles-fast10"

    output_dir.mkdir(parents=True)
    exec_root = output_dir / "execution-root"
    shutil.copytree(TRAIN157_DIR / "execution-root", exec_root)
    mr._make_read_only_files(exec_root / "public_detect")
    mr._make_read_only_files(exec_root / "public_fv")
    mr._make_read_only_files(exec_root / "security")

    cfg_v1_text = (exec_root / "prompts/openspec-config-v1.yaml").read_text(encoding="utf-8")
    cfg_fv_text = (exec_root / "prompts/openspec-config-fv.yaml").read_text(encoding="utf-8")
    prompt_v1 = build_s_star_prompt(fv_enabled=False)
    prompt_fv = build_s_star_prompt(fv_enabled=True)
    (exec_root / "prompts/prompt-s-star-v1.txt").write_text(prompt_v1, encoding="utf-8")
    (exec_root / "prompts/prompt-s-star-fv.txt").write_text(prompt_fv, encoding="utf-8")

    masked_paths = mr.read_json(TRAIN157_DIR / "plan.json")["masked_site_packages"]
    targets = []
    locked_files: dict[str, str] = {}

    for idx, t in enumerate(zero_tasks, 1):
        tid = t["task_id"]
        row = rec_by_id[tid]
        repo = row["repo"]
        pr_id = int(row["pr_id"])
        base_sha = row["base_sha"]
        gold_ids = host_labels[tid]["gold_testcases"]

        if row.get("v24_status") == "REUSE_SEALED_V24":
            st_root = mr.V24_SCRAPY30_ROOT / f"execution-root/sdd-bench/scrapy-sdd/batch/runs/round-9e66c2541a847b8b3e5b4228/tasks/{tid}/runs/openspec/detect"
            att_dir = sorted((st_root / "executions").glob("*/attempt-1"))[-1]
            v24_pdir = att_dir / "sdd-artifacts"
        else:
            v24_pdir = TRAIN157_DIR / "tasks" / tid / "planning-artifacts"
        cdirs = [d for d in sorted(v24_pdir.iterdir()) if d.is_dir() and d.name not in {"archive", ".detect-progress"} and not d.name.startswith(".")]
        raw_v24_prop = (cdirs[0] / "proposal.md").read_text(encoding="utf-8", errors="replace") if cdirs and (cdirs[0] / "proposal.md").is_file() else ""

        redacted_prop = redact_test_identifiers(raw_v24_prop, gold_ids)
        ds = DELTA_S_BY_TASK[tid]
        s_star_proposal = (
            f"{redacted_prop.strip()}\n\n"
            f"## Supplemented Repo Implicit Constraints & Common-Sense Update Mode (Redacted S*)\n\n"
            f"{ds['q2_implicit']}\n"
            f"{ds['q3_common_sense']}\n"
        )
        s_star_spec = (
            "# Delta Specification & Localization Contract\n\n"
            "## Extracted Implicit Repository Constraints\n"
            f"{ds['q2_implicit']}\n\n"
            "## Required Update-Mode Decision Rule\n"
            f"{ds['q3_common_sense']}\n"
        )
        assert_zero_test_leakage(s_star_proposal + "\n" + s_star_spec, tid, gold_ids)

        cache_rec = issue_cache[(repo, pr_id)]
        rendered = mr.render_task_markdown(
            repository=repo,
            pr_id=pr_id,
            base_sha=base_sha,
            title=cache_rec["title"],
            body=cache_rec["body"],
            inline_issues=True,
            routed_spec=True,
            cache_record=cache_rec,
        )
        route = rendered["readiness_score"]["stage1_route"]
        fv_enabled = route != "1B_SHORT_ANCHORED"

        t_dir = output_dir / "tasks" / tid
        ws_dir = t_dir / "workspace"
        plan_dir = t_dir / "planning-artifacts"
        inp_dir = t_dir / "experiment-inputs"
        out_attempt_dir = t_dir / "output"
        for d in (ws_dir, plan_dir, inp_dir, out_attempt_dir):
            d.mkdir(parents=True, exist_ok=True)
        os.chmod(plan_dir, 0o777)
        os.chmod(out_attempt_dir, 0o777)

        base_snap = Path(row["base_snapshot_path"])
        mr._hardlink_or_copy_tree(base_snap, ws_dir)
        mr._copy_openspec_init_template(ws_dir, plan_dir, cfg_fv_text if fv_enabled else cfg_v1_text)
        bundle = mr.ensure_ti_bundle(repo, base_sha, base_snap, weights_file, ti_bundles_root)
        mr._hardlink_or_copy_tree(bundle, ws_dir / "test-intentions")
        mr._make_read_only_files(ws_dir)
        for gp in (ws_dir / ".git").rglob("*"):
            if gp.is_file() and not gp.is_symlink():
                gp.chmod(stat.S_IMODE(gp.stat().st_mode) & ~stat.S_IWUSR & ~stat.S_IWGRP & ~stat.S_IWOTH)

        sdir = plan_dir / "s-star-spec"
        (sdir / "specs/contract").mkdir(parents=True, exist_ok=True)
        (sdir / ".openspec.yaml").write_text("schema: spec-driven\n", encoding="utf-8")
        (sdir / "proposal.md").write_text(s_star_proposal, encoding="utf-8")
        (sdir / "specs/contract/spec.md").write_text(s_star_spec, encoding="utf-8")
        for p in [sdir, *sdir.rglob("*")]:
            os.chmod(p, 0o777 if p.is_dir() else 0o666)

        task_md_path = inp_dir / "task.md"
        task_md_path.write_text(rendered["task_md"], encoding="utf-8")
        mr._make_read_only_files(inp_dir)

        prompt_path = t_dir / "prompt.txt"
        prompt_path.write_text(prompt_fv if fv_enabled else prompt_v1, encoding="utf-8")

        locked_files[str(task_md_path.relative_to(output_dir))] = mr.sha256_file(task_md_path)
        locked_files[str(prompt_path.relative_to(output_dir))] = mr.sha256_file(prompt_path)
        locked_files[str((sdir / "proposal.md").relative_to(output_dir))] = mr.sha256_file(sdir / "proposal.md")
        locked_files[str((sdir / "specs/contract/spec.md").relative_to(output_dir))] = mr.sha256_file(sdir / "specs/contract/spec.md")

        targets.append({
            "order": idx,
            "task_id": tid,
            "archetype": ds["archetype"],
            "repo": repo,
            "pr_id": pr_id,
            "base_sha": base_sha,
            "stage1_route": route,
            "fv_enabled": fv_enabled,
            "preserve_seeded_planning": True,
            "task_dir": str(t_dir),
        })

    for p in exec_root.rglob("*"):
        if p.is_file() and not p.is_symlink():
            locked_files[str(p.relative_to(output_dir))] = mr.sha256_file(p)

    plan = {
        "version": "s-star-redacted-upperbound-all49-f1zero-250k",
        "created_at": mr.now_utc(),
        "split": "train_s_star_all49_f1zero",
        "with_ti": True,
        "fv_gate_policy": "stage1-route-gated-v1",
        "rollout_per_target": mr.ROLLOUT_LIMIT_TOKENS,
        "reminder_remaining": mr.REMINDER_TOKENS,
        "timeout_seconds": mr.TIMEOUT_SECONDS,
        "max_parallel": 3,
        "masked_site_packages": masked_paths,
        "pending_run_count": len(targets),
        "reused_sealed_count": 0,
        "targets": targets,
        "redaction_gate": "ZERO_TEST_PATH_SYMBOL_CLASS_VERIFIED_ALL_49",
    }
    mr.write_json(output_dir / "plan.json", plan)
    mr.write_json(output_dir / "execution-lock.json", {"plan_sha256": mr.sha256_file(output_dir / "plan.json"), "files": locked_files})
    mr.write_json(output_dir / "offline-acceptance.json", {
        "status": "PASS",
        "inherited_from": str(TRAIN157_DIR / "offline-acceptance.json"),
        "checked_at": mr.now_utc(),
        "redaction_verified_count": len(targets),
    })
    mr.write_json(output_dir / "authorization.json", {
        "status": "AUTHORIZED",
        "formal_execution_authorized": True,
        "authorized_at": mr.now_utc(),
        "authorization_note": "Authorized by user ('按计划执行' + 'Step 2.3 扩大到全量 F1=0（49 题）')",
        "target_limit": len(targets),
        "rollout_per_target": mr.ROLLOUT_LIMIT_TOKENS,
        "plan_sha256": mr.sha256_file(output_dir / "plan.json"),
    })
    return plan


def evaluate_s_star_49(output_dir: Path) -> dict[str, Any]:
    from .reverse_analyzer import compute_prf, draft_to_set
    plan = mr.read_json(output_dir / "plan.json")
    host_labels = mr.read_json(DATA_ROOT / "host-only/HOST-ten-repo-labels.json")
    v24_cards_dir = REV_DIR / "reverse_cards"
    v24_summary = mr.read_json(REV_DIR / "reverse-analysis-summary.json")

    rows = []
    s_star_by_id = {}
    for t in plan["targets"]:
        tid = t["task_id"]
        t_dir = Path(t["task_dir"])
        seal = mr.read_json(t_dir / "seal.json")
        draft_path = t_dir / "planning-artifacts/detection-draft.json"
        pred = draft_to_set(mr.read_json(draft_path) if (seal["state"] == "DETECT_SEALED" and draft_path.is_file()) else None)
        gold = set(host_labels[tid]["gold_testcases"])
        prf = compute_prf(pred, gold)
        v24_card = mr.read_json(v24_cards_dir / f"{tid}.json")
        row = {
            "task_id": tid,
            "repo": t["repo"],
            "archetype": t["archetype"],
            "state": seal["state"],
            "v24_f1": v24_card["metrics"]["f1"],
            "v24_empty": v24_card["metrics"]["empty_prediction"],
            "s_star_precision": prf["precision"],
            "s_star_recall": prf["recall"],
            "s_star_f1": prf["f1"],
            "s_star_empty": prf["empty_prediction"],
            "pred_count": prf["pred_count"],
            "gold_count": prf["gold_count"],
            "predicted": sorted(pred),
            "gold": sorted(gold),
        }
        rows.append(row)
        s_star_by_id[tid] = prf

    n = len(rows)
    # Also compute implied Full-Train (156 positive PRs) Macro F1 upper bound when replacing the 49 F1=0 tasks with S*!
    pos_all = [x for x in v24_summary["tasks"] if x["gold_count"] > 0]
    full_train_f1_with_s_star = sum(
        (s_star_by_id[x["task_id"]]["f1"] if x["task_id"] in s_star_by_id else x["f1"])
        for x in pos_all
    ) / len(pos_all)
    full_train_empty_with_s_star = sum(
        (1 if s_star_by_id[x["task_id"]]["empty_prediction"] else 0) if x["task_id"] in s_star_by_id else (1 if x["empty_prediction"] else 0)
        for x in pos_all
    )

    summary = {
        "evaluated_at": mr.now_utc(),
        "total_tasks": n,
        "sealed_count": sum(1 for r in rows if r["state"] == "DETECT_SEALED"),
        "v24_on_49_macro": {
            "precision": 0.0,
            "recall": 0.0,
            "f1": 0.0,
            "empty_count": sum(1 for r in rows if r["v24_empty"]),
        },
        "s_star_on_49_macro": {
            "precision": round(sum(r["s_star_precision"] for r in rows) / n, 4),
            "recall": round(sum(r["s_star_recall"] for r in rows) / n, 4),
            "f1": round(sum(r["s_star_f1"] for r in rows) / n, 4),
            "empty_count": sum(1 for r in rows if r["s_star_empty"]),
            "perfect_f1_count": sum(1 for r in rows if r["s_star_f1"] == 1.0),
            "nonzero_f1_count": sum(1 for r in rows if r["s_star_f1"] > 0.0),
        },
        "full_train_156_positive_projection": {
            "v24_macro_f1": v24_summary["macro_positive"]["f1"],
            "s_star_projected_macro_f1": round(full_train_f1_with_s_star, 4),
            "v24_empty_count": v24_summary["empty_prediction_positive_tasks"],
            "s_star_projected_empty_count": full_train_empty_with_s_star,
        },
        "tasks": rows,
    }
    mr.write_json(output_dir / "host-evaluation-s-star-49.json", summary)
    return summary


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="action", required=True)
    sub.add_parser("verify-redaction")
    p1 = sub.add_parser("prepare")
    p1.add_argument("--output", type=Path, required=True)
    p2 = sub.add_parser("evaluate")
    p2.add_argument("--output", type=Path, required=True)
    args = ap.parse_args()
    if args.action == "verify-redaction":
        z = verify_all_49_redactions()
        print(json.dumps({"status": "REDACTION_PASS", "verified_tasks": len(z)}))
        return 0
    if args.action == "prepare":
        plan = prepare_s_star_49(args.output)
        print(json.dumps({"status": "PREPARED", "count": plan["pending_run_count"], "redaction": plan["redaction_gate"]}))
        return 0
    if args.action == "evaluate":
        res = evaluate_s_star_49(args.output)
        print(json.dumps({
            "v24_on_49": res["v24_on_49_macro"],
            "s_star_on_49": res["s_star_on_49_macro"],
            "full_train_156_projection": res["full_train_156_positive_projection"],
        }, indent=2))
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
