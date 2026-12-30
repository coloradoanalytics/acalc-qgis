---
name: acalc-qgis
description: Inspect, edit, calculate and report on Acalc outdoor-noise models in QGIS. Use when a .qgz/.qgs project uses the Acalc plugin, when a .gpkg contains acalc_* tables, when given an .acalc-project.json, or when asked to change sources, receivers, barriers, buildings, terrain, spectra or variants, run an ISO 9613-2 calculation, or read receiver sound levels.
---

# Acalc models in QGIS

Acalc is a QGIS plugin for outdoor sound propagation (ISO 9613-2:2024). It authors
models; a separate HTTP service, Acalc Engine, calculates them.

**The model is the `.gpkg`, not the QGIS project.** The `.qgz` holds only map
presentation plus a pointer to the model.

| File | Role |
| --- | --- |
| `site.gpkg` | The model: objects, spectra, variants, settings, point results |
| `site_results/<run id>/*.tif` | Area-receiver results: 9 bands, dBA then 63–8000 Hz. Keep beside the `.gpkg` |
| `site.qgz` | Layer tree, styles, layouts. Optional; no acoustic inputs |
| `*.acalc-project.json` | Portable container of one or more models. The plugin extracts a model to a working folder (**Model → Open model…**) and exports it back |

An extracted working folder contains `model.gpkg`, `model.acalc-qgis.json` and
`project.acalc-project.json`. Keep them together with the original names.

## Setup

You need Python with GDAL (`from osgeo import ogr`) and a source checkout of the
plugin, which supplies a command-line tool and the storage API. The installed
plugin ZIP lacks the command-line tool.

```bash
git clone https://github.com/coloradoanalytics/acalc-qgis
```

Python: on Linux the system `python3` with `python3-gdal`; on Windows and macOS the
Python bundled with QGIS (on Windows, use the OSGeo4W shell).

**Match versions.** `SCHEMA_VERSION` in the checkout's `acalc/schema.py` must equal
the one in the user's installed plugin, found in QGIS under
**Settings → User Profiles → Open Active Profile Folder**, then
`python/plugins/acalc/`. If they differ, check out the branch or commit that
matches. On 2026-12-30, `main` was plugin 0.10.0 / schema 16; `dev` can run ahead of
releases. This skill was written against 0.10.0; where it disagrees with the checkout,
the checkout wins.

Run the tool from the checkout root. Every command prints one JSON object with `ok`:

```bash
python3 -m acalc.headless info /path/site.gpkg
```

If `info` reports an older schema, **ask the user before upgrading** (`--upgrade`):
colleagues on an older plugin can no longer open an upgraded model. The original is
kept as `site.schema-<n>.gpkg`.

## Workflow

1. **Find the model.** If given a `.qgz`, read its pointer (relative to the project file):

   ```bash
   unzip -p site.qgz '*.qgs' | grep -o '<model_path[^<]*'
   ```

2. **Choose who writes.** One writer at a time. If the model is open in QGIS, ask the
   user to save layer edits and close QGIS, or work inside that session
   ([Live QGIS](#live-qgis-session)). A `site.gpkg-wal` file beside the model suggests
   it is open, and holds saved edits that a plain copy of the `.gpkg` misses.

3. **Back up.** The API has no undo, and calculating replaces the variant's previous
   results. This copy is safe with a WAL file present:

   ```bash
   python3 -c "import sqlite3,sys; a,b=map(sqlite3.connect,sys.argv[1:]); a.backup(b)" site.gpkg site.backup.gpkg
   ```

   Copy `site_results/` as well if a calculation will be run. Copy a portable
   working folder whole.

4. **Look.** Run `info`; note layer IDs, variant IDs, the CRS, settings, and which
   runs are `stale`. Read existing objects before adding similar ones, and follow
   their elevations, heights and naming.

5. **Edit** with the [editing API](#editing).

6. **Validate** every variant you affected:

   ```bash
   python3 -m acalc.headless validate site.gpkg --variant <id>
   ```

   Done when each returns `valid: true` and its `size` counts match what you intended.
   A count that did not change usually means the layer is not in the variant.

7. **Calculate**, if asked ([Calculating](#calculating)).

8. **Report** what changed (layer, object, old → new), which variants it affects, what
   is now stale, and every value you assumed. The user sees outside edits when they
   reopen the project; missing model layers are added to the map automatically.

## How a model works

**Coordinates cause most errors.**

- X/Y are in the model CRS, always projected; units may be feet.
- **Z is ground elevation in metres. M is height above that ground in metres.** The top
  of a barrier or the position of a source is Z + M. Never put absolute height in Z.
- **Every ground Z shapes the terrain.** Vertices of all sources, receivers, barriers,
  buildings, measurements and terrain layers in the variant are triangulated into one
  surface. A new object left at Z = 0 on a site at 1600 m digs a 1600 m pit. Take Z
  from nearby objects or an elevation raster.
- Two objects at the same X/Y with different Z are an error.
- Ground absorption areas, trees and area-receiver outlines do not shape terrain.

**Variants are scenarios.** A variant is a list of layer IDs plus nothing else. Only
its listed layers are calculated, and **a new layer belongs to no variant until you add
it**. QGIS visibility has no effect. Consequences:

- Editing an object changes every variant that includes its layer.
- To compare "with wall" and "without wall", put the wall in its own layer and create a
  second variant that adds that layer. For alternative positions, use alternative layers.
- Calculation settings are shared by all variants.

**Spectra are catalog entries** that objects reference by ID, so editing one changes
every object using it. All have eight octave bands, 63–8000 Hz.

- Sound power: unweighted dB re 1 pW. **`0` means no emission; `None` means unknown**
  and blocks calculation. Convert A-weighted source data to unweighted before entry.
- `power_basis` is `total`; line sources also accept `per_metre`, area sources
  `per_square_metre`. The basis must agree with how the data was measured.
- Absorption: coefficient α from 0 to 1.

**Results** hold one run per variant. Any model edit, even a rename, marks all runs
`stale`. Stale levels describe the earlier model.

### Object types

Every object has `object_id` (UUID), `name` (required) and `notes`.

| `feature_type` | Geometry | Specific fields (default) |
| --- | --- | --- |
| `point_source` | POINT ZM | `spectrum_id` |
| `line_source` | LINESTRING ZM | `spectrum_id` |
| `path_source` (moving point; each receiver takes the loudest position) | LINESTRING ZM | `spectrum_id`, `spacing_m` (10) |
| `area_source` (planar) | POLYGON ZM | `spectrum_id` |
| `source_building` (building with sources on its faces) | POLYGON ZM | building fields + `face_sources` JSON |
| `building` | POLYGON ZM | `height_mode` (individual), `height_value` (6), `absorption_spectrum_id`, `reflection_coefficient` |
| `barrier` | LINESTRING ZM | same as building, `height_value` (3); no `face_sources` |
| `point_receiver` | POINT ZM | |
| `measurement` (field data; also acts as a receiver) | POINT ZM | `level_63_db` … `level_8000_db`, `broadband_a_db` |
| `area_receiver` (grid; Z and M ignored) | POLYGON ZM | `height_m` (1.5), `spacing_m` (10) |
| `ground_absorption` | POLYGON | `ground_factor` G: 0 hard, 1 porous. Areas may not overlap |
| `trees` (dense foliage) | POLYGON | `canopy_height` (10) |
| `terrain_point` / `terrain_line` | POINT Z / LINESTRING Z | |

Geometry is single-part, polygons have no holes, and rings close with identical Z and M.

- **Heights:** with `height_mode` `individual` or `absolute_individual`, M at each vertex
  is the height. In shared modes (`average`, `highest`, `lowest`, `absolute`; barriers
  only `average`) `height_value` controls the top and M is ignored. Check the mode before
  changing a height.
- **Surface material:** an absorption spectrum wins, then `reflection_coefficient`, which
  is reflected energy (**1 − α**), then the model default when NULL. Zero is a real value.
- **Measurement:** NULL is unknown, 0 is a real 0 dB. dBA is derived from the octaves when
  any are present.
- **Directivity:** a point source with a `directivity_id` cannot be calculated yet. Tell the
  user; clearing it changes the source to omnidirectional.
- `enabled` is a legacy column and has no effect. To exclude objects, use variants.

## Editing

Save as `acalc_edit.py` in a scratch directory. Use `ModelStore` for everything except
objects, and GDAL/OGR for objects. Direct SQL `UPDATE`s on object tables fail on the
spatial-index triggers, and direct writes to `acalc_*` tables bypass validation.

```python
# acalc_edit.py
import os, sys
sys.path.insert(0, os.environ["ACALC_QGIS_REPO"])  # the checkout root
from osgeo import ogr
ogr.UseExceptions()
from acalc.storage import ModelStore
from acalc.schema import definition, new_id
from acalc.spectra import spectrum_definition


def open_model(path):
    return ModelStore.open(path, upgrade=False)  # the default, upgrade=True, migrates silently


def table(store, layer_id):
    return next(r["table_name"] for r in store.layers() if r["layer_id"] == layer_id)


def read_objects(store, layer_id):
    data = ogr.Open(store.path)
    return [{**f.items(), "wkt": f.GetGeometryRef().ExportToIsoWkt()}
            for f in data.GetLayerByName(table(store, layer_id))]


def write_objects(store, layer_id, add=(), change=None, delete=()):
    """add: [{"wkt": ..., "name": ..., field: value}]; change: {object_id: {field: value}}.

    "wkt" sets the geometry. All or nothing. Returns the new object IDs.
    """
    change, delete, created = dict(change or {}), set(delete), []
    data = ogr.Open(store.path, update=1)
    layer = data.GetLayerByName(table(store, layer_id))

    def assign(feature, values):
        for key, value in values.items():
            if key == "wkt":
                feature.SetGeometry(ogr.CreateGeometryFromWkt(value))
            elif value is None:
                feature.SetFieldNull(key)
            else:
                feature.SetField(key, value)

    layer.StartTransaction()
    try:
        existing = {f["object_id"]: f.GetFID() for f in layer}
        missing = (set(change) | delete) - set(existing)
        if missing:
            raise KeyError(f"No such objects: {sorted(missing)}")
        for object_id, values in change.items():
            feature = layer.GetFeature(existing[object_id])
            assign(feature, values)
            layer.SetFeature(feature)
        for object_id in delete:
            layer.DeleteFeature(existing[object_id])
        for values in add:
            feature = ogr.Feature(layer.GetLayerDefn())
            created.append(new_id())
            assign(feature, {"object_id": created[-1], "enabled": 1, **values})
            layer.CreateFeature(feature)
        layer.CommitTransaction()
    except Exception:
        layer.RollbackTransaction()
        raise
    return created
```

Example: add a 4 m wall as its own scenario, and a source with a new spectrum.

```python
from acalc_edit import *
store = open_model("site.gpkg")

fan = store.add_spectrum("Exhaust fan", spectrum_definition(
    "sound_power", [88, 90, 91, 89, 86, 82, 77, 70],
    provenance="Vendor sheet 123, unweighted Lw", power_basis="total"))
sources = store.add_layer("point_source", "Roof fans")
write_objects(store, sources["layer_id"], add=[
    {"name": "EF-1", "wkt": "POINT ZM (500020 4400010 1600 8)", "spectrum_id": fan}])

wall = store.add_layer("barrier", "Option B wall")
write_objects(store, wall["layer_id"], add=[
    {"name": "Wall", "wkt": "LINESTRING ZM (500030 4400000 1600 4, 500030 4400020 1600 4)"}])

base = store.variants()[0]
layers = base["definition"]["layer_ids"] + [sources["layer_id"]]
store.save_variant(base["variant_id"], base["name"], definition(layers))
store.add_variant("Option B", definition(layers + [wall["layer_id"]]))
```

Other operations:

| Task | Call |
| --- | --- |
| New model | `ModelStore.create(path, name, crs_wkt, "EPSG:26913")` |
| Layers | `store.rename_layer(id, name)`, `store.archive_layer(id)`, `store.restore_layer(id)` |
| Variants | `store.variants()`, `store.save_variant(...)`, `store.delete_variant(id)` |
| Spectra | `store.spectra()`, `store.save_spectrum(id, name, value)`, `store.spectrum_usage(id)`, `store.delete_spectrum(id)` |
| Settings | `s = store.calculation()["settings"]`, change keys, `store.save_calculation(s)` |
| Results | `store.latest_calculation_run(variant_id)`, `store.receiver_results(variant_id)` |

- Archiving removes a layer from every variant; restoring does not put it back in them.
- Before editing a spectrum, run `spectrum_usage`. To change one object only, add a new
  spectrum and assign it.
- `ModelError` messages name the problem and the object. Fix the input they name.
- Keep existing `object_id` values: results are linked by them.

**Elevations from a raster** (bare-earth, same vertical datum as the model):

```python
from acalc.raster_elevation import RasterElevation
with RasterElevation("dem.tif", store.metadata()["crs_wkt"]) as dem:
    ground = dem.elevations([(500020, 4400010), (500030, 4400000)])  # metres
```

**Terrain from a raster.** Bounds are in model X/Y, tolerance in metres. Add the
new layer to variants yourself:

```python
from acalc.raster_terrain import generate, save_terrain
mesh = generate({"path": "dem.tif", "band": 1}, store.metadata()["crs_wkt"],
                (499900, 4399900, 500200, 4400200), 0.5)
terrain = save_terrain(store, "Site terrain", mesh)
```

**Sources on a building** go in `face_sources` of a `source_building`, as
`json.dumps([...])` of records such as:

```json
{"id": "<new_id()>", "name": "Louvre", "type": "point", "face": "wall:0:1",
 "vertex_count": 4, "x_m": 5, "y_m": 2, "mounting": "surface", "distance_m": 0,
 "spectrum_id": "<id>"}
```

Wall `a:b` runs between perimeter vertices a and b counter-clockwise; `x_m` runs along
it from a, and `y_m` runs **down from the roof**. Read "Building face sources" in
`docs/GEOPACKAGE.md` before writing roof, area or standoff records.

## Calculating

```bash
python3 -m acalc.headless engines                                      # reachable? which engines?
python3 -m acalc.headless run site.gpkg --variant <id> --engine iso    # calculate and save
python3 -m acalc.headless results site.gpkg --variant <id> --contributions
```

- The engine defaults to `http://127.0.0.1:8343`; override it with `ACALC_ENGINE_URL`.
- If a client key is required, ask the user to set `ACALC_ENGINE_KEY_FILE` or
  `ACALC_ENGINE_KEY` themselves. Keep keys out of commands, output and the model.
- If no engine is reachable, deliver the validated edits and say that nothing was
  calculated. The user can calculate in QGIS from the Acalc **Calculation** page.
- For long runs use `submit`, then `wait JOB_FILE --wait-seconds 60`.

| Exit | Meaning | Do |
| --- | --- | --- |
| 3 | Model, settings or engine unusable | Read `error.message`; fix the named object |
| 4 | Engine unreachable or rejected the request | Check the server before resubmitting; the first request may have been accepted |
| 5 | Large calculation | Tell the user the `size` counts; add `--confirm` only if they agree |
| 6 | Failed, cancelled or unfinished | For `CalculationNotFinished`, `wait` on the job file |

In `results`, `a_weighted_db` is the dBA total and `octave_db` is unweighted SPL in
dB re 20 µPa; `null` means zero received energy, not missing data. Area-receiver levels
are only in the GeoTIFFs, where NoData means excluded or zero energy.

When reporting levels, give the variant, receiver, dBA to one decimal place, engine
version and `request_sha256`, and confirm `stale` is false. Pass on the run's `warnings`
that bear on the conclusion. Results are not certified for regulatory use.

## The QGIS project

Edit the `.qgz` only for presentation: styles, labels, layouts, basemaps, extent.
Use PyQGIS (`QgsProject.instance().read(path)` … `.write()`) rather than editing the XML.
Acalc recognises its layers by custom properties, so restyle existing layers instead of
recreating them:

| Custom property | On |
| --- | --- |
| `acalc/layer_id`, `acalc/feature_type` | Model layers |
| `acalc/variant_id`, `acalc/receiver_layer_id`, `acalc/run_id` | Result layers (read-only outputs) |
| Project entry `acalc` / `model_path` | The model pointer |

To move a project, move the `.qgz`, `.gpkg` and `_results` folder together. Removing a
layer from the map leaves it in the model and its variants; use `archive_layer` to remove
it from the model.

### Live QGIS session

If you can run Python inside the user's QGIS (console or an MCP bridge), use the loaded
plugin so that the map, undo and unsaved edits stay consistent:

```python
from qgis.utils import plugins
acalc = plugins["acalc"]
store = acalc.store                     # the ModelStore above; None if no model is open
layer = acalc.layers["<layer_id>"]      # a QgsVectorLayer
layer.startEditing()
# ... layer.addFeature / changeGeometry / changeAttributeValue ...
acalc.commit_layer(layer)               # validates, then saves
acalc.reload_layers()                   # after store.add_layer(...)
print(acalc.validation_errors())        # [] when the model is valid
```

- Check `layer.isModified()` first: committing also saves the user's own pending edits, so ask.
- New features need every field set, including `object_id` (`acalc.schema.new_id()`),
  `ground_mode = "per_point"` and the defaults in the table above. Plugin forms fill these
  in; `addFeature` does not.
- Use this session's layers for objects, not `write_objects`.

## Going deeper

In the checkout: `docs/GEOPACKAGE.md` (every table, field and rule), `docs/HEADLESS.md`
(all commands and output), `docs/USER_GUIDE.md` (what the user sees in QGIS),
`docs/CADNAA_EXPORT.md` (export limits). For back-calculating source power from
measurements, direct the user to the plugin's Calculation page; the command-line tool
does not do it.
