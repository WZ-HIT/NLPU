"""Presentation-only D v2. Relations and instance provenance remain v1 facts."""
if __package__:
    from . import dynamic_view as v1
else:
    import dynamic_view as v1

VERSION = 'dynamic-intention-v2'


def shared_rows(db, evidence, identity, other=None):
    if other is not None or not v1.metadata(db, identity)['provided']:
        return v1.shared_rows(db, evidence, identity, other)
    # Same query/order as v1. Do not construct every bilateral path just to list names.
    neighbors = db.execute('''
        SELECT b.test_id,COUNT(*),MIN(f.tests)
        FROM coverage a JOIN coverage b ON a.function=b.function
        JOIN frequencies f ON f.function=a.function
        WHERE a.test_id=? AND b.test_id!=? AND a.depth<=2 AND b.depth<=2
        GROUP BY b.test_id ORDER BY MIN(f.tests),COUNT(*) DESC,b.test_id''',
        (identity, identity)).fetchall()
    rows = []
    for target, count, rarest in neighbors:
        record = evidence.execute('SELECT intention FROM tests WHERE id=?', (target,)).fetchone()
        intention = v1.json.loads(record[0]) or {}
        goal = intention.get('summary') or ''
        rows.append({'id': target, 'summary': goal[:96] or None,
                     'summary_truncated': len(goal) > 96,
                     'shared_functions': count, 'rarest_function_test_count': rarest})
    return rows


def trace_rows(root, db, identity, depth=2, instance=None):
    """Preserve every v1 row, put direct edges and a few real paths before inventory."""
    rows = v1.trace_rows(root, db, identity, depth, instance)
    if not v1.metadata(db, identity)['provided']:
        return rows
    edges = [r for r in rows if 'caller' in r]
    tail = [r for r in rows[1:] if 'caller' not in r]
    _, document = v1.graph_document(root, db, identity)
    paths = v1.execution_paths(document)
    # Shallow edges first; deterministic, keeping execution identity on every edge.
    def order(edge):
        path = paths[edge['execution_id']].get(edge['caller'])
        return (len(path) if path else float('inf'), edge['execution_id'],
                edge['caller'], edge['callee'])
    edges.sort(key=order)
    highlights = []
    for execution, reached in paths.items():
        if instance is not None and execution != instance:
            continue
        eligible = [(node, path) for node, path in reached.items()
                    if len(path) > 1 and (not depth or len(path)-1 <= depth)]
        if eligible:
            node, path = min(eligible, key=lambda p: (-len(p[1]), p[0]))
            highlights.append({'key_path': path, 'execution_id': execution,
                               'basis': 'one observed instance path; not assertion causality'})
        if len(highlights) == 2:
            break
    return [rows[0], *edges[:3], *highlights, *edges[3:], *tail]
