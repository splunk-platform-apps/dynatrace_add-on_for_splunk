"""Pure, bounded request classification shared by runtime and offline tools."""

import re
from typing import Any, Optional

REQUEST_LIST = "list"
REQUEST_DESCRIPTOR = "descriptor"
REQUEST_DETAIL = "detail"
UNKNOWN_ENTITY_TYPE = "UNKNOWN"

_ENTITY_TYPE = re.compile(r"^[A-Z][A-Z0-9_]*$")
_ENTITY_SELECTOR = re.compile(r"""^type\(["']([A-Z][A-Z0-9_]*)["']\)$""")


def normalize_entity_type(value: Any) -> str:
    return (
        value if isinstance(value, str) and _ENTITY_TYPE.fullmatch(value) else UNKNOWN_ENTITY_TYPE
    )


def entity_type_from_selector(value: Any) -> Optional[str]:
    match = _ENTITY_SELECTOR.fullmatch(value) if isinstance(value, str) else None
    return normalize_entity_type(match.group(1)) if match else None


def request_kind_from_endpoint_name(endpoint_name: str) -> Optional[str]:
    return {
        "ENTITIES": REQUEST_LIST,
        "ENTITY_TYPES": REQUEST_DESCRIPTOR,
        "ENTITY": REQUEST_DETAIL,
    }.get(endpoint_name)
