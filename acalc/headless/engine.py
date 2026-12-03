# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Colorado Analytics
"""Engine discovery and the calculation job lifecycle, without Qt.

The same protocol rules as the plugin's ``api_connection_check`` and
``engine_runner``: discovery follows ``/v1/engines`` links (there is no default
engine), a submission is never retried, and only transient GET failures are.
"""

from copy import deepcopy
import hashlib
import os
import shutil
import tempfile
import time

from ..api_protocol import (
    ApiError, capabilities_problem, check_job_transition, diagnostic_text, validate_capabilities)
from ..schema import ModelError

MAX_GET_RETRIES = 3
POLL_INTERVAL = 0.5
RESULT_MAX_RESPONSE_BYTES = 1024 * 1024 * 1024
RESULT_TIMEOUT = 5 * 60


def get(client, url, **options):
    """GET with the plugin's bounded retry of transient failures only."""
    for attempt in range(MAX_GET_RETRIES + 1):
        try:
            data, headers = client.request("GET", url, **options)
        except ApiError as error:
            if error.transient and attempt < MAX_GET_RETRIES:
                time.sleep(min(2.0, POLL_INTERVAL * (attempt + 1)))
                continue
            raise
        if headers.get(":status") != 200:
            raise ApiError("The engine returned an unexpected response status for a GET request.",
                           status=headers.get(":status"))
        return data


def discover(client):
    """Return ``{"health", "engines"}``; each engine profile may carry ``error``."""
    health = get(client, "healthz")
    if health.get("status") != "ok":
        raise ApiError("The calculation server is not ready.")
    if health.get("role") == "node":
        raise ModelError("This URL points to a coordinator's internal node. Use the coordinator's URL instead.")
    if health.get("key_required") is True and not client.has_key:
        raise ModelError("This engine requires a client key. Set ACALC_ENGINE_KEY, or pass --key-file "
                         "(or ACALC_ENGINE_KEY_FILE) naming a file that contains it.")
    try:
        listing = get(client, "v1/engines")
    except ApiError as error:
        # Older single-engine services have only the unprefixed routes.
        if error.status not in (404, 405, 501):
            raise
        capabilities = get(client, "v1/capabilities")
        implementation = capabilities.get("implementation")
        implementation = implementation if isinstance(implementation, dict) else {}
        return {"health": health, "engines": [{
            "name": "default", "state": "ready", "engine": implementation.get("name"),
            "version": implementation.get("version"), "capabilities": capabilities,
            "links": {"capabilities": "v1/capabilities", "calculations": "v1/calculations"}}]}
    if not isinstance(listing.get("engines"), list):
        raise ModelError("The engine list response must contain an engines array.")
    profiles, seen = [], set()
    for entry in listing["engines"]:
        if (not isinstance(entry, dict) or not isinstance(entry.get("name"), str)
                or not entry["name"].strip() or entry["name"] in seen):
            raise ModelError("The engine list contains an invalid or duplicate engine name.")
        seen.add(entry["name"])
        profile = {key: deepcopy(entry[key]) for key in (
            "name", "state", "engine", "title", "version", "method", "atmosphere", "message",
            "build_revision", "links") if key in entry}
        profiles.append(profile)
        if profile.get("state") != "ready":
            continue
        links = profile.get("links")
        try:
            if not isinstance(links, dict):
                raise ModelError("The engine did not provide its capability and calculation links.")
            for key in ("capabilities", "calculations"):
                client.resolve_url(links.get(key))
            profile["capabilities"] = get(client, links["capabilities"])
        except (ModelError, ValueError) as error:
            profile["error"] = str(error)
    return {"health": health, "engines": profiles}


def usable(profile):
    return (profile.get("state") == "ready" and not profile.get("error")
            and not capabilities_problem(profile.get("capabilities")))


def profile_summary(profile):
    """A profile without its bulky capabilities document."""
    capabilities = profile.get("capabilities") or {}
    implementation = capabilities.get("implementation") or {}
    problem = profile.get("error") or (capabilities_problem(capabilities) if profile.get("state") == "ready" else "")
    return {"name": profile.get("name"), "state": profile.get("state"), "usable": usable(profile),
            "problem": problem or None, "title": profile.get("title"),
            "method": capabilities.get("method") or profile.get("method"),
            "implementation": implementation.get("name") or profile.get("engine"),
            "version": implementation.get("version") or profile.get("version"),
            "build_revision": implementation.get("build_revision") or profile.get("build_revision"),
            "api_version": capabilities.get("api_version"),
            "features": capabilities.get("features"), "pruning_strategies": capabilities.get("pruning_strategies"),
            "max_reflect_order": capabilities.get("max_reflect_order"),
            "profile_limits": capabilities.get("profile_limits"), "links": profile.get("links")}


def select(profiles, name=None):
    """Pick the named engine, or the only usable one. Nothing is chosen by default."""
    candidates = [profile for profile in profiles if usable(profile)]
    if name is not None:
        match = next((profile for profile in profiles if profile.get("name") == name), None)
        if match is None:
            raise ModelError(f"The server has no engine named “{name}”. Available: "
                             + (", ".join(p["name"] for p in profiles) or "none") + ".")
        if not usable(match):
            raise ModelError(f"Engine “{name}” cannot be used: " + (
                match.get("error") or capabilities_problem(match.get("capabilities"))
                or f"state is {match.get('state')}") + ".")
        return match
    if len(candidates) == 1:
        return candidates[0]
    if not candidates:
        raise ModelError("The server offers no usable ISO 9613-2:2024 engine.")
    raise ModelError("The server offers several engines; choose one with --engine: "
                     + ", ".join(p["name"] for p in candidates) + ".")


def backend_identity(client, profile, capabilities, request_sha256):
    """What produced a run: stored with it, and never includes a credential."""
    connection_id = "headless:" + hashlib.sha256(client.base_url.encode()).hexdigest()[:16]
    implementation = capabilities["implementation"]
    return {"transport": "http_json_v1", "client": "acalc-headless", "api_version": capabilities["api_version"],
            "connection_id": connection_id, "api_name": client.base_url, "base_url": client.base_url,
            "engine_name": profile["name"],
            "engine_id": "api:" + connection_id + ":" + capabilities["method"] + ":" + implementation["name"],
            "implementation": deepcopy(implementation), "build_revision": implementation.get("build_revision"),
            "method": capabilities["method"], "atmospheric_absorption": capabilities["atmospheric_absorption"],
            "request_sha256": request_sha256, "capabilities": deepcopy(capabilities)}


def submit(client, profile, request):
    """POST once. Returns the accepted job snapshot with resolved links."""
    try:
        data, headers = client.request("POST", profile["links"]["calculations"], request)
    except ApiError as error:
        raise ApiError(str(error) + (
            " The submission was not retried. Its outcome may be unknown; check the engine before starting another job."
            if error.transient else " The submission was not retried."),
            status=error.status, code=error.code, transient=error.transient) from error
    if headers.get(":status") != 202:
        raise ApiError("The engine did not acknowledge the submission with HTTP 202. It was not retried.")
    return accept(client, None, data, request)


def accept(client, previous, value, request=None):
    job = deepcopy(check_job_transition(previous, value))
    for key in ("status", "results"):
        job["links"][key] = client.resolve_url(job["links"][key])
    summary = job["progress"].get("model_summary")
    if summary is not None and request is not None and summary["source_count"] != len(request["sources"]):
        raise ModelError("The engine source count disagrees with the submitted model.")
    return job


def poll(client, job, request=None):
    return accept(client, job, get(client, job["links"]["status"]), request)


def cancel(client, job):
    """DELETE the job; returns its terminal (or still stopping) snapshot."""
    try:
        data, headers = client.request("DELETE", job["links"]["status"])
    except ApiError as error:
        raise ApiError("Could not confirm cancellation: " + str(error) + " The engine job may still be running.",
                       status=error.status, code=error.code, transient=error.transient) from error
    if headers.get(":status") != 200:
        raise ApiError("The engine returned an unexpected cancellation status.")
    return accept(client, job, data)


def wait(client, job, request=None, *, deadline=None, on_progress=None, interval=POLL_INTERVAL):
    """Poll until terminal or ``deadline`` (``time.monotonic()``); return the last snapshot."""
    while job["state"] in ("queued", "running"):
        if on_progress:
            on_progress(job)
        if deadline is not None and time.monotonic() >= deadline:
            break
        time.sleep(interval)
        job = poll(client, job, request)
    return job


def failure_text(job):
    return diagnostic_text(job.get("error")) or "The calculation failed without a diagnostic."


def fetch_and_save(client, store, snapshot, backend, job):
    """Download a completed job's results and commit them to the model."""
    from ..api_model import area_raster_downloads, save_completed_calculation
    from ..area_results import results_directory
    if job["state"] != "completed":
        raise ModelError("Only a completed calculation has results to save.")
    result = get(client, job["links"]["results"], max_response_bytes=RESULT_MAX_RESPONSE_BYTES, timeout=RESULT_TIMEOUT)
    downloads = area_raster_downloads(snapshot, result)
    staging, rasters = None, {}
    try:
        if downloads:
            # Stage beside the final folder so finished files stay on one volume.
            directory = results_directory(store)
            directory.mkdir(exist_ok=True)
            staging = tempfile.mkdtemp(prefix=".download-", dir=directory)
        for index, (identity, raster) in enumerate(downloads):
            path = os.path.join(staging, f"area-{index}.tif")
            for attempt in range(MAX_GET_RETRIES + 1):
                try:
                    rasters[identity] = client.download(raster["href"], path, media_type=raster["media_type"],
                                                        max_response_bytes=raster["bytes"], timeout=RESULT_TIMEOUT)
                    break
                except ApiError as error:
                    if not error.transient or attempt == MAX_GET_RETRIES:
                        raise ApiError("Could not download an area result raster: " + str(error)
                                       + " Previous saved results are unchanged.", status=error.status,
                                       code=error.code, transient=error.transient) from error
                    time.sleep(min(2.0, POLL_INTERVAL * (attempt + 1)))
        return save_completed_calculation(store, snapshot, result, backend, job, rasters)
    finally:
        if staging:
            shutil.rmtree(staging, ignore_errors=True)


def checked_capabilities(profile):
    capabilities = profile["capabilities"]
    validate_capabilities(capabilities)
    return capabilities
