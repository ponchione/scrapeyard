"""YAML loading helpers for untrusted service inputs."""

from __future__ import annotations

import re
from typing import Any

import yaml
from yaml.events import AliasEvent, CollectionEndEvent, CollectionStartEvent
from yaml.nodes import MappingNode

_BOOL_TAG = "tag:yaml.org,2002:bool"
_YAML_1_2_BOOL_RE = re.compile(r"^(?:true|false)$", re.IGNORECASE)
MAX_YAML_NESTING = 50


class YamlNestingError(yaml.YAMLError):
    """Raised before user-controlled collection nesting reaches recursion limits."""


class _SafeLoader(yaml.CSafeLoader):
    """Safe loader that rejects duplicate keys and reads only true/false as booleans."""


def _check_structure(text: str) -> None:
    """Refuse aliases and deep nesting from the event stream, before any recursion."""
    depth = 0
    for event in yaml.parse(text, Loader=yaml.CSafeLoader):
        if isinstance(event, AliasEvent):
            raise yaml.YAMLError("YAML aliases are not supported")
        if isinstance(event, CollectionStartEvent):
            depth += 1
            if depth > MAX_YAML_NESTING:
                raise YamlNestingError(f"YAML nesting exceeds {MAX_YAML_NESTING} levels")
        elif isinstance(event, CollectionEndEvent):
            depth -= 1


def _construct_mapping_without_duplicates(
    loader: _SafeLoader,
    node: MappingNode,
    deep: bool = False,
) -> dict[Any, Any]:
    loader.flatten_mapping(node)
    mapping: dict[Any, Any] = {}
    for key_node, value_node in node.value:
        # This is the narrow adapter boundary around PyYAML's untyped constructor.
        key = loader.construct_object(key_node, deep=deep)  # type: ignore[no-untyped-call]
        try:
            duplicate = key in mapping
        except TypeError as exc:
            raise yaml.YAMLError("YAML mapping keys must be hashable") from exc
        if duplicate:
            raise yaml.YAMLError("Duplicate YAML key")
        mapping[key] = loader.construct_object(value_node, deep=deep)  # type: ignore[no-untyped-call]
    return mapping


_SafeLoader.yaml_implicit_resolvers = {
    key: [
        (tag, regexp)
        for tag, regexp in resolvers
        if tag != _BOOL_TAG
    ]
    for key, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}
# types-PyYAML does not type the resolver registration API.
_SafeLoader.add_implicit_resolver(  # type: ignore[no-untyped-call]
    _BOOL_TAG, _YAML_1_2_BOOL_RE, list("tTfF")
)

_SafeLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _construct_mapping_without_duplicates,
)


def load_yaml_mapping(text: str) -> dict[str, Any]:
    """Load a YAML document as a mapping with service safety checks."""
    _check_structure(text)
    data = yaml.load(text, Loader=_SafeLoader)
    if not isinstance(data, dict):
        raise ValueError("YAML root must be a mapping")
    return data
