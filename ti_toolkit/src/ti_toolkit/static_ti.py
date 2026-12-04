"""Full 18-field AST-only static Test Intention (TI) extractor.

Combines the 10 core static fields, 5 maintenance categories, and 3 structured
source-level views (`inputs`, `operations`, `environment_mock`) with bounded
lexical origin tracking and zero LLM calls.
"""
from __future__ import annotations

import ast
import copy
from pathlib import Path
from typing import Any
import unittest

from .ast_index import PortableSourceIndex, digest, dotted, expression
from .constants import FACTS_FIELDS, MAINTENANCE_CATEGORIES
from .maintenance import MaintenanceExtractor

VERSION = "static-ti-v1"
MOCK_TYPES = frozenset({"Mock", "MagicMock", "AsyncMock", "NonCallableMock", "NonCallableMagicMock"})
MOCK_ROOTS = ("unittest.mock.", "mock.")
CHECK_METHODS = {name for name in dir(unittest.TestCase) if name.startswith("assert")} | {
    "fail",
    "successResultOf",
    "failureResultOf",
    "assertNoResult",
    "assertFailure",
}


def source_span(index: PortableSourceIndex, record: dict[str, Any], node: ast.AST) -> dict[str, Any]:
    return {
        "path": record["path"],
        "start_line": node.lineno,
        "end_line": node.end_lineno,
        "start_column": node.col_offset,
        "end_column": node.end_col_offset,
        "file_sha256": index.files[record["path"]]["sha256"],
    }


class LexicalScope:
    """Bounded lexical tracking within a function or class/module block."""

    def __init__(
        self,
        index: PortableSourceIndex,
        record: dict[str, Any],
        statements: list[ast.stmt] | None = None,
    ) -> None:
        self.index = index
        self.record = record
        self.bindings: dict[str, dict[str, Any]] = {}
        self.aliases: dict[str, str] = dict(index.files[record["path"]]["imports"])
        self.mocks: set[str] = set()
        self.inputs: list[dict[str, Any]] = []
        self.operations: list[dict[str, Any]] = []
        self.environment: list[dict[str, Any]] = []
        self.assignment_sources: dict[tuple[str, int], dict[str, Any]] = {}

        node = record.get("node")
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            injected = []
            for decorator in reversed(node.decorator_list):
                name = self.qualified(decorator.func) if isinstance(decorator, ast.Call) else ""
                if isinstance(decorator, ast.Call) and self.is_patch(name):
                    if name.endswith(".dict"):
                        continue
                    if self.patch_creates_mock(decorator):
                        injected.append(decorator)
            arguments = [
                a.arg for a in (*node.args.posonlyargs, *node.args.args) if a.arg not in {"self", "cls"}
            ]
            for arg, _ in zip(arguments, injected):
                self.mocks.add(arg)
            for decorator in node.decorator_list:
                self.visit(decorator, [{"kind": "decorator", "expression": expression(decorator)}])
                self.parameterization(decorator)
            for arg in (
                *node.args.posonlyargs,
                *node.args.args,
                *node.args.kwonlyargs,
                *[a for a in (node.args.vararg, node.args.kwarg) if a],
            ):
                self.aliases.pop(arg.arg, None)
            self.block(node.body, [])
        else:
            self.block(statements or [], [])

        for rows in (self.inputs, self.operations, self.environment):
            rows.sort(key=lambda r: (r["source"]["start_line"], r["source"]["start_column"], r["id"]))

    def fact(self, kind: str, node: ast.AST, controls: list[dict[str, Any]], **values: Any) -> dict[str, Any]:
        item = {
            "kind": kind,
            "scope": self.record["id"],
            "source": source_span(self.index, self.record, node),
            "expression": expression(node),
            "controls": copy.deepcopy(controls),
            **values,
        }
        return {"id": digest(item)[:24], **item}

    def qualified(self, node: ast.AST) -> str:
        name = dotted(node) or ""
        first, _, rest = name.partition(".")
        if first not in self.aliases:
            return ""
        return ".".join(filter(None, (self.aliases[first], rest)))

    @staticmethod
    def is_patch(name: str) -> bool:
        return any(name in {f"{r}patch", f"{r}patch.object", f"{r}patch.dict"} for r in MOCK_ROOTS)

    @staticmethod
    def is_mock(name: str) -> bool:
        return any(name == f"{root}{kind}" for root in MOCK_ROOTS for kind in MOCK_TYPES)

    def patch_creates_mock(self, call: ast.Call) -> bool:
        name = self.qualified(call.func)
        if not self.is_patch(name) or name.endswith(".dict"):
            return False
        if len(call.args) > (2 if name.endswith(".object") else 1):
            return False
        for keyword in call.keywords:
            if keyword.arg in {"new", None}:
                return False
            if keyword.arg == "new_callable" and not self.is_mock(self.qualified(keyword.value)):
                return False
        return True

    def origins(self, node: ast.AST) -> dict[str, Any]:
        name = dotted(node)
        if name and name in self.bindings:
            result = copy.deepcopy(self.bindings[name])
            current = result
            for _ in range(8):
                if not current.get("upstream"):
                    break
                current = current["upstream"]
            if current.get("upstream"):
                current["upstream"] = {
                    "status": "expression_only",
                    "reason": "assignment origin depth limit",
                }
            return result
        return {
            "status": "literal" if isinstance(node, ast.Constant) else "expression_only",
            "expression": expression(node),
            "reason": None if isinstance(node, ast.Constant) else "runtime value is not evaluated",
        }

    def parameterization(self, node: ast.AST) -> None:
        if not isinstance(node, ast.Call) or not self.qualified(node.func).endswith(".mark.parametrize"):
            return
        if not self.qualified(node.func).startswith("pytest.") or len(node.args) < 2:
            return
        self.inputs.append(
            self.fact(
                "parameterization",
                node,
                [],
                names=expression(node.args[0]),
                values_expression=expression(node.args[1]),
                status="source_syntax",
                runtime_value_evaluated=False,
            )
        )

    def block(self, statements: list[ast.stmt], controls: list[dict[str, Any]]) -> None:
        for node in statements:
            self.visit(node, controls)

    def branch(self, groups: list[tuple[list[ast.AST], dict[str, Any]]], controls: list[dict[str, Any]]) -> None:
        saved = copy.deepcopy((self.bindings, self.aliases, self.mocks))
        written: set[str] = set()
        for nodes, marker in groups:
            self.bindings, self.aliases, self.mocks = copy.deepcopy(saved)
            for name in marker.get("bound_names", []):
                self.bindings.pop(name, None)
                self.aliases.pop(name, None)
                self.mocks.discard(name)
                written.add(name)
            self.block(nodes, [*controls, marker])  # type: ignore[arg-type]
            written.update(
                n.id
                for statement in nodes
                for n in ast.walk(statement)
                if isinstance(n, ast.Name) and isinstance(n.ctx, (ast.Store, ast.Del))
            )
            written.update(
                dotted(n) or ""
                for statement in nodes
                for n in ast.walk(statement)
                if isinstance(n, ast.Attribute) and isinstance(n.ctx, (ast.Store, ast.Del))
            )
            written.update(
                alias.asname or alias.name.split(".")[0]
                for statement in nodes
                for n in ast.walk(statement)
                if isinstance(n, (ast.Import, ast.ImportFrom))
                for alias in n.names
            )
            written.update(
                n.name
                for statement in nodes
                for n in ast.walk(statement)
                if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            )
        self.bindings, self.aliases, self.mocks = saved
        for name in written:
            if not name:
                continue
            self.bindings.pop(name, None)
            self.aliases.pop(name, None)
            self.mocks.discard(name)

    def bind(
        self,
        target: ast.AST,
        value: ast.AST,
        node: ast.AST,
        controls: list[dict[str, Any]],
    ) -> None:
        self.assignment_sources[(expression(target), node.lineno)] = source_span(
            self.index, self.record, node
        )
        if isinstance(target, ast.Subscript) and self.qualified(target.value) == "os.environ":
            self.environment.append(
                self.fact(
                    "environment_assignment",
                    node,
                    controls,
                    target=expression(target),
                    value_expression=expression(value),
                    status="source_supported",
                    basis="os.environ lexical import binding",
                )
            )
        name = dotted(target)
        if not name:
            for child in ast.walk(target):
                if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Store):
                    self.bindings.pop(child.id, None)
                    self.aliases.pop(child.id, None)
                    self.mocks.discard(child.id)
            return
        origin = self.origins(value)
        self.bindings[name] = {
            "status": "assignment_source",
            "expression": expression(value),
            "source": source_span(self.index, self.record, node),
            "upstream": origin if dotted(value) in self.bindings else None,
            "reason": "source expression; runtime value is not evaluated",
        }
        if isinstance(value, ast.Call):
            known_mock = self.is_mock(self.qualified(value.func))
        else:
            val_name = dotted(value) or ""
            known_mock = any(val_name == m or val_name.startswith(f"{m}.") for m in self.mocks)
        if known_mock:
            self.mocks.add(name)
        else:
            self.mocks.discard(name)
        if isinstance(target, ast.Name):
            self.aliases.pop(name, None)
        if isinstance(target, ast.Attribute) and target.attr in {"return_value", "side_effect"}:
            receiver = dotted(target.value) or ""
            bound_mock = any(receiver == m or receiver.startswith(f"{m}.") for m in self.mocks)
            self.environment.append(
                self.fact(
                    "mock_configuration",
                    node,
                    controls,
                    target=expression(target),
                    value_expression=expression(value),
                    status="source_supported" if bound_mock else "candidate",
                    basis="lexical mock binding"
                    if bound_mock
                    else "attribute name only; receiver type unknown",
                )
            )

    def visit(self, node: ast.AST, controls: list[dict[str, Any]]) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            if hasattr(node, "name"):
                self.aliases.pop(node.name, None)
                self.bindings.pop(node.name, None)
                self.mocks.discard(node.name)
            return
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                if alias.name == "*":
                    continue
                name = alias.asname or alias.name.split(".")[0]
                if isinstance(node, ast.Import):
                    target = alias.name if alias.asname else alias.name.split(".")[0]
                else:
                    module = node.module or ""
                    if node.level:
                        current = self.index.files[self.record["path"]]["module"].split(".")
                        package = current if self.record["path"].endswith("/__init__.py") else current[:-1]
                        prefix = ".".join(package[: len(package) - node.level + 1])
                        module = ".".join(filter(None, (prefix, module)))
                    target = ".".join(filter(None, (module, alias.name)))
                self.aliases[name] = target
                self.bindings.pop(name, None)
                self.mocks.discard(name)
            return
        if isinstance(node, ast.If):
            self.visit(node.test, controls)
            self.branch(
                [
                    (node.body, {"kind": "if", "expression": expression(node.test), "branch": "body"}),
                    (node.orelse, {"kind": "if", "expression": expression(node.test), "branch": "else"}),
                ],
                controls,
            )
            return
        if isinstance(node, ast.IfExp):
            self.visit(node.test, controls)
            self.branch(
                [
                    ([node.body], {"kind": "conditional_expression", "expression": expression(node.test), "branch": "body"}),
                    ([node.orelse], {"kind": "conditional_expression", "expression": expression(node.test), "branch": "else"}),
                ],
                controls,
            )
            return
        if isinstance(node, ast.Match):
            self.visit(node.subject, controls)
            groups = []
            for case in node.cases:
                names = [
                    n.name for n in ast.walk(case.pattern) if isinstance(n, (ast.MatchAs, ast.MatchStar)) and n.name
                ]
                names += [
                    n.rest for n in ast.walk(case.pattern) if isinstance(n, ast.MatchMapping) and n.rest
                ]
                groups.append((
                    [*([case.guard] if case.guard else []), *case.body],
                    {
                        "kind": "match",
                        "expression": expression(node.subject),
                        "pattern": expression(case.pattern),
                        "bound_names": names,
                    },
                ))
            self.branch(groups, controls)
            return
        if isinstance(node, (ast.ListComp, ast.SetComp, ast.DictComp, ast.GeneratorExp)):
            saved = copy.deepcopy((self.bindings, self.aliases, self.mocks))
            markers = list(controls)
            for generator in node.generators:
                self.visit(generator.iter, markers)
                for name_node in ast.walk(generator.target):
                    if isinstance(name_node, ast.Name):
                        self.bindings.pop(name_node.id, None)
                        self.aliases.pop(name_node.id, None)
                        self.mocks.discard(name_node.id)
                markers.append({
                    "kind": "comprehension",
                    "expression": expression(generator.iter),
                    "target": expression(generator.target),
                    "async": bool(generator.is_async),
                })
                for condition in generator.ifs:
                    self.visit(condition, markers)
                    markers.append({"kind": "comprehension_if", "expression": expression(condition)})
            for element in ([node.key, node.value] if isinstance(node, ast.DictComp) else [node.elt]):
                self.visit(element, markers)
            self.bindings, self.aliases, self.mocks = saved
            return
        if isinstance(node, (ast.For, ast.AsyncFor, ast.While)):
            test = node.test if isinstance(node, ast.While) else node.iter
            self.visit(test, controls)
            groups = [
                (node.body, {"kind": type(node).__name__, "expression": expression(test), "branch": "body"}),
                (node.orelse, {"kind": type(node).__name__, "expression": expression(test), "branch": "else"}),
            ]
            if not isinstance(node, ast.While):
                for name_node in ast.walk(node.target):
                    if isinstance(name_node, ast.Name):
                        self.bindings.pop(name_node.id, None)
                        self.aliases.pop(name_node.id, None)
                        self.mocks.discard(name_node.id)
            self.branch(groups, controls)
            if not isinstance(node, ast.While):
                for name_node in ast.walk(node.target):
                    if isinstance(name_node, ast.Name):
                        self.bindings.pop(name_node.id, None)
                        self.aliases.pop(name_node.id, None)
                        self.mocks.discard(name_node.id)
            return
        if isinstance(node, (ast.Try, getattr(ast, "TryStar", ast.Try))):
            groups = [(node.body, {"kind": "try", "branch": "body"})]
            for handler in node.handlers:
                groups.append((
                    handler.body,
                    {
                        "kind": "except",
                        "expression": expression(handler.type) if handler.type else "*",
                        "bound_names": [handler.name] if handler.name else [],
                    },
                ))
            groups += [
                (node.orelse, {"kind": "try", "branch": "else"}),
                (node.finalbody, {"kind": "try", "branch": "finally"}),
            ]
            self.branch(groups, controls)
            return
        if isinstance(node, (ast.With, ast.AsyncWith)):
            markers = []
            for item in node.items:
                self.visit(item.context_expr, controls)
                markers.append({"kind": type(node).__name__, "expression": expression(item.context_expr)})
                if item.optional_vars:
                    for name_node in ast.walk(item.optional_vars):
                        if isinstance(name_node, ast.Name):
                            self.bindings.pop(name_node.id, None)
                            self.aliases.pop(name_node.id, None)
                            self.mocks.discard(name_node.id)
                    if isinstance(item.context_expr, ast.Call) and self.patch_creates_mock(item.context_expr):
                        name = dotted(item.optional_vars)
                        if name:
                            self.mocks.add(name)
            self.block(node.body, [*controls, *markers])
            return
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            if node.value is not None:
                self.visit(node.value, controls)
                for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                    self.bind(target, node.value, node, controls)
            return
        if isinstance(node, (ast.AugAssign, ast.NamedExpr)):
            self.visit(node.value, controls)
            name = dotted(node.target)
            if name:
                self.bindings.pop(name, None)
                self.aliases.pop(name, None)
                self.mocks.discard(name)
            return
        if isinstance(node, ast.Delete):
            for target in node.targets:
                name = dotted(target)
                if name:
                    self.bindings.pop(name, None)
                    self.aliases.pop(name, None)
                    self.mocks.discard(name)
            return
        if isinstance(node, ast.Await):
            self.visit(node.value, [*controls, {"kind": "await", "expression": expression(node.value)}])
            return
        if isinstance(node, ast.Call):
            name, qualified = dotted(node.func), self.qualified(node.func)
            targets = self.index.resolve(name, self.record)
            status = (
                "ambiguous"
                if any(t in self.index.duplicate_symbols for t in targets)
                else "resolved"
                if len(targets) == 1
                else "ambiguous"
                if targets
                else "unresolved"
            )
            operation = self.fact(
                "call",
                node,
                controls,
                name=name,
                qualified_name_candidate=qualified,
                receiver=expression(node.func.value) if isinstance(node.func, ast.Attribute) else None,
                targets=targets,
                status=status,
                order_basis="source position, not execution order",
            )
            self.operations.append(operation)
            leaf = (name or "").split(".")[-1]
            check = qualified in {"pytest.raises", "pytest.warns"} or (
                isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id in {"self", "cls"}
                and leaf in CHECK_METHODS
            )
            if not check:
                for position, argument in enumerate(node.args):
                    value = argument.value if isinstance(argument, ast.Starred) else argument
                    self.inputs.append(
                        self.fact(
                            "call_argument",
                            value,
                            controls,
                            call_id=operation["id"],
                            call=name or expression(node.func),
                            position=position,
                            call_source=operation["source"],
                            unpack=isinstance(argument, ast.Starred),
                            origin=self.origins(value),
                        )
                    )
                for keyword in node.keywords:
                    self.inputs.append(
                        self.fact(
                            "call_argument",
                            keyword.value,
                            controls,
                            call_id=operation["id"],
                            call=name or expression(node.func),
                            keyword=keyword.arg,
                            call_source=operation["source"],
                            unpack=keyword.arg is None,
                            origin=self.origins(keyword.value),
                        )
                    )
            if self.is_patch(qualified) or self.is_mock(qualified):
                self.environment.append(
                    self.fact(
                        "patch" if self.is_patch(qualified) else "mock_creation",
                        node,
                        controls,
                        qualified_name=qualified,
                        arguments=[expression(a) for a in node.args],
                        keywords=[{"name": k.arg, "expression": expression(k.value)} for k in node.keywords],
                        status="source_supported",
                        basis="lexical import binding; execution not asserted",
                    )
                )
            elif qualified in {"os.putenv", "os.unsetenv"} or (
                qualified.startswith("os.environ.")
                and leaf in {"update", "pop", "clear", "setdefault"}
            ):
                self.environment.append(
                    self.fact(
                        "environment_call",
                        node,
                        controls,
                        qualified_name=qualified,
                        status="source_supported",
                        basis="os lexical import binding",
                    )
                )
            elif name and name.startswith("monkeypatch.") and leaf in {
                "setenv",
                "delenv",
                "setattr",
                "delattr",
                "setitem",
                "delitem",
                "chdir",
                "syspath_prepend",
            }:
                self.environment.append(
                    self.fact(
                        "environment_call",
                        node,
                        controls,
                        qualified_name=qualified,
                        status="candidate",
                        basis="receiver spelling; fixture/runtime binding not proven",
                    )
                )
        for child in ast.iter_child_nodes(node):
            self.visit(child, controls)


class StaticTIExtractor:
    """Build complete 18-field AST-derived records with scope caching."""

    def __init__(
        self,
        repository: Path | str,
        *,
        portable_test_discovery: bool = True,
    ) -> None:
        self.maintenance = MaintenanceExtractor(
            repository, portable_test_discovery=portable_test_discovery
        )
        self.index = self.maintenance.index
        self._scope_cache: dict[str, LexicalScope] = {}

    def scope(self, context: dict[str, Any]) -> LexicalScope:
        identity = context["id"]
        if identity not in self._scope_cache:
            record = self.index.symbols.get(identity)
            if record and record["kind"] == "function":
                self._scope_cache[identity] = LexicalScope(self.index, record)
            else:
                path = context["path"]
                owner = identity.removesuffix("#class-settings")
                parent = self.index.symbols.get(owner)
                tree = parent["node"] if parent else self.index.files[path]["tree"]
                statements = [
                    n
                    for n in tree.body
                    if not isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                ]
                self._scope_cache[identity] = LexicalScope(
                    self.index, {"id": identity, "path": path, "parent": None}, statements
                )
        return self._scope_cache[identity]

    def describe(
        self,
        identity: str,
        *,
        max_depth: int = 2,
        max_context_chars: int = 24000,
    ) -> dict[str, Any]:
        original = self.index.describe(
            identity, max_depth=max_depth, max_context_chars=max_context_chars
        )
        body = self.scope(original["source"])
        sections: dict[str, list[dict[str, Any]]] = {
            "inputs": [],
            "operations": [],
            "environment_mock": [],
        }
        for context in [original["source"], *original["contexts"]]:
            scope_obj = self.scope(context)
            origin_scope = "test_body" if context["id"] == identity else "associated_definition"
            for key, rows in (
                ("inputs", scope_obj.inputs),
                ("operations", scope_obj.operations),
                ("environment_mock", scope_obj.environment),
            ):
                sections[key].extend(dict(row, origin_scope=origin_scope) for row in rows)

        facts = original["static"]
        facts["mock"] = body.environment
        by_call = {(o["expression"], o["source"]["start_line"]): o for o in body.operations}
        for call in facts["calls"]:
            operation = by_call.get((call["expression"], call["line"]))
            if operation:
                call["source"] = operation["source"]
        for assignment in facts["assignments"]:
            span = body.assignment_sources.get((assignment["target"], assignment["line"]))
            if span:
                assignment["source"] = span
        for parameter in facts["parameters"]:
            operation = by_call.get((parameter["expression"], parameter["line"]))
            if operation:
                parameter["source"] = operation["source"]

        direct = [
            e
            for e in facts["dependency_links"]
            if e["source"] == identity and e["depth"] == 1
        ]
        contexts_by_id = {c["id"]: c for c in original["contexts"]}
        coverage = self.maintenance.describe(
            identity,
            [(e["target"], e["relation"]) for e in direct if e["target"] in contexts_by_id],
        )
        maintenance = {
            key: [self.maintenance.facts[fid] for fid in coverage["facts"][key]]
            for key in MAINTENANCE_CATEGORIES
        }
        location = {
            k: original["source"][k] for k in ("path", "start_line", "end_line", "source_sha256")
        }
        qualified = original["qualified_name"]
        return {
            "identity": identity,
            "path": original["path"],
            "owner": qualified.rsplit(".", 1)[0] if "." in qualified else "",
            "dependencies": direct,
            "facts": {key: facts[key] for key in FACTS_FIELDS},
            **sections,
            "maintenance": maintenance,
            "location": location,
            "evidence": [
                {k: c[k] for k in ("id", "path", "start_line", "end_line", "kind")}
                for c in original["contexts"]
            ],
            "uncertainties": original["uncertainty"],
            "extraction": {
                "version": VERSION,
                "max_depth": max_depth,
                "max_context_chars": max_context_chars,
                "maintenance": coverage["coverage"],
                "source_errors": self.index.errors,
                "limitations": [
                    "lexical binding candidates; no runtime dispatch proof",
                    "bounded assignment sources; no interprocedural value evaluation",
                    "environment lifetime is not evaluated",
                ],
                "scope": "source syntax; associated definitions are not execution proof",
            },
        }
