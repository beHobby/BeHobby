"""A stand-in for requests.Session: answers by method + path, records every call."""

import json as jsonlib
import re
from urllib.parse import parse_qs, urlparse

import requests


class FakeResponse:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload
        self.text = jsonlib.dumps(payload)

    def json(self):
        return self._payload


class FakeSession:
    def __init__(self):
        self.routes = []  # (method, regex, payload or callable or exception, status)
        self.calls = []

    def add(self, method, path_regex, payload=None, status=200, raises=None):
        self.routes.append((method, re.compile(path_regex), payload, status, raises))
        return self

    def request(self, method, url, params=None, json=None, data=None, headers=None, auth=None, timeout=None):
        parsed = urlparse(url)
        query = {k: v[0] for k, v in parse_qs(parsed.query).items()} | {k: str(v) for k, v in (params or {}).items()}
        self.calls.append({"method": method, "path": parsed.path, "query": query, "json": json, "data": data,
                           "headers": headers or {}, "auth": auth})
        for m, rx, payload, status, raises in reversed(self.routes):
            if m == method and rx.search(parsed.path):
                if raises:
                    raise raises
                body = payload(self.calls[-1]) if callable(payload) else payload
                return FakeResponse(status, body)
        if method == "GET" and "api.bricklink.com" in url and parsed.path.endswith(("/messages", "/feedback")):
            return FakeResponse(200, {"meta": {"code": 200}, "data": []})  # no messages unless a test adds some
        raise AssertionError(f"Unexpected call {method} {url}")


def timeout():
    return requests.ConnectionError("connection timed out")
