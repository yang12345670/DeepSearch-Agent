"""Shared token counting; context allocation lives in ContextBudgetPolicy."""
from __future__ import annotations
import logging
from app.config import settings
logger = logging.getLogger(__name__)

_tokenizer = None
_tokenizer_attempted = False


def _get_tokenizer():
    """Lazy-load tiktoken; fall back to a conservative UTF-8 byte count."""
    global _tokenizer, _tokenizer_attempted
    if _tokenizer_attempted:
        return _tokenizer
    _tokenizer_attempted = True
    try:
        import tiktoken
        _tokenizer = tiktoken.encoding_for_model(settings.tokenizer_model_name)
        logger.info("Token counter: using tiktoken for %s", settings.tokenizer_model_name)
    except Exception:
        _tokenizer = None
        logger.info("Token counter: tiktoken unavailable, using UTF-8 byte upper bound")
    return _tokenizer


def count_tokens(text: str) -> int:
    """Use tiktoken when available, otherwise a conservative byte upper bound."""
    if not text:
        return 0
    enc = _get_tokenizer()
    if enc is not None:
        return len(enc.encode(text, disallowed_special=()))
    # UTF-8 bytes upper-bound byte-level tokens, including Chinese and emoji.
    # Conservative fallback prevents under-budgeting when the tokenizer is absent.
    return len(text.encode("utf-8"))
