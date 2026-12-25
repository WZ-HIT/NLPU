"""Filesystem storage, timestamped snapshots, and safe read-only artifact preview."""

from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path
import re
from typing import Any

from .schema import SAFE_ID_RE, normalize_project, utc_now_iso, validate_project

REPO_ROOT = Path(__file__).resolve().parents[2]
DATA2_BASE = Path("/data2/wangzuohit/NLPU-data")
DEFAULT_DATA_DIR = (
    DATA2_BASE / "exp-tracker"
    if DATA2_BASE.exists()
    else REPO_ROOT / "data" / "exp-tracker"
)

ALLOWED_PREVIEW_ROOTS: tuple[Path, ...] = (
    REPO_ROOT,
    Path("/data2/wangzuohit/NLPU-data"),
    Path("/data2/wangzuohit/NLPU-experiments"),
    Path("/data2/wangzuohit/NLPU-worktrees"),
)

# Paths and patterns blocked from preview/export to protect credentials and hidden gold labels.
BLOCKED_PATH_PARTS: tuple[str, ...] = (
    "raw_prs",
    ".ssh",
    "secrets",
    "sdd-bench/deepseek-api-key",
    "sdd-bench/bigmodel-api-key",
)

BLOCKED_FILENAME_RE = re.compile(
    r"(^\.env(\..+)?$|.*(secret|api[-_]?key|credential|passwd|private[-_]?key).*|\.token$|gold[-_]?test|hidden[-_]?gold)",
    re.IGNORECASE,
)

GOLD_JSON_KEYS: frozenset[str] = frozenset(
    {"gold_test", "gold_patch", "gold_changes", "gold_methods", "hidden_gold", "test_patch"}
)

MAX_PREVIEW_BYTES = 192 * 1024
MAX_SNAPSHOTS_PER_BUCKET = 80


DEFAULT_SETTINGS: dict[str, Any] = {
    "active_provider": "deepseek",
    "providers": {
        "deepseek": {
            "label": "DeepSeek API (本机 sdd-bench 密钥)",
            "base_url": "https://api.deepseek.com/v1",
            "model": "deepseek-chat",
            "api_key_file": str(Path.home() / ".config/sdd-bench/deepseek-api-key"),
            "api_key_env": "DEEPSEEK_API_KEY",
        },
        "bigmodel": {
            "label": "智谱 GLM API (本机 sdd-bench 密钥)",
            "base_url": "https://open.bigmodel.cn/api/paas/v4",
            "model": "glm-4-plus",
            "api_key_file": str(Path.home() / ".config/sdd-bench/bigmodel-api-key"),
            "api_key_env": "BIGMODEL_API_KEY",
        },
        "bigmodel_v1": {
            "label": "智谱 GLM-5.4 (OpenAI v1 兼容端点)",
            "base_url": "https://open.bigmodel.cn/api/v1",
            "model": "glm-5.4",
            "api_key_file": str(Path.home() / ".config/sdd-bench/bigmodel-api-key"),
            "api_key_env": "BIGMODEL_API_KEY",
        },
        "custom": {
            "label": "自定义 OpenAI 兼容接口",
            "base_url": "https://api.openai.com/v1",
            "model": "gpt-4.1-mini",
            "api_key_file": "",
            "api_key_env": "OPENAI_API_KEY",
        },
    },
}


DEFAULT_IGNORED_SCAN_PATTERNS: list[str] = [
    "*-cache-*",
    "v515-cache-*",
    "v515-rank-gate-*",
    "v515-gate1-*",
    "ten-repo-git-cache",
    "__pycache__",
    ".pytest_cache",
]


def resolve_data_dir(explicit: Path | str | None = None) -> Path:
    if explicit:
        return Path(explicit).expanduser().resolve()
    env_override = os.environ.get("NLPU_EXP_TRACKER_DIR")
    if env_override:
        return Path(env_override).expanduser().resolve()
    return DEFAULT_DATA_DIR


class TrackerStorage:
    """Manages readable JSON persistence and automatic timestamped snapshots."""

    def __init__(self, root: Path | str | None = None) -> None:
        self.root = resolve_data_dir(root)
        self.projects_dir = self.root / "projects"
        self.snapshots_dir = self.root / "snapshots"
        self.glossary_path = self.root / "glossary.json"
        self.inbox_path = self.root / "inbox.json"
        self.settings_path = self.root / "settings.json"

    def ensure_dirs(self) -> None:
        self.projects_dir.mkdir(parents=True, exist_ok=True)
        self.snapshots_dir.mkdir(parents=True, exist_ok=True)

    def list_projects(self) -> list[dict[str, str]]:
        self.ensure_dirs()
        summaries: list[dict[str, str]] = []
        for path in sorted(self.projects_dir.glob("*.json")):
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
                summaries.append(
                    {
                        "project_id": str(payload.get("project_id") or path.stem),
                        "title": str(payload.get("title") or path.stem),
                        "subtitle": str(payload.get("subtitle") or ""),
                        "updated_at": str(payload.get("updated_at") or ""),
                        "node_count": len(payload.get("nodes") or []),
                        "experiment_count": len(payload.get("experiments") or []),
                    }
                )
            except (OSError, json.JSONDecodeError):
                continue
        # Keep primary NLPU tree first if present
        summaries.sort(key=lambda item: (0 if item["project_id"] == "nlpu-localization" else 1, item["project_id"]))
        return summaries

    def project_path(self, project_id: str) -> Path:
        if not SAFE_ID_RE.match(project_id):
            raise ValueError(f"Unsafe project_id: {project_id!r}")
        return self.projects_dir / f"{project_id}.json"

    def has_any_project(self) -> bool:
        return self.projects_dir.exists() and any(self.projects_dir.glob("*.json"))

    def load_project(self, project_id: str) -> dict[str, Any]:
        path = self.project_path(project_id)
        if not path.is_file():
            raise FileNotFoundError(f"Project not found: {project_id}")
        raw = json.loads(path.read_text(encoding="utf-8"))
        return normalize_project(raw)

    def save_project(
        self,
        project: dict[str, Any],
        *,
        reason: str = "update",
        strict: bool = True,
    ) -> dict[str, Any]:
        self.ensure_dirs()
        normalized = normalize_project(project)
        normalized["updated_at"] = utc_now_iso()
        errors = validate_project(normalized)
        if strict and errors:
            raise ValueError("Project validation failed: " + "; ".join(errors))

        target = self.project_path(normalized["project_id"])
        if target.is_file():
            self._write_snapshot(f"project-{normalized['project_id']}", target.read_text(encoding="utf-8"), reason)

        self._atomic_write_json(target, normalized)
        return normalized

    def load_glossary(self) -> list[dict[str, str]]:
        if not self.glossary_path.is_file():
            return []
        payload = json.loads(self.glossary_path.read_text(encoding="utf-8"))
        terms = payload.get("terms") if isinstance(payload, dict) else payload
        if not isinstance(terms, list):
            return []
        out: list[dict[str, str]] = []
        for item in terms:
            if isinstance(item, dict) and str(item.get("term") or "").strip():
                out.append(
                    {
                        "term": str(item["term"]).strip(),
                        "category": str(item.get("category") or "通用").strip(),
                        "plain_meaning": str(item.get("plain_meaning") or "").strip(),
                    }
                )
        return out

    def save_glossary(self, terms: list[dict[str, str]], *, reason: str = "glossary-edit") -> list[dict[str, str]]:
        self.ensure_dirs()
        cleaned: list[dict[str, str]] = []
        for item in terms:
            if isinstance(item, dict) and str(item.get("term") or "").strip():
                cleaned.append(
                    {
                        "term": str(item["term"]).strip(),
                        "category": str(item.get("category") or "通用").strip(),
                        "plain_meaning": str(item.get("plain_meaning") or "").strip(),
                    }
                )
        if self.glossary_path.is_file():
            self._write_snapshot("glossary", self.glossary_path.read_text(encoding="utf-8"), reason)
        self._atomic_write_json(
            self.glossary_path,
            {"updated_at": utc_now_iso(), "terms": cleaned},
        )
        return cleaned

    def load_inbox(self) -> dict[str, Any]:
        if not self.inbox_path.is_file():
            return {
                "last_scanned_at": None,
                "ignored_patterns": list(DEFAULT_IGNORED_SCAN_PATTERNS),
                "ignored_paths": [],
                "active_processes": [],
                "items": [],
            }
        raw = json.loads(self.inbox_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raw = {}
        return {
            "last_scanned_at": raw.get("last_scanned_at"),
            "ignored_patterns": list(raw.get("ignored_patterns") or DEFAULT_IGNORED_SCAN_PATTERNS),
            "ignored_paths": list(raw.get("ignored_paths") or []),
            "active_processes": list(raw.get("active_processes") or []),
            "items": list(raw.get("items") or []),
        }

    def save_inbox(self, inbox: dict[str, Any]) -> dict[str, Any]:
        self.ensure_dirs()
        self._atomic_write_json(self.inbox_path, inbox)
        return inbox

    def load_settings(self) -> dict[str, Any]:
        if not self.settings_path.is_file():
            return json.loads(json.dumps(DEFAULT_SETTINGS))
        try:
            saved = json.loads(self.settings_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return json.loads(json.dumps(DEFAULT_SETTINGS))
        merged = json.loads(json.dumps(DEFAULT_SETTINGS))
        if isinstance(saved, dict):
            if saved.get("active_provider") in merged["providers"]:
                merged["active_provider"] = saved["active_provider"]
            saved_providers = saved.get("providers")
            if isinstance(saved_providers, dict):
                for key, cfg in saved_providers.items():
                    if not isinstance(cfg, dict):
                        continue
                    # Never persist raw api_key strings on disk.
                    safe_cfg = {
                        "label": str(cfg.get("label") or key),
                        "base_url": str(cfg.get("base_url") or ""),
                        "model": str(cfg.get("model") or ""),
                        "api_key_file": str(cfg.get("api_key_file") or ""),
                        "api_key_env": str(cfg.get("api_key_env") or ""),
                    }
                    merged["providers"][key] = safe_cfg
        return merged

    def save_settings(self, settings: dict[str, Any]) -> dict[str, Any]:
        self.ensure_dirs()
        current = self.load_settings()
        if isinstance(settings, dict):
            if settings.get("active_provider"):
                current["active_provider"] = str(settings["active_provider"])
            if isinstance(settings.get("providers"), dict):
                for key, cfg in settings["providers"].items():
                    if not isinstance(cfg, dict):
                        continue
                    current["providers"][str(key)] = {
                        "label": str(cfg.get("label") or key),
                        "base_url": str(cfg.get("base_url") or "").strip(),
                        "model": str(cfg.get("model") or "").strip(),
                        "api_key_file": str(cfg.get("api_key_file") or "").strip(),
                        "api_key_env": str(cfg.get("api_key_env") or "").strip(),
                    }
        if current["active_provider"] not in current["providers"]:
            current["active_provider"] = "deepseek"
        self._atomic_write_json(self.settings_path, current)
        return current

    def list_snapshots(self, project_id: str | None = None) -> list[dict[str, Any]]:
        if not self.snapshots_dir.exists():
            return []
        buckets = [self.snapshots_dir / f"project-{project_id}"] if project_id else list(self.snapshots_dir.iterdir())
        records: list[dict[str, Any]] = []
        for bucket in buckets:
            if not bucket.is_dir():
                continue
            for snap in sorted(bucket.glob("*.json"), reverse=True)[:25]:
                records.append(
                    {
                        "bucket": bucket.name,
                        "filename": snap.name,
                        "path": str(snap),
                        "size_bytes": snap.stat().st_size,
                    }
                )
        return records

    def _write_snapshot(self, bucket_name: str, content: str, reason: str) -> Path:
        safe_reason = re.sub(r"[^A-Za-z0-9_-]+", "-", reason).strip("-")[:32] or "backup"
        stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        bucket = self.snapshots_dir / bucket_name
        bucket.mkdir(parents=True, exist_ok=True)
        snap_path = bucket / f"{stamp}-{safe_reason}.json"
        counter = 1
        while snap_path.exists():
            snap_path = bucket / f"{stamp}-{counter}-{safe_reason}.json"
            counter += 1
        snap_path.write_text(content, encoding="utf-8")

        existing = sorted(bucket.glob("*.json"))
        if len(existing) > MAX_SNAPSHOTS_PER_BUCKET:
            for old in existing[: len(existing) - MAX_SNAPSHOTS_PER_BUCKET]:
                try:
                    old.unlink()
                except OSError:
                    pass
        return snap_path

    @staticmethod
    def _atomic_write_json(target: Path, payload: Any) -> None:
        tmp = target.with_suffix(target.suffix + ".tmp")
        text = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(target)


def _redact_gold_fields(obj: Any) -> tuple[Any, bool]:
    """Recursively redact hidden gold test fields if encountered in JSON artifacts."""
    redacted = False
    if isinstance(obj, dict):
        cleaned: dict[str, Any] = {}
        for k, v in obj.items():
            if k in GOLD_JSON_KEYS:
                cleaned[k] = "[REDACTED_HIDDEN_GOLD]"
                redacted = True
            else:
                sub, sub_r = _redact_gold_fields(v)
                cleaned[k] = sub
                redacted = redacted or sub_r
        return cleaned, redacted
    if isinstance(obj, list):
        out_list = []
        for item in obj:
            sub, sub_r = _redact_gold_fields(item)
            out_list.append(sub)
            redacted = redacted or sub_r
        return out_list, redacted
    return obj, redacted


def read_safe_artifact(
    raw_path: str | Path,
    *,
    extra_allowed_roots: tuple[Path, ...] = (),
    max_bytes: int = MAX_PREVIEW_BYTES,
) -> dict[str, Any]:
    """Read a local artifact or directory listing within whitelisted roots while blocking secrets and gold_test."""
    candidate = Path(str(raw_path)).expanduser()
    if not candidate.is_absolute():
        candidate = REPO_ROOT / candidate
    resolved = candidate.resolve()

    allowed_roots = tuple(r.resolve() for r in (*ALLOWED_PREVIEW_ROOTS, *extra_allowed_roots) if r.exists())
    if not any(resolved == root or root in resolved.parents for root in allowed_roots):
        raise PermissionError(f"路径不在允许预览的项目白名单目录内: {resolved}")

    normalized_str = resolved.as_posix()
    for blocked_part in BLOCKED_PATH_PARTS:
        if f"/{blocked_part}/" in f"{normalized_str}/" or normalized_str.endswith(f"/{blocked_part}"):
            raise PermissionError(f"安全策略已拦截敏感或隐藏 Gold 路径: {resolved}")

    if BLOCKED_FILENAME_RE.match(resolved.name):
        raise PermissionError(f"安全策略已拦截密钥或隐藏 Gold 文件名: {resolved.name}")

    if not resolved.exists():
        raise FileNotFoundError(f"本地文件或目录不存在: {resolved}")

    if resolved.is_dir():
        entries: list[dict[str, Any]] = []
        for child in sorted(resolved.iterdir(), key=lambda p: (not p.is_dir(), p.name))[:120]:
            if BLOCKED_FILENAME_RE.match(child.name):
                continue
            stat = child.stat()
            entries.append(
                {
                    "name": child.name + ("/" if child.is_dir() else ""),
                    "path": str(child),
                    "is_dir": child.is_dir(),
                    "size_bytes": stat.st_size if child.is_file() else None,
                    "modified_at": dt.datetime.fromtimestamp(stat.st_mtime, dt.timezone.utc).replace(microsecond=0).isoformat(),
                }
            )
        return {
            "path": str(resolved),
            "kind": "directory",
            "truncated": False,
            "redacted_gold": False,
            "entries": entries,
            "content": "",
        }

    size = resolved.stat().st_size
    with resolved.open("rb") as fh:
        raw_bytes = fh.read(max_bytes + 1)
    truncated = len(raw_bytes) > max_bytes
    if truncated:
        raw_bytes = raw_bytes[:max_bytes]

    text = raw_bytes.decode("utf-8", errors="replace")
    redacted_gold = False
    if resolved.suffix.lower() == ".json" and not truncated:
        try:
            parsed = json.loads(text)
            cleaned, redacted_gold = _redact_gold_fields(parsed)
            if redacted_gold:
                text = json.dumps(cleaned, ensure_ascii=False, indent=2)
        except json.JSONDecodeError:
            pass
    elif any(f'"{gk}"' in text for gk in GOLD_JSON_KEYS):
        raise PermissionError("文件内容包含受保护的隐藏 Gold 字段，已阻止预览。")

    return {
        "path": str(resolved),
        "kind": "file",
        "size_bytes": size,
        "truncated": truncated,
        "redacted_gold": redacted_gold,
        "entries": [],
        "content": text,
    }
