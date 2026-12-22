"""Transform vocabulary parser and applicator for selector transforms."""

from __future__ import annotations

import csv
import importlib
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

import regex

from scrapeyard.common.settings import get_settings

# Pattern matching spec-style func("arg1", "arg2") syntax.
_FUNC_RE = re.compile(r"^(\w+)\((.*)\)$", re.DOTALL)
_PIPELINE_PREFIX_RE = re.compile(r"\s*(?:(extract:|regex:)|\w+\s*\()")
_CSV_FIELD_RE = re.compile(r'(?:^|,)( *"(?:[^"]|"")*"|[^,]*)')
_WHITESPACE_RE = re.compile(r"\s+")
_DEFAULT_MAX_PIPELINE_STEPS = 32
_DEFAULT_MAX_VALUE_BYTES = 1048576
# The size check walks the library's own parse tree: a separate scanner read
# some patterns differently from the compiler and let oversized ones through.
_regex_core: Any = importlib.import_module("regex._regex_core")
# Parses a replacement template the way a match's expand() does.
_regex_main: Any = importlib.import_module("regex._main")
_MAX_REGEX_EXPANSION = 10_000
# With both the f and i flags (f is on by default in V1), the compiler turns a
# character range or set into a branch of itself and one string for each
# character it matches whose case folding is several characters: about a
# hundred more nodes, 40 KB, for `[\x00-\U0010FFFF]`.
_FULL_IGNORECASE = int(regex.FULLCASE | regex.IGNORECASE)
_EXPAND_ON_FOLDING = tuple(ord(ch) for ch in _regex_core._regex.get_expand_on_folding())
# A target's extraction keeps every pattern its selectors use compiled, so
# one config's patterns are held to a budget together as well.
_MAX_CONFIG_REGEX_EXPANSION = 100_000
_config_regex_budget: ContextVar[list[int] | None] = ContextVar(
    "scrapeyard_config_regex_budget", default=None
)


@contextmanager
def config_regex_budget() -> Iterator[None]:
    """Hold every regex compiled within, together, to one config's budget."""
    token = _config_regex_budget.set([_MAX_CONFIG_REGEX_EXPANSION])
    try:
        yield
    finally:
        _config_regex_budget.reset(token)


class TransformTimeoutError(ValueError):
    """Raised when a user-configured regex exceeds its execution deadline."""


class TransformOutputLimitError(ValueError):
    """Raised before extraction can retain an oversized selector value.

    The historical exception name is retained for compatibility.  The limit
    now applies to every selector value, whether or not it has transforms.
    """


def transform_pipeline_limit() -> int:
    """Return the configured maximum number of transforms per selector."""

    return int(
        getattr(
            get_settings(),
            "transform_max_pipeline_steps",
            _DEFAULT_MAX_PIPELINE_STEPS,
        )
    )


def split_transform_pipeline(raw: str) -> list[str]:
    """Split a pipeline only at top-level pipes outside quoted arguments."""

    steps: list[str] = []
    start = 0
    quote_open = False
    parentheses = 0
    character_class = False
    is_func_call = False
    index = 0
    while index < len(raw):
        if index == start:
            # Classify each step once; never copy a growing argument prefix.
            prefix = _PIPELINE_PREFIX_RE.match(raw, start)
            prefix_end = prefix.end() if prefix else -1
            is_func_call = bool(prefix and prefix[1] is None)
            pattern_end = -1
            if prefix and prefix[1] == "extract:":
                pattern_end = len(raw)
            elif prefix and prefix[1] == "regex:":
                pattern_end = raw.find(":", prefix_end)
                if pattern_end == -1:
                    pattern_end = len(raw)
        character = raw[index]
        colon_pattern = index <= pattern_end
        if quote_open:
            if character == '"':
                if index + 1 < len(raw) and raw[index + 1] == '"':
                    index += 2
                    continue
                quote_open = False
            index += 1
            continue
        if character == "\\":
            index += 2
            continue
        if character == '"' and parentheses and is_func_call:
            quote_open = True
        elif character == "[" and colon_pattern:
            character_class = True
        elif character == "]" and character_class:
            character_class = False
        elif not character_class:
            if character == "(":
                if parentheses or colon_pattern or index + 1 == prefix_end:
                    parentheses += 1
            elif character == ")":
                if parentheses:
                    parentheses -= 1
            elif character == "|" and parentheses == 0:
                steps.append(raw[start:index].strip())
                start = index + 1
        index += 1
    if quote_open:
        raise ValueError("Unbalanced quote in selector transform pipeline")
    if parentheses:
        raise ValueError("Unbalanced parentheses in selector transform pipeline")
    if character_class:
        raise ValueError("Unbalanced character class in selector transform pipeline")
    steps.append(raw[start:].strip())
    return steps


def parse_transform_pipeline(raw: str) -> list[Callable[[str], str]]:
    """Parse and enforce the configured limit for a complete pipeline."""

    steps = split_transform_pipeline(raw)
    limit = transform_pipeline_limit()
    if len(steps) > limit:
        raise ValueError(f"Selector transform pipeline exceeds {limit} steps")
    if any(not step for step in steps):
        raise ValueError("Selector transform steps must not be blank")
    return [parse_transform(step) for step in steps]


def selector_value_limit() -> int:
    """Return the UTF-8 byte ceiling applied to every selector value."""

    return int(
        getattr(
            get_settings(),
            "transform_max_value_bytes",
            _DEFAULT_MAX_VALUE_BYTES,
        )
    )


def _raise_output_limit(observed: int, limit: int) -> None:
    raise TransformOutputLimitError(
        f"Selector value exceeds {limit} UTF-8 bytes (predicted {observed})"
    )


def _utf8_len(value: str) -> int:
    return len(value) if value.isascii() else len(value.encode("utf-8"))


def checked_selector_value_size(value: str, *, limit: int | None = None) -> int:
    """Return a value's UTF-8 size, rejecting it before avoidable allocation."""

    resolved_limit = selector_value_limit() if limit is None else limit
    # Every Unicode code point occupies at least one UTF-8 byte. Avoid making a
    # second large allocation merely to discover an already-over-limit value.
    if len(value) > resolved_limit:
        _raise_output_limit(len(value), resolved_limit)
    size = _utf8_len(value)
    if size > resolved_limit:
        _raise_output_limit(size, resolved_limit)
    return size


class _TransformStep:
    """Self-bounding transform callable that avoids redundant size checks in pipelines."""

    __slots__ = ("_apply_in_pipeline",)

    def __init__(self, apply_in_pipeline: Callable[[str, int], str]) -> None:
        self._apply_in_pipeline = apply_in_pipeline

    def __call__(self, value: str) -> str:
        limit = selector_value_limit()
        checked_selector_value_size(value, limit=limit)
        return self._apply_in_pipeline(value, limit)


def _collapse_whitespace(value: str) -> str:
    return _WHITESPACE_RE.sub(" ", value).strip()


def _non_expanding(fn: Callable[[str], str]) -> _TransformStep:
    def _step(value: str, _limit: int) -> str:
        return fn(value)

    return _TransformStep(_step)


def _bounded_output(fn: Callable[[str], str]) -> _TransformStep:
    def _step(value: str, limit: int) -> str:
        result = fn(value)
        if not value.isascii():
            checked_selector_value_size(result, limit=limit)
        return result

    return _TransformStep(_step)


_ZERO_ARG_TRANSFORMS: dict[str, _TransformStep] = {
    "trim": _non_expanding(str.strip),
    "collapse_whitespace": _non_expanding(_collapse_whitespace),
    "lowercase": _bounded_output(str.lower),
    "uppercase": _bounded_output(str.upper),
}


def _bounded_regex_replace(
    compiled: regex.Pattern[str],
    replacement: str,
    value: str,
    *,
    limit: int,
) -> str:
    """Build a regex replacement incrementally under the value byte ceiling."""

    chunks: list[str] = []
    output_bytes = 0
    reverse = bool(compiled.flags & regex.REVERSE)
    cursor = len(value) if reverse else 0
    try:
        for match in compiled.finditer(value, timeout=_regex_timeout_seconds()):
            unchanged = value[match.end() : cursor] if reverse else value[cursor : match.start()]
            expanded = match.expand(replacement)
            output_bytes += _utf8_len(unchanged) + _utf8_len(expanded)
            if output_bytes > limit:
                _raise_output_limit(output_bytes, limit)
            chunks.append(unchanged)
            chunks.append(expanded)
            cursor = match.start() if reverse else match.end()
    except TimeoutError as exc:
        raise TransformTimeoutError("Regex replacement transform timed out") from exc
    if not chunks:
        return value
    remainder = value[:cursor] if reverse else value[cursor:]
    output_bytes += _utf8_len(remainder)
    if output_bytes > limit:
        _raise_output_limit(output_bytes, limit)
    chunks.append(remainder)
    return "".join(reversed(chunks) if reverse else chunks)


def _check_replacement(compiled: regex.Pattern[str], replacement: str) -> None:
    """Refuse a replacement that names a group the pattern lacks, or a bad escape.

    Otherwise it passes validation and fails only on a page whose text matches.
    """
    try:
        parts = _regex_main._compile_replacement_helper(compiled, replacement)
    except (regex.error, IndexError) as exc:
        raise ValueError(f"Invalid regex replacement {replacement!r}: {exc}") from exc
    for part in parts:
        if isinstance(part, int) and part > compiled.groups:
            raise ValueError(
                f"Invalid regex replacement {replacement!r}: the pattern has no group {part}"
            )


def _parse_regex(pattern: str) -> Any:
    """Parse *pattern* as ``regex.compile`` does, without compiling it."""
    _regex_core.DEFAULT_VERSION = regex.DEFAULT_VERSION
    global_flags = 0
    while True:
        source = _regex_core.Source(pattern)
        info = _regex_core.Info(global_flags, source.char_type, {})
        info.guess_encoding = regex.UNICODE
        source.ignore_space = bool(info.flags & regex.VERBOSE)
        try:
            return _regex_core._parse_pattern(source, info)
        except _regex_core._UnscopedFlagSet:
            # A flag set in the pattern applies to all of it: parse again.
            global_flags = info.global_flags


def _node_weight(node: Any, *, in_set: bool) -> int:
    """Return how many nodes one copy of *node* compiles to, as far as it adds."""
    if (
        in_set
        or not isinstance(node, (_regex_core.Range, _regex_core.SetBase))
        or not node.positive
        or node.case_flags & _FULL_IGNORECASE != _FULL_IGNORECASE
    ):
        return 1
    return 1 + sum(1 for ch in _EXPAND_ON_FOLDING if node.matches(ch))


def _regex_expansion(pattern: str, *, limit: int) -> int:
    """Count the nodes compiling *pattern* builds, stopping once past *limit*.

    Each parsed node counts its weight once for each copy the compiler makes
    of it: a repeat's body is copied its minimum count of times (once at
    least). A set's members are compiled into the set, not expanded apart.
    """
    total = 0
    pending: list[tuple[Any, int, bool]] = [(_parse_regex(pattern), 1, False)]
    while pending:
        node, copies, in_set = pending.pop()
        total += copies * _node_weight(node, in_set=in_set)
        if total > limit:
            return total
        if isinstance(node, _regex_core.GreedyRepeat):
            copies *= max(1, node.min_count)
        in_set = in_set or isinstance(node, _regex_core.SetBase)
        for value in vars(node).values():
            children = value if isinstance(value, (list, tuple)) else (value,)
            pending.extend(
                (child, copies, in_set)
                for child in children
                if isinstance(child, _regex_core.RegexBase)
            )
    return total


def _compile_regex(pattern: str) -> regex.Pattern[str]:
    settings = get_settings()
    pattern_bytes = _utf8_len(pattern)
    if pattern_bytes > settings.transform_regex_max_pattern_bytes:
        raise ValueError(
            "Regex transform pattern exceeds "
            f"{settings.transform_regex_max_pattern_bytes} UTF-8 bytes"
        )
    try:
        expansion = _regex_expansion(pattern, limit=_MAX_REGEX_EXPANSION)
    except regex.error:
        # Compiling stops at the same error, before building anything.
        expansion = 0
    except RecursionError:
        raise ValueError("Invalid regular expression: nested too deeply") from None
    if expansion > _MAX_REGEX_EXPANSION:
        raise ValueError(
            "Regex transform pattern repeats too much: compiled, it would "
            f"exceed {_MAX_REGEX_EXPANSION} nodes; use smaller counted repeats"
        )
    budget = _config_regex_budget.get()
    if budget is not None:
        budget[0] -= expansion
        if budget[0] < 0:
            raise ValueError(
                "Regex transform patterns repeat too much together: compiled, "
                f"one config's would exceed {_MAX_CONFIG_REGEX_EXPANSION} nodes"
            )
    try:
        # Not cached: the module's cache would keep every distinct pattern a
        # client sends, compiled, for the life of the process.
        return regex.compile(pattern, cache_pattern=False)
    except (regex.error, ValueError) as exc:
        raise ValueError(f"Invalid regular expression: {exc}") from exc


def _regex_timeout_seconds() -> float:
    return get_settings().transform_regex_timeout_seconds


def _parse_args(raw_args: str) -> list[str]:
    """Parse CSV arguments, preserving literal whitespace inside quotes."""
    if not raw_args:
        return []
    try:
        parts = next(csv.reader([raw_args], skipinitialspace=True, strict=True))
    except csv.Error as exc:
        raise ValueError(f"Invalid transform arguments: {exc}") from exc
    # CSV removes quote markers; inspect raw fields before trimming unquoted values.
    fields = _CSV_FIELD_RE.finditer(raw_args)
    return [
        part if field.group(1).lstrip(" ").startswith('"') else part.strip()
        for part, field in zip(parts, fields, strict=True)
    ]


_TRANSFORM_ARITY = {
    "trim": 0,
    "collapse_whitespace": 0,
    "lowercase": 0,
    "uppercase": 0,
    "prepend": 1,
    "append": 1,
    "remove": 1,
    "strip_prefix": 1,
    "strip_suffix": 1,
    "extract": 1,
    "default": 1,
    "replace": 2,
    "regex": 2,
}


def _validate_arity(name: str, raw: str, args: list[str]) -> None:
    expected = _TRANSFORM_ARITY.get(name)
    if expected is not None and len(args) != expected:
        noun = "argument" if expected == 1 else "arguments"
        raise ValueError(
            f"{name} requires exactly {expected} {noun}, received {len(args)} in '{raw}'"
        )


def parse_transform(raw: str) -> Callable[[str], str]:
    """Parse a single transform string into a callable.

    Supports both colon syntax (``prepend:value``) and spec function-call
    syntax (``prepend("value")``).

    Raises ValueError for unknown transforms or bad syntax.
    """
    # Try spec func("arg") syntax first.
    m = _FUNC_RE.match(raw)
    if m:
        name = m.group(1)
        args = _parse_args(m.group(2))
    else:
        parts = raw.split(":", 2)
        name = parts[0]
        args = parts[1:] if len(parts) > 1 else []
    _validate_arity(name, raw, args)

    zero_arg = _ZERO_ARG_TRANSFORMS.get(name)
    if zero_arg is not None:
        return zero_arg
    if name == "prepend":
        prefix = args[0]
        prefix_bytes = _utf8_len(prefix)

        def _prepend(value: str, limit: int) -> str:
            predicted = _utf8_len(value) + prefix_bytes
            if predicted > limit:
                _raise_output_limit(predicted, limit)
            return prefix + value

        return _TransformStep(_prepend)
    if name == "append":
        suffix = args[0]
        suffix_bytes = _utf8_len(suffix)

        def _append(value: str, limit: int) -> str:
            predicted = _utf8_len(value) + suffix_bytes
            if predicted > limit:
                _raise_output_limit(predicted, limit)
            return value + suffix

        return _TransformStep(_append)
    if name == "replace":
        old, new = args[0], args[1]
        delta = _utf8_len(new) - _utf8_len(old)
        if delta <= 0:

            def _shrink_replace(value: str, _limit: int) -> str:
                return value.replace(old, new)

            return _TransformStep(_shrink_replace)

        def _grow_replace(value: str, limit: int) -> str:
            predicted = _utf8_len(value) + value.count(old) * delta
            if predicted > limit:
                _raise_output_limit(predicted, limit)
            return value.replace(old, new)

        return _TransformStep(_grow_replace)
    if name == "remove":
        needle = args[0]

        def _remove(value: str, _limit: int) -> str:
            return value.replace(needle, "")

        return _TransformStep(_remove)
    if name == "strip_prefix":
        prefix = args[0]

        def _strip_prefix(value: str, _limit: int) -> str:
            return value.removeprefix(prefix)

        return _TransformStep(_strip_prefix)
    if name == "strip_suffix":
        suffix = args[0]

        def _strip_suffix(value: str, _limit: int) -> str:
            return value.removesuffix(suffix)

        return _TransformStep(_strip_suffix)
    if name == "extract":
        compiled = _compile_regex(args[0])

        def _extract(value: str, _limit: int) -> str:
            try:
                match = compiled.search(value, timeout=_regex_timeout_seconds())
            except TimeoutError as exc:
                raise TransformTimeoutError("Regex extract transform timed out") from exc
            if match is None:
                return ""
            if match.groups():
                return match.group(1) or ""
            return match.group(0)

        return _TransformStep(_extract)
    if name == "default":
        fallback = args[0]
        fallback_bytes = _utf8_len(fallback)

        def _default(value: str, limit: int) -> str:
            if value.strip():
                return value
            if fallback_bytes > limit:
                _raise_output_limit(fallback_bytes, limit)
            return fallback

        return _TransformStep(_default)
    if name == "regex":
        pattern, replacement = args[0], args[1]
        compiled = _compile_regex(pattern)
        _check_replacement(compiled, replacement)

        def _replace_regex(value: str, limit: int) -> str:
            return _bounded_regex_replace(compiled, replacement, value, limit=limit)

        return _TransformStep(_replace_regex)
    if name == "join":
        raise ValueError(
            f"'join' is a list-level operation not supported as a per-value transform. Got '{raw}'"
        )
    raise ValueError(f"Unknown transform: '{name}'")


def apply_transforms(value: str, transforms: list[Callable[[str], str]]) -> str:
    """Chain transforms left-to-right, returning the final string."""
    limit = selector_value_limit()
    checked_selector_value_size(value, limit=limit)
    for transform in transforms:
        if isinstance(transform, _TransformStep):
            value = transform._apply_in_pipeline(value, limit)
        else:
            value = transform(value)
            checked_selector_value_size(value, limit=limit)
    return value
