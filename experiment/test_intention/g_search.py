"""G-only calibrated weights over an isolated copy of the frozen B/C scorer.

Do not mutate search_view.WEIGHTS: B/C/E/F must retain their original defaults.
Only the ten calibrated static fields change; other static fields keep weight 1.
"""
import hashlib
import importlib.util
from pathlib import Path

VERSION = 'g-four-repo-pr-macro-weights-v1'
CALIBRATION_ID = 'weight-audit-four-repos-20261119-v1'
ENGINE_SHA256 = '2f67c676c1f52904a4d8392e584c75686645c5d399c8e4c25af4d125e75d9872'
WEIGHTS = {
    'identity': 7, 'path': 4, 'owner': 2, 'dependencies': 5,
    'facts.calls': 8, 'facts.assignments': 4, 'facts.assertions': 4,
    'facts.conditions': 2, 'facts.mock': 1, 'facts.parameters': 2,
}
DEFAULT_FIELD_WEIGHT = 1

# Function globals belong to this private module, so concurrent B/C/E/F searches
# cannot see G's weights. Standalone bundles carry the same frozen scorer bytes.
_path = Path(__file__).with_name('search_view.py' if __package__ else 'search_engine.py')
if hashlib.sha256(_path.read_bytes()).hexdigest() != ENGINE_SHA256:
    raise ValueError('G requires the frozen B/C scoring engine')
_spec = importlib.util.spec_from_file_location('_g_calibrated_search_engine', _path)
_engine = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_engine)
_engine.WEIGHTS = dict(WEIGHTS)
score = _engine.score


def search(db, queries, mode='or', selected=(), file=None, sort='field-bm25-v1'):
    if __package__:
        from . import static_ti_reader as reader
    else:
        import static_reader as reader
    return reader.search(db, queries, mode, selected, file, sort, scorer=score)
