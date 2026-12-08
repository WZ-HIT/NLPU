"""Explicit static maintenance scope enumeration. No labels or dynamic selection."""
import fnmatch
import json

KINDS = ('annotation', 'naming', 'construction', 'behavior', 'mixed', 'unknown')
SECTIONS = {'annotation': ('annotations',), 'naming': ('imports', 'calls'),
            'construction': ('calls', 'context_calls'), 'behavior': ('assertions', 'conditions'),
            'mixed': ('annotations', 'imports', 'calls', 'assertions'), 'unknown': ()}


def rows(root, db, paths, kind):
    if kind not in KINDS or not paths or any(p.startswith('/') or '..' in p.split('/') or '\\' in p for p in paths):
        raise ValueError('EXPLICIT_SAFE_SCOPE_AND_KIND_REQUIRED')
    result = []
    for identity, path, raw in db.execute('SELECT id,path,facts FROM tests ORDER BY id'):
        if not any(fnmatch.fnmatchcase(path, pattern) for pattern in paths):
            continue
        facts = json.loads(raw)
        counts = {s: len(facts.get(s, [])) for s in SECTIONS[kind]}
        coverage = None
        # P2 annotations/context facts live separately. Absence is not negative evidence.
        if kind in ('annotation', 'naming', 'construction', 'mixed'):
            if __package__:
                from . import maintenance_view
            else:
                import maintenance_view
            saved, coverage = maintenance_view.load(root, identity)
            counts.update({s: len(saved.get(s, [])) for s in SECTIONS[kind] if s in saved})
        result.append({'id': identity, 'kind': kind, 'saved_point_counts': counts,
                       'saved_point_coverage': coverage,
                       'review': 'inspect method and associated static points; no required edit inferred'})
    return result
