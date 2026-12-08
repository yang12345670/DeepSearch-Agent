"""Bounded, credential-free serialization at the telemetry storage boundary."""
from __future__ import annotations

import json
import math
import re

_REDACTED = '[redacted]'
_SECRET_KEY = re.compile(r'(?:authorization|password|passwd|secret|api.?key|(?:access|refresh|auth|session|id).?token|csrf|cookie|credential|private.?key|(?:^|[_-])token$|(?:^|[_-])jwt(?:$|[_-]))', re.I)
_REASONING_KEY = re.compile(r'(?:debug.?trace|reasoning|chain.?of.?thought|thinking)', re.I)
_CONTENT_KEY = re.compile(r'^(?:input|output|query|prompt|system_prompt|user_message|messages|history|content|answer|body|text|arguments|result|payload|decision_summary)$', re.I)
_ASSIGNMENT = re.compile(r'''(?ix)(\b(?:api[_-]?key|password|passwd|secret|(?:access|refresh|auth|session|csrf|id)[_-]?token|csrf|token|authorization|cookie)["']?\s*[=:]\s*)(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\s"'&,;<>]+)''')
_BEARER = re.compile(r'(?i)\b(?:Bearer|Basic)\s+[A-Za-z0-9._~+/=-]+')
_PROVIDER_KEY = re.compile(r'\b(?:sk-[A-Za-z0-9_-]{8,}|apikey_[A-Za-z0-9_-]{8,}|AKIA[A-Z0-9]{16}|gh[pousr]_[A-Za-z0-9]{16,})\b')
_PRIVATE_KEY = re.compile(r'-----BEGIN [^-]*PRIVATE KEY-----.*?-----END [^-]*PRIVATE KEY-----', re.S)
_URL_AUTH = re.compile(r'(?i)(https?://)[^\s/@]+:[^\s/@]+@')
_REASONING_BLOCK = re.compile(r'(?is)\[DEBUG_TRACE_START\].*?(?:\[DEBUG_TRACE_END\]|$)|<(think|analysis|reasoning)\b[^>]*>.*?(?:</\1\s*>|$)')


class Sanitizer:
    def __init__(self, config):
        self.capture = bool(getattr(config, 'opik_capture_content', False))
        self.limit = max(256, min(1_000_000, int(getattr(config, 'opik_max_content_chars', 12000))))
        fields = getattr(type(config), 'model_fields', {})
        names = set(fields) | set(getattr(config, '__dict__', {}))
        secrets = []
        for name in names:
            field = fields.get(name)
            if _SECRET_KEY.search(name) or (field is not None and not field.repr):
                value = getattr(config, name, None)
                if isinstance(value, str) and len(value) >= 4:
                    secrets.append(value)
        self.secrets = sorted(set(secrets), key=len, reverse=True)

    def text(self, value, limit=None):
        if not isinstance(value, str):
            return ''
        for secret in self.secrets:
            value = value.replace(secret, _REDACTED)
        value = _PRIVATE_KEY.sub(_REDACTED, value)
        value = _REASONING_BLOCK.sub(_REDACTED, value)
        value = _URL_AUTH.sub(r'\1[redacted]@', value)
        value = _BEARER.sub(_REDACTED, value)
        value = _PROVIDER_KEY.sub(_REDACTED, value)
        value = _ASSIGNMENT.sub(lambda match: match.group(1) + _REDACTED, value)
        size = self.limit if limit is None else limit
        return value if len(value) <= size else value[:size] + '…[truncated]'

    def value(self, value, *, metadata=False):
        """Do not stringify arbitrary objects or exception messages."""
        remaining = [self.limit]

        def visit(item, depth=0):
            if depth > 8 or remaining[0] <= 0:
                return '[truncated]'
            if item is None or type(item) in (bool, int):
                return item
            if type(item) is float:
                return item if math.isfinite(item) else None
            if isinstance(item, str):
                # Tool-call arguments and provider bodies can contain JSON
                # encoded inside strings, including multiple encoding layers.
                if len(item) <= self.limit * 4 and item.lstrip().startswith(('{', '[', '"')):
                    try:
                        parsed = json.loads(item)
                    except (ValueError, RecursionError):
                        parsed = None
                    if isinstance(parsed, (dict, list, str)) and parsed != item:
                        return json.dumps(visit(parsed, depth + 1), ensure_ascii=False)
                result = self.text(item, min(remaining[0], self.limit))
                remaining[0] -= len(result)
                return result
            if isinstance(item, dict):
                output = {}
                for key, child in list(item.items())[:100]:
                    if not isinstance(key, str):
                        continue
                    safe_key = self.text(key, 100)
                    remaining[0] -= len(safe_key)
                    if _SECRET_KEY.search(key) or _REASONING_KEY.search(key):
                        output[safe_key] = _REDACTED
                    elif metadata and not self.capture and _CONTENT_KEY.fullmatch(key):
                        continue
                    else:
                        output[safe_key] = visit(child, depth + 1)
                    if remaining[0] <= 0:
                        output['_truncated'] = True
                        break
                return output
            if isinstance(item, (tuple, list)):
                output = []
                for child in item[:100]:
                    output.append(visit(child, depth + 1))
                    if remaining[0] <= 0:
                        break
                return output
            return '[unsupported value]'

        return visit(value)

    def content(self, value):
        if not self.capture or value is None:
            return None
        safe = self.value(value)
        return safe if isinstance(safe, dict) else {'value': safe}
