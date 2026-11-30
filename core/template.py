"""Крошечный шаблонизатор: {{ var }}, {% for %}, {% if %}, {% include %}.

Сознательно минималистичный: без зависимостей и без логики в шаблонах.
Поддерживается только то, что реально нужно страницам панели.
"""
from __future__ import annotations

import html
import pathlib
import re

TOKEN_RE = re.compile(r"(\{\{.*?\}\}|\{%.*?%\})", re.S)
VIEWS = pathlib.Path(__file__).resolve().parents[1] / "views"
_cache: dict[str, list] = {}


class TemplateError(Exception):
    pass


class _Text:
    __slots__ = ("value",)

    def __init__(self, value: str) -> None:
        self.value = value


class _Var:
    __slots__ = ("expr", "raw")

    def __init__(self, expr: str) -> None:
        self.raw = expr.endswith("|raw")
        if self.raw:
            expr = expr[: -len("|raw")]
        self.expr = expr.strip()


class _For:
    __slots__ = ("var", "expr", "body")

    def __init__(self, var: str, expr: str, body: list) -> None:
        self.var, self.expr, self.body = var, expr, body


class _If:
    __slots__ = ("cond", "body", "orelse")

    def __init__(self, cond: str, body: list, orelse: list) -> None:
        self.cond, self.body, self.orelse = cond, body, orelse


def _tokenize(source: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    pos = 0
    for match in TOKEN_RE.finditer(source):
        if match.start() > pos:
            out.append(("text", source[pos:match.start()]))
        chunk = match.group(1)
        if chunk.startswith("{{"):
            out.append(("var", chunk[2:-2].strip()))
        else:
            out.append(("tag", chunk[2:-2].strip()))
        pos = match.end()
    if pos < len(source):
        out.append(("text", source[pos:]))
    return out


def _parse(tokens: list[tuple[str, str]], i: int = 0, stops: tuple[str, ...] = ()) -> tuple[list, int]:
    nodes: list = []
    while i < len(tokens):
        kind, value = tokens[i]
        if kind == "text":
            nodes.append(_Text(value))
            i += 1
            continue
        if kind == "var":
            nodes.append(_Var(value))
            i += 1
            continue

        head = value.split(None, 1)[0] if value else ""
        if head in stops:
            return nodes, i
        if head == "for":
            m = re.match(r"for\s+(\w+)\s+in\s+(.+)", value)
            if not m:
                raise TemplateError(f"bad for: {value}")
            body, i = _parse(tokens, i + 1, ("endfor",))
            nodes.append(_For(m.group(1), m.group(2).strip(), body))
            i += 1
        elif head == "if":
            cond = value[2:].strip()
            body, i = _parse(tokens, i + 1, ("else", "endif"))
            orelse: list = []
            if i < len(tokens) and tokens[i][1].split(None, 1)[0] == "else":
                orelse, i = _parse(tokens, i + 1, ("endif",))
            nodes.append(_If(cond, body, orelse))
            i += 1
        elif head == "include":
            m = re.match(r'include\s+"([^"]+)"', value)
            if not m:
                raise TemplateError(f"bad include: {value}")
            nodes.append(_Include(m.group(1)))
            i += 1
        else:
            raise TemplateError(f"unknown tag: {value}")
    return nodes, i


class _Include:
    __slots__ = ("name",)

    def __init__(self, name: str) -> None:
        self.name = name


def _load(name: str) -> list:
    if name not in _cache:
        path = VIEWS / name
        if not path.exists():
            raise TemplateError(f"view not found: {name}")
        _cache[name] = _parse(_tokenize(path.read_text(encoding="utf-8")))[0]
    return _cache[name]


_NAME_RE = re.compile(r"^[A-Za-z_][\w]*(\.[A-Za-z_][\w]*)*$")
_CALL_RE = re.compile(r"^([A-Za-z_]\w*)\(([^()]*)\)$")


def _resolve(expr: str, ctx: dict):
    expr = expr.strip()
    call = _CALL_RE.match(expr)
    if call:
        fn = ctx.get(call.group(1))
        if not callable(fn):
            return None
        args = [_resolve(part, ctx) for part in call.group(2).split(",") if part.strip()]
        try:
            return fn(*args)
        except Exception:
            return None
    if not _NAME_RE.match(expr):
        return None
    value = ctx
    for part in expr.split("."):
        if isinstance(value, dict):
            value = value.get(part)
        else:
            value = getattr(value, part, None)
        if value is None:
            return None
    return value


def _render_nodes(nodes: list, ctx: dict, out: list[str]) -> None:
    for node in nodes:
        if isinstance(node, _Text):
            out.append(node.value)
        elif isinstance(node, _Var):
            value = _resolve(node.expr, ctx)
            text = "" if value is None else str(value)
            out.append(text if node.raw else html.escape(text, quote=True))
        elif isinstance(node, _For):
            items = _resolve(node.expr, ctx) or []
            for item in items:
                _render_nodes(node.body, {**ctx, node.var: item}, out)
        elif isinstance(node, _If):
            _render_nodes(node.body if _resolve(node.cond, ctx) else node.orelse, ctx, out)
        elif isinstance(node, _Include):
            _render_nodes(_load(node.name), ctx, out)


def render(name: str, **ctx) -> str:
    out: list[str] = []
    _render_nodes(_load(name), ctx, out)
    return "".join(out)
