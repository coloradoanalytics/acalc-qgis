# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Colorado Analytics
"""Calculation protocol version 1 rules shared by the QGIS and headless clients.

Pure Python: no QGIS, Qt or GDAL imports. Transport lives elsewhere
(``api_client`` for Qt, ``headless.http`` for the command-line tool).
"""

import math
from urllib.parse import urljoin, urlsplit, urlunsplit

from .run_info import validate_path_counts, validate_work_progress
from .schema import ModelError


ERROR_BODY_LIMIT = 1024 * 1024


class ApiError(ModelError):
    def __init__(self, message, *, status=None, code=None, transient=False):
        super().__init__(message)
        self.status = status
        self.code = code
        self.transient = transient


def _finite_float(value):
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("nonfinite number")
    return number


def _invalid_constant(value):
    raise ValueError("nonfinite number " + value)


def validate_capabilities(value):
    """Validate discovery structure, without claiming acoustic compatibility."""
    if not isinstance(value, dict):
        raise ModelError("The engine capabilities response must be a JSON object.")
    version = value.get("api_version")
    if not isinstance(version, str) or version.split(".")[0] != "1":
        raise ModelError("This plugin requires calculation protocol version 1.")
    implementation = value.get("implementation")
    if not isinstance(implementation, dict) or any(
            not isinstance(implementation.get(key), str) or not implementation[key].strip()
            for key in ("name", "version")):
        raise ModelError("The engine capabilities response is missing its implementation name or version.")
    for key in ("method", "atmospheric_absorption"):
        if not isinstance(value.get(key), str) or not value[key].strip():
            raise ModelError("The engine capabilities response is missing " + key + ".")
    return value


def diagnostic_text(value):
    if not isinstance(value, dict) or not isinstance(value.get("message"), str):
        return None
    message = value["message"]
    if isinstance(value.get("field"), str) and value["field"]:
        message = value["field"] + ": " + message
    if isinstance(value.get("code"), str) and value["code"]:
        message += " [" + value["code"] + "]"
    return message


def _origin(url):
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ModelError("An engine address must be an http:// or https:// URL with a host.")
    if parts.username is not None or parts.password is not None or parts.fragment:
        raise ModelError("Engine addresses cannot contain credentials or fragments.")
    try:
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError as error:
        raise ModelError("The engine address has an invalid port.") from error
    return parts.scheme, parts.hostname.lower(), port


def resolve_link(base_url, url):
    """Absolute URL of a service link, which must stay on the configured origin."""
    if not isinstance(url, str) or not url.strip():
        raise ModelError("The calculation engine returned a missing or invalid link.")
    absolute = urljoin(base_url + "/", url) if base_url else url
    origin = _origin(absolute)
    if base_url and origin != _origin(base_url):
        raise ModelError("The calculation engine returned a link to a different server. Refresh its capabilities and address.")
    return absolute


def redact(value, secret):
    """Remove a reflected credential, in place, before diagnostics or JSON are saved.

    Decoded responses are walked in place to avoid copying large results.
    """
    if not secret:
        return value
    if isinstance(value, str):
        return value.replace(secret, "[redacted]")
    if isinstance(value, dict):
        for key in list(value):
            clean_key = redact(key, secret)
            item = redact(value[key], secret)
            if clean_key != key:
                del value[key]
            value[clean_key] = item
    elif isinstance(value, list):
        for index, item in enumerate(value):
            value[index] = redact(item, secret)
    return value


def http_error(status, diagnostic=None):
    """ApiError for a non-2xx status; ``diagnostic`` must already be redacted."""
    if status == 401:
        return ApiError("HTTP 401: The calculation server did not accept the client key. "
                        "Check the key in the Remote connection settings.",
                        status=401, code="unauthorized")
    return ApiError(f"HTTP {status}: " + (diagnostic_text(diagnostic) or "The service rejected the request."),
                    status=status, code=diagnostic.get("code") if isinstance(diagnostic, dict) else None,
                    transient=status in (429, 502, 503, 504))


LOCAL_BASE_URL = "http://127.0.0.1:8343"
FREQUENCIES = [63, 125, 250, 500, 1000, 2000, 4000, 8000]


def normalize_base_url(value):
    value = str(value).strip()
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError as error:
        raise ModelError("Enter a valid engine URL, including http:// or https://.") from error
    if (parsed.scheme not in ("http", "https") or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or parsed.query or parsed.fragment or any(c.isspace() for c in value)):
        raise ModelError("Use an HTTP or HTTPS engine URL without credentials, a query, or a fragment.")
    if port is not None and not 1 <= port <= 65535:
        raise ModelError("The engine port must be between 1 and 65535.")
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path.rstrip("/"), "", ""))


def connection_mode(connection):
    return connection.get("mode", "local" if connection.get("base_url") == LOCAL_BASE_URL else "remote")


class QgisCredentialStore:
    """Keep bearer secrets exclusively in QGIS's encrypted authentication DB.

    Basic is used as an encrypted password container, never as wire Basic auth.
    QGIS manages its own master-password prompt; failures have no plaintext fallback.
    """

    def __init__(self, manager=None):
        self.manager = manager if manager is not None else QgsApplication.authManager()

    @staticmethod
    def _result(result, config):
        # SIP versions expose the in/out config either as a tuple or in place.
        return result if isinstance(result, tuple) else (result, config)

    def save(self, key, name, authcfg=None):
        validate_client_key(key)
        config = QgsAuthMethodConfig()
        config.setName("Acalc engine: " + name)
        config.setMethod("Basic")
        config.setConfig("username", "acalc-client")
        config.setConfig("password", key)
        if authcfg:
            config.setId(authcfg)
            ok = self.manager.updateAuthenticationConfig(config)
        else:
            ok, config = self._result(self.manager.storeAuthenticationConfig(config), config)
        if not ok or not config.id():
            raise ModelError("The client key could not be saved in QGIS's encrypted credential store. Unlock QGIS authentication and try again.")
        return config.id()

    def load(self, authcfg):
        config = QgsAuthMethodConfig()
        ok, config = self._result(self.manager.loadAuthenticationConfig(authcfg, config, True), config)
        if not ok or config.method() != "Basic":
            raise ModelError("The client key could not be read from QGIS's encrypted credential store. Unlock QGIS authentication or save the key again in Settings.")
        return validate_client_key(config.config("password"))

    def remove(self, authcfg):
        if authcfg and not self.manager.removeAuthenticationConfig(authcfg):
            raise ModelError("The saved client key could not be removed from QGIS authentication. Unlock QGIS authentication and try again.")


def health_problem(data, connection):
    if not isinstance(data, dict) or data.get("status") != "ok":
        return "The calculation server is not ready."
    if data.get("role") == "node":
        return "This URL points to a coordinator's internal node. Enter the coordinator's URL instead."
    if connection_mode(connection) == "local" and data.get("key_required") is True:
        return ("The local engine was configured with a client key. Choose Remote with "
                + LOCAL_BASE_URL + " and enter the client key.")
    return ""


def validate_client_key(key):
    if not isinstance(key, str) or not key or any(not 33 <= ord(c) <= 126 for c in key):
        raise ModelError("Enter a client key without spaces or control characters.")
    return key


def capabilities_problem(value):
    """Return the reason this frontend cannot use a discovered engine profile."""
    if not isinstance(value, dict):
        return "Fetch capabilities to discover an engine."
    version = value.get("api_version")
    if not isinstance(version, str) or version.split(".")[0] != "1":
        return "This frontend requires calculation protocol version 1."
    implementation = value.get("implementation")
    if not isinstance(implementation, dict) or not all(
            isinstance(implementation.get(key), str) and implementation[key].strip()
            for key in ("name", "version")):
        return "Capabilities must identify the engine implementation and version."
    if value.get("method") != "ISO 9613-2:2024":
        return "This frontend does not yet support the advertised calculation method."
    if value.get("atmospheric_absorption") != "ISO 9613-1:1993":
        return "This frontend requires ISO 9613-1:1993 atmospheric absorption."
    if value.get("frequencies_hz") != FREQUENCIES:
        return "The engine must support the eight 63–8,000 Hz octave bands."
    if (type(value.get("max_reflect_order")) is not int
            or value["max_reflect_order"] < 0):
        return "Capabilities must specify the supported reflection order."
    if not all(isinstance(value.get(key), list) and all(isinstance(x, str) for x in value[key])
               for key in ("source_kinds", "receiver_kinds")):
        return "Capabilities must specify source and receiver kinds."
    return ""


def _number(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def validate_job(value, expected_id=None):
    """Validate lifecycle/progress, keeping service IDs opaque."""
    if not isinstance(value, dict) or not isinstance(value.get("id"), str) or not value["id"]:
        raise ModelError("The engine returned a calculation snapshot without an ID.")
    if expected_id is not None and value["id"] != expected_id:
        raise ModelError("The engine returned a different calculation ID while polling.")
    state = value.get("state")
    if state not in ("queued", "running", "completed", "failed", "cancelled"):
        raise ModelError("The engine returned an unknown calculation state.")
    progress = value.get("progress")
    if not isinstance(progress, dict):
        raise ModelError("The engine calculation snapshot has no progress object.")
    total, done, percent = (progress.get(key) for key in
                            ("total_task_points", "completed_task_points", "percent"))
    if (not all(_number(number) for number in (total, done, percent)) or total <= 0
            or not 0 <= done <= total or not 0 <= percent <= 100
            or not isinstance(progress.get("phase"), str)
            or not math.isclose(percent, 100 * done / total, rel_tol=1e-7, abs_tol=1e-7)):
        raise ModelError("The engine returned invalid calculation progress.")
    if (state == "completed" and (done != total or percent != 100)
            or state != "completed" and percent == 100):
        raise ModelError("The engine returned completion progress inconsistent with its calculation state.")
    summary = progress.get("model_summary")
    validate_path_counts(progress.get("path_counts"))
    validate_work_progress(progress.get("work"))
    if summary is not None and (not isinstance(summary, dict) or any(
            type(summary.get(key)) is not int or summary[key] < 0
            for key in ("source_count", "receiver_count"))):
        raise ModelError("The engine returned invalid source or receiver counts.")
    links = value.get("links")
    if not isinstance(links, dict) or any(not isinstance(links.get(key), str) or not links[key]
                                          for key in ("status", "results")):
        raise ModelError("The engine calculation snapshot is missing status or result links.")
    if state in ("failed", "cancelled") and diagnostic_text(value.get("error")) is None:
        raise ModelError("The engine terminal snapshot is missing its diagnostic.")
    sequence = value.get("sequence")
    if type(sequence) is not int or sequence < 0:
        raise ModelError("The engine calculation snapshot has an invalid sequence.")
    return value


def check_job_transition(previous, value):
    """Validate a snapshot against the last accepted one; return the snapshot."""
    job = validate_job(value, previous["id"] if previous else None)
    if previous and previous["state"] == "running" and job["state"] == "queued":
        raise ModelError("The engine calculation state moved backwards from running to queued.")
    if (previous and job["sequence"] == previous["sequence"]
            and (job["state"] != previous["state"] or job["progress"] != previous["progress"])):
        raise ModelError("The engine changed calculation progress without advancing its sequence.")
    if previous and (job["sequence"] < previous["sequence"]
                     or job["progress"]["completed_task_points"] < previous["progress"]["completed_task_points"]
                     or job["progress"]["total_task_points"] != previous["progress"]["total_task_points"]):
        raise ModelError("The engine returned decreasing progress or changed the calculation total.")
    old_counts = previous["progress"].get("path_counts") if previous else None
    counts = job["progress"].get("path_counts")
    if old_counts is not None and (counts is None or any(
            counts[key] < old_counts[key] for key in ("checked", "pruned"))):
        raise ModelError("The engine returned decreasing calculation counts.")
    return job
