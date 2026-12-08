"""One strict wire contract for structured generation and its input budgets."""
from __future__ import annotations

from copy import deepcopy
import json

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError, ValidationError

from app.contracts import ModelProviderError


def strict_schema(schema: dict) -> dict:
    """Close declared objects without silently discarding free-form JSON values.

    Defaults stay on domain models for reading historical records. Fresh model
    output must supply every field; only explicitly nullable fields accept null.
    """
    value = deepcopy(schema)

    def visit(node):
        if not isinstance(node, dict) or not node:
            raise ValueError('A typed schema is required')
        node.pop('default', None)
        if 'const' in node:
            node['enum'] = [node.pop('const')]
        if 'enum' in node and 'type' not in node:
            names = {str: 'string', int: 'integer', float: 'number', bool: 'boolean', type(None): 'null'}
            types = list(dict.fromkeys(names[type(item)] for item in node['enum']))
            node['type'] = types[0] if len(types) == 1 else types
        kinds = node.get('type', [])
        kinds = [kinds] if isinstance(kinds, str) else kinds
        if 'object' in kinds:
            if not isinstance(node.get('properties'), dict) or node.get('additionalProperties', False) is not False:
                raise ValueError('Free-form objects need an explicit wire contract')
            node['additionalProperties'] = False
            node['required'] = list(node['properties'])
            for child in node['properties'].values():
                visit(child)
        if 'array' in kinds:
            visit(node.get('items'))
        for child in node.get('$defs', {}).values():
            visit(child)
        for child in node.get('anyOf', []):
            visit(child)
        if any(key in node for key in ('allOf', 'oneOf', 'not', 'if', 'then', 'else', 'patternProperties')):
            raise ValueError('Unsupported structured output composition')
        if '$ref' in node:
            ref = node['$ref']
            if not isinstance(ref, str) or not (ref == '#' or ref.startswith('#/$defs/')):
                raise ValueError('Only local schema references are allowed')
            target = value
            for part in ref[2:].split('/') if ref != '#' else []:
                target = target[part.replace('~1', '/').replace('~0', '~')]
        if not kinds and '$ref' not in node and 'anyOf' not in node:
            raise ValueError('Unbounded schema')

    try:
        if not isinstance(value, dict) or value.get('type') != 'object' or 'anyOf' in value:
            raise ValueError('Structured output root must be an object')
        visit(value)
        Draft202012Validator.check_schema(value)
    except (ValueError, TypeError, KeyError, SchemaError):
        raise ModelProviderError('invalid_request') from None
    return value


def structured_request(*, system_prompt: str, user_message: str, schema: dict) -> dict:
    """Build the same envelope for Runtime I/O and Harness token accounting."""
    return {
        'messages': [{'role': 'system', 'content': system_prompt},
                     {'role': 'user', 'content': user_message}],
        'response_format': {'type': 'json_schema', 'json_schema': {
            'name': 'structured_response', 'strict': True, 'schema': strict_schema(schema),
        }},
    }


def parse_structured(content, schema: dict) -> dict:
    """Reject malformed provider output before it reaches domain side effects."""
    try:
        value = json.loads(content)
        # Python's decoder accepts non-JSON NaN/Infinity and overflowing floats.
        json.dumps(value, allow_nan=False)
        Draft202012Validator(schema).validate(value)
    except (ValueError, TypeError, ValidationError):
        raise ModelProviderError('invalid_response') from None
    return value
