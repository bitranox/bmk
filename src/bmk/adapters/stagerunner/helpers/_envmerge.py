"""The ``env=`` line an envcheck remedy proposes: the flagged value merged into ``os.environ``.

The line must be code a reader can paste. A plain ``{**os.environ, **<expr>}`` works for most
values, but three shapes need more care:

* a bare name or attribute may be the caller's ``None`` ("inherit the environment"), so the
  remedy offers to keep that case: ``env=None if env is None else {**os.environ, **env}``;
* a copy of a mapping (``dict(env)``, ``env.copy()``, ``copy.copy(env)``) is redundant once the
  mapping is spread, so the remedy merges the mapping itself. ``dict(None)`` and ``None.copy()``
  raise, so after those the mapping cannot be None and no None case is offered;
* ``X if env is not None else None`` already keeps the None case, so the remedy keeps it too,
  around the merged mapping, instead of testing the whole conditional for None.

Any other expression (a helper call such as ``child_environment(env)``) is merged as it is: its
result is not the caller's parameter, so a None test on it would mean nothing. A None it can
evaluate to (``env or None``, ``base if flag else None``) becomes ``{}`` inside the spread:
spreading None raises, while merging an empty mapping gives the child the caller's environment,
which is what None meant.
"""

from __future__ import annotations

import ast

__all__ = ["merge_line"]

# Copies whose argument cannot be None (dict(None) raises) and copies that hand None back.
_RAISING_COPIES = frozenset({"dict"})
_NONE_PASSING_COPIES = frozenset({"copy", "deepcopy"})
# Operands a dict display can spread without parentheses (``**`` binds tighter than these do not).
_BARE_SPREADABLE = (ast.Name, ast.Attribute, ast.Call, ast.Subscript, ast.Dict, ast.DictComp, ast.BinOp)


def merge_line(expression: str, *, keep_none: bool) -> str:
    """The ``env=`` line merging ``expression`` into the caller's environment.

    Args:
        expression: The flagged ``env=`` expression as source text (it may be shortened).
        keep_none: Offer to keep a None value, for a value that may be the caller's None.

    Returns:
        The line, plus a parenthesised None alternative where one applies.

    Examples:
        >>> merge_line("env", keep_none=True)
        'env={**os.environ, **env} (if it may be None, keep that case: env=None if env is None else {**os.environ, **env})'
        >>> merge_line("dict(env)", keep_none=True)
        'env={**os.environ, **env}'
        >>> merge_line("dict(env) if env is not None else None", keep_none=True)
        'env=None if env is None else {**os.environ, **env}'
        >>> merge_line("child_environment(env)", keep_none=True)
        'env={**os.environ, **child_environment(env)}'
    """
    node = _parse(expression)
    if node is None:
        return f"env={{**os.environ, **{expression}}}"
    guarded = _guarded(node)
    if guarded is not None:
        return _none_kept(guarded)
    operand = _copied_operand(node)
    if operand is None:
        spreadable = _none_as_empty(node)
        text = ast.unparse(spreadable)
        spread = text if isinstance(spreadable, _BARE_SPREADABLE) else f"({text})"
        return f"env={{**os.environ, **{spread}}}"
    reference, may_be_none = operand
    merged = _merged(reference)
    if keep_none and may_be_none:
        return f"{merged} (if it may be None, keep that case: {_none_kept(reference)})"
    return merged


def _parse(expression: str) -> ast.expr | None:
    """``expression`` as an AST, or None when it does not parse (a shortened text ends in ``...``)."""
    try:
        return ast.parse(expression, mode="eval").body
    except SyntaxError:
        return None


def _merged(reference: str) -> str:
    return f"env={{**os.environ, **{reference}}}"


def _none_kept(reference: str) -> str:
    return f"env=None if {reference} is None else {{**os.environ, **{reference}}}"


def _is_reference(node: ast.expr) -> bool:
    return isinstance(node, (ast.Name, ast.Attribute))


def _copied_operand(node: ast.expr) -> tuple[str, bool] | None:
    """The mapping ``node`` reads (itself, or what a copy wraps) and whether it can still be None."""
    if _is_reference(node):
        return ast.unparse(node), True
    if not isinstance(node, ast.Call) or node.keywords:
        return None
    func = node.func
    if isinstance(func, ast.Attribute) and func.attr == "copy" and not node.args and _is_reference(func.value):
        return ast.unparse(func.value), False
    if len(node.args) != 1 or not _is_reference(node.args[0]):
        return None
    name = _copy_name(func)
    if name is None:
        return None
    return ast.unparse(node.args[0]), name in _NONE_PASSING_COPIES


def _copy_name(func: ast.expr) -> str | None:
    """``dict``, ``copy`` or ``deepcopy`` when ``func`` names one of them (``copy.copy`` included)."""
    if isinstance(func, ast.Name):
        return func.id if func.id in _RAISING_COPIES | _NONE_PASSING_COPIES else None
    if not isinstance(func, ast.Attribute) or not isinstance(func.value, ast.Name) or func.value.id != "copy":
        return None
    return func.attr if func.attr in _NONE_PASSING_COPIES else None


def _guarded(node: ast.expr) -> str | None:
    """For ``X if v is not None else None`` (either order), the mapping ``v`` when ``X`` copies it."""
    if not isinstance(node, ast.IfExp):
        return None
    body_none, else_none = _is_none(node.body), _is_none(node.orelse)
    if body_none == else_none:
        return None
    branch = node.orelse if body_none else node.body
    operand = _copied_operand(branch)
    tested = _none_tested(node.test, is_none=body_none)
    if operand is None or tested is None or operand[0] != tested:
        return None
    return tested


def _none_tested(test: ast.expr, *, is_none: bool) -> str | None:
    """``v`` when ``test`` is ``v is None`` (``is_none``) or ``v is not None`` (otherwise)."""
    if not isinstance(test, ast.Compare) or len(test.ops) != 1 or not _is_none(test.comparators[0]):
        return None
    wanted = ast.Is if is_none else ast.IsNot
    if not isinstance(test.ops[0], wanted) or not _is_reference(test.left):
        return None
    return ast.unparse(test.left)


def _none_as_empty(node: ast.expr) -> ast.expr:
    """``node`` with each None it can evaluate to (a conditional's branch, an ``or`` operand) as ``{}``."""
    if _is_none(node):
        return ast.Dict(keys=[], values=[])
    if isinstance(node, ast.IfExp):
        return ast.IfExp(test=node.test, body=_none_as_empty(node.body), orelse=_none_as_empty(node.orelse))
    if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
        return ast.BoolOp(op=node.op, values=[_none_as_empty(value) for value in node.values])
    return node


def _is_none(node: ast.expr) -> bool:
    return isinstance(node, ast.Constant) and node.value is None
