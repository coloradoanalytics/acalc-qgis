# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 Colorado Analytics
"""Path sources: a point source moved along a line, loudest position per receiver."""
from copy import deepcopy
import json
import math
from pathlib import Path
from types import SimpleNamespace
import unittest

from qgis.PyQt.QtWidgets import QDialog
from qgis.core import QgsFeature, QgsGeometry, QgsVectorLayer

from acalc.api_model import prepare_calculation, prepare_relationships, save_completed_calculation
from acalc.calculation_ui import ReceiverResultsPage, ResultsPage, path_position_lines
from acalc.dialogs import FeatureDialog
from acalc.headless.cli import size_report
from acalc.layer_import import ImportOptions, import_layer
from acalc.layers import load_layer, required_layer_fields, validate_layer, vertex_rows
from acalc.model_export import export_variant
from acalc.schema import LAYER_TYPES, ModelError
from acalc.spectra import spectrum_definition
from acalc.storage import ModelStore
from tests import test_api_model as fixture
from tests.test_api_model import BACKEND, CAPABILITIES, JOB
from tests.test_model import APP

KIND = LAYER_TYPES["path_source"]
ROUTE = [(0, 0, 12, 1), (60, 0, 13, 1), (60, 40, 13, 2)]


class PathSourceTests(unittest.TestCase):
    def setUp(self):
        self.model = fixture.ApiModelTests()
        self.model.setUp()
        self.addCleanup(self.model.tearDown)
        self.store, self.variant_id = self.model.store, self.model.variant_id

    def scene(self, **values):
        layer, self.path_id = self.model.feature("path_source", ROUTE, name="Truck", **values)
        self.model.feature("point_receiver", [(100, 0, 12, 1.5)])
        return layer

    def result(self, snapshot):
        result = self.model.result(snapshot)
        for receiver in result["receivers"]:
            # The 60 m step is just before the corner on this sloped segment.
            receiver["sources"][0]["path_position"] = dict(index=7, distance_m=math.hypot(60, 1), position=[60, 0, 14])
        return result

    def test_request_keeps_geometry_spacing_and_total_power(self):
        self.scene(spacing_m=7.5)
        source, = self.model.prepare()["request"]["sources"]
        self.assertEqual((source["kind"], source["spacing_m"], source["power_basis"]), ("path", 7.5, "total_power"))
        self.assertEqual(source["geometry"], dict(vertices=[
            dict(ground_ref=dict(position=list(p[:3])), height_m=p[3]) for p in ROUTE]))

    def test_spacing_stays_metres_in_a_foot_model(self):
        self.model.store = self.store = self.model.create_store("feet", 2232)
        self.model.variant_id = self.store.variants()[0]["variant_id"]
        self.model.spectrum_id = self.store.add_spectrum("Power", spectrum_definition("sound_power", [80] * 8))
        self.scene()
        snapshot = self.model.prepare()
        source, = snapshot["request"]["sources"]
        self.assertEqual(source["spacing_m"], 10)
        self.assertAlmostEqual(source["geometry"]["vertices"][1]["ground_ref"]["position"][0], 60 * 1200 / 3937)
        result = self.result(snapshot)
        x = 60 * 1200 / 3937
        result["receivers"][0]["sources"][0]["path_position"] = dict(
            index=2, distance_m=math.hypot(x, 1), position=[x, 0, 14])
        save_completed_calculation(self.store, snapshot, result, BACKEND, JOB)
        position, = self.store.receiver_results(self.model.variant_id)[0]["metadata"]["path_positions"]
        self.assertAlmostEqual(position["x"], 60)
        self.assertEqual(position["elevation_m"], 14)

    def test_older_engines_bad_spacing_and_density_spectra_are_refused(self):
        layer = self.scene()
        old = dict(deepcopy(CAPABILITIES), source_kinds=["point", "line", "area"])
        with self.assertRaisesRegex(ModelError, "Truck.*Update the engine"):
            prepare_calculation(self.store, self.variant_id, old)
        for spacing in (0, -1, None):
            self.model.update_feature(layer, spacing_m=spacing)
            with self.assertRaisesRegex(ModelError, "spacing_m"):
                self.model.prepare()
        density = self.store.add_spectrum("Density", spectrum_definition("sound_power", [80] * 8, power_basis="per_metre"))
        self.model.update_feature(layer, spacing_m=10, spectrum_id=density)
        with self.assertRaisesRegex(ModelError, "power"):
            self.model.prepare()

    def test_back_calculation_refuses_paths(self):
        self.scene()
        capabilities = deepcopy(CAPABILITIES)
        capabilities["features"].append("source_receiver_transfers")
        with self.assertRaisesRegex(ModelError, "Truck: back-calculation does not support path sources"):
            prepare_relationships(self.store, self.variant_id, capabilities)

    def test_governing_position_is_saved_and_shown(self):
        self.scene()
        snapshot = self.model.prepare()
        save_completed_calculation(self.store, snapshot, self.result(snapshot), BACKEND, JOB)
        row, = self.store.receiver_results(self.variant_id)
        position, = row["metadata"]["path_positions"]
        self.assertEqual((position["name"], position["index"], position["x"], position["elevation_m"]), ("Truck", 7, 60, 14))
        page = ReceiverResultsPage((self.store, row["layer_id"], row["object_id"], self.variant_id))
        self.assertIn("Truck: loudest 60.0 m along the path (X 60.00, Y 0.00)", page.summary.text())
        overview = ResultsPage(SimpleNamespace(store=self.store, engine_runner=SimpleNamespace(active=False)))
        overview.refresh(self.variant_id)
        self.assertIn("Truck: loudest", overview.table.item(0, 0).toolTip())

    def test_inconsistent_positions_cannot_replace_a_saved_run(self):
        self.scene()
        snapshot = self.model.prepare()
        result = self.result(snapshot)
        # First spacing step after the corner.
        fraction = (70 - math.hypot(60, 1)) / math.hypot(40, 1)
        result["receivers"][0]["sources"][0]["path_position"] = dict(
            index=8, distance_m=70, position=[60, 40 * fraction, 14 + fraction])
        saved = save_completed_calculation(self.store, snapshot, result, BACKEND, JOB)
        for change in (dict(index=97865), dict(index=6), dict(distance_m=12345),
                       dict(position=[60, 0, 13]), dict(position=[0, 12345, 321])):
            result = self.result(snapshot)
            result["receivers"][0]["sources"][0]["path_position"].update(change)
            with self.subTest(change=change), self.assertRaisesRegex(ModelError, "governing position"):
                save_completed_calculation(self.store, snapshot, result, BACKEND, JOB)
            self.assertEqual(self.store.latest_calculation_run(self.variant_id)["run_id"], saved["run_id"])

    def test_receiver_metadata_cannot_supply_unverified_positions(self):
        self.model.scene()
        snapshot = self.model.prepare()
        result = self.model.result(snapshot)
        result["receivers"][0]["path_positions"] = [{}]
        save_completed_calculation(self.store, snapshot, result, BACKEND, JOB)
        row, = self.store.receiver_results(self.variant_id)
        self.assertNotIn("path_positions", row["metadata"])
        for invalid in (123, "old", [None, {}, {"name": "bad", "distance_m": "far"}]):
            row["metadata"]["path_positions"] = invalid
            self.assertEqual(path_position_lines([row]), [])

    def test_a_result_without_the_governing_position_is_rejected(self):
        self.scene()
        snapshot = self.model.prepare()
        for change in (lambda s: s.pop("path_position"), lambda s: s["path_position"].update(index=-1),
                       lambda s: s["path_position"].update(position=[1, 2])):
            result = self.result(snapshot)
            change(result["receivers"][0]["sources"][0])
            with self.assertRaisesRegex(ModelError, "governing position"):
                save_completed_calculation(self.store, snapshot, result, BACKEND, JOB)
        # A silent path has no position to report.
        save_completed_calculation(self.store, snapshot, self.model.result(snapshot, silent=True), BACKEND, JOB)
        self.assertNotIn("path_positions", self.store.receiver_results(self.variant_id)[0]["metadata"])

    def test_editor_round_trips_spacing_and_layer_validates(self):
        record = self.scene()
        layer = load_layer(self.store, record)
        self.assertLessEqual({"spacing_m", "spectrum_id"}, required_layer_fields(KIND))
        self.assertNotIn("height_m", layer.fields().names())
        self.assertEqual(validate_layer(layer, KIND), [])
        feature = next(layer.getFeatures())
        dialog = FeatureDialog(None, KIND, "m", feature, spectra=self.store.spectra())
        self.assertEqual(dialog.spacing_m.value(), 10)
        dialog.spacing_m.setValue(4)
        dialog.validate()
        self.assertEqual(dialog.result(), QDialog.DialogCode.Accepted, dialog.error.text())
        self.assertEqual(dialog.object_attributes(), {"ground_mode": "per_point", "spacing_m": 4})
        self.assertEqual(vertex_rows(dialog.geometry, KIND), vertex_rows(feature.geometry(), KIND))
        layer.startEditing()
        layer.changeAttributeValue(feature.id(), layer.fields().indexFromName("spacing_m"), 0)
        self.assertRegex(validate_layer(layer, KIND)[0], "Position spacing must be finite and positive")
        layer.rollBack()

    def test_accepting_properties_preserves_spacing_outside_the_normal_editor_range(self):
        layer = load_layer(self.store, self.scene())
        feature = next(layer.getFeatures())
        for unit, scale in (("m", 1.0), ("ft", 0.3048)):
            for spacing in (0.00005, 2000000.25):
                with self.subTest(unit=unit, spacing=spacing):
                    feature["spacing_m"] = spacing
                    dialog = FeatureDialog(None, KIND, unit, feature, spectra=self.store.spectra(),
                                           horizontal_scale=scale)
                    dialog.validate()
                    self.assertEqual(dialog.result(), QDialog.DialogCode.Accepted, dialog.error.text())
                    self.assertEqual(dialog.object_attributes()["spacing_m"], spacing)

    def test_import_copies_a_line_layer_with_spacing(self):
        source = QgsVectorLayer("LineString?crs=EPSG:26913", "roads", "memory")
        feature = QgsFeature(source.fields())
        feature.setGeometry(QgsGeometry.fromWkt("LINESTRING (0 0, 50 0)"))
        source.dataProvider().addFeature(feature)
        record, _, count = import_layer(self.store, source, ImportOptions("path_source", "Routes", height=1, spacing=2.5))
        self.assertEqual(count, 1)
        copied = next(load_layer(self.store, record).getFeatures())
        self.assertEqual(copied["spacing_m"], 2.5)
        self.assertEqual([row[4] for row in vertex_rows(copied.geometry(), KIND)], [1, 1])

    def test_qsi_export_refuses_a_path_and_gis_export_keeps_it(self):
        self.scene()
        folder = Path(self.model.directory.name)
        with self.assertRaisesRegex(ModelError, "path_source needs a verified QSI mapping"):
            export_variant(self.store, self.variant_id, folder / "qsi", "qsi")
        export_variant(self.store, self.variant_id, folder / "gis", "shp")
        snapshot = json.loads((folder / "gis" / "model_snapshot.json").read_text())
        saved = next(layer for layer in snapshot["layers"] if layer["feature_type"] == "path_source")
        self.assertEqual(saved["objects"][0]["spacing_m"], 10)

    def test_schema_15_models_upgrade_with_a_backup_and_accept_paths(self):
        self.model.scene()
        before = self.store.layers()
        with self.store.connection() as db:
            db.execute("UPDATE acalc_project SET schema_version=15")
            db.execute("UPDATE acalc_variants SET definition_json=json_set(definition_json, '$.schema_version', 15)")
        reopened = ModelStore.open(self.store.path)
        self.assertTrue(Path(reopened.migration_backup).exists())
        self.assertEqual(reopened.metadata()["schema_version"], 16)
        self.assertEqual(reopened.layers(), before)
        self.model.store = reopened
        self.model.feature("path_source", ROUTE)
        self.assertEqual({s["kind"] for s in self.model.prepare()["request"]["sources"]}, {"point", "path"})
        self.assertFalse(ModelStore.open(self.store.path).migration_backup)

    def test_headless_size_counts_every_position(self):
        self.scene()
        request = self.model.prepare()["request"]
        size = size_report(request, dict(profile_limits=dict(max_path_positions=12)), 10 ** 9)
        # 100 m plus the slopes: ten whole steps and three vertices.
        self.assertEqual(size["path_positions_upper_bound"], 13)
        self.assertEqual(size["source_receiver_pairs_upper_bound"], 13)
        self.assertEqual(size["limit_violations"], ["path positions: 13 exceeds the engine limit of 12"])

    def test_position_limit_counts_coincident_steps_once_in_either_order(self):
        for end in (4999, 4998.5):
            self.model.feature("path_source", [(0, 0, 0, 1), (end, 0, 0, 1)], spacing_m=1)
        self.model.feature("point_receiver", [(0, 15, 0, 1.5)])
        request = self.model.prepare()["request"]
        caps = dict(profile_limits=dict(max_path_positions=10000))
        for _ in range(2):
            size = size_report(request, caps, 10000)
            self.assertEqual(size["path_positions_upper_bound"], 10000)
            self.assertFalse(size["limit_violations"])
            request["sources"].reverse()
        request["sources"][0]["geometry"]["vertices"][-1]["ground_ref"]["position"][0] = 4999.5
        self.assertTrue(size_report(request, caps, 10000)["limit_violations"])


if __name__ == "__main__":
    unittest.main()
