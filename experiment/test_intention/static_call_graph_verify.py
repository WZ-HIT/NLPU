"""Independently check saved static call bundles against source AST call spans."""
import argparse
import ast
from collections import Counter, defaultdict
import hashlib
import io
import json
from pathlib import Path
import tokenize

from .static_call_graph import connect, encoded, read_bytes, sha


class CallSpans(ast.NodeVisitor):
    """Collect explicit syntax calls owned by one function, without resolving names."""
    def __init__(self, future_annotations):
        self.spans = set()
        self.future_annotations = future_annotations

    def visit_Call(self, node):
        self.spans.add((node.lineno, node.col_offset, node.end_lineno, node.end_col_offset))
        self.generic_visit(node)

    def visit_Lambda(self, node):
        for default in [*node.args.defaults, *[d for d in node.args.kw_defaults if d]]:
            self.visit(default)

    def visit_FunctionDef(self, node):
        for decorator in node.decorator_list:
            self.visit(decorator)
        self.visit_Lambda(node)
        if not self.future_annotations:
            args = node.args
            for arg in [*args.posonlyargs, *args.args, *args.kwonlyargs,
                        *([args.vararg] if args.vararg else []), *([args.kwarg] if args.kwarg else [])]:
                if arg.annotation:
                    self.visit(arg.annotation)
            if node.returns:
                self.visit(node.returns)

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_ClassDef(self, node):
        for expression in [*node.decorator_list, *node.bases, *[k.value for k in node.keywords]]:
            self.visit(expression)

    def visit_AnnAssign(self, node):
        # Local annotations do not execute. Attribute/subscript targets can.
        self.visit(node.target)
        if node.value:
            self.visit(node.value)


def verify(bundle, repository=None):
    bundle = Path(bundle)
    manifest = json.loads(read_bytes(bundle/'manifest.json'))
    for name, checksum in manifest['files'].items():
        if sha(bundle/name) != checksum:
            raise ValueError('Bundle file checksum mismatch: ' + name)
    functions = {}
    for raw in read_bytes(bundle/'functions.jsonl').splitlines():
        value = json.loads(raw)
        if value['id'] in functions:
            raise ValueError('Duplicate function')
        functions[value['id']] = value
    by_caller = defaultdict(list)
    calls = {}
    statuses = Counter()
    edges = set()
    for raw in read_bytes(bundle/'calls.jsonl').splitlines():
        call = json.loads(raw)
        identity = call['id']
        if identity in calls or call['caller'] not in functions:
            raise ValueError('Duplicate or orphan call')
        calls[identity] = call
        by_caller[call['caller']].append(call)
        statuses[call['status']] += 1
        if call['status'] == 'resolved' and (len(call['targets']) != 1 or
                call['external_targets'] or call['unknown_reasons'] or call['relation'] != 'direct_call'):
            raise ValueError('Invalid resolved call')
        for target in call['targets']:
            if target not in functions:
                raise ValueError('Orphan callee')
            edges.add((call['caller'], target, identity, call['status'], call['relation']))
    with connect(bundle) as db:
        if db.execute('PRAGMA integrity_check').fetchone() != ('ok',):
            raise ValueError('SQLite integrity failure')
        if {i:json.loads(data) for i,data in db.execute('SELECT id,data FROM functions')} != functions:
            raise ValueError('Function index mismatch')
        if {i:json.loads(data) for i,data in db.execute('SELECT id,data FROM calls')} != calls:
            raise ValueError('Call index mismatch')
        if set(db.execute('SELECT caller,callee,call_id,status,relation FROM edges')) != edges:
            raise ValueError('Edge index mismatch')
        tree_index = {i:(offset,length,checksum) for i,offset,length,checksum in
                      db.execute('SELECT id,offset,length,sha256 FROM test_trees')}
    metrics = Counter()
    root_statuses = Counter()
    depth2_statuses = Counter()
    reachable_total = 0
    with (bundle/'test_trees.jsonl').open('rb') as stream:
        seen = set()
        while True:
            offset = stream.tell()
            raw = stream.readline()
            if not raw:
                break
            tree = json.loads(raw)
            identity = tree['test_id']
            if identity in seen or tree_index.get(identity) != (offset,len(raw),hashlib.sha256(raw).hexdigest()):
                raise ValueError('Tree offset/checksum mismatch')
            seen.add(identity)
            if tree['base_sha'] != manifest['base_sha'] or tree['depth_limit'] != 2 or tree['root'] != functions[identity]:
                raise ValueError('Tree metadata mismatch')
            reachable = set()
            def walk(caller, items, depth, ancestors):
                expected = {call['id']:call for call in by_caller[caller]}
                if len(items) != len(expected) or {i['id'] for i in items} != set(expected):
                    raise ValueError('Incomplete or extra tree call site')
                for item in items:
                    if item['depth'] != depth or depth > 2:
                        raise ValueError('Invalid call depth')
                    if {k:v for k,v in item.items() if k not in {'depth','branches'}} != expected[item['id']]:
                        raise ValueError('Tree call content mismatch')
                    if depth == 1:
                        root_statuses[item['status']] += 1
                    else:
                        depth2_statuses[item['status']] += 1
                    if len(item['branches']) != len(item['targets']) or {b['function'] for b in item['branches']} != set(item['targets']):
                        raise ValueError('Tree branches mismatch')
                    for branch in item['branches']:
                        target = branch['function']
                        if item['relation'] == 'direct_call':
                            reachable.add(target)
                        if branch['depth'] != depth:
                            raise ValueError('Target depth mismatch')
                        if item['status'] != 'resolved' or item['relation'] != 'direct_call':
                            expansion = 'uncertain_target'
                        elif target in ancestors:
                            expansion = 'cycle_reference'
                        elif depth == 2:
                            expansion = 'depth_limit' if by_caller[target] else 'leaf'
                        else:
                            expansion = 'expanded' if by_caller[target] else 'leaf'
                        if branch['expansion'] != expansion:
                            raise ValueError('Incorrect expansion state')
                        if expansion == 'expanded':
                            walk(target,branch['calls'],depth+1,ancestors|{target})
                        elif expansion == 'leaf' and depth < 2:
                            if branch.get('calls', []) != []:
                                raise ValueError('Nonempty leaf')
                        elif 'calls' in branch:
                            raise ValueError('Unexpected uncertain/truncated expansion')
            walk(identity, tree['calls'],1,{identity})
            if reachable != set(tree['reachable_function_candidates']):
                raise ValueError('Reachable candidate set mismatch')
            reachable_total += len(reachable)
            metrics['tests'] += 1
            metrics['with_root_calls' if tree['calls'] else 'without_root_calls'] += 1
            if reachable:
                metrics['with_internal_candidates'] += 1
            resolved = [c for c in tree['calls'] if c['status'] == 'resolved']
            if resolved:
                metrics['with_resolved_internal_first_layer'] += 1
            if any(b.get('calls') for c in tree['calls'] for b in c['branches']):
                metrics['with_second_layer_calls'] += 1
            if any(c['status'] in {'unresolved','ambiguous'} for c in tree['calls']):
                metrics['with_uncertain_root_calls'] += 1
    if seen != set(tree_index) or len(seen) != manifest['test_count']:
        raise ValueError('Tree inventory mismatch')
    summary = manifest['summary']
    if (summary['functions'],summary['call_sites'],summary['candidate_edges']) != (len(functions),len(calls),len(edges)) or summary['call_statuses'] != dict(statuses):
        raise ValueError('Summary totals mismatch')
    source_checked = 0
    syntax_calls_checked = 0
    if repository:
        repository = Path(repository)
        syntax_by_file = {}
        for path, checksum in manifest['source_files'].items():
            raw = read_bytes(repository/path)
            if hashlib.sha256(raw).hexdigest() != checksum:
                raise ValueError('Source changed: '+path)
            source_checked += 1
            try:
                encoding,_ = tokenize.detect_encoding(io.BytesIO(raw).readline)
                module = ast.parse(raw.decode(encoding))
            except (UnicodeError,SyntaxError,ValueError,LookupError):
                continue
            future = any(isinstance(n,ast.ImportFrom) and n.module == '__future__' and
                         any(a.name == 'annotations' for a in n.names) for n in module.body)
            nodes = {(n.lineno,n.col_offset):n for n in ast.walk(module)
                     if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef,ast.Lambda))}
            syntax_by_file[path] = (future,nodes)
        for identity, function in functions.items():
            future, nodes = syntax_by_file[function['path']]
            node = nodes[(function['line'],function['column'])]
            visitor = CallSpans(future)
            if isinstance(node, ast.Lambda):
                visitor.visit(node.body)
            else:
                for statement in node.body:
                    visitor.visit(statement)
            actual = {(c['line'],c['column'],c['end_line'],c['end_column']) for c in by_caller[identity]}
            if actual != visitor.spans:
                raise ValueError('Source call span mismatch: '+identity+' '+str(visitor.spans ^ actual))
            syntax_calls_checked += len(actual)
    return {'status':'VERIFIED','base_sha':manifest['base_sha'],'metrics':dict(metrics),
            'root_call_statuses':dict(root_statuses),'depth2_call_statuses':dict(depth2_statuses),
            'reachable_candidates_total':reachable_total,'source_files_checked':source_checked,
            'syntax_call_sites_checked':syntax_calls_checked,
            'bundle_manifest_sha256':sha(bundle/'manifest.json')}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--bundle',type=Path,required=True)
    parser.add_argument('--repository',type=Path)
    args = parser.parse_args()
    print(json.dumps(verify(args.bundle,args.repository),ensure_ascii=False))


if __name__ == '__main__':
    main()
