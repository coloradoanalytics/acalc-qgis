# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Colorado Analytics
"""Command-line tool for Acalc models: ``python3 -m acalc.headless``.

Every command prints exactly one JSON document on standard output and exits
with one of the codes below. Progress, when requested, is JSON lines on
standard error. A client key is read only from the environment or a file.
"""

import argparse
import json
import math
import os
from pathlib import Path
import signal
import sqlite3
import sys
import time
import uuid
import warnings

from ..api_protocol import ApiError, LOCAL_BASE_URL, normalize_base_url
from ..schema import ModelError, SCHEMA_VERSION

EXIT_OK, EXIT_INTERNAL, EXIT_USAGE, EXIT_MODEL, EXIT_ENGINE, EXIT_CONFIRM, EXIT_CALCULATION = 0, 1, 2, 3, 4, 5, 6
OUTPUT_VERSION = 1
JOB_FORMAT = "acalc-headless-job-1"
DEFAULT_CONFIRM_ABOVE = 250_000
REFERENCE = Path(__file__).with_name("reference_capabilities.json")


class Failure(Exception):
    """A reported failure with its exit code and optional extra output fields."""

    def __init__(self, code, kind, message, **details):
        super().__init__(message)
        self.code, self.kind, self.details = code, kind, details


class _Parser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        # No abbreviations: "--key" must never be read as "--key-file".
        super().__init__(*args, **{**kwargs, "allow_abbrev": False})

    def error(self, message):
        raise Failure(EXIT_USAGE, "UsageError", message, usage=self.format_usage().strip())


class _Interrupted(Exception):
    pass


# ---------------------------------------------------------------- model access

def open_store(path, upgrade=False):
    from ..schema import UpgradeRequired
    from ..storage import ModelStore
    try:
        return ModelStore.open(str(path), upgrade=upgrade)
    except UpgradeRequired as error:
        raise ModelError(f"{error} Run “info MODEL --upgrade” to upgrade it; the original is kept beside it "
                         f"as {error.original_name}.") from error


def open_model(args):
    store = open_store(args.model, args.upgrade)
    if store.migration_backup:
        args.upgraded = {"schema_version": store.metadata()["schema_version"], "original_model": store.migration_backup}
    return store


def pick_variant(store, value):
    variants = store.variants()
    if value is None:
        if len(variants) == 1:
            return variants[0]
        raise ModelError("Choose a variant with --variant: " + ", ".join(v["name"] for v in variants) + ".")
    matches = [v for v in variants if v["variant_id"] == value] or [v for v in variants if v["name"] == value]
    if len(matches) != 1:
        raise ModelError(f"No single variant is named or identified by “{value}”. Available: "
                         + ", ".join(v["name"] for v in variants) + ".")
    return matches[0]


def run_record(run):
    backend = run["metadata"].get("backend") or {}
    snapshot = run["metadata"].get("api_snapshot") or {}
    implementation = backend.get("implementation") or {}
    return {"run_id": run["run_id"], "variant_id": run["variant_id"], "variant_name": run["variant_name"],
            "finished_at": run["finished_at"], "stale": run["stale"], "engine": run["engine"],
            "engine_version": run["engine_version"],
            "engine_build_revision": backend.get("build_revision") or implementation.get("build_revision"),
            "standard": run["standard"], "source_count": run["source_count"],
            "receiver_count": run["receiver_count"], "elapsed_seconds": run["elapsed_seconds"],
            "input_sha256": run["input_sha256"], "request_sha256": backend.get("request_sha256")
            or snapshot.get("request_sha256"), "model_revision": snapshot.get("model_revision"),
            "warnings": run["warnings"]}


# ------------------------------------------------------------- engine settings

def client_key(args):
    """The bearer key from the environment or a key file; never from an argument."""
    key = os.environ.get("ACALC_ENGINE_KEY", "")
    path = args.key_file or os.environ.get("ACALC_ENGINE_KEY_FILE")
    if path:
        try:
            key = Path(path).read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError) as error:
            raise ModelError(f"Could not read the key file: {error}") from error
        if not key:
            raise ModelError("The key file is empty.")
    return key


def make_client(args, base_url=None):
    from .http import BlockingClient
    url = normalize_base_url(base_url or args.engine_url or os.environ.get("ACALC_ENGINE_URL") or LOCAL_BASE_URL)
    return BlockingClient(url, client_key=client_key(args), timeout=args.timeout)


def offline_capabilities(args):
    """Capabilities for a dry run without network access."""
    if args.capabilities:
        try:
            value = json.loads(Path(args.capabilities).read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise ModelError(f"Could not read the capabilities file: {error}") from error
        value = value.get("capabilities", value) if isinstance(value, dict) else value
        return value, str(args.capabilities)
    reference = json.loads(REFERENCE.read_text(encoding="utf-8"))
    return reference["capabilities"], "bundled reference: " + reference["source"]


def live_profile(args):
    from . import engine
    client = make_client(args)
    profile = engine.select(engine.discover(client)["engines"], args.engine)
    return client, profile, engine.checked_capabilities(profile)


# ------------------------------------------------------------------ preparation

def path_position_count(source):
    """Count each vertex once, including vertices at spacing multiples."""
    from ..api_scene import PathSamples
    return PathSamples(source).count


def size_report(request, capabilities, confirm_above):
    """Counts, engine limit violations and whether the run needs --confirm."""
    from ..api_model import _grid_axis_count
    limits = capabilities.get("profile_limits") or {}
    transport = capabilities.get("transport") or {}
    cells, largest = 0, 0
    for area in request.get("area_receivers", []):
        xs, ys = [p[0] for p in area["boundary"]], [p[1] for p in area["boundary"]]
        count = (_grid_axis_count(min(xs), max(xs), area["spacing_m"])
                 * _grid_axis_count(min(ys), max(ys), area["spacing_m"]))
        cells, largest = cells + count, max(largest, count)
    sources, receivers = len(request["sources"]), len(request.get("receivers", []))
    order = request["settings"].get("max_reflect_order", 0)
    request_bytes = len(json.dumps(request, allow_nan=False, separators=(",", ":")).encode("utf-8"))
    positions = [path_position_count(source) for source in request["sources"] if source["kind"] == "path"]
    pairs = (sources - len(positions) + sum(positions)) * (receivers + cells)
    work = pairs * (order + 1)
    violations = []
    for label, value, limit in (
            ("sources", sources, limits.get("max_sources")),
            ("path positions", sum(positions), limits.get("max_path_positions")),
            ("receiver areas", len(request.get("area_receivers", [])), limits.get("max_receiver_areas")),
            ("grid cells in one receiver area", largest, limits.get("max_grid_candidates")),
            ("request bytes", request_bytes, transport.get("max_request_bytes"))):
        if type(limit) is int and value > limit:
            violations.append(f"{label}: {value:,} exceeds the engine limit of {limit:,}")
    return {"source_count": sources, "path_positions_upper_bound": sum(positions), "receiver_count": receivers,
            "area_receiver_count": len(request.get("area_receivers", [])), "area_grid_cells_upper_bound": cells,
            "building_count": len(request.get("buildings", [])),
            "barrier_count": len(request.get("barriers", [])) + len(request.get("reflectors", [])),
            "max_reflect_order": order, "request_bytes": request_bytes,
            "source_receiver_pairs_upper_bound": pairs, "work_units": work,
            "confirm_above_work_units": confirm_above, "needs_confirm": work > confirm_above,
            "limit_violations": violations}


def prepare(store, variant, capabilities, args):
    from ..api_model import prepare_calculation
    snapshot = prepare_calculation(store, variant["variant_id"], capabilities)
    request = snapshot["request"]
    size = size_report(request, capabilities, args.confirm_above)
    if size["limit_violations"]:
        raise ModelError("The model exceeds the engine's advertised limits: " + "; ".join(size["limit_violations"]) + ".")
    strategy = request["settings"].get("pruning_strategy")
    if strategy is not None and not args.allow_pruning:
        raise ModelError(f"The model's calculation settings switch pruning on ({strategy}). Pruned results are "
                         "approximate and can differ between runs. Switch pruning off in the model, or pass "
                         "--allow-pruning to accept it.")
    return snapshot, size


def identity(snapshot):
    return {"variant_id": snapshot["variant_id"], "variant_name": snapshot["variant_name"],
            "request_sha256": snapshot["request_sha256"], "input_sha256": snapshot["input_sha256"],
            "model_revision": snapshot["model_revision"],
            "pruning_strategy": snapshot["request"]["settings"].get("pruning_strategy")}


def require_confirmation(size, args):
    if size["needs_confirm"] and not args.confirm:
        raise Failure(EXIT_CONFIRM, "ConfirmationRequired",
                      f"This calculation is large ({size['work_units']:,} work units, above "
                      f"{size['confirm_above_work_units']:,}). Review the size report and repeat with --confirm.",
                      size=size)


# ------------------------------------------------------------------------ jobs

def job_summary(job):
    progress = job["progress"]
    return {"id": job["id"], "state": job["state"], "percent": progress["percent"], "phase": progress["phase"],
            "path_counts": progress.get("path_counts"), "error": job.get("error")}


def write_job_file(path, document):
    path = Path(path)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(document, allow_nan=False), encoding="utf-8")
    os.replace(temporary, path)


def read_job_file(path):
    try:
        document = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ModelError(f"Could not read the job file: {error}") from error
    if not isinstance(document, dict) or document.get("format") != JOB_FORMAT:
        raise ModelError("This is not an Acalc headless job file.")
    return document


def default_job_file(model):
    model = Path(model)
    return model.with_name(f"{model.stem}.job-{uuid.uuid4().hex[:8]}.json")


def progress_printer(args):
    if not args.progress:
        return None
    last = [None]

    def emit(job):
        line = job_summary(job)
        if line != last[0]:
            last[0] = line
            print(json.dumps(line, allow_nan=False), file=sys.stderr, flush=True)
    return emit


def wait_for(client, document, args, job_file=None):
    """Wait within --wait-seconds; cancel at the engine if interrupted."""
    from . import engine
    deadline = None if args.wait_seconds is None else time.monotonic() + args.wait_seconds
    request = document["snapshot"]["request"]

    def interrupted(*_):
        raise _Interrupted()
    previous = {number: signal.signal(number, interrupted) for number in (signal.SIGINT, signal.SIGTERM)}
    try:
        try:
            document["job"] = engine.wait(client, document["job"], request, deadline=deadline,
                                          on_progress=progress_printer(args))
        except _Interrupted:
            for number in previous:
                signal.signal(number, signal.SIG_IGN)
            document["job"] = engine.cancel(client, document["job"])
            document["job"] = engine.wait(client, document["job"], request, deadline=time.monotonic() + 30)
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)
        if job_file:
            write_job_file(job_file, document)
    return document["job"]


def completed_snapshot(store, document):
    """Check a pending job against the upgraded model before fetching results."""
    submitted = document["snapshot"]
    version = submitted["provenance"]["project"]["schema_version"]
    if not 13 <= version < SCHEMA_VERSION:
        return submitted

    # A schema migration changes both revision checks. Rebuild from the saved
    # variant using the submitting engine's profile. The normal commit checks
    # still protect against edits during download and raster preparation.
    from ..api_model import prepare_calculation
    current = prepare_calculation(store, submitted["variant_id"], submitted["capabilities"])
    digest = current["request_sha256"]
    if (current["project_id"] != submitted["project_id"]
            or current["project_id"] != submitted["provenance"]["project"]["project_id"]
            or current["variant_id"] != document["identity"]["variant_id"]
            or current["request"] != submitted["request"]
            or any(record["request_sha256"] != digest for record in
                   (submitted, document["identity"], document["backend"]))):
        raise ModelError("The upgraded model differs from the submitted calculation. "
                         "Previous results were preserved. Run again for the current model.")
    current["started_at"] = submitted["started_at"]
    current["submitted_identity"] = dict(document["identity"], schema_version=version,
                                         project_modified_at=submitted["project_modified_at"])
    return current


def finish(client, store, document, job_file):
    """Turn a terminal or still-running job into the command's outcome."""
    from . import engine
    job = document["job"]
    if job["state"] == "completed":
        snapshot = completed_snapshot(store, document)
        summary = engine.fetch_and_save(client, store, snapshot, document["backend"], job)
        if job_file:
            Path(job_file).unlink(missing_ok=True)
        return {**identity(snapshot), "state": "completed", "saved": True, "run": summary, "job": job_summary(job)}
    if job["state"] in ("failed", "cancelled"):
        if job_file:
            Path(job_file).unlink(missing_ok=True)
        from ..api_diagnostics import named_diagnostic
        message = (named_diagnostic(engine.failure_text(job), document["snapshot"]) if job["state"] == "failed"
                   else "The calculation was cancelled. Previous saved results are unchanged.")
        raise Failure(EXIT_CALCULATION, "CalculationFailed" if job["state"] == "failed" else "CalculationCancelled",
                      message, state=job["state"], job=job_summary(job))
    raise Failure(EXIT_CALCULATION, "CalculationNotFinished",
                  "The calculation is still running. Use wait, fetch or cancel with the job file.",
                  state=job["state"], job=job_summary(job), job_file=str(job_file) if job_file else None)


def start_job(args):
    """Prepare, check size, submit once; returns (client, store, document)."""
    from . import engine
    store = open_model(args)
    variant = pick_variant(store, args.variant)
    client, profile, capabilities = live_profile(args)
    snapshot, size = prepare(store, variant, capabilities, args)
    require_confirmation(size, args)
    backend = engine.backend_identity(client, profile, capabilities, snapshot["request_sha256"])
    job = engine.submit(client, profile, snapshot["request"])
    document = {"format": JOB_FORMAT, "model": str(Path(args.model).resolve()), "base_url": client.base_url,
                "engine_name": profile["name"], "identity": identity(snapshot), "size": size,
                "job": job, "snapshot": snapshot, "backend": backend}
    return client, store, document


# -------------------------------------------------------------------- commands

def cmd_info(args):
    store = open_model(args)
    metadata = store.metadata()
    with store.connection(readonly=True) as db:
        counts = {}
        for layer in store.layers():
            try:
                counts[layer["layer_id"]] = db.execute(f'SELECT COUNT(*) FROM "{layer["table_name"]}"').fetchone()[0]
            except sqlite3.Error:
                counts[layer["layer_id"]] = None
    calculation = store.calculation()
    return {"model": {"path": str(Path(args.model).resolve()), "name": metadata["name"],
                      "project_id": metadata["project_id"], "schema_version": metadata["schema_version"],
                      "author": metadata.get("author"), "description": metadata.get("description"),
                      "crs_authid": metadata.get("crs_authid"), "modified_at": metadata.get("modified_at")},
            "layers": [{"layer_id": layer["layer_id"], "name": layer["name"], "feature_type": layer["feature_type"],
                        "object_count": counts[layer["layer_id"]]} for layer in store.layers()],
            "variants": [{"variant_id": v["variant_id"], "name": v["name"],
                          "layer_ids": v["definition"].get("layer_ids", [])} for v in store.variants()],
            "spectra": [{"spectrum_id": s["spectrum_id"], "name": s["name"], "kind": s["spectrum"].get("kind")}
                        for s in store.spectra()],
            "calculation": {"engine": calculation["engine"], "settings": calculation["settings"]},
            "runs": [run_record(run) for run in store.calculation_runs()]}


def cmd_engines(args):
    from . import engine
    client = make_client(args)
    found = engine.discover(client)
    if args.save_capabilities:
        profile = engine.select(found["engines"], args.engine)
        Path(args.save_capabilities).write_text(json.dumps(
            {"source": f"{client.base_url} engine {profile['name']}", "capabilities": profile["capabilities"]},
            indent=1, sort_keys=True, allow_nan=False), encoding="utf-8")
    health = found["health"]
    return {"base_url": client.base_url, "key_sent": client.has_key,
            "health": {key: health.get(key) for key in ("status", "service", "version", "edition", "key_required", "role")},
            "engines": [engine.profile_summary(profile) for profile in found["engines"]],
            "saved_capabilities": args.save_capabilities}


def cmd_validate(args):
    store = open_model(args)
    variant = pick_variant(store, args.variant)
    capabilities, source = offline_capabilities(args)
    snapshot, size = prepare(store, variant, capabilities, args)
    return {"valid": True, "network_used": False, "validation_scope": "local request build; the engine may still reject it",
            "capabilities_source": source, **identity(snapshot), "size": size}


def cmd_request(args):
    store = open_model(args)
    variant = pick_variant(store, args.variant)
    if args.online:
        _, _, capabilities = live_profile(args)
        source = "live engine"
    else:
        capabilities, source = offline_capabilities(args)
    snapshot, size = prepare(store, variant, capabilities, args)
    output = {"capabilities_source": source, **identity(snapshot), "size": size}
    if args.output:
        # The exact bytes that are hashed and would be sent.
        Path(args.output).write_text(json.dumps(snapshot["request"], allow_nan=False, separators=(",", ":")),
                                     encoding="utf-8")
        output["request_file"] = str(args.output)
    else:
        output["request"] = snapshot["request"]
    return output


def cmd_submit(args):
    client, _, document = start_job(args)
    job_file = Path(args.job_file) if args.job_file else default_job_file(args.model)
    write_job_file(job_file, document)
    return {"submitted": True, "job_file": str(job_file), "engine": document["engine_name"],
            "base_url": document["base_url"], **document["identity"], "size": document["size"],
            "job": job_summary(document["job"])}


def cmd_run(args):
    client, store, document = start_job(args)
    job_file = Path(args.job_file) if args.job_file else default_job_file(args.model)
    write_job_file(job_file, document)
    wait_for(client, document, args, job_file)
    outcome = finish(client, store, document, job_file)
    return {"engine": document["engine_name"], "base_url": document["base_url"],
            "size": document["size"], **outcome}


def _job_context(args):
    document = read_job_file(args.job_file)
    return document, make_client(args, document["base_url"])


def cmd_status(args):
    from . import engine
    document, client = _job_context(args)
    document["job"] = engine.poll(client, document["job"], document["snapshot"]["request"])
    write_job_file(args.job_file, document)
    return {"job_file": str(args.job_file), **document["identity"], "job": job_summary(document["job"])}


def cmd_wait(args):
    document, client = _job_context(args)
    wait_for(client, document, args, args.job_file)
    return finish(client, open_store(document["model"]), document, args.job_file)


def cmd_fetch(args):
    from . import engine
    document, client = _job_context(args)
    document["job"] = engine.poll(client, document["job"], document["snapshot"]["request"])
    write_job_file(args.job_file, document)
    return finish(client, open_store(document["model"]), document, args.job_file)


def cmd_cancel(args):
    from . import engine
    document, client = _job_context(args)
    job = document["job"]
    if job["state"] in ("queued", "running"):
        job = engine.cancel(client, job)
        job = engine.wait(client, job, deadline=time.monotonic() + 30)
    document["job"] = job
    if job["state"] in ("queued", "running"):
        write_job_file(args.job_file, document)
    else:
        Path(args.job_file).unlink(missing_ok=True)
    return {**document["identity"], "cancelled": job["state"] == "cancelled", "job": job_summary(job)}


def cmd_results(args):
    from ..api_model import saved_path_positions
    store = open_model(args)
    variant = pick_variant(store, args.variant)
    run = store.latest_calculation_run(variant["variant_id"])
    if run is None:
        raise ModelError(f"Variant “{variant['name']}” has no saved calculation.")
    layers = {layer["layer_id"]: layer["name"] for layer in [*store.layers(), *store.layers(archived=True)]}
    receivers = []
    for row in store.receiver_results(variant["variant_id"], run_id=run["run_id"]):
        metadata = row["metadata"]
        item = {"object_id": row["object_id"], "name": row["receiver_name"], "layer_id": row["layer_id"],
                "layer_name": layers.get(row["layer_id"]), "position": metadata.get("position"),
                "a_weighted_db": row["broadband_a_db"], "z_weighted_db": row["broadband_z_db"],
                "octave_db": row["octave_levels"], "state": metadata.get("state"),
                "band_states": metadata.get("band_states")}
        positions = saved_path_positions(metadata)
        if positions:
            item["path_positions"] = positions
        if args.contributions:
            item["sources"] = metadata.get("sources")
        receivers.append(item)
    return {"run": run_record(run), "octave_frequencies_hz": [63, 125, 250, 500, 1000, 2000, 4000, 8000],
            "unit": "dB re 20 uPa", "receivers": receivers,
            "area_rasters": run["metadata"].get("area_rasters", [])}


# ---------------------------------------------------------------------- parser

def build_parser():
    parser = _Parser(prog="python3 -m acalc.headless",
                     description="Inspect Acalc models and run calculations without QGIS. Output is JSON.")
    commands = parser.add_subparsers(dest="command", required=True, parser_class=_Parser)

    def add(name, function, text):
        sub = commands.add_parser(name, help=text, description=text)
        sub.set_defaults(function=function)
        return sub

    def model(sub, variant=True):
        sub.add_argument("model", help="Path to the model GeoPackage (.gpkg).")
        sub.add_argument("--upgrade", action="store_true", help="Upgrade a model saved with an older schema, "
                         "keeping the original beside it. Without this, an older model is refused.")
        if variant:
            sub.add_argument("--variant", help="Variant name or ID. Optional when the model has one variant.")

    def engine(sub, choose=True):
        sub.add_argument("--engine-url", help="Engine base URL. Default: $ACALC_ENGINE_URL or " + LOCAL_BASE_URL + ".")
        sub.add_argument("--key-file", help="File holding the client key. Default: $ACALC_ENGINE_KEY_FILE; "
                         "otherwise $ACALC_ENGINE_KEY. There is no key argument.")
        sub.add_argument("--timeout", type=float, default=15.0, help="Seconds per request (default 15).")
        if choose:
            sub.add_argument("--engine", help="Engine name from the engines command. Required when several are usable.")

    def checks(sub):
        sub.add_argument("--allow-pruning", action="store_true", help="Accept a model whose settings switch pruning on.")
        sub.add_argument("--confirm-above", type=int, default=DEFAULT_CONFIRM_ABOVE, metavar="WORK_UNITS",
                         help=f"Size above which --confirm is required (default {DEFAULT_CONFIRM_ABOVE:,}).")

    def offline(sub):
        sub.add_argument("--capabilities", help="Capabilities JSON saved by “engines --save-capabilities”. "
                         "Default: the bundled engine-iso reference.")

    def waiting(sub):
        sub.add_argument("--wait-seconds", type=float, help="Stop waiting after this long, leaving the job running.")
        sub.add_argument("--progress", action="store_true", help="Print progress as JSON lines on standard error.")

    sub = add("info", cmd_info, "Describe a model: layers, variants, spectra, settings and saved runs.")
    model(sub, variant=False)

    sub = add("engines", cmd_engines, "Discover the engines a calculation server offers.")
    engine(sub)
    sub.add_argument("--save-capabilities", metavar="FILE", help="Write the chosen engine's capabilities for offline validation.")

    sub = add("validate", cmd_validate, "Dry run: build and check the calculation request without network access.")
    model(sub)
    offline(sub)
    checks(sub)

    sub = add("request", cmd_request, "Build the calculation request and report its SHA-256.")
    model(sub)
    offline(sub)
    checks(sub)
    engine(sub)
    sub.add_argument("--online", action="store_true", help="Use the live engine's capabilities instead of a file.")
    sub.add_argument("--output", metavar="FILE", help="Write the request JSON to a file instead of the output document.")

    for name, function, text in (
            ("run", cmd_run, "Submit a calculation, wait for it and save its results in the model."),
            ("submit", cmd_submit, "Submit a calculation and return at once, leaving a job file.")):
        sub = add(name, function, text)
        model(sub)
        engine(sub)
        checks(sub)
        sub.add_argument("--confirm", action="store_true", help="Proceed with a calculation above the size threshold.")
        sub.add_argument("--job-file", help="Where to keep the job file. Default: beside the model.")
        if name == "run":
            waiting(sub)

    for name, function, text in (
            ("status", cmd_status, "Report a submitted job's state."),
            ("wait", cmd_wait, "Wait for a submitted job and save its results in the model."),
            ("fetch", cmd_fetch, "Save a completed job's results in the model."),
            ("cancel", cmd_cancel, "Cancel a submitted job at the engine.")):
        sub = add(name, function, text)
        sub.add_argument("job_file", help="Job file written by submit or run.")
        engine(sub, choose=False)
        if name == "wait":
            waiting(sub)

    sub = add("results", cmd_results, "Read the saved receiver results of a variant.")
    model(sub)
    sub.add_argument("--contributions", action="store_true", help="Include each source's contribution at every receiver.")
    return parser


def _clean(value):
    """JSON has no NaN or infinity; report them as null rather than fail."""
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {str(key): _clean(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clean(item) for item in value]
    return value


def main(argv=None):
    warnings.filterwarnings("ignore", category=FutureWarning, module="osgeo")
    args, command, code = None, None, EXIT_OK
    try:
        args = build_parser().parse_args(argv)
        command = args.command
        output = {"ok": True, "output_version": OUTPUT_VERSION, "command": command, **args.function(args)}
    except Failure as failure:
        code = failure.code
        output = {"ok": False, "output_version": OUTPUT_VERSION, "command": command,
                  "error": {"type": failure.kind, "message": str(failure)}, **failure.details}
    except ApiError as error:
        code = EXIT_ENGINE
        output = {"ok": False, "output_version": OUTPUT_VERSION, "command": command,
                  "error": {"type": "ApiError", "message": str(error), "status": error.status, "code": error.code,
                            "transient": error.transient}}
    except ModelError as error:
        code = EXIT_MODEL
        output = {"ok": False, "output_version": OUTPUT_VERSION, "command": command,
                  "error": {"type": "ModelError", "message": str(error)}}
    except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, RuntimeError) as error:
        code = EXIT_INTERNAL
        output = {"ok": False, "output_version": OUTPUT_VERSION, "command": command,
                  "error": {"type": type(error).__name__, "message": str(error)}}
    if hasattr(args, "upgraded"):  # Also when the command then failed.
        output["model_upgrade"] = args.upgraded
    print(json.dumps(_clean(output), indent=None if os.environ.get("ACALC_COMPACT_JSON") else 1, default=str))
    return code
