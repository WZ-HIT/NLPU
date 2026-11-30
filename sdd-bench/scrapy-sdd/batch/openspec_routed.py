"""Opt-in OpenSpec-Routed v1 integration for scaffold, gold_audit, rounds, and stages.

When an experiment config does not declare `openspec_routed`, none of these hooks
activate and all baseline methods remain byte-for-byte unchanged.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from .core import BatchError, sha256_file

VERSION = "openspec-routed-v1"
VERSION_V2_FV = "openspec-routed-v2-fv"
SUPPORTED_VERSIONS = {VERSION, VERSION_V2_FV}


def _ensure_repo_on_path(root: Path) -> None:
    resolved = str(root.resolve())
    if resolved not in sys.path:
        sys.path.insert(0, resolved)


def _pinned(root: Path, ref: dict[str, str], label: str) -> Path:
    relative = Path(ref["path"])
    if relative.is_absolute() or ".." in relative.parts:
        raise BatchError("OPENSPEC_ROUTED_PATH_INVALID", f"{label} path must be repository-relative", path=ref["path"])
    path = (root / relative).resolve()
    try:
        path.relative_to(root.resolve())
    except ValueError as exc:
        raise BatchError("OPENSPEC_ROUTED_PATH_ESCAPE", f"{label} escapes repository root", path=ref["path"]) from exc
    if path.is_symlink() or not path.is_file() or sha256_file(path) != ref["sha256"]:
        raise BatchError("OPENSPEC_ROUTED_ARTIFACT_MISMATCH", f"{label} is missing or changed", path=ref["path"])
    return path


def config_artifacts(config: dict[str, Any]) -> list[dict[str, str]]:
    section = config.get("openspec_routed")
    if not section:
        return []
    artifacts = []
    for key in ("issue_cache", "config_overlay", "prompt_overlay", "fv_runtime_manifest"):
        if section.get(key):
            artifacts.append(section[key])
    return artifacts


def _verify_fv_runtime_manifest(manifest_path: Path) -> Path:
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    runtime_dir_raw = data.get("runtime_dir")
    if not isinstance(runtime_dir_raw, str) or not runtime_dir_raw:
        raise BatchError("FV_RUNTIME_MANIFEST_INVALID", "Missing runtime_dir in fv_runtime_manifest")
    runtime_dir = Path(runtime_dir_raw)
    if not runtime_dir.is_absolute() or runtime_dir.is_symlink() or not runtime_dir.is_dir():
        raise BatchError("FV_RUNTIME_DIR_INVALID", "fv runtime_dir must be an existing non-symlink directory", path=runtime_dir_raw)
    pinned_files = data.get("pinned_files")
    if not isinstance(pinned_files, dict) or not pinned_files:
        raise BatchError("FV_RUNTIME_MANIFEST_INVALID", "fv_runtime_manifest must pin key runtime files")
    for rel, expected_sha in pinned_files.items():
        candidate = (runtime_dir / rel).resolve()
        try:
            candidate.relative_to(runtime_dir.resolve())
        except ValueError as exc:
            raise BatchError("FV_RUNTIME_FILE_ESCAPE", "Pinned runtime file escapes runtime_dir", file=rel) from exc
        if candidate.is_symlink() or not candidate.is_file() or sha256_file(candidate) != expected_sha:
            raise BatchError("FV_RUNTIME_FILE_MISMATCH", "Pinned fv runtime file missing or changed", file=rel)
    return runtime_dir


def load_config(config: dict[str, Any], root: Path) -> dict[str, Any] | None:
    """Validate and load optional `openspec_routed` section from experiment config."""
    section = config.get("openspec_routed")
    if not section:
        return None
    version = section.get("version")
    if version not in SUPPORTED_VERSIONS:
        raise BatchError("OPENSPEC_ROUTED_VERSION_INVALID", "Unsupported openspec_routed version", version=version)
    inline_issues = bool(section.get("inline_issues"))
    routed_spec = bool(section.get("routed_spec"))
    fv_tools = bool(section.get("fv_tools", False))
    if routed_spec and set(config.get("methods", [])) != {"openspec"}:
        raise BatchError(
            "OPENSPEC_ROUTED_METHOD_SCOPE",
            "OpenSpec-Routed with routed_spec=true supports methods=['openspec'] only",
            methods=config.get("methods"),
        )
    _ensure_repo_on_path(root)
    from experiment.openspec_routed.issue_enrichment import load_verified_issue_cache

    issue_cache_records: dict[tuple[str, int], dict[str, Any]] = {}
    issue_cache_ref = section.get("issue_cache")
    if inline_issues or issue_cache_ref is not None:
        if issue_cache_ref is None:
            raise BatchError("OPENSPEC_ROUTED_CACHE_MISSING", "issue_cache is required when inline_issues is enabled")
        cache_path = _pinned(root, issue_cache_ref, "issue_cache")
        try:
            issue_cache_records = load_verified_issue_cache(cache_path, expected_sha256=issue_cache_ref["sha256"])
        except Exception as exc:
            raise BatchError("OPENSPEC_ROUTED_CACHE_INVALID", str(exc)) from exc

    config_overlay_ref = section.get("config_overlay")
    config_overlay_bytes: bytes | None = None
    prompt_overlay_ref = section.get("prompt_overlay")
    prompt_overlay_text: str | None = None
    if routed_spec:
        if config_overlay_ref is None or prompt_overlay_ref is None:
            raise BatchError(
                "OPENSPEC_ROUTED_OVERLAY_MISSING",
                "config_overlay and prompt_overlay are required when routed_spec is enabled",
            )
        config_overlay_path = _pinned(root, config_overlay_ref, "config_overlay")
        prompt_overlay_path = _pinned(root, prompt_overlay_ref, "prompt_overlay")
        config_overlay_bytes = config_overlay_path.read_bytes()
        prompt_overlay_text = prompt_overlay_path.read_text(encoding="utf-8")

    fv_runtime_manifest_ref = section.get("fv_runtime_manifest")
    fv_runtime_dir: Path | None = None
    if fv_tools:
        if fv_runtime_manifest_ref is None:
            raise BatchError("FV_RUNTIME_MANIFEST_MISSING", "fv_runtime_manifest is required when fv_tools=true")
        manifest_path = _pinned(root, fv_runtime_manifest_ref, "fv_runtime_manifest")
        fv_runtime_dir = _verify_fv_runtime_manifest(manifest_path)

    return {
        "version": version,
        "inline_issues": inline_issues,
        "routed_spec": routed_spec,
        "fv_tools": fv_tools,
        "fv_runtime_manifest_ref": fv_runtime_manifest_ref,
        "fv_runtime_dir": str(fv_runtime_dir) if fv_runtime_dir is not None else None,
        "issue_cache_ref": issue_cache_ref,
        "issue_cache_records": issue_cache_records,
        "config_overlay_ref": config_overlay_ref,
        "config_overlay_bytes": config_overlay_bytes,
        "prompt_overlay_ref": prompt_overlay_ref,
        "prompt_overlay_text": prompt_overlay_text,
    }


def render_for_task(
    bundle: dict[str, Any],
    *,
    repository: str,
    pr_id: int,
    base_sha: str,
    title: str,
    body: str,
    repository_root: Path,
) -> dict[str, Any]:
    """Deterministically render task.md and metadata for one PR under OpenSpec-Routed."""
    _ensure_repo_on_path(repository_root)
    from experiment.openspec_routed.issue_enrichment import render_task_markdown

    cache_record = bundle["issue_cache_records"].get((repository, int(pr_id)))
    if (bundle["inline_issues"] or bundle["issue_cache_ref"] is not None) and cache_record is None:
        raise BatchError(
            "OPENSPEC_ROUTED_PR_NOT_IN_CACHE",
            "PR is absent from verified pre-PR issue cache",
            repository=repository,
            pr_id=pr_id,
        )
    try:
        return render_task_markdown(
            repository=repository,
            pr_id=pr_id,
            base_sha=base_sha,
            title=title,
            body=body,
            inline_issues=bundle["inline_issues"],
            routed_spec=bundle["routed_spec"],
            cache_record=cache_record,
        )
    except Exception as exc:
        raise BatchError("OPENSPEC_ROUTED_RENDER_FAILED", str(exc), repository=repository, pr_id=pr_id) from exc


def make_task_binding(
    bundle: dict[str, Any],
    *,
    task_md_sha256: str,
    inlined_issue_numbers: list[int],
    readiness_score: dict[str, Any] | None,
) -> dict[str, Any]:
    binding: dict[str, Any] = {
        "schema_version": 1,
        "version": bundle["version"],
        "inline_issues": bundle["inline_issues"],
        "routed_spec": bundle["routed_spec"],
        "task_md_sha256": task_md_sha256,
        "inlined_issue_numbers": inlined_issue_numbers,
        "readiness_score": readiness_score,
    }
    if bundle.get("issue_cache_ref") is not None:
        binding["issue_cache"] = bundle["issue_cache_ref"]
    if bundle.get("config_overlay_ref") is not None:
        binding["config_overlay"] = bundle["config_overlay_ref"]
    if bundle.get("prompt_overlay_ref") is not None:
        binding["prompt_overlay"] = bundle["prompt_overlay_ref"]
    if bundle.get("fv_tools"):
        binding["fv_tools"] = True
        if bundle.get("fv_runtime_manifest_ref") is not None:
            binding["fv_runtime_manifest"] = bundle["fv_runtime_manifest_ref"]
    return binding


def verify_task_binding(
    task_root: Path,
    *,
    repository: str,
    pr_id: int,
    base_sha: str,
    title: str,
    body: str,
    repository_root: Path,
) -> tuple[dict[str, Any], str]:
    """Verify openspec-routed.json and deterministically re-verify experiment-inputs/task.md."""
    binding_path = task_root / "openspec-routed.json"
    if not binding_path.is_file():
        raise BatchError("OPENSPEC_ROUTED_BINDING_MISSING", "openspec-routed.json is missing")
    binding = json.loads(binding_path.read_text(encoding="utf-8"))
    if binding.get("version") not in SUPPORTED_VERSIONS:
        raise BatchError("OPENSPEC_ROUTED_VERSION_INVALID", "Unexpected openspec-routed binding version")

    pseudo_config: dict[str, Any] = {
        "methods": ["openspec"],
        "openspec_routed": {
            "version": binding["version"],
            "inline_issues": binding["inline_issues"],
            "routed_spec": binding["routed_spec"],
            **({"fv_tools": True} if binding.get("fv_tools") else {}),
        },
    }
    for key in ("issue_cache", "config_overlay", "prompt_overlay", "fv_runtime_manifest"):
        if key in binding:
            pseudo_config["openspec_routed"][key] = binding[key]
    bundle = load_config(pseudo_config, repository_root)
    assert bundle is not None
    rendered = render_for_task(
        bundle,
        repository=repository,
        pr_id=pr_id,
        base_sha=base_sha,
        title=title,
        body=body,
        repository_root=repository_root,
    )
    actual_bytes = (task_root / "experiment-inputs/task.md").read_bytes()
    if actual_bytes != rendered["task_md"].encode("utf-8"):
        raise BatchError(
            "PROMPT_PROVENANCE_FAILED",
            "Task input does not match deterministic OpenSpec-Routed render",
        )
    if sha256_file(task_root / "experiment-inputs/task.md") != binding.get("task_md_sha256"):
        raise BatchError("PROMPT_PROVENANCE_FAILED", "Task input SHA-256 differs from openspec-routed.json")
    if binding.get("routed_spec"):
        config_yaml = task_root / "runs/openspec/detect/workspace/openspec/config.yaml"
        if not config_yaml.is_file() or sha256_file(config_yaml) != binding["config_overlay"]["sha256"]:
            raise BatchError(
                "OPENSPEC_ROUTED_CONFIG_DRIFT",
                "Detect workspace openspec/config.yaml does not match pinned config_overlay",
            )
    return binding, rendered["approved_public_text"]


def verify_fv_runtime(task_root: Path, repository_root: Path) -> Path | None:
    """Return verified host fv_runtime_dir if task_root enables fv_tools, else None."""
    binding_path = task_root / "openspec-routed.json"
    if not binding_path.is_file():
        return None
    binding = json.loads(binding_path.read_text(encoding="utf-8"))
    if not binding.get("fv_tools"):
        return None
    manifest_ref = binding.get("fv_runtime_manifest")
    if not manifest_ref:
        raise BatchError("FV_RUNTIME_MANIFEST_MISSING", "fv_runtime_manifest missing from openspec-routed.json")
    manifest_path = _pinned(repository_root, manifest_ref, "fv_runtime_manifest")
    return _verify_fv_runtime_manifest(manifest_path)


def verify_workspace_and_prompt(
    task_root: Path,
    detect_workspace: Path,
    method: str,
    repository_root: Path,
) -> str:
    """Verify openspec-routed workspace overlay and return prompt addendum if active."""
    binding_path = task_root / "openspec-routed.json"
    if not binding_path.is_file():
        return ""
    binding = json.loads(binding_path.read_text(encoding="utf-8"))
    if binding.get("version") not in SUPPORTED_VERSIONS:
        raise BatchError("OPENSPEC_ROUTED_VERSION_INVALID", "Unexpected openspec-routed binding version")
    if sha256_file(task_root / "experiment-inputs/task.md") != binding.get("task_md_sha256"):
        raise BatchError("OPENSPEC_ROUTED_TASK_DRIFT", "experiment-inputs/task.md changed since scaffolding")
    if not binding.get("routed_spec") or method != "openspec":
        return ""
    config_ref = binding.get("config_overlay")
    prompt_ref = binding.get("prompt_overlay")
    if not config_ref or not prompt_ref:
        raise BatchError("OPENSPEC_ROUTED_OVERLAY_MISSING", "Missing pinned config or prompt overlay")
    _pinned(repository_root, config_ref, "config_overlay")
    prompt_path = _pinned(repository_root, prompt_ref, "prompt_overlay")
    workspace_cfg = detect_workspace / "openspec/config.yaml"
    if not workspace_cfg.is_file() or sha256_file(workspace_cfg) != config_ref["sha256"]:
        raise BatchError(
            "OPENSPEC_ROUTED_CONFIG_DRIFT",
            "Workspace openspec/config.yaml differs from pinned overlay",
        )
    return prompt_path.read_text(encoding="utf-8")
