"""Keep URLs out of logs and error messages.

A client library's error or request line can name a provider's base URL, its host, a request path or a query (with a key in it);
none of that belongs in a trace, a log or a message shown to a person. :func:`scrub_urls` removes it from text and
:func:`install_url_scrub` does the same for a whole process's logging (the operator commands use it).
"""
from __future__ import annotations

import logging
import re

_URL = re.compile(r"\b[A-Za-z][A-Za-z0-9+.-]*://[^\s'\"<>)\]}]+")
_HOST_ARG = re.compile(r"\bhost=(['\"])[^'\"]*\1")
_URL_PATH = re.compile(r"\burl:\s*/\S*")

#: Loggers of HTTP client libraries: they log one line per request (the full URL) at INFO.
HTTP_CLIENT_LOGGERS = ("httpx", "httpcore", "urllib3", "requests")


def scrub_urls(text: str) -> str:
    """``text`` with every URL, ``host='...'`` argument and ``url: /path`` of a client library's error removed.

    The exception's type and the rest of its words are kept.
    """
    out = _URL.sub("[url]", text)
    out = _HOST_ARG.sub("host=[host]", out)
    return _URL_PATH.sub("url: [path]", out)


class UrlScrubFilter(logging.Filter):
    """A handler filter that rewrites every record's message through :func:`scrub_urls`."""

    def filter(self, record: logging.LogRecord) -> bool:
        """Scrub the record's message in place; always keeps the record."""
        try:
            message = record.getMessage()
        except Exception:  # noqa: BLE001 - never drop a record over its formatting
            return True
        scrubbed = scrub_urls(message)
        if scrubbed != message:
            record.msg = scrubbed
            record.args = None
        return True


def install_url_scrub() -> None:
    """No URL in this process's logs: HTTP client request lines are silenced and every other record is scrubbed.

    Call it once the process has configured its logging (the filter goes on the handlers that exist then, the root logger's and
    the ``f2w.output`` console logger's).
    """
    for name in HTTP_CLIENT_LOGGERS:
        logging.getLogger(name).setLevel(logging.WARNING)
    for logger in (logging.getLogger(), logging.getLogger("f2w.output")):
        for handler in logger.handlers:
            if not any(isinstance(item, UrlScrubFilter) for item in handler.filters):
                handler.addFilter(UrlScrubFilter())
