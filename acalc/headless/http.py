# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Colorado Analytics
"""Blocking JSON transport for calculation protocol version 1 (standard library).

Mirrors ``acalc.api_client.ApiClient``: no automatic retries, no redirects,
links confined to the configured origin, bounded responses, finite JSON, and
the client key is never sent to ``/healthz`` or reflected into results.
"""

import hashlib
import json
import os
import socket
import urllib.error
import urllib.request
from urllib.parse import urljoin, urlsplit

from ..api_protocol import (
    ERROR_BODY_LIMIT, ApiError, _finite_float, _invalid_constant, _origin, http_error, redact, resolve_link)
from ..schema import ModelError

CHUNK = 1024 * 1024


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class BlockingClient:
    def __init__(self, base_url, *, client_key="", timeout=15.0):
        self.base_url = base_url.rstrip("/")
        _origin(self.base_url)
        if client_key and any(not 33 <= ord(c) <= 126 for c in client_key):
            raise ModelError("The client key must not contain spaces or control characters.")
        self._client_key = client_key or ""
        self.timeout = timeout
        self._opener = urllib.request.build_opener(_NoRedirect)

    @property
    def has_key(self):
        return bool(self._client_key)

    def resolve_url(self, url):
        return resolve_link(self.base_url, url)

    def _redact(self, value):
        return redact(value, self._client_key)

    def _open(self, method, absolute, payload, accept, timeout):
        request = urllib.request.Request(absolute, data=payload, method=method)
        request.add_header("Accept", accept)
        if payload is not None:
            request.add_header("Content-Type", "application/json")
        health_path = urlsplit(urljoin(self.base_url + "/", "healthz")).path
        if self._client_key and not (method == "GET" and urlsplit(absolute).path in ("/healthz", health_path)):
            request.add_header("Authorization", "Bearer " + self._client_key)
        try:
            return self._opener.open(request, timeout=self.timeout if timeout is None else timeout)
        except urllib.error.HTTPError as response:
            return response
        except (socket.timeout, TimeoutError) as problem:
            raise ApiError("The engine request timed out. Check the connection and service health.",
                           transient=True) from problem
        except (urllib.error.URLError, OSError) as problem:
            reason = getattr(problem, "reason", problem)
            if isinstance(reason, (socket.timeout, TimeoutError)):
                raise ApiError("The engine request timed out. Check the connection and service health.",
                               transient=True) from problem
            raise ApiError("Could not reach the calculation engine: " + self._redact(str(reason)),
                           transient=True) from problem

    def _headers(self, response):
        headers = {key.lower(): value for key, value in response.headers.items()}
        self._redact(headers)
        headers[":status"] = response.status
        return headers

    def _read(self, response, limit):
        try:
            data = response.read(limit + 1)
        except (socket.timeout, TimeoutError) as problem:
            raise ApiError("The engine request timed out. Check the connection and service health.",
                           transient=True) from problem
        except OSError as problem:
            raise ApiError("Could not reach the calculation engine: " + self._redact(str(problem)),
                           transient=True) from problem
        if len(data) > limit:
            raise ApiError(f"The engine response exceeds the allowed size ({limit:,} bytes).",
                           code="response_too_large")
        return data

    def request(self, method, url, json_data=None, *, timeout=None, max_response_bytes=128 * 1024 * 1024):
        """Return ``(object, headers)``; raise ApiError for transport and HTTP failures."""
        absolute = self.resolve_url(url)
        payload = None
        if json_data is not None:
            try:
                payload = json.dumps(json_data, allow_nan=False, separators=(",", ":")).encode("utf-8")
            except (TypeError, ValueError, OverflowError) as error:
                raise ModelError("The calculation request cannot be encoded as finite JSON: " + str(error)) from error
        with self._open(method.upper(), absolute, payload, "application/json", timeout) as response:
            status, headers = response.status, self._headers(response)
            if status == 401:
                raise http_error(401)
            body = self._read(response, max_response_bytes)
        data = None
        try:
            data = json.loads(body.decode("utf-8"), parse_float=_finite_float, parse_constant=_invalid_constant)
            if not isinstance(data, dict):
                raise ValueError("expected a JSON object")
            self._redact(data)
        except (ValueError, UnicodeError, RecursionError) as problem:
            if 200 <= status < 300:
                raise ApiError("The engine returned invalid JSON: " + self._redact(str(problem)), status=status) from problem
            data = None
        if not 200 <= status < 300:
            raise http_error(status, data.get("error") if data else None)
        if headers.get("content-type", "").lower().split(";", 1)[0].strip() != "application/json":
            raise ApiError("The engine response has an invalid content type; expected application/json.", status=status)
        return data, headers

    def download(self, url, path, *, media_type, max_response_bytes, timeout=None):
        """Stream a binary artifact to ``path``; return ``{"path","bytes","sha256"}``."""
        absolute = self.resolve_url(url)
        try:
            with self._open("GET", absolute, None, media_type, timeout) as response:
                status = response.status
                if status == 401:
                    raise http_error(401)
                if not 200 <= status < 300:
                    try:
                        diagnostic = json.loads(self._read(response, ERROR_BODY_LIMIT).decode("utf-8")).get("error")
                    except (ValueError, UnicodeError, AttributeError):
                        diagnostic = None
                    raise http_error(status, self._redact(diagnostic))
                if response.headers.get("Content-Type", "").lower().split(";", 1)[0].strip() != media_type:
                    raise ApiError(f"The engine artifact has an invalid content type; expected {media_type}.", status=status)
                digest, written = hashlib.sha256(), 0
                with open(path, "wb") as output:
                    while True:
                        try:
                            chunk = response.read(CHUNK)
                        except OSError as problem:
                            raise ApiError("Could not reach the calculation engine: " + self._redact(str(problem)),
                                           transient=True) from problem
                        if not chunk:
                            break
                        written += len(chunk)
                        if written > max_response_bytes:
                            raise ApiError(f"The engine response exceeds the allowed size ({max_response_bytes:,} bytes).",
                                           code="response_too_large")
                        digest.update(chunk)
                        output.write(chunk)
        except BaseException:
            try:
                os.remove(path)
            except FileNotFoundError:
                pass
            raise
        return {"path": path, "bytes": written, "sha256": digest.hexdigest()}
