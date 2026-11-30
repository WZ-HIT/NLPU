# Public Formal Verification Helper (`public-fv-v2`)

Repository-agnostic, read-only, offline, byte-bounded CLI helper for NLPU test-case update localization.
Designed to mount alongside `/run/sdd-public` without modifying base repositories,
running project tests, installing packages, or accessing host labels/diffs/context.

## Mount Layout (Zero Docker Image Rebuilds)

- `/run/fv-runtime` (`ro`): offline `cp311-manylinux_x86_64` `site-packages` (`z3-solver`, `mypy`)
- `/run/fv-tools` (`ro`): this directory (`fv.py`, `README.md`)
- `/tmp` (`rw` tmpfs): temporary `mypy` configs, Z3 partial-contract JSON specs, & `/tmp/fv-mypy-cache/`

## Commands

All commands accept `--max-bytes N` (`1024..12000`, default `6000`) and `--runtime PATH`
either before or after the subcommand.

1. **Container & Policy Self-Test**
   ```sh
   python3 /run/fv-tools/fv.py selftest
   ```

2. **Repository-Agnostic AST Test Discovery & Peer File Profiling (Paginated)**
   ```sh
   # Per-file AST structural & typing profile across matching globs/dirs:
   python3 /run/fv-tools/fv.py ast-scope --repository /workspace \
     --paths "tests/*spider*" --summarize-by-file [--offset N]

   # Exact test method enumeration & filtering (including unconstrained Mock() detection):
   python3 /run/fv-tools/fv.py ast-scope --repository /workspace \
     --paths "tests/test_foo.py" [--only-untyped] [--only-unconstrained-mocks] [--calls sym] [--offset N]
   ```

3. **Read-Only `mypy` Static Type-Diff (ALWAYS BATCH FILES in comma-separated `--paths`)**
   ```sh
   python3 /run/fv-tools/fv.py mypy-diff --repository /workspace \
     --paths "tests/test_a.py,tests/test_b.py" \
     [--override-module-setting check_untyped_defs=true] \
     [--mypy-arg=--disallow-untyped-defs] \
     [--section all|direct|helper|non_test] [--offset N]
   ```
   Inherits native `pyproject.toml` / `mypy.ini` / `setup.cfg` automatically; reports `owner_bases`
   and separates `direct_test_errors` from `helper_call_only_tests` (`[no-untyped-call]`).

4. **Z3 Partial-Contract Verification (Declarative `--json-spec` + Dual-Bound Gate)**
   ```sh
   python3 /run/fv-tools/fv.py z3-verify --repository /workspace \
     --json-spec /tmp/fv_spec.json [--timeout 10] [--offset N]
   ```
   Enforces both **Lower-Bound Diff Gate** (`changed_cases` must satisfy `old != new`) and
   **Upper-Bound Frame Gate** (`frame_cases` must preserve `old == new`), validates test IDs
   against `/workspace` AST, and emits `{MUST_UPDATE, NO_UPDATE, UNCERTAIN}` verdicts.
   Python builder scripts (`--spec /tmp/fv_spec.py`) remain supported for custom arithmetic/logic.
