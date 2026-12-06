"""Render request-field reference tables from the generated OpenAPI schemas."""

import json
from collections.abc import Iterator
from typing import Any

_FORMAT_NAMES = {
    "binary": "file",
    "date-time": "ISO 8601 date-time",
    "email": "email address",
    "uuid": "UUID",
}
_PATTERN_NAMES = {
    r"^[A-Za-z]{2}$": "2 letters",
    r"^[0-9]{6}$": "6 digits",
    r"^\+[1-9][0-9]{1,14}$": "international phone format",
    r"^[^\x00-\x1f\x7f]+$": "no control characters",
    r"^(?!^[-+.]*$)[+-]?0*\d*\.?\d*$": "decimal notation",
}
_BOUNDS = {
    "minLength": "min. {} character{}",
    "maxLength": "max. {} character{}",
    "minItems": "min. {} item{}",
    "maxItems": "max. {} item{}",
    "minimum": "≥ {}",
    "maximum": "≤ {}",
    "exclusiveMinimum": "> {}",
    "exclusiveMaximum": "< {}",
    "multipleOf": "multiple of {}",
}


def request_body_reference(
    content: dict[str, Any], schemas: dict[str, Any],
) -> str:
    """Render a compact input reference for each accepted request media type."""
    sections = []
    for media_type, media in content.items():
        rows = list(_field_rows(media.get("schema", {}), schemas))
        if not rows:
            continue
        header = "### Request body fields"
        if media_type != "application/json" or len(content) > 1:
            header += f" (`{media_type}`)"
        lines = [
            header,
            "",
            "| Field | Required | Type and constraints | Default | Description |",
            "| --- | --- | --- | --- | --- |",
        ]
        lines.extend("| " + " | ".join(_escape(cell) for cell in row) + " |" for row in rows)
        sections.append("\n".join(lines))
    return "\n\n".join(sections)


def parameter_reference(schema: dict[str, Any], schemas: dict[str, Any]) -> str:
    """Show constraints and defaults in the native parameter description column."""
    resolved = _resolve(schema, schemas)
    type_description = _describe_type(resolved, schemas)
    parts = [f"**Type and constraints:** {type_description}."]
    if "default" in resolved:
        parts.append(f"**Default:** {_literal(resolved['default'])}.")
    return " ".join(parts)


def _field_rows(
    schema: dict[str, Any],
    schemas: dict[str, Any],
    prefix: str = "",
    ancestors: frozenset[str] = frozenset(),
) -> Iterator[tuple[str, str, str, str, str]]:
    ref = schema.get("$ref")
    if ref in ancestors:
        return
    if ref:
        ancestors = ancestors | {ref}
    schema = _resolve(schema, schemas)
    required = set(schema.get("required", []))
    for name, field in schema.get("properties", {}).items():
        resolved = _resolve(field, schemas)
        key = f"{prefix}{name}"
        is_required = name in required
        yield (
            f"`{key}`",
            "Yes" if is_required else "No",
            _describe_type(resolved, schemas),
            _literal(resolved["default"]) if "default" in resolved else ("—" if is_required else "Not set"),
            resolved.get("description", ""),
        )
        nested, child_prefix = _nested_schema(resolved, key, schemas)
        if nested:
            yield from _field_rows(nested, schemas, child_prefix, ancestors)


def _nested_schema(
    schema: dict[str, Any], key: str, schemas: dict[str, Any],
) -> tuple[dict[str, Any], str]:
    variants = schema.get("anyOf") or [schema]
    for variant in variants:
        resolved = _resolve(variant, schemas)
        if "properties" in resolved:
            return variant, f"{key}."
        items = resolved.get("items", {})
        if "properties" in _resolve(items, schemas):
            return items, f"{key}[]."
    return {}, ""


def _describe_type(schema: dict[str, Any], schemas: dict[str, Any]) -> str:
    schema = _resolve(schema, schemas)
    variants = schema.get("anyOf") or schema.get("oneOf")
    if variants:
        values = [_describe_type(item, schemas) for item in variants if item.get("type") != "null"]
        types = " or ".join(dict.fromkeys(values))
        nullable = any(item.get("type") == "null" for item in variants)
        return f"{types} (nullable)" if nullable else types
    if "enum" in schema:
        return ", ".join(_literal(value, quote_strings=False) for value in schema["enum"])
    if "const" in schema:
        return _literal(schema["const"], quote_strings=False)
    if "items" in schema:
        label = f"array of {_describe_type(schema['items'], schemas)}"
    elif schema.get("contentMediaType") == "application/octet-stream":
        label = "file"
    else:
        label = _FORMAT_NAMES.get(schema.get("format"), schema.get("type", "object"))
    bounds = [
        template.format(schema[key], "" if schema[key] == 1 else "s")
        for key, template in _BOUNDS.items()
        if key in schema
    ]
    if pattern := schema.get("pattern"):
        bounds.append(_PATTERN_NAMES.get(pattern, f"pattern `{pattern}`"))
    return "; ".join([label, *bounds])


def _resolve(schema: dict[str, Any], schemas: dict[str, Any]) -> dict[str, Any]:
    if ref := schema.get("$ref"):
        return schemas.get(ref.rsplit("/", 1)[-1], {}) | schema
    return schema


def _literal(value: Any, *, quote_strings: bool = True) -> str:
    text = json.dumps(value, ensure_ascii=False) if quote_strings or not isinstance(value, str) else value
    return f"`{text}`"


def _escape(text: str) -> str:
    return text.replace("|", r"\|").replace("\n", " ")
