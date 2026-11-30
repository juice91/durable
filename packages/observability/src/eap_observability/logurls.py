"""No query strings in log records.

HTTP libraries log the URLs they call (httpx2 at INFO: "HTTP Request: GET <url>"), and a query can carry a
credential. A log-record factory removes the query, fragment and user info of every URL in a record, whichever
logger made it: in the arguments, in the formatted message and in the traceback text. It is a factory rather than a
`logging.Filter` because a filter on a logger does not see the records of its child loggers.
"""

from __future__ import annotations

import logging
import re
from typing import Any

HIDDEN = "[REDACTED]"
# One word at a time, each looked at once: a log message can be very long.
_WORD = re.compile(r"\S+")
_QUERY_START = re.compile(r"[?#]")
_PATH = re.compile(r"(?<![\w.<])/")  # a path that starts a word ("/p", "url=/p"), not "and/or"
_USER_INFO = re.compile(r"""(?<=://)[^\s/?#"']+@""")
_AFTER_URL = "\"'>),.:;"  # a closing quote or punctuation after a URL stays
_traceback = logging.Formatter()


def _without_query(match: re.Match[str]) -> str:
    word = match.group(0)
    start = _QUERY_START.search(word)
    if start is None:
        return word
    head, query = word[: start.start()], word[start.end() :]
    if "://" not in head and _PATH.search(head) is None:
        return word
    return f"{head}?{HIDDEN}{query[len(query.rstrip(_AFTER_URL)) :]}"


def strip_url_secrets(text: str) -> str:
    """`text` with the query, fragment and user info of every URL or path replaced."""
    if "@" in text:
        text = _USER_INFO.sub(f"{HIDDEN}@", text)
    if "?" in text or "#" in text:
        text = _WORD.sub(_without_query, text)
    return text


def _clean_argument(value: Any) -> Any:
    """`value`, or its cleaned text when its text names a URL that needs cleaning."""
    if value is None or isinstance(value, (bool, int, float)):
        return value
    text = str(value)
    clean = strip_url_secrets(text)
    return value if clean == text else clean


def _clean(record: logging.LogRecord) -> None:
    # Each argument on its own first, so a formatter that unpacks `args` still finds them in their places.
    if isinstance(record.args, tuple):
        record.args = tuple(_clean_argument(a) for a in record.args)
    elif isinstance(record.args, dict):
        record.args = {k: _clean_argument(v) for k, v in record.args.items()}
    # Then the whole message: a URL written into it, or put together from several arguments.
    message = record.getMessage()
    clean = strip_url_secrets(message)
    if clean != message:
        record.msg, record.args = clean, ()
    if record.exc_info and record.exc_info[0] is not None:
        text = _traceback.formatException(record.exc_info)
        clean = strip_url_secrets(text)
        if clean != text:
            record.exc_text = clean  # a formatter uses this text instead of formatting the exception again


def install_log_url_redaction() -> None:
    """Clean every log record this process makes from here on. Idempotent."""
    inner = logging.getLogRecordFactory()
    if getattr(inner, "eap_url_redaction", False):
        return

    def factory(*args: Any, **kwargs: Any) -> logging.LogRecord:
        record = inner(*args, **kwargs)
        try:
            _clean(record)
        except Exception:  # noqa: BLE001 - a record that cannot be cleaned is not written as it is
            record.msg, record.args, record.exc_info = "log message withheld: it could not be formatted", (), None
        return record

    factory.eap_url_redaction = True  # type: ignore[attr-defined]
    logging.setLogRecordFactory(factory)


__all__ = ["install_log_url_redaction", "strip_url_secrets"]
