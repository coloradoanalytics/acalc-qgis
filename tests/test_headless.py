# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Colorado Analytics
"""The headless command-line tool: output contract, engine protocol and a real run."""

import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import platform
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from unittest.mock import patch

from acalc.headless import cli
from acalc.storage import ModelStore
from tests.test_api_runner import FakeCalculationAPI
from tests.test_model_upgrade import set_schema

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "examples" / "iso17543-3" / "T01.gpkg"
KEY = "test-key-0123456789"

BLOCK_QGIS = """
import sys
class Block:
    def find_spec(self, name, path=None, target=None):
        if name.split('.')[0] in ('qgis', 'PyQt5', 'PyQt6', 'PySide2', 'PySide6'):
            raise ImportError('blocked for the headless import test: ' + name)
sys.meta_path.insert(0, Block())
"""


def run_cli(*argv, env=None):
    """Run the tool in process; return (exit code, decoded output, raw stdout)."""
    stream = io.StringIO()
    values = {"ACALC_ENGINE_URL": "http://127.0.0.1:9", **(env or {})}
    cleared = {key: value for key, value in os.environ.items() if not key.startswith("ACALC_")}
    with patch.dict(os.environ, {**cleared, **values}, clear=True), contextlib.redirect_stdout(stream):
        code = cli.main([str(value) for value in argv])
    text = stream.getvalue()
    return code, json.loads(text), text


def named_engines(api, names=("iso",)):
    """Serve /v1/engines with per-engine links, as current services do."""
    def on_request(method, path, body):
        if method == "GET" and path == "/v1/engines":
            return 200, {"engines": [{"name": name, "state": "ready", "engine": "test_http", "version": "0.1.0",
                                      "links": {"capabilities": f"/v1/engines/{name}/capabilities",
                                                "calculations": f"/v1/engines/{name}/calculations"}}
                                     for name in names]}
        if path in ("/v1/capabilities", "/v1/calculations"):
            return 400, {"error": {"code": "engine_required", "message": "Choose an engine"}}
        for name in names:
            if method == "GET" and path == f"/v1/engines/{name}/capabilities":
                return 200, api.capabilities
            if method == "POST" and path == f"/v1/engines/{name}/calculations":
                return api.default_response("POST", "/v1/calculations", body)
        return None
    api.on_request = on_request
    api.capabilities["implementation"]["build_revision"] = "sha256:" + "ab" * 32
    return api


class HeadlessCase(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.model = Path(self.directory.name) / "model.gpkg"
        shutil.copy(EXAMPLE, self.model)
        ModelStore.open(self.model)  # The example may have an older schema.

    def job_files(self):
        return sorted(Path(self.directory.name).glob("*.job-*.json"))


class ImportTests(unittest.TestCase):
    def test_package_imports_and_runs_without_qgis_or_pyqt(self):
        with tempfile.TemporaryDirectory() as directory:
            model = Path(directory) / "model.gpkg"
            shutil.copy(EXAMPLE, model)
            ModelStore.open(model)
            script = BLOCK_QGIS + """
import json
import acalc.api_protocol, acalc.api_model, acalc.storage, acalc.area_results
import acalc.headless.cli, acalc.headless.engine, acalc.headless.http
code = acalc.headless.cli.main(["validate", sys.argv[1]])
loaded = sorted(name for name in sys.modules if name.split('.')[0] in ('qgis', 'PyQt5', 'PyQt6'))
print(json.dumps({"code": code, "loaded": loaded}), file=sys.stderr)
"""
            completed = subprocess.run([sys.executable, "-c", script, str(model)], cwd=ROOT,
                                       capture_output=True, text=True, timeout=120)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertEqual(json.loads(completed.stderr.strip().splitlines()[-1]), {"code": 0, "loaded": []})
            self.assertTrue(json.loads(completed.stdout)["valid"])

    def test_module_entry_point_prints_one_json_document(self):
        # Opening a model may upgrade it, so never open the committed example.
        with tempfile.TemporaryDirectory() as directory:
            model = Path(directory) / "model.gpkg"
            shutil.copy(EXAMPLE, model)
            ModelStore.open(model)
            completed = subprocess.run([sys.executable, "-m", "acalc.headless", "info", str(model)], cwd=ROOT,
                                       capture_output=True, text=True, timeout=120)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertEqual(json.loads(completed.stdout)["model"]["name"], "T01 · Reflecting ground")


class OfflineTests(HeadlessCase):
    def test_info_describes_layers_variants_and_settings(self):
        code, output, _ = run_cli("info", self.model)
        self.assertEqual((code, output["ok"], output["output_version"], output["command"]), (0, True, 1, "info"))
        self.assertEqual([variant["name"] for variant in output["variants"]], ["T01"])
        self.assertEqual({layer["feature_type"] for layer in output["layers"]} >= {"point_source", "point_receiver"}, True)
        self.assertTrue(all(type(layer["object_count"]) is int for layer in output["layers"]))
        self.assertIsNone(output["calculation"]["settings"]["pruning_strategy"])
        self.assertEqual(output["runs"], [])

    def test_an_older_model_is_upgraded_only_on_request(self):
        older = Path(self.directory.name) / "older.gpkg"
        original = older.with_name("older.schema-15.gpkg")
        shutil.copy(self.model, older)
        set_schema(older, 15)
        before = older.read_bytes()
        for command in ("info", "validate", "results"):
            code, output, _ = run_cli(command, older)
            self.assertEqual((code, output["error"]["type"]), (3, "ModelError"))
            self.assertIn("--upgrade", output["error"]["message"])
        self.assertEqual(older.read_bytes(), before)
        self.assertFalse(original.exists())
        # The upgrade is reported even when the command itself then fails.
        code, output, _ = run_cli("validate", older, "--upgrade", "--variant", "missing")
        self.assertEqual((code, output["model_upgrade"]), (3, dict(schema_version=16, original_model=str(original))))
        code, output, _ = run_cli("info", older, "--upgrade")
        self.assertEqual(code, 0, output)
        self.assertNotIn("model_upgrade", output)

    def test_validate_is_a_dry_run_without_network(self):
        with patch("urllib.request.OpenerDirector.open", side_effect=AssertionError("network used")), \
                patch("socket.create_connection", side_effect=AssertionError("network used")):
            code, output, _ = run_cli("validate", self.model)
        self.assertEqual(code, 0, output)
        self.assertIs(output["network_used"], False)
        self.assertIn("bundled reference", output["capabilities_source"])
        self.assertEqual(output["size"]["source_count"], 1)
        self.assertEqual(output["size"]["source_receiver_pairs_upper_bound"], 3)
        self.assertRegex(output["request_sha256"], "^[0-9a-f]{64}$")
        self.assertRegex(output["model_revision"], "^[0-9a-f]{64}$")

    def test_request_is_deterministic_and_hash_matches_the_written_bytes(self):
        target = Path(self.directory.name) / "request.json"
        code, first, _ = run_cli("request", self.model, "--output", target)
        self.assertEqual(code, 0, first)
        self.assertEqual(hashlib.sha256(target.read_bytes()).hexdigest(), first["request_sha256"])
        _, second, _ = run_cli("request", self.model)
        self.assertEqual(second["request_sha256"], first["request_sha256"])
        self.assertEqual(second["request"], json.loads(target.read_text()))
        self.assertNotIn("pruning_strategy", second["request"]["settings"])

    def test_model_errors_are_json_with_exit_code_3(self):
        code, output, _ = run_cli("validate", self.model, "--variant", "missing")
        self.assertEqual((code, output["ok"], output["error"]["type"]), (3, False, "ModelError"))
        self.assertIn("T01", output["error"]["message"])
        code, output, _ = run_cli("info", Path(self.directory.name) / "absent.gpkg")
        self.assertEqual((code, output["error"]["type"]), (3, "ModelError"))

    def test_usage_errors_are_json_with_exit_code_2_and_there_is_no_key_argument(self):
        code, output, _ = run_cli("run", self.model, "--key", KEY)
        self.assertEqual((code, output["ok"], output["error"]["type"]), (2, False, "UsageError"))
        code, output, _ = run_cli("unknown")
        self.assertEqual(code, 2)

    def test_pruning_is_refused_unless_explicitly_allowed(self):
        store = ModelStore.open(str(self.model))
        store.save_calculation(dict(store.calculation()["settings"], pruning_strategy="dba"))
        code, output, _ = run_cli("validate", self.model)
        self.assertEqual(code, 3)
        self.assertIn("--allow-pruning", output["error"]["message"])
        code, output, _ = run_cli("validate", self.model, "--allow-pruning")
        self.assertEqual((code, output["pruning_strategy"]), (0, "dba"))

    def test_engine_limits_reject_an_oversized_model(self):
        reference = json.loads(cli.REFERENCE.read_text())
        reference["capabilities"]["profile_limits"]["max_sources"] = 0
        capabilities = Path(self.directory.name) / "capabilities.json"
        capabilities.write_text(json.dumps(reference))
        code, output, _ = run_cli("validate", self.model, "--capabilities", capabilities)
        self.assertEqual(code, 3)
        self.assertIn("sources: 1 exceeds the engine limit of 0", output["error"]["message"])

    def test_results_without_a_run_is_a_model_error(self):
        code, output, _ = run_cli("results", self.model)
        self.assertEqual(code, 3)
        self.assertIn("no saved calculation", output["error"]["message"])


class FakeEngineTests(HeadlessCase):
    def submit_older_model(self, api):
        set_schema(self.model, 15)
        validate = ModelStore.validate_definition
        with patch("acalc.storage.SCHEMA_VERSION", 15), patch("acalc.api_model.SCHEMA_VERSION", 15), \
                patch.object(ModelStore, "validate_definition", staticmethod(
                    lambda value, ids, version=15, terrain=None: validate(value, ids, version, terrain))):
            code, submitted, _ = run_cli("submit", self.model, env={"ACALC_ENGINE_URL": api.url})
        self.assertEqual(code, 0, submitted)
        return submitted

    def test_fetch_after_upgrade_verifies_request_and_keeps_submission_identity(self):
        with named_engines(FakeCalculationAPI()) as api:
            submitted = self.submit_older_model(api)
            job = Path(submitted["job_file"])
            original = cli.read_job_file(job)["snapshot"]
            code, output, _ = run_cli("fetch", job)
            self.assertEqual(code, 3, output)
            self.assertIn("--upgrade", output["error"]["message"])
            self.assertTrue(job.exists())
            self.assertEqual(run_cli("info", self.model, "--upgrade")[0], 0)
            # An identical request alone cannot authorize a different project
            # or variant. Keep the actual pending job unchanged for the retry.
            store = ModelStore.open(self.model)
            for section, key in (("snapshot", "project_id"), ("identity", "variant_id"),
                                 ("backend", "request_sha256")):
                mismatched = cli.read_job_file(job)
                mismatched[section][key] = "different"
                with self.subTest(key=key), self.assertRaisesRegex(cli.ModelError, "differs from the submitted"):
                    cli.completed_snapshot(store, mismatched)
            code, fetched, _ = run_cli("fetch", job)
            self.assertEqual(code, 0, fetched)
            self.assertFalse(job.exists())
            self.assertEqual(sum(method == "POST" for method, _, _ in api.requests), 1)
        run, = ModelStore.open(self.model).calculation_runs()
        self.assertFalse(run["stale"])
        saved = run["metadata"]["api_snapshot"]
        self.assertEqual(saved["started_at"], original["started_at"])
        self.assertEqual(saved["submitted_identity"]["model_revision"], submitted["model_revision"])
        self.assertEqual(fetched["request_sha256"], submitted["request_sha256"])
        self.assertEqual(fetched["model_revision"], saved["model_revision"])
        self.assertNotEqual(fetched["model_revision"], submitted["model_revision"])

    def test_wait_after_upgrade_rejects_changed_inputs_and_keeps_saved_run(self):
        with named_engines(FakeCalculationAPI()) as api:
            submitted = self.submit_older_model(api)
            store = ModelStore.open(self.model)
            store.save_calculation(dict(store.calculation()["settings"], temperature_c=17.5))
            code, previous, _ = run_cli("run", self.model, env={"ACALC_ENGINE_URL": api.url})
            self.assertEqual(code, 0, previous)
            code, output, _ = run_cli("wait", submitted["job_file"])
            self.assertEqual(code, 3, output)
            self.assertIn("differs from the submitted", output["error"]["message"])
            self.assertTrue(Path(submitted["job_file"]).exists())
            self.assertEqual(store.calculation_runs()[0]["run_id"], previous["run"]["run_id"])

    def test_run_follows_engine_links_and_records_identity(self):
        with named_engines(FakeCalculationAPI()) as api:
            code, output, _ = run_cli("run", self.model, env={"ACALC_ENGINE_URL": api.url})
            self.assertEqual(code, 0, output)
            paths = [(method, path) for method, path, _ in api.requests]
        self.assertEqual(paths[:3], [("GET", "/healthz"), ("GET", "/v1/engines"), ("GET", "/v1/engines/iso/capabilities")])
        self.assertEqual([path for method, path in paths if method == "POST"], ["/v1/engines/iso/calculations"])
        self.assertNotIn(("GET", "/v1/capabilities"), paths)
        self.assertEqual((output["state"], output["saved"], output["engine"]), ("completed", True, "iso"))
        self.assertEqual(self.job_files(), [])
        store = ModelStore.open(str(self.model))
        run = store.calculation_runs()[0]
        backend = run["metadata"]["backend"]
        self.assertEqual(backend["request_sha256"], output["request_sha256"])
        self.assertEqual(run["metadata"]["api_snapshot"]["model_revision"], output["model_revision"])
        self.assertEqual(backend["build_revision"], "sha256:" + "ab" * 32)
        self.assertEqual(backend["client"], "acalc-headless")
        posted = next(body for method, _, body in api.requests if method == "POST")
        self.assertEqual(hashlib.sha256(json.dumps(posted, separators=(",", ":")).encode()).hexdigest(),
                         output["request_sha256"])
        code, results, _ = run_cli("results", self.model, "--contributions")
        self.assertEqual(code, 0, results)
        self.assertEqual(len(results["receivers"]), 3)
        self.assertEqual(results["receivers"][0]["octave_db"], [20] * 8)
        self.assertEqual(results["run"]["request_sha256"], output["request_sha256"])
        self.assertEqual(results["run"]["engine_build_revision"], "sha256:" + "ab" * 32)
        self.assertEqual(len(results["receivers"][0]["sources"]), 1)

    def test_several_engines_need_an_explicit_choice(self):
        with named_engines(FakeCalculationAPI(), ("iso", "other")) as api:
            code, output, _ = run_cli("run", self.model, env={"ACALC_ENGINE_URL": api.url})
            self.assertEqual(code, 3)
            self.assertIn("--engine: iso, other", output["error"]["message"])
            self.assertFalse(any(method == "POST" for method, _, _ in api.requests))
            code, output, _ = run_cli("run", self.model, "--engine", "other", env={"ACALC_ENGINE_URL": api.url})
            self.assertEqual(code, 0, output)
            self.assertIn(("POST", "/v1/engines/other/calculations"), [(m, p) for m, p, _ in api.requests])
            code, output, _ = run_cli("engines", "--engine", "absent", "--save-capabilities",
                                      Path(self.directory.name) / "c.json", env={"ACALC_ENGINE_URL": api.url})
            self.assertEqual(code, 3)

    def test_older_single_engine_service_uses_its_unprefixed_routes(self):
        with FakeCalculationAPI() as api:
            code, output, _ = run_cli("run", self.model, env={"ACALC_ENGINE_URL": api.url})
            self.assertEqual(code, 0, output)
            self.assertIn(("POST", "/v1/calculations"), [(m, p) for m, p, _ in api.requests])

    def test_engines_lists_profiles_and_saves_capabilities_for_offline_validation(self):
        target = Path(self.directory.name) / "capabilities.json"
        with named_engines(FakeCalculationAPI()) as api:
            code, output, _ = run_cli("engines", "--save-capabilities", target, env={"ACALC_ENGINE_URL": api.url})
        self.assertEqual(code, 0, output)
        self.assertEqual([(engine["name"], engine["usable"]) for engine in output["engines"]], [("iso", True)])
        self.assertIs(output["key_sent"], False)
        code, output, _ = run_cli("validate", self.model, "--capabilities", target)
        self.assertEqual((code, output["capabilities_source"]), (0, str(target)))

    def test_key_comes_only_from_environment_or_file_and_never_reaches_output(self):
        key_file = Path(self.directory.name) / "key"
        key_file.write_text(KEY + "\n")
        with named_engines(FakeCalculationAPI()) as api:
            api.client_key = KEY
            code, output, _ = run_cli("run", self.model, env={"ACALC_ENGINE_URL": api.url})
            self.assertEqual(code, 3)
            self.assertIn("ACALC_ENGINE_KEY", output["error"]["message"])
            self.assertEqual([path for _, path, _ in api.requests], ["/healthz"])
            code, output, _ = run_cli("run", self.model, env={"ACALC_ENGINE_URL": api.url, "ACALC_ENGINE_KEY": "wrong-key"})
            self.assertEqual((code, output["error"]["status"]), (4, 401))
            code, output, text = run_cli("submit", self.model, env={"ACALC_ENGINE_URL": api.url, "ACALC_ENGINE_KEY": KEY})
            self.assertEqual(code, 0, output)
            self.assertNotIn(KEY, text)
            self.assertNotIn(KEY, Path(output["job_file"]).read_text())
            code, output, text = run_cli("wait", output["job_file"], "--key-file", key_file)
            self.assertEqual(code, 0, output)
            self.assertNotIn(KEY, text)
            health = [headers for (_, path, _), headers in zip(api.requests, api.request_headers) if path == "/healthz"]
            self.assertTrue(health and all("Authorization" not in headers for headers in health))
        with ModelStore.open(str(self.model)).connection(readonly=True) as db:
            stored = " ".join(str(value) for row in db.execute("SELECT * FROM acalc_calculation_runs") for value in tuple(row))
        self.assertNotIn(KEY, stored)

    def test_large_calculation_needs_confirm_before_any_submission(self):
        with named_engines(FakeCalculationAPI()) as api:
            env = {"ACALC_ENGINE_URL": api.url}
            code, output, _ = run_cli("run", self.model, "--confirm-above", 2, env=env)
            self.assertEqual((code, output["error"]["type"]), (5, "ConfirmationRequired"))
            self.assertTrue(output["size"]["needs_confirm"])
            self.assertFalse(any(method == "POST" for method, _, _ in api.requests))
            code, output, _ = run_cli("run", self.model, "--confirm-above", 2, "--confirm", env=env)
            self.assertEqual(code, 0, output)

    def test_submit_status_cancel_and_fetch_use_the_job_file(self):
        with named_engines(FakeCalculationAPI()) as api:
            env = {"ACALC_ENGINE_URL": api.url}
            api.hold = True
            code, submitted, _ = run_cli("submit", self.model, env=env)
            self.assertEqual((code, submitted["job"]["state"]), (0, "queued"))
            job_file = submitted["job_file"]
            code, status, _ = run_cli("status", job_file)
            self.assertEqual((code, status["job"]["state"]), (0, "running"))
            code, waited, _ = run_cli("wait", job_file, "--wait-seconds", 0)
            self.assertEqual((code, waited["error"]["type"], waited["state"]), (6, "CalculationNotFinished", "running"))
            self.assertTrue(Path(job_file).exists())
            code, fetched, _ = run_cli("fetch", job_file)
            self.assertEqual((code, fetched["error"]["type"]), (6, "CalculationNotFinished"))
            routed = api.on_request

            def stop(method, path, body):
                if method == "DELETE":
                    return 200, dict(api.snapshot(path.split("/")[2], "cancelled", completed=0.5, sequence=10))
                return routed(method, path, body)
            api.on_request = stop
            code, cancelled, _ = run_cli("cancel", job_file)
            self.assertEqual((code, cancelled["cancelled"]), (0, True))
            self.assertFalse(Path(job_file).exists())
            self.assertEqual(ModelStore.open(str(self.model)).calculation_runs(), [])
            api.hold, api.on_request = False, routed
            code, submitted, _ = run_cli("submit", self.model, env=env)
            run_cli("status", submitted["job_file"])
            code, fetched, _ = run_cli("fetch", submitted["job_file"])
            self.assertEqual((code, fetched["saved"]), (0, True))
            self.assertEqual(len(ModelStore.open(str(self.model)).calculation_runs()), 1)

    def test_submission_is_never_retried_and_polling_survives_transient_failures(self):
        with named_engines(FakeCalculationAPI()) as api:
            env = {"ACALC_ENGINE_URL": api.url}
            api.poll_failures = 2
            with patch("acalc.headless.engine.time.sleep"):
                code, output, _ = run_cli("run", self.model, env=env)
            self.assertEqual(code, 0, output)
            routed = api.on_request

            def refuse(method, path, body):
                if method == "POST":
                    return 503, {"error": {"code": "busy", "message": "Try later"}}
                return routed(method, path, body)
            api.on_request = refuse
            before = sum(method == "POST" for method, _, _ in api.requests)
            code, output, _ = run_cli("run", self.model, env=env)
            self.assertEqual((code, output["error"]["type"], output["error"]["transient"]), (4, "ApiError", True))
            self.assertIn("was not retried", output["error"]["message"])
            self.assertEqual(sum(method == "POST" for method, _, _ in api.requests), before + 1)

    def test_failed_calculation_exits_6_and_keeps_previous_results(self):
        with named_engines(FakeCalculationAPI()) as api:
            env = {"ACALC_ENGINE_URL": api.url}
            self.assertEqual(run_cli("run", self.model, env=env)[0], 0)
            previous = ModelStore.open(str(self.model)).calculation_runs()[0]["run_id"]
            routed = api.on_request

            def fail(method, path, body):
                if method == "GET" and path.startswith("/service-jobs/") and not path.endswith("/output"):
                    return 200, api.snapshot(path.split("/")[2], "failed", sequence=5)
                return routed(method, path, body)
            api.on_request = fail
            code, output, _ = run_cli("run", self.model, env=env)
        self.assertEqual((code, output["error"]["type"], output["state"]), (6, "CalculationFailed", "failed"))
        self.assertIn("Fixture failed", output["error"]["message"])
        self.assertEqual(ModelStore.open(str(self.model)).calculation_runs()[0]["run_id"], previous)
        self.assertEqual(self.job_files(), [])

    def test_interrupting_run_cancels_the_job_at_the_engine(self):
        import signal
        with named_engines(FakeCalculationAPI()) as api:
            api.hold = True
            routed = api.on_request

            def stop(method, path, body):
                if method == "DELETE":
                    return 200, api.snapshot(path.split("/")[2], "cancelled", completed=0.5, sequence=10)
                return routed(method, path, body)
            api.on_request = stop
            env = {key: value for key, value in os.environ.items() if not key.startswith("ACALC_")}
            process = subprocess.Popen([sys.executable, "-W", "ignore", "-m", "acalc.headless", "run", str(self.model)],
                                       cwd=ROOT, env={**env, "ACALC_ENGINE_URL": api.url},
                                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline and not any(
                    method == "GET" and path.startswith("/service-jobs/") for method, path, _ in api.requests):
                time.sleep(0.05)
            process.send_signal(signal.SIGINT)
            stdout, stderr = process.communicate(timeout=30)
            self.assertEqual(process.returncode, 6, stdout + stderr)
            output = json.loads(stdout)
            self.assertEqual((output["error"]["type"], output["state"]), ("CalculationCancelled", "cancelled"))
            self.assertEqual(sum(method == "DELETE" for method, _, _ in api.requests), 1)
        self.assertEqual(self.job_files(), [])
        self.assertEqual(ModelStore.open(str(self.model)).calculation_runs(), [])

    def test_unreachable_engine_exits_4(self):
        code, output, _ = run_cli("engines", env={"ACALC_ENGINE_URL": "http://127.0.0.1:9"})
        self.assertEqual((code, output["error"]["type"], output["error"]["transient"]), (4, "ApiError", True))

    def test_link_to_another_server_is_refused(self):
        with named_engines(FakeCalculationAPI()) as api:
            routed = api.on_request

            def elsewhere(method, path, body):
                if path == "/v1/engines":
                    return 200, {"engines": [{"name": "iso", "state": "ready", "links": {
                        "capabilities": "http://198.51.100.7/caps", "calculations": "/v1/engines/iso/calculations"}}]}
                return routed(method, path, body)
            api.on_request = elsewhere
            code, output, _ = run_cli("engines", env={"ACALC_ENGINE_URL": api.url})
        self.assertEqual(code, 0, output)
        self.assertIs(output["engines"][0]["usable"], False)
        self.assertIn("different server", output["engines"][0]["problem"])


def _release(repository, pattern):
    matches = sorted((ROOT.parent / repository / "releases").glob(pattern))
    return matches[-1] if matches else None


@unittest.skipUnless(platform.system() == "Linux" and platform.machine() == "x86_64",
                     "the packaged engine used here is Linux x86-64")
class RealEngineTests(HeadlessCase):
    """A real ISO 9613-2 calculation by a keyless local acalc-engine.

    Uses $ACALC_TEST_ENGINE_URL when set; otherwise starts the released
    community service and ISO engine from the sibling repositories.
    """

    @classmethod
    def setUpClass(cls):
        cls.process = cls.home = None
        cls.url = os.environ.get("ACALC_TEST_ENGINE_URL")
        if cls.url:
            return
        service = _release("acalc-engine", "*/acalc-engine-*-linux-x86_64.tar.gz")
        iso = _release("engine-iso", "0.1.4/engine-iso-*-linux-x86_64.tar.gz")
        if service is None or iso is None:
            raise unittest.SkipTest("no local acalc-engine and engine-iso release archives, and "
                                    "ACALC_TEST_ENGINE_URL is not set")
        cls.home = tempfile.mkdtemp(prefix="acalc-engine-test-")
        with tarfile.open(service) as archive:
            archive.extractall(cls.home, filter="data")
        with tarfile.open(iso) as archive:
            archive.extractall(Path(cls.home) / "engines", filter="data")
        ports = []
        for _ in range(2):
            with socket.socket() as probe:
                probe.bind(("127.0.0.1", 0))
                ports.append(probe.getsockname()[1])
        cls.process = subprocess.Popen(
            [str(Path(cls.home) / "acalc-engine"), "-api-port", str(ports[0]), "-admin-port", str(ports[1]),
             "-data-dir", str(Path(cls.home) / "data")], cwd=cls.home,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        cls.url = f"http://127.0.0.1:{ports[0]}"
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            code, output, _ = run_cli("engines", env={"ACALC_ENGINE_URL": cls.url})
            if code == 0 and any(engine["usable"] for engine in output["engines"]):
                return
            time.sleep(0.25)
        cls.tearDownClass()
        raise unittest.SkipTest("the local engine did not become ready")

    @classmethod
    def tearDownClass(cls):
        if cls.process is not None:
            cls.process.terminate()
            try:
                cls.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                cls.process.kill()
        if cls.home:
            shutil.rmtree(cls.home, ignore_errors=True)

    def test_end_to_end_calculation_is_saved_with_its_provenance(self):
        env = {"ACALC_ENGINE_URL": self.url}
        code, engines, _ = run_cli("engines", env=env)
        self.assertEqual(code, 0, engines)
        engine = next(item for item in engines["engines"] if item["usable"])
        self.assertIs(engines["health"]["key_required"], False)
        code, output, _ = run_cli("run", self.model, "--engine", engine["name"], env=env)
        self.assertEqual(code, 0, output)
        self.assertEqual((output["state"], output["saved"], output["pruning_strategy"]), ("completed", True, None))
        code, results, _ = run_cli("results", self.model)
        self.assertEqual(code, 0, results)
        self.assertEqual(results["run"]["request_sha256"], output["request_sha256"])
        self.assertEqual(results["run"]["model_revision"], output["model_revision"])
        self.assertEqual(results["run"]["engine_build_revision"], engine["build_revision"])
        self.assertIs(results["run"]["stale"], False)
        self.assertEqual(len(results["receivers"]), 3)
        for receiver in results["receivers"]:
            # One point source over reflecting ground: finite, audible, physically plausible levels.
            self.assertEqual(receiver["state"], "calculated")
            self.assertTrue(20 < receiver["a_weighted_db"] < 90, receiver)
            self.assertEqual(len(receiver["octave_db"]), 8)
        # The same inputs give the same request and, unpruned, the same levels.
        code, again, _ = run_cli("run", self.model, "--engine", engine["name"], env=env)
        self.assertEqual((code, again["request_sha256"]), (0, output["request_sha256"]))
        _, repeated, _ = run_cli("results", self.model)
        self.assertEqual([r["octave_db"] for r in repeated["receivers"]], [r["octave_db"] for r in results["receivers"]])


if __name__ == "__main__":
    unittest.main()
