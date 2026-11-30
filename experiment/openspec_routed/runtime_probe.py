"""No-network, no-credential container probe for OpenSpec-Routed v1 (R1_pure & R2_b2_ti).

Verifies:
1. Standard public_detect probe('openspec', planning) passes.
2. Zero API credentials and zero host experiment paths are visible.
3. R1_pure has no test-intentions; R2_b2_ti has read-only frozen B2 static TI with verified weights.
4. OpenSpec 1.12.0 natively parses the overlaid /workspace/openspec/config.yaml and injects
   our two-stage routing context and per-artifact rules into `openspec instructions proposal --json`.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import uuid
from pathlib import Path


def _verify_openspec_config_live(planning: Path, routed_spec: bool) -> dict[str, object]:
    if not routed_spec:
        return {"routed_spec": False, "checked": False}
    change_name = f"probe-routed-{uuid.uuid4().hex[:8]}"
    change_dir = planning / change_name
    env = dict(os.environ, BASH_ENV="/run/sdd-public/shell-env.sh")
    try:
        new_res = subprocess.run(
            ["/bin/bash", "-lc", f"openspec new change {change_name}"],
            cwd="/workspace",
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert new_res.returncode == 0, f"openspec new change failed: {new_res.stderr}"
        inst_res = subprocess.run(
            ["/bin/bash", "-lc", f"openspec instructions proposal --change {change_name} --json"],
            cwd="/workspace",
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert inst_res.returncode == 0, f"openspec instructions failed: {inst_res.stderr}"
        payload = json.loads(inst_res.stdout)
        ctx = payload.get("context") or ""
        rules = payload.get("rules") or []
        assert "Stage 1: Requirement Completeness Route" in ctx, "Missing Stage 1 context in openspec instructions"
        assert "Stage 2: Task Evolution-Type Route" in ctx, "Missing Stage 2 context in openspec instructions"
        assert "Graded Open Evidence Check" in ctx, "Missing Graded Open Evidence Check in openspec instructions"
        assert any("Routing Decision" in r for r in rules), "Missing proposal Routing Decision rule"
        return {
            "routed_spec": True,
            "checked": True,
            "context_chars": len(ctx),
            "proposal_rule_count": len(rules),
        }
    finally:
        if change_dir.exists():
            shutil.rmtree(change_dir, ignore_errors=True)


def _verify_fv_tools_live() -> dict[str, object]:
    fv_tools = Path("/run/fv-tools")
    fv_runtime = Path("/run/fv-runtime")
    assert fv_tools.is_dir() and (fv_tools / "fv.py").is_file(), "/run/fv-tools/fv.py missing"
    assert fv_runtime.is_dir(), "/run/fv-runtime missing"
    for ro_dir in (fv_tools, fv_runtime):
        try:
            (ro_dir / "forbidden-write").write_text("bad")
        except OSError:
            pass
        else:
            raise AssertionError(f"{ro_dir} is writable")

    self_res = subprocess.run(
        ["/usr/local/bin/python3", "/run/fv-tools/fv.py", "selftest"],
        cwd="/workspace",
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert self_res.returncode == 0, f"fv selftest failed: {self_res.stdout} {self_res.stderr}"
    self_json = json.loads(self_res.stdout)
    assert self_json.get("ok") is True, self_json
    assert self_json["checks"]["z3"]["ok"] is True
    assert self_json["checks"]["mypy"]["ok"] is True
    assert self_json["checks"]["no_tests_policy"]["ok"] is True

    ast_res = subprocess.run(
        ["/usr/local/bin/python3", "/run/fv-tools/fv.py", "ast-scope", "--repository", "/workspace", "--max-bytes", "2048"],
        cwd="/workspace",
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert ast_res.returncode == 0, f"fv ast-scope failed: {ast_res.stdout} {ast_res.stderr}"
    assert len(ast_res.stdout.strip().encode("utf-8")) <= 2048
    ast_json = json.loads(ast_res.stdout)
    assert ast_json.get("ok") is True and ast_json["summary"]["scoped_tests"] > 0

    return {
        "checked": True,
        "readonly": True,
        "fv_version": self_json.get("version"),
        "z3_version": self_json["checks"]["z3"].get("version"),
        "mypy_version": self_json["checks"]["mypy"].get("version"),
        "scoped_tests": ast_json["summary"]["scoped_tests"],
    }


def inside(group: str, planning: str, routed_spec: bool, fv_tools: bool = False) -> None:
    assert group in ("R1_pure", "R2_b2_ti"), f"Unexpected group: {group}"
    sys.dont_write_bytecode = True
    sys.path.insert(0, "/run/sdd-public")
    from probe import probe

    result = probe("openspec", planning)
    assert result["pass"], result
    assert not Path("/run/secrets/deepseek-api-key").exists()
    assert not Path("/run/secrets/deepseek_api_key").exists()
    assert not Path("/data2/wangzuohit/NLPU-experiments").exists()

    openspec_check = _verify_openspec_config_live(Path(planning), routed_spec)
    result["openspec_config_probe"] = openspec_check

    if fv_tools:
        result["fv_tools_probe"] = _verify_fv_tools_live()
    else:
        assert not Path("/run/fv-tools").exists(), "fv-tools must not be mounted when disabled"
        result["fv_tools_probe"] = {"checked": False, "absent": True}

    ti_root = Path("/workspace/test-intentions")
    if group == "R1_pure":
        assert not ti_root.exists(), "R1_pure must not mount test-intentions"
        result.update(material_absent=True, reader_checks=0, weights_verified=True)
    else:
        import runpy

        assert ti_root.is_dir(), "R2_b2_ti requires test-intentions"
        sys.path.insert(0, str(ti_root))
        reader_main = runpy.run_path(str(ti_root / "read.py"))["main"]

        def call(args: list[str]) -> dict:
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = reader_main(args, root=ti_root, repository=Path("/workspace"))
            assert code == 0, out.getvalue()
            assert len(out.getvalue().encode()) <= 6000
            return json.loads(out.getvalue())

        with sqlite3.connect((ti_root / ".evidence.sqlite3").as_uri() + "?mode=ro", uri=True) as db:
            identity = db.execute("SELECT id FROM tests ORDER BY id LIMIT 1").fetchone()[0]
            assert db.execute("SELECT count(*) FROM tests WHERE intention!='null'").fetchone()[0] == 0
            statuses = {json.loads(c)["status"] for (c,) in db.execute("SELECT card FROM tests")}
            assert statuses == {"STATIC_ONLY"}

        import search_view

        expected = json.loads((ti_root / "field-contract.json").read_text())["weights"]
        assert search_view.WEIGHTS == expected
        assert expected["path"] == 0 and not (ti_root / ".dynamic.sqlite3").exists()
        returned = call(["search", "--query", identity])
        assert returned["items"] and returned["items"][0]["id"] == identity
        assert call(["show", identity])["items"]
        assert call(["source", identity])["items"]
        assert not (ti_root / "__pycache__").exists()
        try:
            (ti_root / "forbidden-write").write_text("bad")
        except OSError:
            pass
        else:
            raise AssertionError("test-intentions bundle is writable")
        result.update(material_group="B", reader_checks=3, readonly=True, weights_verified=True)

    result.update(group=group, network="none", model_credentials=False, model_requests=0)
    print(json.dumps(result))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--inside", action="store_true", required=True)
    parser.add_argument("--group", required=True, choices=["R1_pure", "R2_b2_ti"])
    parser.add_argument("--planning", required=True)
    parser.add_argument("--routed-spec", action="store_true")
    parser.add_argument("--fv-tools", action="store_true")
    args = parser.parse_args()
    inside(args.group, args.planning, args.routed_spec, fv_tools=args.fv_tools)


if __name__ == "__main__":
    main()
