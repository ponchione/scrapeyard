"""DOM text-content compatibility helpers."""

from __future__ import annotations

from typing import Any

from lxml import etree  # type: ignore[import-untyped]

_NON_VISIBLE_TAGS = frozenset({"script", "style"})


def _is_non_visible_tag(tag: object) -> bool:
    if type(tag) is not str:
        return False
    if tag in _NON_VISIBLE_TAGS:
        return True
    if "}" in tag:
        return tag.rsplit("}", 1)[-1].lower() in _NON_VISIBLE_TAGS
    return not tag.islower() and tag.lower() in _NON_VISIBLE_TAGS


def element_text_content(element: object) -> str:
    """Return an element's complete visible text in document order.

    Scrapling 0.2 exposes direct text and descendant text separately, omits
    descendant tails, and represents missing direct text as the string
    ``"None"``. Its wrapped lxml node retains the complete mixed-content tree,
    so prefer that representation. Text segments are concatenated without an
    invented separator, matching DOM ``textContent`` semantics and preserving
    whitespace supplied by the page.

    The public-accessor fallback keeps lightweight test doubles and compatible
    third-party element objects working.
    """

    if element is None:
        return ""
    if isinstance(element, str):
        # Convert lxml _ElementUnicodeResult / TextHandler subclasses to plain str
        # so retained values never pin a C libxml2 document tree in memory.
        return element if type(element) is str else str(element)
    if etree.iselement(element):
        return _extract_lxml_text(element)

    root = getattr(element, "_root", None)
    if etree.iselement(root):
        return _extract_lxml_text(root)

    direct_text = _text_attribute(element)
    get_all_text = getattr(element, "get_all_text", None)
    if not callable(get_all_text):
        return direct_text

    descendant_value = get_all_text()
    descendant_text = descendant_value if isinstance(descendant_value, str) else ""
    if direct_text and descendant_text:
        return f"{direct_text}\n{descendant_text}"
    return descendant_text or direct_text


def _extract_lxml_text(root: Any) -> str:
    if _is_non_visible_tag(root.tag):
        return ""
    if not len(root):
        text = root.text
        return text if type(text) is str else ""

    parts: list[str] = []
    # A stack, not recursion: a page nested deeper than Python's recursion
    # limit would otherwise fail its target. A string on it is a tail.
    pending: list[Any] = [root]
    while pending:
        node = pending.pop()
        if type(node) is str:
            parts.append(node)
            continue
        if _is_non_visible_tag(node.tag):
            continue

        text = node.text
        if type(text) is str:
            parts.append(text)
        for index in range(len(node) - 1, -1, -1):
            child = node[index]
            tail = child.tail
            if type(tail) is str:
                pending.append(tail)
            pending.append(child)
    return "".join(parts)


def _text_attribute(element: object) -> str:
    text = getattr(element, "text", None)
    if callable(text):
        text = text()
    return _coerce_text(text)


def _coerce_text(value: object) -> str:
    if isinstance(value, str):
        return value
    if value is None:
        return ""
    return str(value)
