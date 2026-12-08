"""Offline Python call-site index and saved depth-two test trees.

This module parses source; it never imports the analyzed repository. Resolved
means a unique lexical source candidate, not proof of runtime dispatch/coverage.
"""
from __future__ import annotations

import argparse
import ast
import builtins
from collections import Counter, defaultdict
from dataclasses import dataclass, field
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import sqlite3
import tempfile
import tokenize

VERSION = 'static-call-graph-v1'
EXCLUDED = {'.git', '.venv', 'venv', '__pycache__', 'node_modules', '.tox',
            'build', 'dist', 'test-intentions'}
UNKNOWN = frozenset({('unknown', 'value_not_inferred')})


def read_bytes(path):
    try:
        descriptor = os.open(path, os.O_RDONLY | getattr(os, 'O_NOATIME', 0))
    except PermissionError:
        descriptor = os.open(path, os.O_RDONLY)
    with os.fdopen(descriptor, 'rb') as stream:
        return stream.read()


def sha(path):
    return hashlib.sha256(read_bytes(path)).hexdigest()


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()


def write_json(path, value):
    path.write_bytes(encoded(value) + b'\n')


def dotted(node):
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        left = dotted(node.value)
        return left + '.' + node.attr if left else None
    return None


def binding(kind, target):
    return frozenset({(kind, target)})


def merge(*environments):
    return {name: frozenset().union(*(env.get(name, UNKNOWN) for env in environments))
            for name in set().union(*(env.keys() for env in environments))}


@dataclass(eq=False)
class Scope:
    path: str
    qualified: str
    kind: str
    node: ast.AST
    parent: Scope | None = None
    inventory_test: bool = False
    identity: str = ''
    definitions: dict = field(default_factory=lambda: defaultdict(list))
    local_names: set = field(default_factory=set)
    writes: Counter = field(default_factory=Counter)
    globals: set = field(default_factory=set)
    nonlocals: set = field(default_factory=set)
    env: dict | None = None
    building: bool = False


class LocalNames(ast.NodeVisitor):
    """Python local shadowing applies throughout a function, including before bind."""
    def __init__(self, scope):
        self.scope = scope

    def add(self, name):
        self.scope.local_names.add(name)
        self.scope.writes[name] += 1

    def visit_Name(self, node):
        if isinstance(node.ctx, (ast.Store, ast.Del)):
            self.add(node.id)

    def visit_Import(self, node):
        for alias in node.names:
            self.add(alias.asname or alias.name.split('.')[0])

    def visit_ImportFrom(self, node):
        for alias in node.names:
            if alias.name != '*':
                self.add(alias.asname or alias.name)

    def visit_FunctionDef(self, node):
        self.add(node.name)

    visit_AsyncFunctionDef = visit_FunctionDef
    visit_ClassDef = visit_FunctionDef

    def visit_Lambda(self, node):
        pass

    def visit_Global(self, node):
        self.scope.globals.update(node.names)

    def visit_Nonlocal(self, node):
        self.scope.nonlocals.update(node.names)

    def visit_ExceptHandler(self, node):
        if node.name:
            self.add(node.name)
        self.generic_visit(node)

    def visit_MatchAs(self, node):
        if node.name:
            self.add(node.name)
        self.generic_visit(node)

    visit_MatchStar = visit_MatchAs

    def visit_MatchMapping(self, node):
        if node.rest:
            self.add(node.rest)
        self.generic_visit(node)

    def visit_ListComp(self, node):
        # Comprehension targets have their own local scope. A walrus binds out.
        for child in ast.walk(node):
            if isinstance(child, ast.NamedExpr):
                self.visit(child.target)

    visit_SetComp = visit_ListComp
    visit_DictComp = visit_ListComp
    visit_GeneratorExp = visit_ListComp


class Repository:
    def __init__(self, repository):
        self.root = Path(repository).resolve()
        self.files = {}
        self.modules = defaultdict(list)
        self.scopes = []
        self.by_node = {}
        self.by_id = {}
        self.canonical = defaultdict(list)
        self.errors = []
        self.calls = defaultdict(list)
        for directory, dirs, filenames in os.walk(self.root, followlinks=False):
            dirs[:] = sorted(d for d in dirs if d not in EXCLUDED and not (Path(directory)/d).is_symlink())
            for name in sorted(filenames):
                if not name.endswith('.py'):
                    continue
                path = Path(directory)/name
                relative = path.relative_to(self.root).as_posix()
                if path.is_symlink():
                    self.errors.append({'path': relative, 'reason': 'unsafe_source'})
                    continue
                raw = read_bytes(path)
                checksum = hashlib.sha256(raw).hexdigest()
                module = relative[:-3].replace('/', '.')
                if module.startswith('src.'):
                    module = module[4:]
                if module.endswith('.__init__'):
                    module = module[:-9]
                info = {'sha256': checksum, 'module': module, 'is_package': name == '__init__.py'}
                self.files[relative] = info
                try:
                    encoding, _ = tokenize.detect_encoding(io.BytesIO(raw).readline)
                    tree = ast.parse(raw.decode(encoding), filename=relative)
                except (UnicodeError, SyntaxError, LookupError, ValueError) as error:
                    self.errors.append({'path': relative, 'reason': type(error).__name__})
                    continue
                scope = Scope(relative, '', 'module', tree)
                info['scope'] = scope
                info['future_annotations'] = any(isinstance(n, ast.ImportFrom) and n.module == '__future__'
                    and any(a.name == 'annotations' for a in n.names) for n in tree.body)
                self.modules[module].append(scope)
                self.scopes.append(scope)
                self._collect(tree.body, scope, direct=True)
        groups = defaultdict(list)
        for scope in self.scopes:
            groups[scope.path + '::' + (scope.qualified or '<module>')].append(scope)
        for identity, scopes in groups.items():
            for scope in scopes:
                suffix = f'@{scope.node.lineno}:{scope.node.col_offset}' if len(scopes) > 1 else ''
                scope.identity = identity + suffix
                self.by_id[scope.identity] = scope
                self.canonical[identity].append(scope)
        for scope in self.scopes:
            names = LocalNames(scope)
            if isinstance(scope.node, ast.Lambda):
                names.visit(scope.node.body)
            else:
                for statement in scope.node.body:
                    names.visit(statement)
            if scope.kind == 'function':
                for arg in self.arguments(scope):
                    scope.local_names.add(arg.arg)
                scope.local_names -= scope.globals | scope.nonlocals
        for scope in self.scopes:
            if scope.kind in ('module', 'class'):
                self.environment(scope)
        for scope in self.scopes:
            if scope.kind == 'function':
                Frame(self, scope, record=True).run()

    def _collect(self, body, parent, direct=False):
        for statement in body:
            if isinstance(statement, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                kind = 'class' if isinstance(statement, ast.ClassDef) else 'function'
                qualified = '.'.join(filter(None, (parent.qualified, statement.name)))
                decorators = [ast.unparse(d.func if isinstance(d, ast.Call) else d).split('.')[-1]
                              for d in statement.decorator_list]
                test = (direct and parent.kind in ('module', 'class') and
                        all(p.kind != 'function' for p in self.ancestors(parent)) and
                        kind == 'function' and statement.name.startswith('test') and
                        not set(decorators) & {'fixture', 'fixturefunc'} and
                        parent.path.split('/')[0] in {'test', 'tests'})
                child = Scope(parent.path, qualified, kind, statement, parent, test)
                parent.definitions[statement.name].append(child)
                self.scopes.append(child)
                self.by_node[id(statement)] = child
                # Defaults/decorators belong to the defining scope, not callee.
                self._collect_lambdas_in_header(statement, parent)
                self._collect(statement.body, child, direct=True)
            else:
                for child in ast.iter_child_nodes(statement):
                    if isinstance(child, ast.Lambda):
                        self._lambda(child, parent)
                    elif isinstance(child, ast.stmt):
                        self._collect([child], parent, direct=False)
                    else:
                        self._collect_expression(child, parent)

    def _collect_expression(self, node, parent):
        if isinstance(node, ast.Lambda):
            self._lambda(node, parent)
        elif isinstance(node, ast.stmt):
            self._collect([node], parent, direct=False)
        else:
            for child in ast.iter_child_nodes(node):
                self._collect_expression(child, parent)

    def _lambda(self, node, parent):
        if id(node) in self.by_node:
            return
        qualified = '.'.join(filter(None, (parent.qualified, f'<lambda>@{node.lineno}:{node.col_offset}')))
        child = Scope(parent.path, qualified, 'function', node, parent)
        self.scopes.append(child)
        self.by_node[id(node)] = child
        self._collect_expression(node.body, child)

    def _collect_lambdas_in_header(self, node, parent):
        headers = list(node.decorator_list)
        if isinstance(node, ast.ClassDef):
            headers += list(node.bases) + [k.value for k in node.keywords]
        else:
            headers += list(node.args.defaults) + [v for v in node.args.kw_defaults if v]
            headers += [a.annotation for a in [*node.args.posonlyargs, *node.args.args,
                        *node.args.kwonlyargs, *([node.args.vararg] if node.args.vararg else []),
                        *([node.args.kwarg] if node.args.kwarg else [])] if a.annotation]
            if node.returns:
                headers.append(node.returns)
        for header in headers:
            self._collect_expression(header, parent)

    @staticmethod
    def ancestors(scope):
        while scope:
            yield scope
            scope = scope.parent

    @staticmethod
    def arguments(scope):
        args = scope.node.args
        return [*args.posonlyargs, *args.args, *args.kwonlyargs,
                *([args.vararg] if args.vararg else []), *([args.kwarg] if args.kwarg else [])]

    def environment(self, scope):
        if scope.env is not None:
            return scope.env
        scope.env = {}
        scope.building = True
        try:
            scope.env.update(Frame(self, scope, record=False).run())
        finally:
            scope.building = False
        return scope.env

    def qualified(self, name, seen=None):
        seen = set() if seen is None else set(seen)
        if name in seen:
            return binding('unknown', 'cyclic_import_or_alias')
        seen.add(name)
        if name in self.modules:
            return binding('module', name)
        parts = name.split('.')
        for count in range(len(parts)-1, 0, -1):
            prefix = '.'.join(parts[:count])
            if prefix not in self.modules:
                continue
            values = frozenset()
            for module in self.modules[prefix]:
                candidate = self.environment(module).get(parts[count], UNKNOWN)
                values |= self.expand(candidate, seen)
            for attribute in parts[count+1:]:
                values = self.attribute(values, attribute, seen)
            return values
        roots = {module.split('.')[0] for module in self.modules}
        if parts[0] in roots:
            return binding('unknown', 'internal_symbol_not_resolved:' + name)
        return binding('external', name)

    def expand(self, values, seen=None):
        result = frozenset()
        for kind, target in values:
            result |= self.qualified(target, seen) if kind == 'symbol' else binding(kind, target)
        return result or UNKNOWN

    def lookup(self, scope, name, env):
        if name in env:
            return self.expand(env[name])
        if scope.kind == 'function' and name in scope.local_names:
            return binding('unknown', 'local_binding_not_yet_known:' + name)
        if name not in scope.globals:
            for parent in self.ancestors(scope.parent):
                if parent.kind == 'function' and name in parent.local_names:
                    definitions = parent.definitions.get(name, [])
                    if definitions and parent.writes[name] == len(definitions):
                        return frozenset((d.kind, d.identity) for d in definitions)
                    return binding('unknown', 'closure_value_not_inferred:' + name)
        module = next(p for p in self.ancestors(scope) if p.kind == 'module')
        if module is not scope:
            global_env = self.environment(module)
            if name in global_env:
                return self.expand(global_env[name])
        if name in dir(builtins):
            if self.environment(module).get('<star-import>'):
                return binding('unknown', 'star_import_binding:' + name)
            return binding('external', 'builtins.' + name)
        return binding('unknown', 'name_not_resolved:' + name)

    def class_member(self, identity, attribute, seen=None, bases_only=False):
        seen = set() if seen is None else set(seen)
        if identity in seen:
            return binding('unknown', 'cyclic_inheritance')
        seen.add(identity)
        scope = self.by_id[identity]
        env = self.environment(scope)
        if not bases_only and attribute in env:
            return self.expand(env[attribute])
        values = frozenset()
        frame = Frame(self, scope, record=False)
        for base in scope.node.bases:
            for kind, target in frame.expr(base, dict(env)):
                if kind == 'class':
                    values |= self.class_member(target, attribute, seen)
                elif kind in ('external', 'module'):
                    values |= binding('external', target + '.' + attribute)
                else:
                    values |= binding('unknown', 'base_class_not_resolved')
        return values or binding('unknown', 'attribute_not_resolved:' + attribute)

    def attribute(self, values, attribute, seen=None):
        result = frozenset()
        for kind, target in self.expand(values, seen):
            if kind == 'module':
                modules = self.modules.get(target, [])
                for module in modules:
                    env = self.environment(module)
                    if attribute in env:
                        result |= self.expand(env[attribute], seen)
                    elif target + '.' + attribute in self.modules:
                        result |= binding('module', target + '.' + attribute)
                    else:
                        result |= binding('unknown', 'module_attribute_not_resolved:' + attribute)
            elif kind in ('class', 'instance', 'super'):
                result |= self.class_member(target, attribute, bases_only=kind == 'super')
            elif kind in ('external', 'external_instance'):
                result |= binding('external', target + '.' + attribute)
            else:
                result |= binding('unknown', 'receiver_not_resolved:' + attribute)
        return result or UNKNOWN

    def metadata(self, identity):
        scope = self.by_id[identity]
        node = scope.node
        decorators = getattr(node, 'decorator_list', [])
        return {'id': identity, 'path': scope.path, 'qualified_name': scope.qualified,
                'kind': scope.kind, 'line': node.lineno, 'column': node.col_offset,
                'end_line': node.end_lineno,
                'definition_start': min([node.lineno, *[d.lineno for d in decorators]]),
                'async': isinstance(node, ast.AsyncFunctionDef),
                'decorators': [ast.unparse(d) for d in decorators],
                'file_sha256': self.files[scope.path]['sha256']}

    def tests(self):
        return sorted(s.identity for s in self.scopes if s.inventory_test)

    def tree(self, identity, depth=2):
        if depth < 0:
            raise ValueError('Depth must be nonnegative')
        scope = self.by_id.get(identity)
        if scope is None or scope.kind != 'function':
            raise ValueError('Unknown function identity: ' + identity)
        reachable = set()
        def visit(caller, level, ancestors):
            result = []
            if level >= depth:
                return result
            for call in self.calls.get(caller, []):
                item = dict(call)
                item['depth'] = level + 1
                branches = []
                for target in call['targets']:
                    if call['relation'] == 'direct_call':
                        reachable.add(target)
                    branch = {'function': target, 'depth': level + 1}
                    if call['status'] != 'resolved' or call['relation'] != 'direct_call':
                        branch['expansion'] = 'uncertain_target'
                    elif target in ancestors:
                        branch['expansion'] = 'cycle_reference'
                    elif level + 1 == depth:
                        branch['expansion'] = 'depth_limit' if self.calls.get(target) else 'leaf'
                    else:
                        branch['expansion'] = 'expanded' if self.calls.get(target) else 'leaf'
                        branch['calls'] = visit(target, level+1, ancestors | {target})
                    branches.append(branch)
                item['branches'] = branches
                result.append(item)
            return result
        calls = visit(identity, 0, {identity})
        return {'schema_version': 1, 'version': VERSION, 'test_id': identity,
                'depth_limit': depth, 'root': self.metadata(identity), 'calls': calls,
                'reachable_function_candidates': sorted(reachable),
                'interpretation': 'lexical source candidates, not runtime coverage'}


class Frame:
    def __init__(self, repo, scope, record):
        self.repo, self.scope, self.record = repo, scope, record
        self.controls = []
        self.deferred = False

    def run(self):
        scope = self.scope
        env = {name: binding('unknown', 'local_binding_not_yet_known:' + name)
               for name in scope.local_names} if scope.kind == 'function' else scope.env
        if env is None:
            env = {}
        if scope.kind == 'function':
            args = self.repo.arguments(scope)
            for argument in args:
                env[argument.arg] = binding('unknown', 'parameter_value_not_inferred')
            parent = scope.parent
            decorators = [ast.unparse(d) for d in getattr(scope.node, 'decorator_list', [])]
            if parent and parent.kind == 'class' and args and 'staticmethod' not in decorators and not isinstance(scope.node, ast.Lambda):
                kind = 'class' if 'classmethod' in decorators or getattr(scope.node, 'name', '') == '__new__' else 'instance'
                env[args[0].arg] = binding(kind, parent.identity)
        if isinstance(scope.node, ast.Lambda):
            self.expr(scope.node.body, env)
        else:
            self.block(scope.node.body, env)
        return env

    def assign(self, target, value, env):
        if isinstance(target, ast.Name):
            for key in list(env):
                if key.startswith(target.id + '.'):
                    del env[key]
            env[target.id] = value
        elif isinstance(target, ast.Attribute):
            name = dotted(target)
            if name:
                env[name] = value
        elif isinstance(target, (ast.Tuple, ast.List)):
            for item in target.elts:
                self.assign(item, UNKNOWN, env)
        elif isinstance(target, ast.Starred):
            self.assign(target.value, UNKNOWN, env)

    def assignment_target_calls(self, target, env):
        if isinstance(target, ast.Attribute):
            self.expr(target.value, env)
        elif isinstance(target, ast.Subscript):
            self.expr(target.value, env)
            self.expr(target.slice, env)
        elif isinstance(target, (ast.Tuple, ast.List)):
            for item in target.elts:
                self.assignment_target_calls(item, env)
        elif isinstance(target, ast.Starred):
            self.assignment_target_calls(target.value, env)

    def expr(self, node, env):
        if node is None:
            return UNKNOWN
        if isinstance(node, ast.Name):
            return self.repo.lookup(self.scope, node.id, env)
        if isinstance(node, ast.Attribute):
            name = dotted(node)
            if name and name in env:
                return self.repo.expand(env[name])
            return self.repo.attribute(self.expr(node.value, env), node.attr)
        if isinstance(node, ast.Constant):
            return binding('external_instance', 'builtins.' + type(node.value).__name__)
        if isinstance(node, ast.Call):
            values = self.expr(node.func, env)
            for argument in node.args:
                self.expr(argument, env)
            for keyword in node.keywords:
                self.expr(keyword.value, env)
            self.call(node, values)
            instances = frozenset()
            for kind, target in values:
                if kind == 'class':
                    cls = self.repo.by_id[target]
                    custom_new = self.repo.class_member(target, '__new__')
                    if any(k == 'function' for k,v in custom_new) or cls.node.keywords:
                        instances |= binding('unknown', 'constructor_return_dispatch_not_inferred')
                    else:
                        instances |= binding('instance', target)
                elif kind == 'external' and target == 'builtins.super' and not node.args:
                    parent = self.scope.parent
                    if parent and parent.kind == 'class':
                        instances |= binding('super', parent.identity)
                    else:
                        instances |= UNKNOWN
                elif kind == 'external' and target in {'builtins.str','builtins.list','builtins.dict','builtins.set','builtins.tuple'}:
                    instances |= binding('external_instance', target)
                else:
                    instances |= binding('unknown', 'call_result_not_inferred')
            return instances or UNKNOWN
        if isinstance(node, ast.Lambda):
            for default in [*node.args.defaults, *[d for d in node.args.kw_defaults if d]]:
                self.expr(default, env)
            scope = self.repo.by_node[id(node)]
            return binding('function', scope.identity)
        if isinstance(node, ast.IfExp):
            self.expr(node.test, env)
            left, right = dict(env), dict(env)
            values = self.expr(node.body, left) | self.expr(node.orelse, right)
            env.update(merge(left, right))
            return values
        if isinstance(node, ast.NamedExpr):
            value = self.expr(node.value, env)
            self.assign(node.target, value, env)
            return value
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            local = dict(env)
            old_deferred = self.deferred
            for number,generator in enumerate(node.generators):
                self.expr(generator.iter, env if number == 0 else local)
                self.assign(generator.target, binding('unknown','comprehension_item'), local)
                if isinstance(node, ast.GeneratorExp):
                    self.deferred = True
                for condition in generator.ifs:
                    self.expr(condition, local)
            for value in ([node.key,node.value] if isinstance(node, ast.DictComp) else [node.elt]):
                self.expr(value, local)
            for child in ast.walk(node):
                if isinstance(child, ast.NamedExpr) and isinstance(child.target, ast.Name):
                    name = child.target.id
                    env[name] = env.get(name, UNKNOWN) | local.get(name, UNKNOWN) | UNKNOWN
            self.deferred = old_deferred
            return UNKNOWN
        if isinstance(node, ast.BoolOp):
            alternatives = []
            alternative = dict(env)
            for value in node.values:
                self.expr(value, alternative)
                alternatives.append(dict(alternative))
            env.update(merge(*alternatives))
            return UNKNOWN
        for child in ast.iter_child_nodes(node):
            self.expr(child, env)
        return UNKNOWN

    def call(self, node, values):
        if not self.record:
            return
        values = self.repo.expand(values)
        targets = set()
        external = set()
        unknown = set()
        classes = set()
        for kind, target in values:
            if kind == 'function':
                targets.add(target)
            elif kind == 'class':
                classes.add(target)
                members = self.repo.class_member(target, '__init__') | self.repo.class_member(target, '__new__')
                constructor_targets = set()
                for mk, mt in members:
                    if mk == 'function':
                        constructor_targets.add(mt)
                targets.update(constructor_targets)
                if not constructor_targets:
                    unknown.add('implicit_or_external_constructor')
                if self.repo.by_id[target].node.keywords:
                    unknown.add('metaclass_dispatch_not_inferred')
            elif kind == 'external':
                external.add(target)
            else:
                unknown.add(target if kind == 'unknown' else 'callable_value_not_inferred')
        for target in targets:
            target_scope = self.repo.by_id[target]
            decorators = [ast.unparse(d) for d in getattr(target_scope.node, 'decorator_list', [])]
            if any(d not in {'staticmethod','classmethod'} for d in decorators):
                unknown.add('decorator_dispatch_not_inferred')
        if len(targets) == 1 and not external and not unknown and len(classes) <= 1:
            status = 'resolved'
        elif targets or len(values) > 1:
            status = 'ambiguous'
        elif external and not unknown:
            status = 'external'
        else:
            status = 'unresolved'
        relation = 'deferred_call_candidate' if self.deferred else 'direct_call'
        if self.deferred:
            unknown.add('deferred_generator_body')
            status = 'unresolved'
        item = {'id': self.scope.identity + f'#call:{node.lineno}:{node.col_offset}:{node.end_lineno}:{node.end_col_offset}',
                'caller': self.scope.identity, 'path': self.scope.path,
                'line': node.lineno, 'column': node.col_offset, 'end_line': node.end_lineno,
                'end_column': node.end_col_offset,
                'expression': ast.unparse(node), 'callee_expression': ast.unparse(node.func),
                'kind': 'constructor' if classes else 'call', 'relation': relation,
                'status': status, 'targets': sorted(targets), 'target_classes': sorted(classes),
                'external_targets': sorted(external), 'unknown_reasons': sorted(unknown),
                'controls': list(self.controls)}
        self.repo.calls[self.scope.identity].append(item)

    def block(self, statements, env):
        for statement in statements:
            self.statement(statement, env)

    def statement(self, node, env):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            for decorator in node.decorator_list:
                self.expr(decorator, env)
            if isinstance(node, ast.ClassDef):
                for base in node.bases:
                    self.expr(base, env)
                for keyword in node.keywords:
                    self.expr(keyword.value, env)
            else:
                for default in [*node.args.defaults, *[v for v in node.args.kw_defaults if v]]:
                    self.expr(default, env)
                if not self.repo.files[self.scope.path]['future_annotations']:
                    for arg in self.repo.arguments(self.repo.by_node[id(node)]):
                        self.expr(arg.annotation, env)
                    self.expr(node.returns, env)
            child = self.repo.by_node[id(node)]
            env[node.name] = binding(child.kind, child.identity)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                env[alias.asname or alias.name.split('.')[0]] = binding('symbol', alias.name if alias.asname else alias.name.split('.')[0])
        elif isinstance(node, ast.ImportFrom):
            info = self.repo.files[self.scope.path]
            package = info['module'].split('.') if info['is_package'] else info['module'].split('.')[:-1]
            prefix = package[:len(package)-node.level+1] if node.level else []
            module = '.'.join([*prefix, *([node.module] if node.module else [])])
            for alias in node.names:
                if alias.name == '*':
                    # A star import can shadow any statically visible name.
                    for name in env:
                        env[name] |= binding('unknown', 'star_import_binding')
                    env['<star-import>'] = binding('unknown', 'star_import_binding')
                else:
                    env[alias.asname or alias.name] = binding('symbol', '.'.join(filter(None,(module,alias.name))))
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            if isinstance(node, ast.AnnAssign) and node.value is None:
                self.assignment_target_calls(node.target, env)
                return
            value = self.expr(node.value, env)
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                self.assignment_target_calls(target, env)
                self.assign(target, value, env)
        elif isinstance(node, ast.AugAssign):
            self.expr(node.target, env)
            self.expr(node.value, env)
            self.assign(node.target, UNKNOWN, env)
        elif isinstance(node, ast.Delete):
            for target in node.targets:
                self.assignment_target_calls(target, env)
                self.assign(target, binding('unknown','deleted_binding'), env)
        elif isinstance(node, ast.If):
            self.expr(node.test, env)
            alternatives = []
            for label,body in [('if',node.body),('else',node.orelse)]:
                alternative = dict(env)
                self.controls.append(label + ':' + ast.unparse(node.test))
                self.block(body, alternative)
                self.controls.pop()
                alternatives.append(alternative)
            env.update(merge(*alternatives))
        elif isinstance(node, (ast.For, ast.AsyncFor, ast.While)):
            # Later iterations can observe bindings assigned by earlier ones.
            names = Scope('', '', 'function', node)
            visitor = LocalNames(names)
            for statement in node.body:
                visitor.visit(statement)
            for name in names.local_names:
                env[name] = env.get(name, UNKNOWN) | binding('unknown', 'loop_carried_binding')
            self.expr(node.test if isinstance(node, ast.While) else node.iter, env)
            alternative = dict(env)
            if not isinstance(node, ast.While):
                self.assign(node.target, binding('unknown','loop_item'), alternative)
            self.controls.append('loop:' + str(node.lineno))
            self.block(node.body, alternative)
            self.controls.pop()
            env.update(merge(env, alternative))
            self.block(node.orelse, env)
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                self.expr(item.context_expr, env)
                if item.optional_vars:
                    self.assign(item.optional_vars, binding('unknown','context_enter_value'), env)
            self.controls.append('with:' + str(node.lineno))
            self.block(node.body, env)
            self.controls.pop()
        elif isinstance(node, (ast.Try, ast.TryStar)):
            body = dict(env)
            self.controls.append('try:' + str(node.lineno))
            self.block(node.body, body)
            self.block(node.orelse, body)
            alternatives = [body]
            for handler in node.handlers:
                alternative = merge(env, body)
                names = Scope('', '', 'function', node)
                visitor = LocalNames(names)
                for statement in node.body:
                    visitor.visit(statement)
                for name in names.local_names:
                    alternative[name] = alternative.get(name, UNKNOWN) | binding('unknown', 'exception_intermediate_binding')
                self.expr(handler.type, alternative)
                if handler.name:
                    alternative[handler.name] = binding('unknown','exception_value')
                self.block(handler.body, alternative)
                if handler.name:
                    alternative[handler.name] = binding('unknown','deleted_exception_binding')
                alternatives.append(alternative)
            self.controls.pop()
            env.update(merge(*alternatives))
            self.block(node.finalbody, env)
        elif isinstance(node, ast.Match):
            self.expr(node.subject, env)
            alternatives = [dict(env)]
            for case in node.cases:
                alternative = dict(env)
                for pattern in ast.walk(case.pattern):
                    name = getattr(pattern, 'name', None) or getattr(pattern, 'rest', None)
                    if isinstance(name, str):
                        alternative[name] = binding('unknown','pattern_value')
                self.expr(case.guard, alternative)
                self.block(case.body, alternative)
                alternatives.append(alternative)
            env.update(merge(*alternatives))
        else:
            for child in ast.iter_child_nodes(node):
                if isinstance(child, ast.stmt):
                    self.statement(child, env)
                else:
                    self.expr(child, env)


def connect(root):
    return sqlite3.connect((Path(root)/'calls.sqlite3').resolve().as_uri()+'?mode=ro&immutable=1', uri=True)


def load_tree(root, identity):
    root = Path(root)
    with connect(root) as db:
        row = db.execute('SELECT offset,length,sha256 FROM test_trees WHERE id=?',(identity,)).fetchone()
    if row is None:
        raise ValueError('Unknown saved test: ' + identity)
    with (root/'test_trees.jsonl').open('rb') as stream:
        stream.seek(row[0]); raw = stream.read(row[1])
    if hashlib.sha256(raw).hexdigest() != row[2]:
        raise ValueError('Saved test tree checksum mismatch')
    return json.loads(raw)


def build(repository, base_sha, output, material_manifest=None, baseline_lock=None):
    repository, output = Path(repository).resolve(), Path(output).resolve()
    if output.exists() or output.is_relative_to(repository):
        raise ValueError('Use a fresh output outside the source repository')
    if len(base_sha) != 40 or any(c not in '0123456789abcdef' for c in base_sha):
        raise ValueError('Expected full lowercase base SHA')
    repo = Repository(repository)
    expected = None
    source_material = None
    if material_manifest:
        material_manifest = Path(material_manifest)
        material = json.loads(read_bytes(material_manifest))
        if material['base_sha'] != base_sha:
            raise ValueError('Material base mismatch')
        parsed = {p:f['sha256'] for p,f in repo.files.items() if 'scope' in f}
        if parsed != material['source_files']:
            raise ValueError('Base Python source differs from frozen TI material')
        database = material_manifest.parent/'.ti.sqlite3'
        if sha(database) != material['files']['.ti.sqlite3']:
            raise ValueError('Frozen TI database changed')
        if '.dynamic.sqlite3' in material['files'] and sha(material_manifest.parent/'.dynamic.sqlite3') != material['files']['.dynamic.sqlite3']:
            raise ValueError('Frozen shared database changed')
        with sqlite3.connect(database.resolve().as_uri()+'?mode=ro&immutable=1',uri=True) as db:
            expected = [row[0] for row in db.execute('SELECT id FROM tests ORDER BY id')]
        if repo.tests() != expected:
            raise ValueError('Source test inventory differs from frozen TI')
        source_material = {'manifest_sha256':sha(material_manifest),
                           'canonical_content_sha256':material['canonical_content_sha256'],
                           'ti_database_sha256':material['files']['.ti.sqlite3'],
                           'shared_database_sha256':material['files'].get('.dynamic.sqlite3')}
    if baseline_lock:
        lock = json.loads(read_bytes(Path(baseline_lock)))
        if lock['base_sha'] != base_sha:
            raise ValueError('Baseline base mismatch')
        declared = {r['path']:r['sha256'] for r in lock['checkout_files']
                    if r['path'].endswith('.py') and not set(Path(r['path']).parts) & EXCLUDED}
        if declared != {p:f['sha256'] for p,f in repo.files.items()}:
            raise ValueError('Base source differs from baseline lock')
    tests = expected if expected is not None else repo.tests()
    output.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix='.'+output.name+'-',dir=output.parent))
    try:
        db = sqlite3.connect(temporary/'calls.sqlite3')
        db.executescript('''CREATE TABLE functions(id TEXT PRIMARY KEY,data TEXT NOT NULL);
          CREATE TABLE calls(id TEXT PRIMARY KEY,caller TEXT NOT NULL,data TEXT NOT NULL);
          CREATE INDEX calls_by_caller ON calls(caller);
          CREATE TABLE edges(caller TEXT,callee TEXT,call_id TEXT,status TEXT,relation TEXT,
                             PRIMARY KEY(caller,callee,call_id));
          CREATE TABLE test_trees(id TEXT PRIMARY KEY,offset INTEGER,length INTEGER,sha256 TEXT);
          CREATE TABLE metadata(key TEXT PRIMARY KEY,value TEXT NOT NULL);''')
        status_counts = Counter(); tree_counts = Counter()
        function_count = edge_count = 0
        with (temporary/'functions.jsonl').open('wb') as functions, (temporary/'calls.jsonl').open('wb') as calls:
            for identity,scope in sorted(repo.by_id.items()):
                if scope.kind != 'function':
                    continue
                metadata = repo.metadata(identity)
                functions.write(encoded(metadata)+b'\n')
                db.execute('INSERT INTO functions VALUES(?,?)',(identity,encoded(metadata).decode()))
                function_count += 1
                for call in sorted(repo.calls.get(identity,[]),key=lambda c:(c['line'],c['column'])):
                    status_counts[call['status']] += 1
                    calls.write(encoded(call)+b'\n')
                    db.execute('INSERT INTO calls VALUES(?,?,?)',(call['id'],identity,encoded(call).decode()))
                    for target in call['targets']:
                        db.execute('INSERT INTO edges VALUES(?,?,?,?,?)',
                                   (identity,target,call['id'],call['status'],call['relation']))
                        edge_count += 1
        with (temporary/'test_trees.jsonl').open('wb') as trees:
            for identity in tests:
                tree = repo.tree(identity)
                tree['base_sha'] = base_sha
                raw = encoded(tree)+b'\n'
                offset = trees.tell(); trees.write(raw)
                db.execute('INSERT INTO test_trees VALUES(?,?,?,?)',
                           (identity,offset,len(raw),hashlib.sha256(raw).hexdigest()))
                tree_counts['with_root_calls' if tree['calls'] else 'without_root_calls'] += 1
                tree_counts['reachable_function_candidates'] += len(tree['reachable_function_candidates'])
        summary = {'tests':len(tests),'functions':function_count,'call_sites':sum(status_counts.values()),
                   'candidate_edges':edge_count,'call_statuses':dict(status_counts),'trees':dict(tree_counts),
                   'source_files':len(repo.files),'parse_errors':repo.errors}
        db.execute('INSERT INTO metadata VALUES(?,?)',('version',VERSION))
        db.execute('INSERT INTO metadata VALUES(?,?)',('base_sha',base_sha))
        db.execute('INSERT INTO metadata VALUES(?,?)',('summary',encoded(summary).decode()))
        db.commit(); db.close()
        write_json(temporary/'summary.json',summary)
        manifest = {'schema_version':1,'version':VERSION,'base_sha':base_sha,'max_depth':2,
                    'builder_sha256':sha(Path(__file__)),'source_material':source_material,
                    'source_files':{p:f['sha256'] for p,f in sorted(repo.files.items())},
                    'test_count':len(tests),'summary':summary,
                    'files':{p.name:sha(p) for p in sorted(temporary.iterdir())},
                    'models_called':0,'target_tests_executed':0,
                    'limitations':['Lexical candidates do not prove execution or runtime dispatch.',
                        'No interprocedural value/return solving, external dependency import, or runtime monkeypatch simulation.',
                        'Ambiguous/decorated targets are retained but not recursively expanded.',
                        'Two layers count explicit call sites; implicit lifecycle calls are excluded.',
                        'Source order is not execution order; branches are conservatively merged.']}
        write_json(temporary/'manifest.json',manifest)
        os.replace(temporary,output)
        return manifest
    except BaseException:
        shutil.rmtree(temporary)
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest='action',required=True)
    make = actions.add_parser('build')
    make.add_argument('--repository',type=Path,required=True)
    make.add_argument('--base-sha',required=True)
    make.add_argument('--output',type=Path,required=True)
    make.add_argument('--material-manifest',type=Path)
    make.add_argument('--baseline-lock',type=Path)
    tree = actions.add_parser('tree')
    tree.add_argument('--bundle',type=Path,required=True)
    tree.add_argument('--test-id',required=True)
    args = parser.parse_args()
    if args.action == 'build':
        result = build(args.repository,args.base_sha,args.output,args.material_manifest,args.baseline_lock)
        print(json.dumps({'base_sha':args.base_sha,'output':str(args.output),'summary':result['summary']},ensure_ascii=False))
    else:
        print(json.dumps(load_tree(args.bundle,args.test_id),ensure_ascii=False,indent=2))


if __name__ == '__main__':
    main()
