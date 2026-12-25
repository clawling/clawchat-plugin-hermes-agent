"""``urlopen`` that follows the proxy settings in effect for each request.

``urllib.request.urlopen`` builds one opener on first use and keeps the proxies
it found then until the process exits. The websocket client selects its proxy on
every connect. If a system proxy is turned off or replaced while the gateway
runs, the socket recovers but every HTTP request, token refresh included, still
goes to the old proxy until a restart.
"""

from __future__ import annotations

from typing import Any
from urllib.request import Request, build_opener


def urlopen(request: Request | str, **kwargs: Any) -> Any:
    return build_opener().open(request, **kwargs)
