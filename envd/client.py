"""Submit engine management batches from the command line."""

import json
import os
import sys
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from envd.api import BATCH_BODY_LIMIT, BATCH_PATH


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def submit_batch(filename):
    base = os.environ.get("ENVD_API_URL", "http://127.0.0.1:8766").rstrip("/")
    token = os.environ.get("ENVD_API_TOKEN")
    url = urlsplit(base)
    if (not url.hostname or url.username is not None or url.password is not None
            or url.query or url.fragment or url.path
            or (url.scheme != "https" and not (
                url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1", "::1"}
            ))):
        raise ValueError("Set ENVD_API_URL to an HTTPS origin or a loopback HTTP origin.")
    if not token:
        raise ValueError("Set ENVD_API_TOKEN to the engine management token.")
    if filename == "-":
        payload = sys.stdin.buffer.read(BATCH_BODY_LIMIT + 1)
    else:
        with Path(filename).open("rb") as source:
            payload = source.read(BATCH_BODY_LIMIT + 1)
    if len(payload) > BATCH_BODY_LIMIT:
        raise ValueError(f"Batch JSON must fit in {BATCH_BODY_LIMIT} bytes.")
    request = Request(base + BATCH_PATH, data=payload, headers={
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    })
    try:
        with build_opener(NoRedirect()).open(request, timeout=10) as response:
            return json.load(response)
    except HTTPError as exc:
        with exc:
            raise ValueError(f"The engine rejected the batch with HTTP {exc.code}.") from None
