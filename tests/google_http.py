"""Stub HTTP after google-auth and requests have prepared the real request."""

import json
from unittest.mock import Mock

from requests import Response
from requests.adapters import HTTPAdapter


def mock_send(monkeypatch):
    send = Mock()

    def dispatch(_adapter, request, **kwargs):
        response = send(request, **kwargs)
        response.request = request
        response.url = request.url
        return response

    monkeypatch.setattr(HTTPAdapter, "send", dispatch)
    return send


def reply(data, status=200, *, location=None):
    response = Response()
    response.status_code = status
    response.headers["Content-Type"] = "application/json"
    if location is not None:
        response.headers["Location"] = location
    response._content = json.dumps(data).encode()
    return response
