"""Open a URL, trying again when the server refuses the connection.

A busy archive refuses connections at random: on 2026-12-22 ENA refused about half of them for
hours, and three attempts left one RNA-seq run in five without a read sample. A refused connection
costs the server almost nothing and no data has been read, so it is repeated here; every other
error is left to the caller.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from http.client import HTTPResponse
from urllib.error import URLError
from urllib.request import Request, urlopen

ATTEMPTS = 12  # 0.2% of requests fail when 60% of connections are refused


def refused(error: URLError) -> bool:
    return isinstance(error.reason, ConnectionRefusedError)


def open_url(
    request: Request,
    timeout: float,
    attempts: int = ATTEMPTS,
    opener: Callable[..., HTTPResponse] = urlopen,
    sleep: Callable[[float], None] = time.sleep,
) -> HTTPResponse:
    for attempt in range(1, attempts):
        try:
            return opener(request, timeout=timeout)
        except URLError as error:
            if not refused(error):
                raise
            sleep(min(attempt, 5))
    return opener(request, timeout=timeout)
