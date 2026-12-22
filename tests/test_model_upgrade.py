# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Colorado Analytics
"""Opening an older model asks first, and keeps the original under a versioned name."""
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import unittest
from unittest.mock import patch

from qgis.PyQt.QtWidgets import QMessageBox

from acalc.api_model import save_completed_calculation
from acalc.plugin import AcalcPlugin
from acalc.portable_project import export_model, import_model, models, read
from acalc.schema import SCHEMA_VERSION, UpgradeRequired
from acalc.storage import ModelError, ModelStore
from tests import test_api_model as api_fixture
from tests.test_api_model import BACKEND, JOB
from tests.test_model import APP, FakeIface, ModelFixture

YES, NO = QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No


def set_schema(path, version):
    """Schema 16 changed no tables, so only the version distinguishes schema 15."""
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE acalc_project SET schema_version=?", (version,))
        db.execute("UPDATE acalc_variants SET definition_json=json_set(definition_json, '$.schema_version', ?)", (version,))


def content(path):
    with closing(sqlite3.connect(path)) as db:
        return list(db.iterdump())


class ModelUpgradeTests(ModelFixture):
    def setUp(self):
        super().setUp()
        self.path = Path(self.path)
        self.store.add_layer("point_source", "Sources")
        self.root = self.path.parent
        self.original = self.path.with_name(self.path.stem + ".schema-15.gpkg")
        self.iface = FakeIface()
        self.plugin = AcalcPlugin(self.iface)
        self.plugin.initGui()

    def tearDown(self):
        self.plugin.unload()
        self.iface.window.close()
        APP.processEvents()
        super().tearDown()

    def answer(self, value):
        return patch("acalc.plugin.QMessageBox.question", return_value=value)

    def test_yes_keeps_the_original_under_a_versioned_name_and_upgrades_in_place(self):
        set_schema(self.path, 15)
        os.chmod(self.path, 0o664)
        before = content(self.path)
        with self.answer(YES) as question:
            self.assertTrue(self.plugin.open_project(self.path))
        text = question.call_args.args[2]
        for part in ("schema 15", f"schema {SCHEMA_VERSION}", self.path.name, self.original.name):
            self.assertIn(part, text)
        self.assertEqual(content(self.original), before)
        self.assertEqual(self.original.stat().st_mode & 0o777, 0o664)
        self.assertEqual(Path(self.plugin.store.path), self.path.resolve())
        self.assertEqual(self.plugin.store.metadata()["schema_version"], SCHEMA_VERSION)
        # A current model opens without a question.
        self.plugin.close_project()
        with self.answer(NO) as question:
            self.assertTrue(self.plugin.open_project(self.path))
            question.assert_not_called()

    def test_no_leaves_the_file_and_the_open_model_alone(self):
        other = ModelStore.create(self.root / "other.gpkg", "Other", self.store.metadata()["crs_wkt"])
        self.plugin.open_project(other.path)
        set_schema(self.path, 15)
        before, files = self.path.read_bytes(), sorted(self.root.iterdir())
        with self.answer(NO):
            self.assertFalse(self.plugin.open_project(self.path))
        self.assertEqual(self.path.read_bytes(), before)
        self.assertEqual(sorted(self.root.iterdir()), files)
        self.assertEqual(self.plugin.store.path, other.path)

    def test_an_earlier_original_is_never_overwritten(self):
        self.original.write_text("mine")
        set_schema(self.path, 15)
        with self.assertRaises(UpgradeRequired) as required:
            ModelStore.open(self.path, upgrade=False)
        second = self.path.with_name(self.path.stem + ".schema-15-2.gpkg")
        self.assertEqual(required.exception.original_name, second.name)
        self.assertEqual(Path(ModelStore.open(self.path).migration_backup).name, second.name)
        self.assertEqual(self.original.read_text(), "mine")

    def test_backup_holds_writer_reservation_and_includes_committed_wal(self):
        set_schema(self.path, 15)
        backup = ModelStore._backup_original
        with closing(sqlite3.connect(self.path, timeout=0)) as other:
            other.execute("PRAGMA journal_mode=WAL")
            with other:
                other.execute("UPDATE acalc_project SET name='Committed in WAL'")

            def check_lock(store, version):
                with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                    other.execute("BEGIN IMMEDIATE")
                return backup(store, version)

            with patch.object(ModelStore, "_backup_original", check_lock):
                ModelStore.open(self.path)
            other.execute("BEGIN IMMEDIATE")
            other.rollback()
        original = ModelStore(self.original).metadata()
        self.assertEqual((original["schema_version"], original["name"]), (15, "Committed in WAL"))

    def test_failed_maintenance_rolls_back_the_entire_upgrade(self):
        set_schema(self.path, 15)
        before = content(self.path)
        with patch.object(ModelStore, "_discard_calculation_history", side_effect=ModelError("maintenance failed")):
            with self.assertRaisesRegex(ModelError, "maintenance failed"):
                ModelStore.open(self.path)
        self.assertEqual(content(self.path), before)
        self.assertEqual(content(self.original), before)

    def test_broken_working_folder_fails_before_upgrade(self):
        set_schema(self.path, 15)
        self.path.with_suffix(".acalc-qgis.json").write_text(
            '{"project_file":"missing.acalc-project.json","model_id":"abc"}')
        before = self.path.read_bytes()
        with self.assertRaisesRegex(ModelError, "missing.acalc-project.json"):
            ModelStore.open(self.path)
        self.assertEqual(self.path.read_bytes(), before)
        self.assertFalse(self.original.exists())

    def results(self, version, stale=False):
        """A saved run on an older model, current unless `stale`."""
        fixture = api_fixture.ApiModelTests()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        fixture.scene()
        snapshot = fixture.prepare()
        save_completed_calculation(fixture.store, snapshot, fixture.result(snapshot), BACKEND, JOB)
        if stale:
            fixture.store.update_metadata("Edited", "", "", "", {})
        set_schema(fixture.store.path, version)
        with closing(sqlite3.connect(fixture.store.path)) as db, db:
            # The helper's own edits are not part of the older model's history.
            if not stale:
                db.execute("UPDATE acalc_calculation_runs SET project_modified_at=(SELECT modified_at FROM acalc_project)")
        store = ModelStore(fixture.store.path)
        self.assertEqual(store.latest_calculation_run(fixture.variant_id)["stale"], stale)
        return fixture, snapshot

    def test_upgrade_keeps_current_results_current_and_stale_results_stale(self):
        for version in (13, 14, 15):
            for stale in (False, True):
                with self.subTest(version=version, stale=stale):
                    fixture, snapshot = self.results(version, stale)
                    levels = ModelStore(fixture.store.path).receiver_results(fixture.variant_id)[0]["octave_levels"]
                    store = ModelStore.open(fixture.store.path)
                    self.assertEqual(store.latest_calculation_run(fixture.variant_id)["stale"], stale)
                    self.assertEqual(store.receiver_results(fixture.variant_id)[0]["octave_levels"], levels)
                    # The upgraded model still asks the engine for exactly the same calculation.
                    fixture.store = store
                    self.assertEqual(fixture.prepare()["request"], snapshot["request"])
                    # A later edit still makes the results out of date.
                    store.update_metadata("Later edit", "", "", "", {})
                    self.assertTrue(store.latest_calculation_run(fixture.variant_id)["stale"])

    def test_results_that_ignored_measurements_do_not_become_current(self):
        fixture, _ = self.results(15)
        table = fixture.store.add_layer("measurement", "Observed")["table_name"]
        with closing(sqlite3.connect(fixture.store.path)) as db, db:
            for event in ("insert", "update", "delete"):
                db.execute(f'DROP TRIGGER "acalc_touch_{table}_{event}"')
            db.execute("UPDATE acalc_calculation_runs SET project_modified_at=(SELECT modified_at FROM acalc_project)")
        store = ModelStore.open(fixture.store.path)
        self.assertTrue(store.latest_calculation_run(fixture.variant_id)["stale"])

    def test_upgrade_from_before_schema_13_needs_a_new_calculation(self):
        fixture, _ = self.results(12)
        store = ModelStore.open(fixture.store.path)
        self.assertTrue(store.latest_calculation_run(fixture.variant_id)["stale"])

    def test_agreeing_saves_the_upgrade_at_once(self):
        set_schema(self.path, 15)
        with self.answer(YES) as question:
            self.assertTrue(self.plugin.open_project(self.path))
            self.assertEqual(ModelStore(self.path).metadata()["schema_version"], SCHEMA_VERSION)
            # Nothing is left to save.
            question.reset_mock()
            self.assertFalse(any(layer.isModified() for layer in self.plugin.layers.values()))
            self.assertTrue(self.plugin.close_project())
            question.assert_not_called()

    def test_agreeing_opens_the_model_without_further_questions(self):
        set_schema(self.path, 15)
        with self.answer(YES) as question, \
                patch("acalc.plugin.QFileDialog.getOpenFileName", return_value=(str(self.path), "")):
            self.plugin.choose_project()
            question.assert_called_once()
        self.assertEqual(Path(self.plugin.store.path), self.path.resolve())
        self.assertEqual(len(self.plugin.layers), 1)

    def test_unsaved_changes_are_settled_before_the_upgrade(self):
        other = ModelStore.create(self.root / "other.gpkg", "Other", self.store.metadata()["crs_wkt"])
        self.plugin.open_project(other.path)
        self.plugin.dock.project_name.setText("Renamed")
        set_schema(self.path, 15)
        before = self.path.read_bytes()
        with patch("acalc.plugin.QMessageBox.question", side_effect=[YES, QMessageBox.StandardButton.Cancel]):
            self.assertFalse(self.plugin.open_project(self.path))
        self.assertEqual(self.path.read_bytes(), before)
        self.assertFalse(self.original.exists())
        self.assertEqual(self.plugin.store.path, other.path)
        with patch("acalc.plugin.QMessageBox.question", side_effect=[YES, QMessageBox.StandardButton.Save]):
            self.assertTrue(self.plugin.open_project(self.path))
        self.assertEqual(other.metadata()["name"], "Renamed")
        self.assertEqual(Path(self.plugin.store.path), self.path.resolve())
        self.assertEqual(self.plugin.store.metadata()["schema_version"], SCHEMA_VERSION)

    def portable(self):
        """A portable project exported by a schema 15 plugin."""
        set_schema(self.path, 15)
        project = self.root / "shared.acalc-project.json"
        with patch("acalc.portable_project.SCHEMA_VERSION", 15):
            export_model(ModelStore(self.path), project)
        return project, content(self.path)

    def test_portable_project_import_asks_first(self):
        project, native = self.portable()
        shared = project.read_bytes()
        with self.answer(NO), patch("acalc.plugin.QFileDialog.getExistingDirectory") as folder:
            self.assertFalse(self.plugin.import_portable_project(project))
            folder.assert_not_called()
        with self.answer(YES) as question, \
                patch("acalc.plugin.QFileDialog.getExistingDirectory", return_value=str(self.root)), \
                patch("acalc.plugin.QInputDialog.getText", return_value=("working", True)):
            self.assertTrue(self.plugin.import_portable_project(project))
            question.assert_called_once()
        self.assertEqual(content(self.root / "working/model.schema-15/model.gpkg"), native)
        self.assertEqual(self.plugin.store.metadata()["schema_version"], SCHEMA_VERSION)
        self.assertEqual(project.read_bytes(), shared)
        again = self.root / "again.acalc-project.json"
        export_model(self.plugin.store, again)
        self.assertEqual(models(read(again))[0]["payload"]["model_schema_version"].text, str(SCHEMA_VERSION))

    def test_older_portable_import_without_consent_leaves_nothing(self):
        project, _ = self.portable()
        ident = models(read(project))[0]["id"]
        with self.assertRaises(UpgradeRequired):
            import_model(project, self.root / "working", ident)
        self.assertFalse((self.root / "working").exists())
        self.assertEqual(list(self.root.glob(".acalc-import-*")), [])

    def test_older_portable_working_folder_asks_and_upgrades(self):
        project, native = self.portable()
        ident = models(read(project))[0]["id"]
        with patch("acalc.portable_project.SCHEMA_VERSION", 15), patch("acalc.storage.SCHEMA_VERSION", 15):
            model = Path(import_model(project, self.root / "working", ident).path)
        previous = model.parent / "model.schema-15"
        previous.mkdir()
        with self.answer(YES) as question:
            self.assertTrue(self.plugin.open_project(model))
        self.assertIn(str(Path("model.schema-15-2") / "model.gpkg"), question.call_args.args[2])
        self.assertEqual(list(previous.iterdir()), [])
        self.assertEqual(self.plugin.store.portable_context["model_id"], ident)
        self.assertEqual(content(model.parent / "model.schema-15-2/model.gpkg"), native)

    def test_portable_backup_opens_independently_with_its_elevation_raster(self):
        from osgeo import gdal
        from acalc.raster_elevation import RasterElevation
        path = self.root / "ground.tif"
        raster = gdal.GetDriverByName("GTiff").Create(str(path), 2, 2, 1, gdal.GDT_Float32)
        raster.SetProjection(self.store.metadata()["crs_wkt"])
        raster.SetGeoTransform((0, 10, 0, 20, 0, -10))
        raster.GetRasterBand(1).SetUnitType("m")
        raster.GetRasterBand(1).Fill(42)
        raster = None
        self.store.add_elevation_raster(path)
        project, native = self.portable()
        path.unlink()
        ident = models(read(project))[0]["id"]
        upgraded = import_model(project, self.root / "working", ident, upgrade=True)
        backup = Path(upgraded.migration_backup)
        self.assertEqual(content(backup), native)
        backup.parent.rename(self.root / "restored")
        with patch("acalc.portable_project.SCHEMA_VERSION", 15), patch("acalc.storage.SCHEMA_VERSION", 15):
            original = ModelStore.open(self.root / "restored/model.gpkg", upgrade=False)
        self.assertEqual(original.portable_context["model_id"], ident)
        for store in (original, upgraded):
            relocated = Path(store.elevation_rasters()[0]["path"])
            self.assertIn(Path(store.path).parent, relocated.parents)
            with RasterElevation(relocated, store.metadata()["crs_wkt"]) as reader:
                self.assertEqual(reader.elevation(5, 15), 42)

    def test_missing_rasters_do_not_block_a_portable_upgrade(self):
        # The older plugin opened such a folder; its backup lacks the same files.
        import json
        project, _ = self.portable()
        ident = models(read(project))[0]["id"]
        with patch("acalc.portable_project.SCHEMA_VERSION", 15), patch("acalc.storage.SCHEMA_VERSION", 15):
            store = import_model(project, self.root / "working", ident)
        model = Path(store.path)
        descriptor = model.parent / "project.acalc-project.json"
        document = json.loads(descriptor.read_text())
        entity, = document["project"]["models"]
        record = dict(document["files"][0], id="ground")
        document["files"].append(record)
        entity["payload"]["file_ids"].append("ground")
        entity["payload"]["extensions"]["acalc-qgis"]["files"]["ground"] = "elevation/ground.tif"
        descriptor.write_text(json.dumps(document))
        fixture, _ = self.results(15)
        with closing(sqlite3.connect(fixture.store.path)) as db:
            run = db.execute("SELECT * FROM acalc_calculation_runs").fetchone()
            names = [c[1] for c in db.execute("PRAGMA table_info(acalc_calculation_runs)")]
        run = list(run)
        run[names.index("metadata_json")] = json.dumps(dict(area_rasters=[dict(path="deleted.tif"), dict(path="damaged.tif")]))
        with closing(sqlite3.connect(model)) as db, db:
            db.execute(f"INSERT INTO acalc_calculation_runs VALUES ({','.join('?' * len(run))})", run)
        (model.parent / "model_results").mkdir()
        (model.parent / "model_results/damaged.tif").write_text("not a raster")
        self.assertEqual(ModelStore.open(model).metadata()["schema_version"], SCHEMA_VERSION)
        backup = model.parent / "model.schema-15"
        self.assertFalse((backup / "elevation").exists())
        self.assertEqual([f.name for f in (backup / "model_results").iterdir()], ["damaged.tif"])

    def test_failed_portable_backup_leaves_schema_and_previous_files_intact(self):
        project, _ = self.portable()
        ident = models(read(project))[0]["id"]
        with patch("acalc.portable_project.SCHEMA_VERSION", 15), patch("acalc.storage.SCHEMA_VERSION", 15):
            model = Path(import_model(project, self.root / "working", ident).path)
        before = content(model)
        with patch("acalc.portable_project.shutil.copyfileobj", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                ModelStore.open(model)
        self.assertEqual(content(model), before)
        self.assertFalse((model.parent / "model.schema-15").exists())

    def test_a_newer_portable_model_is_refused(self):
        project, _ = self.portable()
        with patch("acalc.portable_project.SCHEMA_VERSION", 14), self.assertRaisesRegex(ModelError, "Unsupported"):
            import_model(project, self.root / "working", models(read(project))[0]["id"])


if __name__ == "__main__":
    unittest.main()
