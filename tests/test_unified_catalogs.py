"""Exercise unified release validation, preview shards and health rollback."""

import contextlib
import hashlib
import json
import os
import shutil
import sqlite3
import tempfile
import unittest
import unittest.mock
import zipfile
from pathlib import Path

import unified_catalog_fixtures as fixtures
from test_assets_watcher import _MANIFEST_URL, watcher


class UnifiedCatalogTests(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.sources = self.directory / "sources"
        fixtures.make_sources(self.sources)
        self.original = self.directory / "original"
        shutil.copytree(self.sources, self.original)
        self.remote = self.directory / "remote"
        self.remote.mkdir()
        self.root = self.directory / "runtime"
        (self.root / "releases").mkdir(parents=True)
        self.token = self.root / "restart.token"

    def publish(self, revision: str, *, sharded: bool = True, modules: tuple[str, ...] = ("units", "items", "songs", "events", "previews")) -> dict:
        entries = {}
        with tempfile.TemporaryDirectory(dir=self.directory) as temporary:
            prepared = Path(temporary)
            for name in modules:
                source = self.sources / name
                files = {path.relative_to(source).as_posix(): path for path in source.rglob("*") if path.is_file()}
                shards = []
                if name == "previews" and sharded:
                    index = json.loads(files["manifest.json"].read_bytes())
                    image_files = {path: source for path, source in files.items() if path.startswith("images/")}
                    shard = self.remote / "previews-shard-001.zip"
                    fixtures.archive(shard, image_files)
                    metadata = {"bundle": shard.name, **fixtures.record(shard)}
                    shards = [metadata]
                    index["max_shard_bytes"] = shard.stat().st_size + 1
                    index["shards"] = [{**metadata, "files": sorted(image_files)}]
                    prepared_index = prepared / "preview-index.json"
                    fixtures.write_json(prepared_index, index)
                    files = {"module.json": files["module.json"], "manifest.json": prepared_index}
                bundle = self.remote / f"{name}-bundle.zip"
                fixtures.archive(bundle, files)
                entries[name] = {"bundle": bundle.name, **fixtures.record(bundle)}
                if shards:
                    entries[name]["shards"] = shards
        manifest = {"schema_version": 1, "base_client_version": "59.4", "revision": revision, "modules": entries}
        fixtures.write_json(self.remote / "manifest.json", manifest)
        return manifest

    def fetch(self, url: str, destination: Path, _token: str) -> None:
        shutil.copyfile(self.remote / url.rsplit("/", 1)[-1], destination)

    def poll(self) -> None:
        with unittest.mock.patch.object(watcher, "fetch", side_effect=self.fetch):
            watcher.poll(self.root, _MANIFEST_URL, "", self.token)

    def activate(self) -> None:
        self.publish("good")
        with unittest.mock.patch.dict(os.environ, {"EVENT_HEALTH_URL": ""}):
            self.poll()

    def restore_sources(self) -> None:
        shutil.rmtree(self.sources)
        shutil.copytree(self.original, self.sources)

    def assert_rejected(self, revision: str) -> None:
        self.publish(revision)
        active = (self.root / "current").resolve()
        token = self.token.read_bytes()
        with unittest.mock.patch.dict(os.environ, {"EVENT_HEALTH_URL": ""}), self.assertRaises(watcher.InvalidRelease):
            self.poll()
        self.assertEqual((self.root / "current").resolve(), active)
        self.assertEqual(self.token.read_bytes(), token)
        self.assertFalse((self.root / "releases" / revision).exists())

    def test_single_and_sharded_releases_and_module_reuse(self) -> None:
        self.activate()
        self.assertTrue((self.root / "current/units/custom_card_art.json").is_file())
        self.assertTrue((self.root / "current/events/event_catalog.sqlite").is_file())
        self.assertTrue((self.root / "current/previews/images/scene.png").is_file())
        self.publish("reused")
        with unittest.mock.patch.dict(os.environ, {"EVENT_HEALTH_URL": ""}), unittest.mock.patch.object(watcher, "fetch", side_effect=self.fetch) as fetch:
            watcher.poll(self.root, _MANIFEST_URL, "", self.token)
        self.assertEqual([call.args[0] for call in fetch.call_args_list], [_MANIFEST_URL])
        self.publish("single", sharded=False)
        with unittest.mock.patch.dict(os.environ, {"EVENT_HEALTH_URL": ""}):
            self.poll()
        self.assertEqual((self.root / "current").resolve().name, "single")
        self.assertEqual((self.root / "current/.previous-1").resolve().name, "reused")

    def test_corrupt_unit_catalogs_and_client_artifacts_never_activate(self) -> None:
        self.activate()
        for failure in ("native", "catalog", "missing-sidecar", "wrong-sidecar", "package", "asset", "mapping", "missing-curve"):
            with self.subTest(failure=failure):
                self.restore_sources()
                units = self.sources / "units"
                if failure in ("native", "catalog"):
                    (units / ("unit.db_" if failure == "native" else "unit_catalog.sqlite")).write_bytes(b"invalid database")
                elif failure == "missing-sidecar":
                    (units / "custom_card_art.json").unlink()
                elif failure == "wrong-sidecar":
                    fixtures.write_json(units / "custom_card_art.json", {"schema_version": 1, "cards": []})
                elif failure == "package":
                    next((units / "client/update").glob("unit_db_*.zip")).write_bytes(b"invalid zip")
                elif failure == "asset":
                    next((units / "assets").glob("*.png")).write_bytes(b"corrupt")
                elif failure == "mapping":
                    metadata = json.loads((units / "catalog_meta.json").read_bytes())
                    metadata["unit_level_limit_ids"]["50"] = 3
                    fixtures.write_json(units / "catalog_meta.json", metadata)
                else:
                    with contextlib.closing(sqlite3.connect(units / "unit.db_")) as database, database:
                        database.execute("DELETE FROM unit_level_limit_pattern_m WHERE unit_level_limit_id=3")
                self.assert_rejected("bad-unit-" + failure)

    def test_non_content_addressed_unit_assets_never_activate(self) -> None:
        self.activate()
        for index, name in enumerate(("renamed.png", "0" * 64 + ".png", "nested/image.png")):
            with self.subTest(name=name):
                self.restore_sources()
                units = self.sources / "units"
                manifest_path = units / "assets_manifest.json"
                assets = json.loads(manifest_path.read_bytes())["assets"]
                record = assets[fixtures.CUSTOM_ASSET]
                old_path = units / record["path"]
                new_path = units / "assets" / name
                new_path.parent.mkdir(parents=True, exist_ok=True)
                old_path.rename(new_path)
                record["path"] = new_path.relative_to(units).as_posix()
                fixtures.write_json(manifest_path, {"assets": assets})

                update = units / "client/update"
                next(update.glob("unit_assets_*.zip")).unlink()
                suffix = hashlib.sha256(fixtures.encoded(assets)).hexdigest()[:8]
                fixtures.archive(update / f"unit_assets_{suffix}.zip", {fixtures.CUSTOM_ASSET: new_path})
                self.assert_rejected(f"bad-unit-asset-path-{index}")

    def test_event_and_preview_reference_failures_never_activate(self) -> None:
        self.activate()
        for failure in ("event-db", "event-unit", "reward-unit", "reward-item", "song", "event-preview", "unit-preview", "preview-image"):
            with self.subTest(failure=failure):
                self.restore_sources()
                database_path = self.sources / "events/event_catalog.sqlite"
                if failure == "event-db":
                    database_path.write_bytes(b"invalid database")
                elif failure.startswith("event-") and failure != "event-preview":
                    with contextlib.closing(sqlite3.connect(database_path)) as database, database:
                        summary = json.loads(database.execute("SELECT summary_json FROM events").fetchone()[0])
                        summary["focus"] = [999999]
                        database.execute("UPDATE events SET summary_json=?", (json.dumps(summary),))
                        database.execute("UPDATE event_details SET event_json=?", (json.dumps(summary),))
                elif failure.startswith("reward-"):
                    reference = "u51" if failure == "reward-unit" else "general:999999"
                    with contextlib.closing(sqlite3.connect(database_path)) as database, database:
                        database.execute("UPDATE event_details SET rewards_json=?", (json.dumps([[0, "1", "0", reference, "1"]]),))
                elif failure == "song":
                    with contextlib.closing(sqlite3.connect(database_path)) as database, database:
                        database.execute("UPDATE event_details SET songs_json='[999999]'")
                elif failure.endswith("preview"):
                    path = self.sources / "previews/manifest.json"
                    preview = json.loads(path.read_bytes())
                    key = fixtures.CUSTOM_ASSET if failure == "unit-preview" else f"events/definitions/{fixtures.EVENT_ID}/assets/banner.png"
                    del preview["items"][key]
                    fixtures.write_json(path, preview)
                else:
                    (self.sources / "previews/images/scene.png").write_bytes(b"bad image")
                self.assert_rejected("bad-ref-" + failure)

    def test_incomplete_limit_curve_is_rejected_before_activation(self) -> None:
        self.activate()
        units = self.sources / "units"
        with contextlib.closing(sqlite3.connect(units / "unit.db_")) as database, database:
            database.execute("DELETE FROM unit_level_limit_pattern_m WHERE unit_level_limit_id=3 AND unit_level=150")
        with self.assertRaisesRegex(watcher.InvalidRelease, "Invalid unit limit curve mappings"):
            watcher.validate_unit_bundle(units)
        self.assert_rejected("incomplete-curve")

    def test_incomplete_custom_asset_manifest_never_activates(self) -> None:
        self.activate()
        for failure in ("empty", "missing-main"):
            with self.subTest(failure=failure):
                self.restore_sources()
                units = self.sources / "units"
                original = json.loads((units / "assets_manifest.json").read_bytes())["assets"]
                assets = {}
                if failure == "missing-main":
                    with contextlib.closing(sqlite3.connect(units / "unit_catalog.sqlite")) as database, database:
                        database.execute(
                            "UPDATE units SET override_json=? WHERE unit_id=?",
                            (json.dumps({"art": {"main": "fixture", "awakened": "fixture"}}), fixtures.CUSTOM_ID),
                        )
                    awakened = f"assets/image/units/custom/{fixtures.CUSTOM_ID}/awakened.png"
                    assets = {awakened: original[fixtures.CUSTOM_ASSET]}
                for package in (units / "client/update").glob("unit_assets_*.zip"):
                    package.unlink()
                fixtures.write_json(units / "assets_manifest.json", {"assets": assets})
                if assets:
                    suffix = hashlib.sha256(fixtures.encoded(assets)).hexdigest()[:8]
                    fixtures.archive(
                        units / f"client/update/unit_assets_{suffix}.zip",
                        {virtual: units / record["path"] for virtual, record in assets.items()},
                    )
                with self.assertRaisesRegex(watcher.InvalidRelease, "asset manifest differs"):
                    watcher.validate_unit_bundle(units)
                self.assert_rejected("incomplete-assets-" + failure)

    def test_custom_unit_with_empty_art_declaration_never_activates(self) -> None:
        self.activate()
        units = self.sources / "units"
        with contextlib.closing(sqlite3.connect(units / "unit_catalog.sqlite")) as database, database:
            database.execute("UPDATE units SET override_json=? WHERE unit_id=?", ('{"art": {}}', fixtures.CUSTOM_ID))
        fixtures.write_json(units / "assets_manifest.json", {"assets": {}})
        for package in (units / "client/update").glob("unit_assets_*.zip"):
            package.unlink()
        with self.assertRaisesRegex(watcher.InvalidRelease, "Invalid custom unit art"):
            watcher.validate_unit_bundle(units)
        self.assert_rejected("empty-custom-art")

    def test_incomplete_catalog_content_never_activates(self) -> None:
        self.activate()
        corruptions = {
            "missing-documents": "DELETE FROM catalog_documents",
            "null-document": "UPDATE catalog_documents SET document_json='null' WHERE name='tags'",
            "invalid-document": "UPDATE catalog_documents SET document_json='{\"bad\":NaN}' WHERE name='tags'",
            "null-card": "UPDATE units SET card_json=NULL WHERE unit_id=50",
            "null-native": "UPDATE units SET native_json=NULL WHERE unit_id=50",
            "wrong-native": "UPDATE units SET native_json='{}' WHERE unit_id=50",
            "wrong-facet": "UPDATE units SET rarity='N' WHERE unit_id=50",
            "orphan-tag": "INSERT INTO unit_tags VALUES (999999, 1)",
            "missing-tag": "DELETE FROM unit_tags WHERE unit_id=50",
            "missing-album": "DELETE FROM unit_albums WHERE unit_id=50",
            "unknown-tag": "UPDATE catalog_documents SET document_json='{}' WHERE name='tags'",
            "unknown-album": "UPDATE catalog_documents SET document_json='{}' WHERE name='series'",
        }
        for failure, statement in corruptions.items():
            with self.subTest(failure=failure):
                self.restore_sources()
                units = self.sources / "units"
                with contextlib.closing(sqlite3.connect(units / "unit_catalog.sqlite")) as database, database:
                    database.execute(statement)
                with self.assertRaises(watcher.InvalidRelease):
                    watcher.validate_unit_bundle(units)
                self.assert_rejected("bad-content-" + failure)

    def test_server_incompatible_unit_schemas_are_rejected_before_activation(self) -> None:
        self.activate()
        for failure, filename, statement, message in (
            ("native-schema", "unit.db_", "ALTER TABLE unit_m ADD COLUMN unexpected INTEGER", "Incomplete native unit schema"),
            ("catalog-schema", "unit_catalog.sqlite", "DROP INDEX units_name", "Incomplete unit catalog schema"),
        ):
            with self.subTest(failure=failure):
                self.restore_sources()
                units = self.sources / "units"
                with contextlib.closing(sqlite3.connect(units / filename)) as database, database:
                    database.execute(statement)
                with self.assertRaisesRegex(watcher.InvalidRelease, message):
                    watcher.validate_unit_bundle(units)
                self.assert_rejected(failure)

    def test_missing_and_corrupt_shards_preserve_active_release(self) -> None:
        self.activate()
        for failure in ("missing", "corrupt", "metadata"):
            with self.subTest(failure=failure):
                self.restore_sources()
                path = self.sources / "previews/manifest.json"
                index = json.loads(path.read_bytes())
                index["items"]["frames/new.png"] = next(iter(index["items"].values()))
                fixtures.write_json(path, index)
                manifest = self.publish("bad-shard-" + failure)
                shard = self.remote / "previews-shard-001.zip"
                if failure == "missing":
                    shard.unlink()
                elif failure == "corrupt":
                    shard.write_bytes(b"bad shard")
                else:
                    manifest["modules"]["previews"]["shards"][0]["sha256"] = "0" * 64
                    fixtures.write_json(self.remote / "manifest.json", manifest)
                active = (self.root / "current").resolve()
                token = self.token.read_bytes()
                with unittest.mock.patch.dict(os.environ, {"EVENT_HEALTH_URL": ""}), self.assertRaises((OSError, watcher.InvalidRelease)):
                    self.poll()
                self.assertEqual((self.root / "current").resolve(), active)
                self.assertEqual(self.token.read_bytes(), token)

    def test_overlapping_shards_are_rejected_before_activation(self) -> None:
        self.activate()
        manifest = self.publish("duplicate-shard")
        module = manifest["modules"]["previews"]
        first = self.remote / "previews-shard-001.zip"
        second = self.remote / "previews-shard-002.zip"
        shutil.copyfile(first, second)
        second_record = {"bundle": second.name, **fixtures.record(second)}
        module["shards"].append(second_record)
        bundle = self.remote / "previews-bundle.zip"
        with zipfile.ZipFile(bundle) as archive:
            index = json.loads(archive.read("manifest.json"))
            module_data = archive.read("module.json")
        index["shards"].append({**second_record, "files": index["shards"][0]["files"]})
        index_path = self.directory / "overlap-index.json"
        module_path = self.directory / "overlap-module.json"
        fixtures.write_json(index_path, index)
        module_path.write_bytes(module_data)
        fixtures.archive(bundle, {"manifest.json": index_path, "module.json": module_path})
        module.update(fixtures.record(bundle))
        fixtures.write_json(self.remote / "manifest.json", manifest)
        with unittest.mock.patch.dict(os.environ, {"EVENT_HEALTH_URL": ""}), self.assertRaisesRegex(watcher.InvalidRelease, "Duplicate ZIP member"):
            self.poll()
        self.assertEqual((self.root / "current").resolve().name, "good")

    def test_published_event_snapshot_and_saved_revision_remain_consistent(self) -> None:
        self.activate()
        fixtures.publish_event(self.sources / "events")
        self.publish("published")
        with unittest.mock.patch.dict(os.environ, {"EVENT_HEALTH_URL": ""}):
            self.poll()
        pinned = self.root / f"current/events/definitions/{fixtures.EVENT_ID}/assets/banner.png"
        original = pinned.read_bytes()
        (self.sources / f"events/definitions/{fixtures.EVENT_ID}/assets/banner.png").write_bytes(b"modified")
        self.assert_rejected("changed-snapshot")
        self.assertEqual(pinned.read_bytes(), original)
        fixtures.publish_event(self.sources / "events")
        database_path = self.sources / "events/event_catalog.sqlite"
        with contextlib.closing(sqlite3.connect(database_path)) as database, database:
            database.execute("UPDATE events SET published_revision=3")
        self.assert_rejected("changed-publication")

    def test_failed_health_rolls_back_release_without_events(self) -> None:
        self.publish("old", modules=("units",))
        with unittest.mock.patch.dict(os.environ, {"EVENT_HEALTH_URL": "http://health.test"}), unittest.mock.patch.object(watcher, "healthy", return_value=True):
            self.poll()
        self.publish("new", modules=("units",))
        with unittest.mock.patch.dict(os.environ, {"EVENT_HEALTH_URL": "http://health.test"}), unittest.mock.patch.object(watcher, "healthy", side_effect=[False, True]) as health, self.assertRaisesRegex(watcher.InvalidRelease, "Startup check failed"):
            self.poll()
        self.assertEqual([call.args for call in health.call_args_list], [("new",), ("old",)])
        self.assertEqual((self.root / "current").resolve().name, "old")
        self.assertEqual((self.root / "releases/new/.previous-1").resolve().name, "old")
        self.assertIn("assets-revision=old", self.token.read_text())
        self.assertEqual(json.loads((self.root / "event-status.json").read_bytes()), {"state": "rolled_back", "revision": "new"})

    def test_interrupted_health_check_is_reconciled_before_fetch(self) -> None:
        self.publish("old", modules=("units",))
        with unittest.mock.patch.dict(os.environ, {"EVENT_HEALTH_URL": "http://health.test"}), unittest.mock.patch.object(watcher, "healthy", return_value=True):
            self.poll()
        self.publish("new", modules=("units",))
        with unittest.mock.patch.dict(os.environ, {"EVENT_HEALTH_URL": "http://health.test"}), unittest.mock.patch.object(watcher, "healthy", side_effect=SystemExit), self.assertRaises(SystemExit):
            self.poll()
        with unittest.mock.patch.dict(os.environ, {"EVENT_HEALTH_URL": "http://health.test"}), unittest.mock.patch.object(watcher, "healthy", side_effect=[False, True]), unittest.mock.patch.object(watcher, "fetch", side_effect=AssertionError("unexpected fetch")):
            watcher.poll(self.root, _MANIFEST_URL, "", self.token)
        self.assertEqual((self.root / "current").resolve().name, "old")
        self.assertEqual(json.loads((self.root / "event-status.json").read_bytes())["state"], "rolled_back")


if __name__ == "__main__":
    unittest.main()
