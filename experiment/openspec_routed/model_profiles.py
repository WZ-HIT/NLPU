"""Model-profile registry and offline bundle validator for the 10-repo OpenSpec-Routed pipeline.

Each profile binds a Codex CLI 0.153.4 named profile (plain identifier without dots),
its audited `models.json` catalog, its dedicated TLS-passthrough HAProxy egress config,
and its parent-only Docker secret contract.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import tomllib
from typing import Any

DEFAULT_MODEL_PROFILE = "deepseek-flash"


@dataclass(frozen=True)
class ModelProfileSpec:
    profile_name: str
    model_slug: str
    provider_name: str
    provider_host: str
    base_url: str
    reasoning_effort: str
    config_filename: str
    catalog_relpath: str
    haproxy_cfg_relpath: str
    secret_name: str
    secret_target: str
    default_secret_file: Path
    secret_env_var: str
    api_refusal_tokens: tuple[str, ...]
    allow_reuse_sealed_v24: bool


MODEL_PROFILES: dict[str, ModelProfileSpec] = {
    "deepseek-flash": ModelProfileSpec(
        profile_name="deepseek-flash",
        model_slug="deepseek-flash",
        provider_name="deepseek",
        provider_host="api.deepseek.com",
        base_url="https://api.deepseek.com",
        reasoning_effort="high",
        config_filename="deepseek-flash.config.toml",
        catalog_relpath="model-catalogs/deepseek-flash/models.json",
        haproxy_cfg_relpath="environments/network/haproxy-3.2.23/deepseek-tls-egress.cfg",
        secret_name="deepseek_api_key",
        secret_target="/run/secrets/deepseek_api_key",
        default_secret_file=Path.home() / ".config/sdd-bench/deepseek-api-key",
        secret_env_var="DEEPSEEK_API_KEY_FILE",
        api_refusal_tokens=(
            "insufficient balance",
            "insufficient_balance",
            "invalid api key",
            "invalid_api_key",
        ),
        allow_reuse_sealed_v24=True,
    ),
    "glm-5-3-flash": ModelProfileSpec(
        profile_name="glm-5-3-flash",
        model_slug="glm-5.3-flash",
        provider_name="bigmodel",
        provider_host="open.bigmodel.cn",
        base_url="https://open.bigmodel.cn/api/v1",
        reasoning_effort="high",
        config_filename="glm-5-3-flash.config.toml",
        catalog_relpath="model-catalogs/glm-5-3-flash/models.json",
        haproxy_cfg_relpath="environments/network/haproxy-3.2.23/bigmodel-tls-egress.cfg",
        secret_name="bigmodel_api_key",
        secret_target="/run/secrets/bigmodel_api_key",
        default_secret_file=Path.home() / ".config/sdd-bench/bigmodel-api-key",
        secret_env_var="BIGMODEL_API_KEY_FILE",
        api_refusal_tokens=(
            "insufficient balance",
            "insufficient_balance",
            "insufficient_quota",
            "invalid api key",
            "invalid_api_key",
            "authentication_error",
            "arrearage",
            "余额不足",
            "无可用资源包",
            "账户已欠费",
            "token已过期",
            '"code":"1113"',
            '"code": "1113"',
            '"code":1113',
            '"code":"1001"',
            '"code": "1001"',
            '"code":"1002"',
            '"code": "1002"',
        ),
        allow_reuse_sealed_v24=False,
    ),
    "glm-5-4": ModelProfileSpec(
        profile_name="glm-5-4",
        model_slug="glm-5.4",
        provider_name="bigmodel",
        provider_host="open.bigmodel.cn",
        base_url="https://open.bigmodel.cn/api/v1",
        reasoning_effort="high",
        config_filename="glm-5-4.config.toml",
        catalog_relpath="model-catalogs/glm-5-4/models.json",
        haproxy_cfg_relpath="environments/network/haproxy-3.2.23/bigmodel-tls-egress.cfg",
        secret_name="bigmodel_api_key",
        secret_target="/run/secrets/bigmodel_api_key",
        default_secret_file=Path.home() / ".config/sdd-bench/bigmodel-api-key",
        secret_env_var="BIGMODEL_API_KEY_FILE",
        api_refusal_tokens=(
            "insufficient balance",
            "insufficient_balance",
            "insufficient_quota",
            "invalid api key",
            "invalid_api_key",
            "authentication_error",
            "arrearage",
            "余额不足",
            "无可用资源包",
            "账户已欠费",
            "token已过期",
            '"code":"1113"',
            '"code": "1113"',
            '"code":1113',
            '"code":"1001"',
            '"code": "1001"',
            '"code":"1002"',
            '"code": "1002"',
        ),
        allow_reuse_sealed_v24=False,
    ),
}

# Friendly aliases accepted by CLI / Python callers; always normalized to canonical Codex profile_name.
MODEL_PROFILE_ALIASES: dict[str, str] = {
    "glm-5.3-flash": "glm-5-3-flash",
    "glm-5.4": "glm-5-4",
    "GLM-5.4": "glm-5-4",
}

SUPPORTED_MODEL_PROFILES: tuple[str, ...] = tuple(MODEL_PROFILES.keys())
CLI_MODEL_PROFILE_CHOICES: tuple[str, ...] = tuple(MODEL_PROFILES.keys()) + tuple(MODEL_PROFILE_ALIASES.keys())


def resolve_model_profile(name: str | None = None) -> ModelProfileSpec:
    """Resolve a profile name (or alias) to its canonical `ModelProfileSpec`, failing closed if unknown."""
    key = DEFAULT_MODEL_PROFILE if name is None else str(name).strip()
    canonical = MODEL_PROFILE_ALIASES.get(key, key)
    if canonical not in MODEL_PROFILES:
        supported = ", ".join(CLI_MODEL_PROFILE_CHOICES)
        raise ValueError(f"Unsupported model_profile: {name!r} (supported: {supported})")
    return MODEL_PROFILES[canonical]


def resolve_secret_file(spec: ModelProfileSpec) -> Path:
    """Return the host credential file path (respecting optional env override)."""
    override = os.environ.get(spec.secret_env_var)
    if override:
        return Path(override).expanduser()
    return spec.default_secret_file


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def verify_profile_bundle(
    spec: ModelProfileSpec,
    runtime_dir: Path,
    bench_dir: Path,
) -> dict[str, Any]:
    """Statically verify that the Codex profile TOML, model catalog JSON, and HAProxy egress config match `spec`."""
    profile_path = runtime_dir / spec.config_filename
    catalog_path = runtime_dir / spec.catalog_relpath
    haproxy_path = bench_dir / spec.haproxy_cfg_relpath

    for label, path in (
        ("profile TOML", profile_path),
        ("model catalog JSON", catalog_path),
        ("HAProxy egress config", haproxy_path),
    ):
        if path.is_symlink() or not path.is_file():
            raise FileNotFoundError(f"Missing {label} for profile {spec.profile_name}: {path}")

    parsed = tomllib.loads(profile_path.read_text(encoding="utf-8"))
    if parsed.get("model") != spec.model_slug:
        raise ValueError(f"{profile_path}: model={parsed.get('model')!r} != {spec.model_slug!r}")
    if parsed.get("model_provider") != spec.provider_name:
        raise ValueError(f"{profile_path}: model_provider={parsed.get('model_provider')!r} != {spec.provider_name!r}")
    if parsed.get("model_reasoning_effort") != spec.reasoning_effort:
        raise ValueError(
            f"{profile_path}: model_reasoning_effort={parsed.get('model_reasoning_effort')!r} != {spec.reasoning_effort!r}"
        )
    expected_catalog_in_container = f"/home/bench/.codex/{spec.catalog_relpath}"
    if parsed.get("model_catalog_json") != expected_catalog_in_container:
        raise ValueError(
            f"{profile_path}: model_catalog_json={parsed.get('model_catalog_json')!r} != {expected_catalog_in_container!r}"
        )
    if parsed.get("forced_login_method") != "api":
        raise ValueError(f"{profile_path}: forced_login_method must be 'api'")

    providers = parsed.get("model_providers") or {}
    provider_cfg = providers.get(spec.provider_name)
    if not isinstance(provider_cfg, dict):
        raise ValueError(f"{profile_path}: missing [model_providers.{spec.provider_name}]")
    if provider_cfg.get("base_url") != spec.base_url:
        raise ValueError(f"{profile_path}: base_url={provider_cfg.get('base_url')!r} != {spec.base_url!r}")
    if provider_cfg.get("wire_api") != "responses":
        raise ValueError(f"{profile_path}: wire_api must be 'responses' for Codex CLI 0.153.4")
    if provider_cfg.get("supports_websockets") is not False:
        raise ValueError(f"{profile_path}: supports_websockets must be false")

    auth_cfg = provider_cfg.get("auth")
    if not isinstance(auth_cfg, dict) or auth_cfg.get("command") != "/bin/cat" or auth_cfg.get("args") != [spec.secret_target]:
        raise ValueError(
            f"{profile_path}: auth must use command='/bin/cat' and args={[spec.secret_target]!r}"
        )

    catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    models = catalog.get("models")
    if not isinstance(models, list) or not models:
        raise ValueError(f"{catalog_path}: 'models' must be a non-empty list")
    matches = [m for m in models if isinstance(m, dict) and m.get("slug") == spec.model_slug]
    if len(matches) != 1:
        raise ValueError(f"{catalog_path}: expected exactly one model entry with slug={spec.model_slug!r}")
    entry = matches[0]
    if entry.get("default_reasoning_level") != spec.reasoning_effort:
        raise ValueError(
            f"{catalog_path}: default_reasoning_level={entry.get('default_reasoning_level')!r} != {spec.reasoning_effort!r}"
        )
    efforts = {
        lvl.get("effort")
        for lvl in (entry.get("supported_reasoning_levels") or [])
        if isinstance(lvl, dict)
    }
    if spec.reasoning_effort not in efforts:
        raise ValueError(f"{catalog_path}: reasoning effort {spec.reasoning_effort!r} missing from supported_reasoning_levels")

    haproxy_text = haproxy_path.read_text(encoding="utf-8")
    expected_server = f"{spec.provider_host}:443"
    if expected_server not in haproxy_text or "mode tcp" not in haproxy_text:
        raise ValueError(f"{haproxy_path}: expected TCP passthrough backend targeting {expected_server}")

    return {
        "profile_name": spec.profile_name,
        "model_slug": spec.model_slug,
        "provider_name": spec.provider_name,
        "provider_host": spec.provider_host,
        "reasoning_effort": spec.reasoning_effort,
        "profile_toml_sha256": _sha256_file(profile_path),
        "model_catalog_sha256": _sha256_file(catalog_path),
        "haproxy_cfg_sha256": _sha256_file(haproxy_path),
    }
