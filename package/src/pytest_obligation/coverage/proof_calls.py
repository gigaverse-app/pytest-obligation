"""Opt-in declaration policy: find direct proof calls outside ExtraProof runners.

Standalone proof calls remain supported by the library. Applications choosing
mandatory generated enrollment can use this scan with their own reviewed list.
It does not resolve local proof aliases or reflective getattr calls.
"""

import ast
from collections.abc import Iterator, Mapping

from pytest_obligation.coverage.project import dotted_parts, terminal_name
from pytest_obligation.models import HarnessModel
from pytest_obligation.worker_death import module_in_packages

# Equality/reporting helpers do not exercise a generated guarantee.
_NOT_PROOFS = frozenset({"assert_observation"})

_HARNESS_PACKAGES = ("pytest_obligation", "due_work_harness", "due.django.conformance")


class ProofCall(HarnessModel):
    """One direct assertion call: dotted source module, local proof name and line."""

    module: str
    proof: str
    line: int


def _harness_names(tree: ast.Module) -> tuple[set[str], set[str]]:
    """
    Local names bound to harness proofs, and to harness modules, at any depth.

    ``from <harness>... import assert_x [as y]`` binds a proof;
    ``from <harness or its parent> import sweep [as s]`` and
    ``import <harness>.sweep as s`` bind a module, whose ``s.assert_x(...)``
    calls are proofs too. A lowercase non-proof name imported from the harness
    is taken for a module; a function imported that way only matters if it has
    an ``assert_*`` attribute, which none has.
    """
    proofs: set[str] = set()
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            for alias in node.names:
                bound = alias.asname or alias.name
                if (
                    module_in_packages(node.module, _HARNESS_PACKAGES)
                    and alias.name.startswith("assert_")
                    and alias.name not in _NOT_PROOFS
                ):
                    proofs.add(bound)
                elif module_in_packages(f"{node.module}.{alias.name}", _HARNESS_PACKAGES) and alias.name.islower():
                    modules.add(bound)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if module_in_packages(alias.name, _HARNESS_PACKAGES) and alias.asname:
                    modules.add(alias.asname)
    return proofs, modules


def _partial_wrappers(tree: ast.Module) -> set[str]:
    """Unshadowed module imports of functools.partial, including import aliases.

    Ambiguous bindings fail closed: a reassignment or a shadow in any scope leaves
    the proof visible to the declaration policy rather than exempting it.
    """
    imported: dict[str, str] = {}
    aliases: set[int] = set()
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module == "functools" and not node.level:
            for alias in node.names:
                if alias.name == "partial":
                    imported[alias.asname or alias.name] = ""
                    aliases.add(id(alias))
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "functools":
                    imported[alias.asname or alias.name] = ".partial"
                    aliases.add(id(alias))
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del)):
            imported.pop(node.id, None)
        elif isinstance(node, ast.Attribute) and isinstance(node.ctx, (ast.Store, ast.Del)):
            if parts := dotted_parts(node):
                imported.pop(parts[0], None)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            imported.pop(node.name, None)
        elif isinstance(node, ast.arg):
            imported.pop(node.arg, None)
        elif isinstance(node, ast.alias) and id(node) not in aliases:
            imported.pop(node.asname or node.name.split(".", 1)[0], None)
    return {name + suffix for name, suffix in imported.items()}


def _extra_proof_runners(tree: ast.Module) -> set[int]:
    """
    Node ids of the runners passed to ``ExtraProof``: the sanctioned way to apply a configured proof.

    Only the module-level function the runner names, or the lambda itself, is
    spared, never another function that happens to share the name. Imported
    ``functools.partial`` may configure that runner without creating a new proof.
    """
    module_functions = {
        node.name: node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    partials = _partial_wrappers(tree)
    runners: set[int] = set()
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and terminal_name(node.func) == "ExtraProof"):
            continue
        passed = [keyword.value for keyword in node.keywords if keyword.arg == "run"] + node.args[1:2]
        for runner in passed:
            while isinstance(runner, ast.Call) and ast.unparse(runner.func) in partials and runner.args:
                runner = runner.args[0]
            if isinstance(runner, ast.Lambda):
                runners.add(id(runner))
            elif isinstance(runner, ast.Name) and runner.id in module_functions:
                runners.add(id(module_functions[runner.id]))
    return runners


def _proof_called(call: ast.Call, proofs: set[str], modules: set[str]) -> str | None:
    if isinstance(call.func, ast.Name) and call.func.id in proofs:
        return call.func.id
    if (
        isinstance(call.func, ast.Attribute)
        and call.func.attr.startswith("assert_")
        and call.func.attr not in _NOT_PROOFS
    ):
        parts = dotted_parts(call.func.value)
        owner = None if parts is None else [parts[0], *parts[1]]
        if owner is not None and (owner[0] in modules or module_in_packages(".".join(owner), _HARNESS_PACKAGES)):
            return call.func.attr
    return None


def proof_calls(module: str, source: str) -> Iterator[ProofCall]:
    """Calls to harness proofs outside an ``ExtraProof`` runner."""
    tree = ast.parse(source)
    proofs, modules = _harness_names(tree)
    if not (proofs or modules or any(prefix in source for prefix in _HARNESS_PACKAGES)):
        return
    runners = _extra_proof_runners(tree)

    def visit(node: ast.AST, inside_runner: bool) -> Iterator[ProofCall]:
        inside_runner = inside_runner or id(node) in runners
        if not inside_runner and isinstance(node, ast.Call) and (proof := _proof_called(node, proofs, modules)):
            yield ProofCall(module=module, proof=proof, line=node.lineno)
        for child in ast.iter_child_nodes(node):
            yield from visit(child, inside_runner)

    yield from visit(tree, False)


def assert_declared_proofs(sources: Mapping[str, str], *, reviewed: Mapping[tuple[str, str], str]) -> None:
    """Reject unexplained calls and stale reviewed exceptions in caller-selected test source."""
    calls = [call for module, source in sources.items() for call in proof_calls(module, source)]
    named = {(call.module, call.proof) for call in calls}
    unreviewed = [
        f"{call.module}:{call.line} -> {call.proof}" for call in calls if (call.module, call.proof) not in reviewed
    ]
    stale = sorted(reviewed.keys() - named)
    thin = sorted(key for key, reason in reviewed.items() if len(reason.strip()) < 20)
    assert not (unreviewed or stale or thin), (
        f"Declare generated proofs: unreviewed={unreviewed}; stale={stale}; thin reasons={thin}"
    )
