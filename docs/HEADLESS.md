# Acalc headless command-line tool

`python3 -m acalc.headless` inspects an Acalc model (a `.gpkg` file) and runs
calculations on it without QGIS. It is meant for scripts and AI agents: every
command prints one JSON document and returns a documented exit code.

This is the first phase. It reads models, validates them, builds the engine
request, submits it, follows the job, and saves the results in the model.
Creating and changing model objects from the command line, working copies,
diff and undo are not in this phase.

## Requirements

- Python 3 (developed and tested with Python 3.14).
- GDAL's Python bindings (`osgeo`), which bring NumPy with them. On
  Debian/Ubuntu: `apt install python3-gdal`. This is the only dependency.
- No QGIS and no PyQt. A test proves the package imports and runs with both
  blocked.
- For calculations, a running Acalc Engine service. See
  [Install and run Acalc](../README.md#install-and-run-acalc).

Run it from the repository root (or with the repository root on `PYTHONPATH`):

```bash
python3 -m acalc.headless info path/to/model.gpkg
```

The plugin ZIP does not contain the tool; use a checkout of this repository.

## Output contract

- Standard output is exactly one JSON object. It always has `ok` (boolean),
  `output_version` (currently `1`) and `command`.
- On failure, `ok` is `false` and `error` holds `type` and `message`. The
  message is the same text the plugin would show.
- Standard error carries progress lines only when `--progress` is given.
- Set `ACALC_COMPACT_JSON=1` for single-line output.
- New fields may be added within an `output_version`. Existing fields are not
  renamed or removed without raising it.

| Exit code | Meaning | `error.type` |
| --- | --- | --- |
| 0 | Success | |
| 1 | Unexpected failure in the tool or file system | Python exception name |
| 2 | Wrong command line | `UsageError` |
| 3 | The model, its settings or the chosen engine cannot be used | `ModelError` |
| 4 | The engine could not be reached or rejected the request | `ApiError` (with `status`, `code`, `transient`) |
| 5 | The calculation is above the size threshold and `--confirm` was not given | `ConfirmationRequired` |
| 6 | The calculation failed, was cancelled, or is not finished | `CalculationFailed`, `CalculationCancelled`, `CalculationNotFinished` |

## Engine connection

| Setting | Source | Default |
| --- | --- | --- |
| Engine URL | `--engine-url`, else `ACALC_ENGINE_URL` | `http://127.0.0.1:8343` |
| Client key | `--key-file FILE`, else `ACALC_ENGINE_KEY_FILE`, else `ACALC_ENGINE_KEY` | none |
| Engine name | `--engine NAME` | the only usable engine |

- A keyless local engine needs no settings beyond its URL.
- The key is read from a file or the environment only. There is no key
  argument, and option abbreviations are disabled so `--key` is rejected.
- The key is never sent to `/healthz`, never written to output, job files or
  the model, and is removed from any engine response that echoes it.
- Discovery calls `/healthz`, then `/v1/engines`, then each engine's own
  capability link. There is no default engine: when a server offers several
  usable engines, `--engine` is required. Services older than `/v1/engines`
  are reached through their unprefixed routes.
- Links returned by the server must stay on the configured host and port.
  Redirects are not followed.

## Commands

| Command | Network | Changes the model | Purpose |
| --- | --- | --- | --- |
| `info MODEL` | no | no | Layers with object counts, variants, spectra, calculation settings, saved runs. |
| `engines` | yes | no | Server health and the engines it offers, with limits and features. `--save-capabilities FILE` stores one engine's capabilities. |
| `validate MODEL` | no | no | Dry run: build the request and check sizes. |
| `request MODEL` | only with `--online` | no | The request JSON and its SHA-256. `--output FILE` writes the exact bytes that are hashed. |
| `run MODEL` | yes | yes | Submit, wait, save results. |
| `submit MODEL` | yes | no | Submit and return at once with a job file. |
| `status JOB_FILE` | yes | no | Current state and progress. |
| `wait JOB_FILE` | yes | yes | Wait for a submitted job and save its results. |
| `fetch JOB_FILE` | yes | yes | Save the results of a job that has completed. |
| `cancel JOB_FILE` | yes | no | Cancel the job at the engine. |
| `results MODEL` | no | no | Saved receiver levels of a variant. `path_positions` names each path source's governing position; `--contributions` adds each source's part. |

`--variant NAME_OR_ID` selects the variant; it may be omitted when the model
has exactly one.

A model saved with an older schema is refused with exit code 3 and left unchanged
unless you pass `--upgrade` to a command that takes a model path, such as
`info MODEL --upgrade`. The original is saved beside it as
`<name>.schema-<version>.gpkg`. A portable working model gets a backup folder
containing `model.schema-<version>/model.gpkg`, the project bindings and rasters.
The model is upgraded under its own name. The output's `model_upgrade` object gives the new
`schema_version` and the path of the `original_model`.

### Validation without a network

`validate` runs the same request builder as a real submission and never opens
a connection. It needs to know what the engine supports:

- by default it uses a bundled copy of the capabilities of an engine-iso 0.1.5
  development build with path sources, and
  says so in `capabilities_source`;
- `--capabilities FILE` uses a file saved by `engines --save-capabilities`,
  which is the accurate choice for a different engine version.

A valid dry run means the request can be built. The engine performs its own
checks on submission and may still reject it.

### Size checks

`validate`, `request`, `run` and `submit` report a `size` object:

- `source_count`, `receiver_count`, `area_receiver_count`,
  `area_grid_cells_upper_bound` (bounding-box cells of the receiver areas),
  `max_reflect_order`, `request_bytes`;
- `path_positions_upper_bound`: the count across all paths, counting a spacing
  step within 1e-6 m of a vertex once at that vertex;
- `source_receiver_pairs_upper_bound` = sources × (point receivers + grid cells),
  with each path source counted once per position;
- `work_units` = pairs × (reflection order + 1). This is a rough ordering of
  cost, not a time estimate.

A model above the engine's advertised `profile_limits` (`max_sources`,
`max_path_positions`, `max_receiver_areas`, `max_grid_candidates`) or `transport.max_request_bytes`
is refused with exit code 3. A model above `--confirm-above` work units
(default 250,000) is refused with exit code 5 unless `--confirm` is given;
nothing is submitted in either case.

### Pruning

Pruned calculations are approximate and can differ between runs. The tool
refuses a model whose settings switch pruning on unless `--allow-pruning` is
given. Unpruned runs of the same request give the same levels.

### Jobs

`run` is `submit` followed by `wait`. Both keep a job file beside the model
(`<model>.job-<id>.json`, or `--job-file`) holding the request snapshot and
the job's links; it contains no credential. The file is removed when the job
ends and its results are saved, or when it fails or is cancelled.

- A submission is sent once and never retried. If the connection drops while
  submitting, the outcome is unknown and the error says so.
- Status requests retry transient failures (HTTP 429, 502, 503, 504, timeouts)
  up to three times.
- `--wait-seconds N` stops waiting after N seconds and exits with code 6 and
  `CalculationNotFinished`; the job keeps running and the job file remains.
- Interrupting `run` or `wait` (Ctrl+C, SIGTERM) cancels the job at the engine
  and exits with code 6.
- Results are saved only if the model's inputs are unchanged since the request
  was built. Otherwise the previous results are kept and the command fails.
- For a pending job from schemas 13–15, run `info MODEL --upgrade` if needed,
  then retry `wait JOB_FILE` or `fetch JOB_FILE`. The tool rebuilds the request
  using the original engine profile and checks the project, variant and exact
  request hash before saving. A mismatch leaves the job file and previous
  results intact. A recovered run records the upgraded model revision and keeps
  the submission's identifiers in `api_snapshot.submitted_identity`.
- Saving results replaces the variant's previous run, as in the plugin.
  Receiver-area rasters go to `<model>_results/<run_id>/`.

### What is recorded with a run

`results` and `info` report, for each saved run: `request_sha256` (SHA-256 of
the request bytes sent), `model_revision` (SHA-256 of the model input tables),
`input_sha256`, the engine name and version, and `engine_build_revision` as
advertised by the engine. Runs saved by the plugin before this tool existed
have no `request_sha256`.

## Agent usage guide

A reliable sequence for an agent working on a user's machine:

1. **Work on a copy.** Copy the `.gpkg` to a scratch location and use the copy.
   This phase has no undo, and `run` replaces the variant's saved results.
2. **Look first.** `info MODEL` gives variant names, layers and current
   settings. Use variant IDs, not names, in later commands if names could
   repeat.
3. **Check the engine.** `engines` shows whether the server is reachable,
   whether it needs a key, and which engine names are usable. If it reports
   that a key is required, ask the user to set `ACALC_ENGINE_KEY` or
   `ACALC_ENGINE_KEY_FILE`; never put a key on a command line.
4. **Dry run.** `validate MODEL --variant ID`. Read `error.message` on failure;
   it names the object and the problem. Read `size` on success.
5. **Decide on size.** If `needs_confirm` is true, tell the user the counts and
   get their agreement before adding `--confirm`.
6. **Calculate.** `run MODEL --variant ID --engine NAME`. For long runs use
   `submit`, then `status` or `wait --wait-seconds N` so that no single command
   outlives your tool timeout.
7. **Read results.** `results MODEL --variant ID`. Levels are dB re 20 µPa;
   `octave_db` follows `octave_frequencies_hz`. A `null` octave level means
   zero received energy.
8. **Report provenance.** Quote `request_sha256`, `engine_version` and
   `engine_build_revision` with any level you report.

Rules worth following:

- Branch on the exit code and `error.type`, not on message text.
- Exit code 4 with `transient: true` may be retried for read-only commands.
  Do not blindly repeat `run` or `submit` after a transient error: the first
  submission may have been accepted. Check the server before submitting again.
- Exit code 6 with `CalculationNotFinished` is not a failure; continue with
  the `job_file` it names.
- `stale: true` on a run means the model changed after it was calculated.
- Calculation results are not certified for regulatory use; pass on the
  `warnings` saved with a run.

## Module layout

| Module | Role |
| --- | --- |
| `acalc/headless/cli.py` | Commands, JSON output, exit codes. |
| `acalc/headless/engine.py` | Discovery and the job lifecycle. |
| `acalc/headless/http.py` | Blocking HTTP transport (standard library). |
| `acalc/api_protocol.py` | Protocol rules shared with the plugin's Qt client. |
| `acalc/api_model.py`, `acalc/storage.py` | Request building, result saving and the model store, shared with the plugin. |
