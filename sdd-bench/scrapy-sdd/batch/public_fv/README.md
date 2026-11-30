# Public Formal Verification Helper (`public-fv-phase0-v2`)

Read-only, offline, byte-bounded CLI helper for NLPU test-case update localization.
Designed to mount alongside `/run/sdd-public` without modifying base repositories,
running project tests, installing packages, or accessing host labels/diffs/context.

## Mount Layout (Zero Docker Image Rebuilds)

- `/run/fv-runtime` (`ro`): offline `cp311-manylinux_x86_64` `site-packages` (`z3-solver`, `mypy`)
- `/run/fv-tools` (`ro`): this directory (`fv.py`, `README.md`)
- `/tmp` (`rw` tmpfs): temporary `mypy` config & persistent `/tmp/fv-mypy-cache/`

## Commands

All commands accept `--max-bytes N` (`1024..12000`, default `6000`) and `--runtime PATH`
either before or after the subcommand.

1. **Container & Policy Self-Test**
   ```sh
   python3 /run/fv-tools/fv.py selftest
   ```
   Verifies `z3` (`libz3.so`), `mypy`, writable `/tmp` cache, and confirms `SDD_AGENT_NO_TESTS=1`
   still blocks `pytest`/`unittest`.

2. **Deterministic AST Test Scope & Filter (Paginated)**
   ```sh
   python3 /run/fv-tools/fv.py ast-scope --repository /workspace \
     --from-pyproject-untyped --only-untyped [--offset N] [--max-bytes 6000]
   ```
   Supports `--paths`, `--modules`, `--calls`, `--decorator`, `--name-regex`.
   All returned `path::Class.method` IDs match `public_detect/contract.py` identity rules.

3. **Read-Only `mypy` Static Type-Diff (Section-Paginated + Warm Cache)**
   ```sh
   python3 /run/fv-tools/fv.py mypy-diff --repository /workspace \
     --flip-pyproject-untyped [--section all|direct|helper|non_test] [--offset N]
   ```
   Splits diagnostics into `direct_test_errors` (strong method-content candidates),
   `helper_call_only_tests` (pure `[no-untyped-call]` — inspect shared helpers first),
   and `non_test_errors`. Uses `/tmp/fv-mypy-cache/<hash>` so subsequent pages are fast.

4. **Z3 Behavioral Contract Verification (Pre-Fix Gate + Timeout Guard + Paginated)**
   ```sh
   python3 /run/fv-tools/fv.py z3-verify --repository /workspace \
     --spec /scratch/fv_spec.py [--timeout 10] [--offset N]
   ```
   Enforces the mandatory Pre-Fix Discrimination Gate (`old_spec != new_spec` must be SAT),
   validates every test ID against `/workspace` AST, and returns 3-way verdicts:
   `MUST_UPDATE`, `NO_UPDATE`, or `UNCERTAIN`.
