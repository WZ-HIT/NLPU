"""Optional, hash-pinned base-derived representation input for fresh rounds."""
from pathlib import Path, PurePosixPath
import json

from .core import BatchError, sha256_file
from .prepare import _pinned

ENTRYPOINT = 'test-intentions/README.md'


def static_ti_material_prompt(reading_mode: str) -> str:
    """Same static content/shared evidence, with only the TI reading treatment changed."""
    if reading_mode not in {'paged', 'full'}:
        raise ValueError('Unknown static TI reading mode')
    common = (
        ' Source-derived static TI is available at /workspace/test-intentions/README.md. '
        'Read the guide. Use python3 test-intentions/read.py search across all existing tests '
        'and all static fields, including inputs, operations and environment_mock. '
        'These sections are extracted from base source without a model. Search uses B/C field-weighted '
        'BM25 with exact-value bonuses and the original weight table (new static views default to 1); '
        'source-evidence score merging is disabled. Search returns '
        'field/source references; OR/AND and --search-field are available. '
        'Use source TEST_ID to verify original test source. Static candidates, associated '
        'definitions and source order do not prove execution or required edits. '
        'shared TEST_ID lists existing two-layer shared production coverage; shared TEST_ID '
        '--with OTHER_TEST_ID reads saved bilateral paths. Inspect related tests individually '
        'against the task and assertions; do not select them merely for sharing a function. '
        'Incomplete dynamic evidence is unknown. Shared relations are reused, not recollected. '
        'Search/shared navigation uses --offset/--limit and next_offset identically in both modes. '
        'No standalone coverage/trace input, D2 investigation receipts or scope audit is required. '
        'Keep all tests independently searchable and do not add a production localization stage. '
    )
    if reading_mode == 'paged':
        return common + (
            ' TI reading is paged by fields: show TEST_ID returns page 1 containing identity, '
            'path, owner, dependencies and the six facts fields only. show TEST_ID --page 2 '
            'returns inputs, operations, environment_mock, five maintenance fields and provenance. '
            'Each field page is complete; read page 2 when useful. '
        )
    return common + (
        ' TI reading is unpaged: show TEST_ID returns the complete TI; show --file PATH or '
        'show --all returns complete records for a file or the entire inventory. '
        'all-ti.jsonl and ti-files/*.jsonl are directly readable; you may read any or all TIs '
        'without field pagination. Reading the entire inventory is allowed, not mandatory. '
    )


def verify_bundle(manifest_path: Path, base_sha: str) -> Path:
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise BatchError('INTENTION_MANIFEST_INVALID', 'Missing or unsafe representation manifest')
    root = manifest_path.parent.resolve()
    if any(p.is_symlink() for p in root.rglob('*')):
        raise BatchError('INTENTION_PATH_INVALID', 'Representation contains a symbolic link')
    manifest = json.loads(manifest_path.read_text())
    if manifest.get('base_sha') != base_sha or not isinstance(manifest.get('files'), dict):
        raise BatchError('INTENTION_BASE_MISMATCH', 'Representation base identity mismatch')
    expected = set(manifest['files'])
    actual = {p.relative_to(root).as_posix() for p in root.rglob('*') if p.is_file() and p != manifest_path}
    if expected != actual or not {'README.md', 'index.json', 'relations.json'} <= expected:
        raise BatchError('INTENTION_FILES_CHANGED', 'Representation file inventory differs')
    for relative, checksum in manifest['files'].items():
        path = PurePosixPath(relative)
        if path.is_absolute() or '..' in path.parts or '\\' in relative:
            raise BatchError('INTENTION_PATH_INVALID', 'Unsafe representation path')
        target = root / relative
        if target.is_symlink() or not target.resolve().is_relative_to(root) or sha256_file(target) != checksum:
            raise BatchError('INTENTION_FILES_CHANGED', 'Representation source changed', path=relative)
    return root


def bundles(config: dict, root: Path, bases: set[str]) -> dict[str, Path]:
    augmentation = config.get('test_intention')
    if augmentation is None:
        return {}
    refs = augmentation['artifacts']
    if set(refs) != bases or augmentation['entrypoint'] != ENTRYPOINT:
        raise BatchError('INTENTION_SCOPE_MISMATCH', 'Representations must cover exactly the selected bases')
    return {base: verify_bundle(_pinned(root, ref), base) for base, ref in refs.items()}
