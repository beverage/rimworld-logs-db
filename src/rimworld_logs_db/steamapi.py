"""Steam Web API calls that need the key, which travels on a header and never in a URL."""

from __future__ import annotations

import http.client
import json
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable

from . import listing
from .common import GiveUp
from .settings import USER_AGENT

HOST = "https://api.steampowered.com"
PAUSE = 1.0


def get(
    path: str, params: dict, key: str, what: str, hollow: Callable[[dict], str | None], pause: float = PAUSE
) -> dict:
    """The `response` object of one call, tried again until it comes and is not hollow.

    Steam can answer 200 with nothing in it, so `hollow` looks at each answer and returns what is
    wrong with it, or None. Errors are reported by type alone: Python's own message about a header
    it cannot send quotes the header, which is the key.
    """
    url = f"{HOST}{path}?{urllib.parse.urlencode(params)}"
    headers = {"User-Agent": USER_AGENT, "x-webapi-key": key}
    delay, last = 2.0, ""
    for _ in range(listing.ATTEMPTS):
        time.sleep(pause)
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=60) as response:
                answer = json.loads(response.read())["response"]
            last = hollow(answer) or ""
            if not last:
                return answer
        except urllib.error.HTTPError as exc:
            last = f"HTTP {exc.code}"
            if exc.code in (400, 401, 403):
                raise GiveUp(f"{what}: {last}, so the Steam key was refused or is missing") from exc
        except (http.client.HTTPException, OSError, ValueError, LookupError, TypeError, AttributeError) as exc:
            last = type(exc).__name__
        time.sleep(delay)
        delay = min(delay * 2, 300.0)
    raise GiveUp(f"{what}: still failing, last {last}")
