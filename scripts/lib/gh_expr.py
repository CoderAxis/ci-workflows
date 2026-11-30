#!/usr/bin/env python3
"""Evaluate a GitHub Actions expression, for self-tests that assert what an `if:` DOES.

The wiring self-tests used to assert that a clause appears in a job's `if:` as a substring. That
catches a missing clause, but not one that is present and inert: a clause inside the wrong side of
an `||`, a clause reading a `needs.<job>` the job does not list (GitHub evaluates that to null,
which is `!= 'true'`, so the job runs regardless), or an env expression whose `&&` returns the
wrong operand. Evaluating the expression against a context answers the question that matters,
"does this job run here", the way the runner would.

Covers what service-ci.yaml uses: literals, property paths (including `needs.*.result` object
filters), `!`, `==`, `!=`, `<`, `<=`, `>`, `>=`, `&&`, `||`, parentheses, and the functions
contains, startsWith, endsWith, format, always, success, failure and cancelled. Anything else
raises, so a test can never pass on an expression this module silently misread.

Semantics follow the documented ones: `&&` and `||` return an operand rather than a boolean,
string comparison ignores case, mixed-type comparison coerces to numbers, and a missing property
is null. Status functions read `ctx["__status__"]` ("success" when absent).
"""

from __future__ import annotations

import math
import re
from typing import Any

_TOKEN = re.compile(r"""\s*(?:
    (?P<str>'(?:[^']|'')*')
  | (?P<num>\d+(?:\.\d+)?)
  | (?P<op>&&|\|\||==|!=|<=|>=|[!()<>,])
  | (?P<ident>[A-Za-z_][A-Za-z0-9_-]*(?:\.(?:\*|[A-Za-z_][A-Za-z0-9_-]*))*)
)""", re.X)


class ExpressionError(ValueError):
    pass


def strip_template(text: str) -> str:
    """`${{ x }}` -> `x`; a bare `if:` expression is returned as it is."""
    s = " ".join(str(text).split())
    m = re.fullmatch(r"\$\{\{(.*)\}\}", s)
    if m:
        return m.group(1).strip()
    if "${{" in s:
        raise ExpressionError(f"mixed template and text is not supported: {text!r}")
    return s


def _tokens(src: str) -> list[tuple[str, str]]:
    out, pos = [], 0
    while pos < len(src):
        if src[pos:].strip() == "":
            break
        m = _TOKEN.match(src, pos)
        if not m or m.end() == pos:
            raise ExpressionError(f"cannot read {src[pos:]!r}")
        kind = m.lastgroup
        out.append((kind, m.group(kind)))
        pos = m.end()
    return out


def _to_number(v: Any) -> float:
    if v is None:
        return 0.0
    if isinstance(v, bool):
        return 1.0 if v else 0.0
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        try:
            return float(v.strip()) if v.strip() else 0.0
        except ValueError:
            return math.nan
    return math.nan


def _eq(a: Any, b: Any) -> bool:
    if isinstance(a, str) and isinstance(b, str):
        return a.lower() == b.lower()
    if type(a) is type(b) or (a is None and b is None):
        return a == b
    return _to_number(a) == _to_number(b)


def truthy(v: Any) -> bool:
    if v is None or v is False:
        return False
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return v != 0 and not math.isnan(v)
    if isinstance(v, str):
        return v != ""
    return True


def as_string(v: Any) -> str:
    """How the runner writes an expression's value into an env var or an output."""
    if v is None:
        return ""
    if isinstance(v, bool):
        return "true" if v else "false"
    return str(v)


def _lookup(ctx: dict, path: str) -> Any:
    values = [ctx]
    filtered = False
    for part in path.split("."):
        nxt = []
        for v in values:
            if part == "*":
                if isinstance(v, dict):
                    nxt.extend(v.values())
                elif isinstance(v, list):
                    nxt.extend(v)
                filtered = True
            elif isinstance(v, dict):
                nxt.append(v.get(part))
            else:
                nxt.append(None)
        values = nxt
    if filtered:
        return values
    return values[0] if values else None


class _Parser:
    def __init__(self, tokens: list[tuple[str, str]], ctx: dict) -> None:
        self.t, self.i, self.ctx = tokens, 0, ctx

    def peek(self) -> tuple[str, str] | None:
        return self.t[self.i] if self.i < len(self.t) else None

    def take(self, value: str | None = None) -> tuple[str, str]:
        tok = self.peek()
        if tok is None or (value is not None and tok[1] != value):
            raise ExpressionError(f"expected {value or 'a token'}, found {tok}")
        self.i += 1
        return tok

    def parse(self) -> Any:
        v = self.or_()
        if self.peek() is not None:
            raise ExpressionError(f"unexpected {self.peek()}")
        return v

    def or_(self) -> Any:
        v = self.and_()
        while self.peek() == ("op", "||"):
            self.take()
            rhs = self.and_()
            v = v if truthy(v) else rhs
        return v

    def and_(self) -> Any:
        v = self.cmp()
        while self.peek() == ("op", "&&"):
            self.take()
            rhs = self.cmp()
            v = rhs if truthy(v) else v
        return v

    def cmp(self) -> Any:
        v = self.unary()
        tok = self.peek()
        if tok and tok[0] == "op" and tok[1] in ("==", "!=", "<", "<=", ">", ">="):
            self.take()
            rhs = self.unary()
            if tok[1] == "==":
                return _eq(v, rhs)
            if tok[1] == "!=":
                return not _eq(v, rhs)
            a, b = _to_number(v), _to_number(rhs)
            return {"<": a < b, "<=": a <= b, ">": a > b, ">=": a >= b}[tok[1]]
        return v

    def unary(self) -> Any:
        if self.peek() == ("op", "!"):
            self.take()
            return not truthy(self.unary())
        return self.primary()

    def primary(self) -> Any:
        tok = self.take()
        kind, text = tok
        if kind == "op" and text == "(":
            v = self.or_()
            self.take(")")
            return v
        if kind == "str":
            return text[1:-1].replace("''", "'")
        if kind == "num":
            return float(text)
        if kind == "ident":
            if self.peek() == ("op", "("):
                return self.call(text)
            if text == "true":
                return True
            if text == "false":
                return False
            if text == "null":
                return None
            return _lookup(self.ctx, text)
        raise ExpressionError(f"unexpected {tok}")

    def call(self, name: str) -> Any:
        self.take("(")
        args = []
        if self.peek() != ("op", ")"):
            args.append(self.or_())
            while self.peek() == ("op", ","):
                self.take()
                args.append(self.or_())
        self.take(")")
        status = self.ctx.get("__status__", "success")
        fn = name.lower()
        if fn == "always":
            return True
        if fn == "success":
            return status == "success"
        if fn == "failure":
            return status == "failure"
        if fn == "cancelled":
            return status == "cancelled"
        if fn == "contains":
            hay, needle = args
            if isinstance(hay, list):
                return any(_eq(x, needle) for x in hay)
            return as_string(needle).lower() in as_string(hay).lower()
        if fn == "startswith":
            return as_string(args[0]).lower().startswith(as_string(args[1]).lower())
        if fn == "endswith":
            return as_string(args[0]).lower().endswith(as_string(args[1]).lower())
        if fn == "format":
            out = as_string(args[0])
            for n, a in enumerate(args[1:]):
                out = out.replace("{" + str(n) + "}", as_string(a))
            return out
        raise ExpressionError(f"function {name}() is not supported")


def evaluate(expression: str, ctx: dict) -> Any:
    """The value of `expression` (with or without `${{ }}`) in `ctx`."""
    src = strip_template(expression)
    if not src:
        raise ExpressionError("empty expression")
    return _Parser(_tokens(src), ctx).parse()


def job_runs(job: dict, ctx: dict) -> bool:
    """Whether a job whose needs all succeeded runs, given its `if:` (absent means it runs).

    `needs` is narrowed to the job's own `needs:` list first, as the runner does: a clause reading
    a job that is not listed sees null, and that is exactly the miswiring this exists to catch.
    """
    declared = job.get("needs") or []
    declared = [declared] if isinstance(declared, str) else list(declared)
    scoped = dict(ctx)
    scoped["needs"] = {k: v for k, v in (ctx.get("needs") or {}).items() if k in declared}
    cond = job.get("if")
    if cond is None:
        return True
    return truthy(evaluate(str(cond), scoped))
