"""Selector extraction: applies CSS/XPath selectors and transforms to a Scrapling page."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from functools import lru_cache, partial
from json.encoder import encode_basestring_ascii
from typing import Any, cast

from lxml import etree  # type: ignore[import-untyped]
from lxml.cssselect import (  # type: ignore[import-untyped]
    SelectorError,
    SelectorSyntaxError,
)
from scrapling.core.storage_adaptors import StorageSystemMixin
from scrapling.core.translator import HTMLTranslator
from scrapling.engines.toolbelt.custom import Response
from scrapling.parser import Adaptor

from scrapeyard.common.traffic import OFFLINE_TLD_EXTRACTOR
from scrapeyard.config.schema import SelectorType, SelectorValue
from scrapeyard.config.transforms import (
    apply_transforms,
    checked_selector_value_size,
    parse_transform_pipeline,
)
from scrapeyard.engine.dom_text import element_text_content

_CSS_TRANSLATOR = HTMLTranslator()


@lru_cache(maxsize=256)
def _adaptive_base_url(url: str, default_value: str) -> str:
    extracted = OFFLINE_TLD_EXTRACTOR(url)
    return extracted.top_domain_under_public_suffix or extracted.domain or default_value


def _patch_scrapling_storage_base_url() -> None:
    """Keep Scrapling 0.2.99 adaptive storage offline and free of tldextract deprecations."""

    def _get_base_url(self: Any, default_value: str = "default") -> str:
        url = getattr(self, "url", None)
        if not url or type(url) is not str:
            return default_value
        return _adaptive_base_url(url, default_value)

    cast(Any, StorageSystemMixin)._get_base_url = _get_base_url


_patch_scrapling_storage_base_url()

OutputByteReserver = Callable[[int], None]
# Parsed transform pipelines keyed by their source, shared by one target's pages.
TransformCache = dict[str, list[Callable[[str], str]]]
# Compiled lxml XPath expressions keyed by (selector_type, query), scoped per call/target.
XPathCache = dict[tuple[SelectorType, str], Any]


class SelectorExecutionError(Exception):
    """Raised when selector execution fails inside the selector engine."""

    def __init__(
        self,
        *,
        operation: str,
        query: str,
        selector_type: SelectorType,
        original_exception: Exception,
        field_name: str | None = None,
    ) -> None:
        self.operation = operation
        self.query = query
        self.selector_type = selector_type
        self.field_name = field_name
        self.original_exception = original_exception
        self.query_sha256 = hashlib.sha256(query.encode("utf-8")).hexdigest()
        field_detail = f" for field '{field_name}'" if field_name else ""
        message = (
            f"Selector execution failed during {operation}{field_detail} "
            f"({selector_type.value}, query_sha256={self.query_sha256}): "
            f"{type(original_exception).__name__}"
        )
        super().__init__(message)

    @property
    def debug(self) -> dict[str, Any]:
        return {
            "operation": self.operation,
            "field_name": self.field_name,
            "query_sha256": self.query_sha256,
            "selector_type": self.selector_type.value,
            "exception_type": type(self.original_exception).__name__,
        }


def precompute_selector_key_sizes(selectors: dict[str, SelectorValue]) -> dict[str, int]:
    """Precompute JSON-encoded byte sizes for selector field names once per page."""
    return {name: _json_string_serialized_size(name) for name in selectors}


_ADAPTIVE_RELOCATE_MIN_PERCENTAGE = 70


def select_items_strict(
    page: object,
    item_selector: SelectorValue,
    *,
    xpath_cache: XPathCache | None = None,
    adaptive_save: bool = True,
    adaptive_relocate: bool = True,
) -> list[object]:
    return select_elements_strict(
        page,
        item_selector,
        operation="select_items",
        xpath_cache=xpath_cache,
        adaptive_save=adaptive_save,
        adaptive_relocate=adaptive_relocate,
    )


def select_elements_strict(
    scope: object,
    selector: SelectorValue,
    *,
    operation: str,
    field_name: str | None = None,
    xpath_cache: XPathCache | None = None,
    adaptive_save: bool = True,
    adaptive_relocate: bool = True,
) -> list[object]:
    query, sel_type, _ = _unpack_selector(selector)
    return _select_elements(
        scope,
        query,
        sel_type,
        operation=operation,
        field_name=field_name,
        xpath_cache=xpath_cache,
        adaptive_save=adaptive_save,
        adaptive_relocate=adaptive_relocate,
    )


def count_selector_matches_strict(
    scope: object,
    selector: SelectorValue,
    *,
    field_name: str | None = None,
    xpath_cache: XPathCache | None = None,
) -> int:
    query, sel_type, _ = _unpack_selector(selector)
    return len(
        _select_elements(
            scope,
            query,
            sel_type,
            operation="count_selector_matches",
            field_name=field_name,
            xpath_cache=xpath_cache,
            adaptive_save=False,
            adaptive_relocate=False,
        )
    )


def extract_selectors_strict(
    page: object,
    selectors: dict[str, SelectorValue],
    *,
    reserve_output_bytes: OutputByteReserver | None = None,
    transform_cache: TransformCache | None = None,
    xpath_cache: XPathCache | None = None,
    serialized_key_sizes: dict[str, int] | None = None,
    adaptive_save: bool = True,
    adaptive_relocate: bool = True,
) -> dict[str, Any]:
    result: dict[str, Any] = {}
    if reserve_output_bytes is not None:
        reserve_output_bytes(2)
    for name, selector in selectors.items():
        if reserve_output_bytes is not None:
            key_size = (
                serialized_key_sizes[name]
                if serialized_key_sizes is not None and name in serialized_key_sizes
                else _json_key_serialized_size(name)
            )
            reserve_output_bytes(key_size + 1 + int(bool(result)))
        result[name] = extract_selector_value_strict(
            page,
            selector,
            field_name=name,
            reserve_output_bytes=reserve_output_bytes,
            transform_cache=transform_cache,
            xpath_cache=xpath_cache,
            adaptive_save=adaptive_save,
            adaptive_relocate=adaptive_relocate,
        )
    return result


def extract_selector_value_strict(
    page: object,
    selector: SelectorValue,
    *,
    field_name: str,
    reserve_output_bytes: OutputByteReserver | None = None,
    transform_cache: TransformCache | None = None,
    xpath_cache: XPathCache | None = None,
    adaptive_save: bool = True,
    adaptive_relocate: bool = True,
) -> Any:
    query, sel_type, transform_str = _unpack_selector(selector)
    elements = _select_elements(
        page,
        query,
        sel_type,
        operation="extract_selectors",
        field_name=field_name,
        xpath_cache=xpath_cache,
        adaptive_save=adaptive_save,
        adaptive_relocate=adaptive_relocate,
    )
    if not elements:
        return None
    transforms = _transform_pipeline(transform_str, transform_cache) if transform_str else []
    texts: list[str] = []
    for element in elements:
        text = element_text_content(element)
        if transforms:
            transformed = apply_transforms(text, transforms)
        else:
            checked_selector_value_size(text)
            transformed = text
        if reserve_output_bytes is not None:
            reserve_output_bytes(_json_string_serialized_size(transformed))
        texts.append(transformed)
    if reserve_output_bytes is not None and len(texts) > 1:
        reserve_output_bytes(len(texts) + 1)
    return texts[0] if len(texts) == 1 else texts


def _transform_pipeline(
    transform_str: str,
    transform_cache: TransformCache | None,
) -> list[Callable[[str], str]]:
    if transform_cache is None:
        return parse_transform_pipeline(transform_str)
    transforms = transform_cache.get(transform_str)
    if transforms is None:
        transforms = transform_cache[transform_str] = parse_transform_pipeline(transform_str)
    return transforms


def _json_string_serialized_size(value: str) -> int:
    """Return json.dumps' UTF-8 size for one string via C's ASCII encoder."""

    return len(encode_basestring_ascii(value))


@lru_cache(maxsize=512)
def _cached_json_string_size(value: str) -> int:
    return len(encode_basestring_ascii(value))


def _json_key_serialized_size(name: str) -> int:
    if len(name) <= 128:
        return _cached_json_string_size(name)
    return _json_string_serialized_size(name)


def _unpack_selector(selector: SelectorValue) -> tuple[str, SelectorType, str | None]:
    """Normalise a selector value into (query, type, transform)."""
    if isinstance(selector, str):
        return selector, SelectorType.css, None
    return selector.query, selector.type, selector.transform


def _fast_lxml_root(
    scope: object,
    selector_type: SelectorType,
    *,
    allow_adaptive_scope: bool = False,
) -> Any | None:
    if etree.iselement(scope):
        return scope
    if type(scope) in (Adaptor, Response) and (
        allow_adaptive_scope or not getattr(scope, "_Adaptor__auto_match_enabled", False)
    ):
        method_name = "xpath" if selector_type == SelectorType.xpath else "css"
        if method_name not in scope.__dict__:
            root = getattr(scope, "_root", None)
            if etree.iselement(root):
                return root
    return None


def _compile_xpath(
    query: str,
    selector_type: SelectorType,
    xpath_cache: XPathCache | None,
) -> Any:
    cache_key = (selector_type, query)
    if xpath_cache is not None:
        compiled = xpath_cache.get(cache_key)
        if compiled is not None:
            return compiled
    if selector_type == SelectorType.css:
        try:
            xpath_query = _CSS_TRANSLATOR.css_to_xpath(query)
            compiled = etree.XPath(xpath_query)
        except (SelectorError, SelectorSyntaxError, etree.XPathError) as exc:
            raise SelectorSyntaxError(f"Invalid CSS selector: {query}") from exc
    else:
        try:
            compiled = etree.XPath(query)
        except (SelectorError, SelectorSyntaxError, etree.XPathError) as exc:
            raise SelectorSyntaxError(f"Invalid XPath selector: {query}") from exc
    if xpath_cache is not None:
        xpath_cache[cache_key] = compiled
    return compiled


def select_fast_lxml(
    scope: object,
    query: str,
    selector_type: SelectorType,
    *,
    xpath_cache: XPathCache | None = None,
    allow_adaptive_scope: bool = False,
) -> list[object] | None:
    """Evaluate a compiled XPath directly against *scope*'s lxml node when safe."""
    root = _fast_lxml_root(
        scope,
        selector_type,
        allow_adaptive_scope=allow_adaptive_scope,
    )
    if root is None:
        return None
    compiled = _compile_xpath(query, selector_type, xpath_cache)
    try:
        matched = compiled(root)
    except (etree.XPathError, etree.XPathEvalError) as exc:
        label = "CSS" if selector_type == SelectorType.css else "XPath"
        raise SelectorSyntaxError(f"Invalid {label} selector: {query}") from exc
    if isinstance(matched, str) and not matched:
        return []
    if not isinstance(matched, list):
        raise TypeError(
            f"Selector returned {type(matched).__name__}, expected a sequence of nodes"
        )
    return cast(list[object], matched)


def is_adaptive_scope(scope: object) -> bool:
    """Return True when *scope* is an adaptive Scrapling Adaptor with auto-match enabled."""
    return isinstance(scope, Adaptor) and bool(
        getattr(scope, "_Adaptor__auto_match_enabled", False)
    )


def _wrap_adaptive_child(parent: Adaptor, element: Any) -> Adaptor:
    child = Adaptor(
        root=element,
        text="",
        body=b"",
        url=parent.url,
        encoding=parent.encoding,
        auto_match=False,
        keep_comments=getattr(parent, "_Adaptor__keep_comments", False),
        keep_cdata=getattr(parent, "_Adaptor__keep_cdata", False),
        huge_tree=getattr(parent, "_Adaptor__huge_tree_enabled", True),
        **getattr(parent, "_Adaptor__response_data", {}),
    )
    cast(Any, child)._Adaptor__auto_match_enabled = True
    storage = getattr(parent, "_storage", None)
    if storage is not None:
        child._storage = storage
    return child


def _select_adaptive_elements(
    adaptor_scope: Adaptor,
    select_fn: Callable[..., Any],
    query: str,
    *,
    selector_type: SelectorType,
    identifier: str,
    adaptive_save: bool,
    adaptive_relocate: bool,
) -> list[object]:
    effective_identifier = (
        "" if selector_type == SelectorType.css and "," in query else identifier
    )
    root = getattr(adaptor_scope, "_root", None)
    has_element_descendant = root is not None and any(
        isinstance(child.tag, str) for child in root
    )
    had_custom_convertor = "_Adaptor__element_convertor" in adaptor_scope.__dict__
    prev_convertor = adaptor_scope.__dict__.get("_Adaptor__element_convertor")
    if not had_custom_convertor:
        cast(Any, adaptor_scope)._Adaptor__element_convertor = partial(
            _wrap_adaptive_child,
            adaptor_scope,
        )
    try:
        matched = cast(
            list[object],
            select_fn(
                query,
                identifier=effective_identifier,
                auto_match=False,
                auto_save=adaptive_save,
            ),
        )
        if not matched and adaptive_relocate and has_element_descendant:
            matched = cast(
                list[object],
                select_fn(
                    query,
                    identifier=effective_identifier,
                    auto_match=True,
                    auto_save=False,
                    percentage=_ADAPTIVE_RELOCATE_MIN_PERCENTAGE,
                ),
            )
    finally:
        if not had_custom_convertor:
            adaptor_scope.__dict__.pop("_Adaptor__element_convertor", None)
        else:
            cast(Any, adaptor_scope)._Adaptor__element_convertor = prev_convertor

    parent_storage = getattr(adaptor_scope, "_storage", None)
    if parent_storage is not None:
        for item in matched:
            if isinstance(item, Adaptor) and getattr(item, "_storage", None) is not parent_storage:
                item._storage = parent_storage
    return matched


def _select_elements(
    scope: object,
    query: str,
    selector_type: SelectorType,
    *,
    operation: str,
    field_name: str | None = None,
    xpath_cache: XPathCache | None = None,
    adaptive_save: bool = True,
    adaptive_relocate: bool = True,
) -> list[object]:
    """Select elements from a page or item scope using CSS or XPath."""
    try:
        fast = select_fast_lxml(
            scope,
            query,
            selector_type,
            xpath_cache=xpath_cache,
            allow_adaptive_scope=not adaptive_save and not adaptive_relocate,
        )
        if fast is not None:
            return fast
    except Exception as exc:
        raise SelectorExecutionError(
            operation=operation,
            query=query,
            selector_type=selector_type,
            field_name=field_name,
            original_exception=exc,
        ) from exc

    select_fn = getattr(scope, "xpath" if selector_type == SelectorType.xpath else "css", None)
    if select_fn is None:
        return []
    try:
        if is_adaptive_scope(scope):
            return _select_adaptive_elements(
                cast(Adaptor, scope),
                select_fn,
                query,
                selector_type=selector_type,
                identifier=field_name or query,
                adaptive_save=adaptive_save,
                adaptive_relocate=adaptive_relocate,
            )
        return cast(list[object], select_fn(query))
    except Exception as exc:
        raise SelectorExecutionError(
            operation=operation,
            query=query,
            selector_type=selector_type,
            field_name=field_name,
            original_exception=exc,
        ) from exc
