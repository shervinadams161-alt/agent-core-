"""Schema validation for tool arguments and tool outputs.

A deliberately small subset of JSON Schema is supported — enough to declare
tool contracts precisely without a dependency:

* ``type``: object | array | string | integer | number | boolean | null, or a
  list of those (for example ``["string", "null"]``)
* ``properties``: per-key schemas
* ``required``: list of required keys
* ``additionalProperties``: bool (defaults to **false** — unknown keys are rejected)
* ``enum``: allowed values
* ``minLength`` / ``maxLength`` for strings
* ``minimum`` / ``maximum`` for numbers
* ``items`` for arrays, ``maxItems``
* ``maxProperties``

Validation errors raise :class:`~agent_core.errors.ValidationError` with a
path to the offending value, and unknown properties are rejected to avoid
smuggling extra arguments past the declared schema.
"""

from __future__ import annotations

from typing import Any

from ..errors import ValidationError

_PRIMITIVES: dict[str, tuple[type, ...]] = {
    "object": (dict,),
    "array": (list,),
    "string": (str,),
    "integer": (int,),
    "number": (int, float),
    "boolean": (bool,),
    "null": (type(None),),
}


def _type_ok(value: Any, expected: str | list[str]) -> bool:
    if isinstance(expected, list):
        return any(_type_ok(value, item) for item in expected)
    if expected == "boolean" and isinstance(value, bool):
        return True
    if expected in ("integer", "number") and isinstance(value, bool):
        return False  # bool is a subclass of int in Python; reject it here
    python_types = _PRIMITIVES.get(expected)
    if python_types is None:
        return True
    return isinstance(value, python_types)


def validate_arguments(schema: dict[str, Any], arguments: Any, *, path: str = "$") -> None:
    """Validate ``arguments`` against ``schema``; raise ValidationError on failure."""
    expected = schema.get("type")
    if expected is not None and not _type_ok(arguments, expected):
        raise ValidationError(
            f"{path}: expected {expected}",
            details={"path": path, "expected": expected, "got": type(arguments).__name__},
        )

    if "enum" in schema and arguments not in schema["enum"]:
        raise ValidationError(
            f"{path}: value not in enum",
            details={"path": path, "allowed": list(schema["enum"])},
        )

    if isinstance(arguments, str):
        if "minLength" in schema and len(arguments) < schema["minLength"]:
            raise ValidationError(
                f"{path}: shorter than minLength {schema['minLength']}",
                details={"path": path, "minLength": schema["minLength"]},
            )
        if "maxLength" in schema and len(arguments) > schema["maxLength"]:
            raise ValidationError(
                f"{path}: longer than maxLength {schema['maxLength']}",
                details={"path": path, "maxLength": schema["maxLength"]},
            )

    if isinstance(arguments, int | float) and not isinstance(arguments, bool):
        if "minimum" in schema and arguments < schema["minimum"]:
            raise ValidationError(
                f"{path}: below minimum {schema['minimum']}",
                details={"path": path, "minimum": schema["minimum"]},
            )
        if "maximum" in schema and arguments > schema["maximum"]:
            raise ValidationError(
                f"{path}: above maximum {schema['maximum']}",
                details={"path": path, "maximum": schema["maximum"]},
            )

    if isinstance(arguments, dict):
        properties: dict[str, dict[str, Any]] = schema.get("properties", {})
        for required_key in schema.get("required", []):
            if required_key not in arguments:
                raise ValidationError(
                    f"{path}.{required_key}: required property missing",
                    details={"path": f"{path}.{required_key}", "reason": "required"},
                )
        additional = schema.get("additionalProperties", False)
        if "maxProperties" in schema and len(arguments) > schema["maxProperties"]:
            raise ValidationError(
                f"{path}: more than maxProperties {schema['maxProperties']}",
                details={"path": path, "maxProperties": schema["maxProperties"]},
            )
        for key, value in arguments.items():
            if key in properties:
                validate_arguments(properties[key], value, path=f"{path}.{key}")
            elif additional is False:
                raise ValidationError(
                    f"{path}.{key}: unknown property",
                    details={"path": f"{path}.{key}", "reason": "additionalProperties"},
                )
            elif isinstance(additional, dict):
                validate_arguments(additional, value, path=f"{path}.{key}")

    if isinstance(arguments, list):
        if "maxItems" in schema and len(arguments) > schema["maxItems"]:
            raise ValidationError(
                f"{path}: more than maxItems {schema['maxItems']}",
                details={"path": path, "maxItems": schema["maxItems"]},
            )
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for index, item in enumerate(arguments):
                validate_arguments(item_schema, item, path=f"{path}[{index}]")
