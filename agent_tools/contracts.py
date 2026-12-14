"""Strict, deliberately small JSON contract language and version constraints."""
from __future__ import annotations

import json
import math
import re
from typing import Any, Mapping


class ContractError(ValueError):
    pass


def json_bytes(value: Any) -> bytes:
    def check(item: Any, depth: int = 0) -> None:
        if depth > 32:
            raise ContractError('value too deep')
        if item is None or isinstance(item, (str, bool, int)):
            return
        if isinstance(item, float):
            if not math.isfinite(item):
                raise ContractError('non-finite number')
            return
        if isinstance(item, list):
            for child in item: check(child, depth + 1)
            return
        if isinstance(item, dict) and all(isinstance(key, str) for key in item):
            for child in item.values(): check(child, depth + 1)
            return
        raise ContractError('value is not JSON')
    check(value)
    try:
        return json.dumps(value, sort_keys=True, ensure_ascii=True, allow_nan=False, separators=(',', ':')).encode('ascii')
    except (ValueError, TypeError, OverflowError) as exc:
        raise ContractError('invalid JSON') from exc


def validate_schema(schema: Mapping[str, Any], depth: int = 0) -> None:
    if depth > 16 or not isinstance(schema, dict):
        raise ContractError('invalid schema')
    kind = schema.get('type')
    allowed = {'type', 'enum'}
    if kind == 'object': allowed |= {'properties', 'required', 'additionalProperties'}
    elif kind == 'array': allowed |= {'items', 'minItems', 'maxItems'}
    elif kind == 'string': allowed |= {'minLength', 'maxLength'}
    elif kind in ('integer', 'number'): allowed |= {'minimum', 'maximum'}
    elif kind not in ('boolean', 'null'): raise ContractError('unsupported schema type')
    if set(schema) - allowed:
        raise ContractError('unsupported schema keyword')
    if 'enum' in schema:
        if not isinstance(schema['enum'], list) or not schema['enum']:
            raise ContractError('enum must be nonempty')
        json_bytes(schema['enum'])
    if kind == 'object':
        props = schema.get('properties', {})
        required = schema.get('required', [])
        if not isinstance(props, dict) or not all(isinstance(k, str) for k in props): raise ContractError('invalid properties')
        if not isinstance(required, list) or not all(isinstance(k, str) and k in props for k in required) or len(set(required)) != len(required): raise ContractError('invalid required')
        if schema.get('additionalProperties', False) is not False: raise ContractError('additional properties are forbidden')
        for child in props.values(): validate_schema(child, depth + 1)
    if kind == 'array':
        if 'items' not in schema: raise ContractError('array items schema required')
        validate_schema(schema['items'], depth + 1)
    for name in ('minItems', 'maxItems', 'minLength', 'maxLength'):
        if name in schema and (not isinstance(schema[name], int) or isinstance(schema[name], bool) or schema[name] < 0): raise ContractError('invalid bound')
    for name in ('minimum', 'maximum'):
        if name in schema and (not isinstance(schema[name], (int, float)) or isinstance(schema[name], bool) or not math.isfinite(schema[name])): raise ContractError('invalid bound')
    for lower, upper in (('minItems','maxItems'), ('minLength','maxLength'), ('minimum','maximum')):
        if lower in schema and upper in schema and schema[lower] > schema[upper]: raise ContractError('inverted bounds')


def validate(value: Any, schema: Mapping[str, Any]) -> None:
    """Validate a JSON value against an already checked schema; never coerce."""
    json_bytes(value)
    def visit(item: Any, spec: Mapping[str, Any]) -> None:
        kind = spec['type']
        valid = {'object': lambda: isinstance(item, dict), 'array': lambda: isinstance(item, list),
                 'string': lambda: isinstance(item, str), 'boolean': lambda: isinstance(item, bool),
                 'integer': lambda: isinstance(item, int) and not isinstance(item, bool),
                 'number': lambda: isinstance(item, (int, float)) and not isinstance(item, bool),
                 'null': lambda: item is None}[kind]()
        if not valid: raise ContractError('type mismatch')
        if 'enum' in spec and not any(json_bytes(item) == json_bytes(x) for x in spec['enum']): raise ContractError('not in enum')
        if kind == 'object':
            props = spec.get('properties', {})
            if set(item) - set(props) or not set(spec.get('required', [])).issubset(item): raise ContractError('object fields mismatch')
            for k, v in item.items(): visit(v, props[k])
        elif kind == 'array':
            if len(item) < spec.get('minItems', 0) or len(item) > spec.get('maxItems', float('inf')): raise ContractError('array length')
            for child in item: visit(child, spec['items'])
        elif kind == 'string':
            if len(item) < spec.get('minLength', 0) or len(item) > spec.get('maxLength', float('inf')): raise ContractError('string length')
        elif kind in ('integer', 'number'):
            if item < spec.get('minimum', -float('inf')) or item > spec.get('maximum', float('inf')): raise ContractError('number bounds')
    visit(value, schema)


_VERSION = re.compile(r'^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$')


def version(value: str) -> tuple[int, int, int]:
    match = _VERSION.fullmatch(value) if isinstance(value, str) else None
    if not match: raise ContractError('version must be MAJOR.MINOR.PATCH')
    return tuple(int(x) for x in match.groups())  # type: ignore[return-value]


def compatible(value: str, constraint: str) -> bool:
    current = version(value)
    if not isinstance(constraint, str) or not constraint.strip(): raise ContractError('empty version constraint')
    checks = []
    for part in constraint.split(','):
        match = re.fullmatch(r'\s*(==|>=|<=|>|<)\s*(\d+\.\d+\.\d+)\s*', part)
        if not match: raise ContractError('invalid version constraint')
        op, target = match.group(1), version(match.group(2))
        checks.append({'==': current == target, '>=': current >= target, '<=': current <= target,
                       '>': current > target, '<': current < target}[op])
    return all(checks)
