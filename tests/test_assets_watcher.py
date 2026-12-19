import base64
import contextlib
import errno
import hashlib
import importlib.util
import io
import json
import pathlib
import re
import sqlite3
import stat
import subprocess
import tempfile
import unittest
import unittest.mock
import zipfile

import item_bundle_fixtures

DOCKER = pathlib.Path(__file__).resolve().parents[1] / "docker"
WATCHER_SPEC = importlib.util.spec_from_file_location("assets_watcher", DOCKER / "assets-watcher.py")
assert WATCHER_SPEC is not None and WATCHER_SPEC.loader is not None
watcher = importlib.util.module_from_spec(WATCHER_SPEC)
WATCHER_SPEC.loader.exec_module(watcher)

_MANIFEST_URL = "https://releases.test/static/manifest.json"
_CONFIG_CHECKSUM = "a" * 64


class AssetsWatcherTest(unittest.TestCase):
    def setUp(self) -> None:
        self.directory = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = self.directory / "game-assets"
        self.releases = self.root / "releases"
        self.releases.mkdir(parents=True)
        self.current = self.root / "current"
        self.restart_token = self.directory / "restart.token"
        self.restart_token.write_text(f"{_CONFIG_CHECKSUM}\n")
        self.bundle = self.directory / "songs-bundle.zip"
        with zipfile.ZipFile(self.bundle, "w") as archive:
            archive.writestr("assets/song.wav", b"song")
        self.remote_manifest = self.directory / "manifest.json"

    def publish(self, revision: str) -> str:
        manifest = json.dumps(
            {
                "schema_version": 1,
                "base_client_version": "59.4",
                "revision": revision,
                "commit_sha": revision,
                "built_at": "2026-12-10T00:00:00Z",
                "modules": {
                    "songs": {
                        "bundle": self.bundle.name,
                        "sha256": hashlib.sha256(self.bundle.read_bytes()).hexdigest(),
                        "content_hash": "0" * 64,
                        "size": self.bundle.stat().st_size,
                    }
                },
            }
        )
        self.remote_manifest.write_text(manifest)
        return manifest

    def installed_release(self, revision: str) -> pathlib.Path:
        release = self.releases / revision
        release.mkdir()
        (release / "manifest.json").write_text(self.publish(revision))
        watcher.extract_bundle(self.bundle, release / "songs")
        return release

    def mirror_fetch(self, url: str, destination: pathlib.Path, _token: str) -> None:
        if url == _MANIFEST_URL:
            destination.write_bytes(self.remote_manifest.read_bytes())
        elif url == f"https://releases.test/static/{self.bundle.name}":
            destination.write_bytes(self.bundle.read_bytes())
        else:
            self.fail(f"Unexpected download {url}")

    def poll(self) -> None:
        watcher.poll(self.root, _MANIFEST_URL, "", self.restart_token)

    def test_rejects_zip_slip_and_symlinks_before_extracting(self) -> None:
        for entry, symbolic_link in (
            ("../outside", False),
            ("/outside", False),
            ("assets/../outside", False),
            (r"assets\..\outside", False),
            ("assets/link.wav", True),
        ):
            with self.subTest(entry=entry):
                member = zipfile.ZipInfo(entry)
                if symbolic_link:
                    member.create_system = 3
                    member.external_attr = (stat.S_IFLNK | 0o777) << 16
                with zipfile.ZipFile(self.bundle, "w") as archive:
                    archive.writestr("assets/valid.wav", b"valid")
                    archive.writestr(member, "../outside")
                destination = self.directory / "extract"
                with self.assertRaisesRegex(watcher.InvalidRelease, "Unsafe ZIP member"):
                    watcher.extract_bundle(self.bundle, destination)
                self.assertFalse(destination.exists())
                self.assertFalse((self.directory / "outside").exists())

    def test_rollback_to_previous_release_reuses_tree_without_preparing_modules(self) -> None:
        older = self.installed_release("older")
        previous = self.installed_release("previous")
        active = self.installed_release("active")
        watcher.link_history(active, previous, older)
        self.current.symlink_to(active)
        watcher.signal_release(self.restart_token, active.name)
        self.publish(previous.name)
        previous_inode = (previous / "songs" / "assets" / "song.wav").stat().st_ino

        with (
            unittest.mock.patch.object(watcher, "fetch", side_effect=self.mirror_fetch) as fetch,
            unittest.mock.patch.object(watcher, "prepare_module") as prepare,
        ):
            self.poll()
        self.assertEqual([call.args[0] for call in fetch.call_args_list], [_MANIFEST_URL])
        prepare.assert_not_called()
        self.assertEqual(self.current.resolve(), previous)
        self.assertEqual((previous / ".previous-1").resolve(), active)
        self.assertEqual((previous / ".previous-2").resolve(), older)
        self.assertEqual((previous / "songs" / "assets" / "song.wav").stat().st_ino, previous_inode)
        self.assertEqual(self.restart_token.read_text(), f"{_CONFIG_CHECKSUM}\nassets-revision=previous\n")

    def test_reconciles_swapped_revision_before_attempting_network_fetch(self) -> None:
        self.publish("next")
        replace = pathlib.Path.replace

        def interrupt_token_update(path: pathlib.Path, target: pathlib.Path) -> pathlib.Path:
            if target == self.restart_token:
                raise SystemExit("simulated exit between swap and signal")
            return replace(path, target)

        with (
            unittest.mock.patch.object(watcher, "fetch", side_effect=self.mirror_fetch),
            unittest.mock.patch.object(pathlib.Path, "replace", interrupt_token_update),
            self.assertRaisesRegex(SystemExit, "between swap and signal"),
        ):
            self.poll()
        self.assertEqual(self.current.resolve(), self.releases / "next")
        self.assertEqual(self.restart_token.read_text(), f"{_CONFIG_CHECKSUM}\n")

        with (
            unittest.mock.patch.object(watcher, "fetch", side_effect=OSError("offline")),
            self.assertRaisesRegex(OSError, "offline"),
        ):
            self.poll()
        self.assertEqual(self.restart_token.read_text(), f"{_CONFIG_CHECKSUM}\nassets-revision=next\n")

        with (
            unittest.mock.patch.object(watcher, "fetch", side_effect=self.mirror_fetch),
            unittest.mock.patch.object(watcher.tempfile, "NamedTemporaryFile") as write_token,
        ):
            self.poll()
        write_token.assert_not_called()

    def test_config_and_assets_each_preserve_other_restart_token_line(self) -> None:
        watcher.signal_release(self.restart_token, "first")
        self.assertEqual(self.restart_token.read_text(), f"{_CONFIG_CHECKSUM}\nassets-revision=first\n")

        config = self.directory / "config.toml"
        config.write_text("[main]\n")
        expected = hashlib.sha256(config.read_bytes()).hexdigest()
        script = (DOCKER / "entrypoint-config-watcher.sh").read_text()
        functions = []
        for name in ("stamp", "atomic_write", "signal_config_change"):
            definition = re.search(rf"^{name}\(\) \{{\n.*?^\}}", script, flags=re.MULTILINE | re.DOTALL)
            assert definition is not None
            functions.append(definition[0])
        test_script = "\n".join((*functions, "config=$1\nruntime=$2\nsignal_config_change"))
        subprocess.run(["bash", "-euo", "pipefail", "-c", test_script, "test", config, self.directory], check=True)

        self.assertEqual(self.restart_token.read_text(), f"{expected}\nassets-revision=first\n")
        watcher.signal_release(self.restart_token, "second")
        self.assertEqual(self.restart_token.read_text(), f"{expected}\nassets-revision=second\n")

    def test_incremental_reuse_copies_when_hardlink_is_unavailable(self) -> None:
        active = self.installed_release("active")
        self.current.symlink_to(active)
        self.publish("next")
        original = active / "songs" / "assets" / "song.wav"
        for error_code in (errno.EXDEV, errno.EMLINK):
            with self.subTest(error_code=error_code):
                revision = f"revision-{error_code}"
                self.publish(revision)
                with (
                    unittest.mock.patch.object(watcher, "fetch", side_effect=self.mirror_fetch) as fetch,
                    unittest.mock.patch.object(watcher.os, "link", side_effect=OSError(error_code, "hardlink failed")),
                ):
                    self.poll()
                self.assertEqual([call.args[0] for call in fetch.call_args_list], [_MANIFEST_URL])
                copied = self.current / "songs" / "assets" / "song.wav"
                self.assertEqual(copied.read_bytes(), original.read_bytes())
                self.assertNotEqual(copied.stat().st_ino, original.stat().st_ino)
                self.assertEqual(copied.stat().st_mtime_ns, original.stat().st_mtime_ns)

    def test_github_release_urls_resolve_to_authenticated_asset_downloads(self) -> None:
        browser = "https://github.com/Example/Assets/releases/download/latest-main/"
        release = "https://api.github.com/repos/Example/Assets/releases"

        def github_fetch(url: str, destination: pathlib.Path, _token: str, *, accept: str = "*/*") -> None:
            if url == f"{release}/tags/latest-main":
                self.assertEqual(accept, "application/vnd.github+json")
                destination.write_text(
                    json.dumps({"assets": [{"name": "manifest.json", "id": 1}, {"name": "songs-bundle.zip", "id": 2}]})
                )

        with unittest.mock.patch.object(watcher, "fetch", side_effect=github_fetch) as fetch:
            fetch_release = watcher.release_fetcher(f"{browser}manifest.json", "private-token", self.directory)
            fetch_release(f"{browser}manifest.json", self.remote_manifest)
            fetch_release(f"{browser}songs-bundle.zip", self.bundle)
            fetch_release("https://mirror.test/songs-bundle.zip", self.bundle)
            public_fetch = watcher.release_fetcher(f"{browser}manifest.json", "", self.directory)
            public_fetch(f"{browser}manifest.json", self.remote_manifest)

        self.assertEqual(
            fetch.call_args_list,
            [
                unittest.mock.call(
                    f"{release}/tags/latest-main",
                    self.directory / "github-release.json",
                    "private-token",
                    accept="application/vnd.github+json",
                ),
                unittest.mock.call(
                    f"{release}/assets/1", self.remote_manifest, "private-token", accept="application/octet-stream"
                ),
                unittest.mock.call(
                    f"{release}/assets/2", self.bundle, "private-token", accept="application/octet-stream"
                ),
                unittest.mock.call("https://mirror.test/songs-bundle.zip", self.bundle, ""),
                unittest.mock.call(f"{browser}manifest.json", self.remote_manifest, ""),
            ],
        )


class MultiModuleAssetsTest(AssetsWatcherTest):
    def setUp(self) -> None:
        super().setUp()
        database = self.directory / "item.db_"
        item_bundle_fixtures.create_database(database)
        self.item_metadata = item_bundle_fixtures.metadata(database)
        self.database_bytes = database.read_bytes()
        self.package_name = f"client/update/item_db_{hashlib.sha256(self.database_bytes).hexdigest()[:8]}.zip"

    def item_files(self, database: bytes | None = None) -> dict[str, bytes]:
        database = self.database_bytes if database is None else database
        package = io.BytesIO()
        with zipfile.ZipFile(package, "w") as archive:
            archive.writestr(zipfile.ZipInfo("db/item/item.db_"), database)
        metadata = self.item_metadata
        return {
            "item.db_": database,
            "catalog_meta.json": json.dumps(metadata).encode(),
            "assets_manifest.json": b'{"assets": {}}',
            f"client/update/item_db_{hashlib.sha256(database).hexdigest()[:8]}.zip": package.getvalue(),
        }

    def publish_all(self, revision: str) -> dict:
        manifest = json.loads(self.publish(revision))
        for name in ("previews", "items"):
            bundle = self.directory / f"{name}-bundle.zip"
            preview_files = {
                "module.json": json.dumps({"schema_version": 1, "module": "previews", "base_client_version": "59.4"}).encode(),
                "manifest.json": json.dumps({"schema_version": 1, "items": {}}).encode(),
            }
            with zipfile.ZipFile(bundle, "w") as archive:
                for path, content in (self.item_files() if name == "items" else preview_files).items():
                    archive.writestr(zipfile.ZipInfo(path), content)
            manifest["modules"][name] = {
                "bundle": bundle.name,
                "size": bundle.stat().st_size,
                "sha256": hashlib.sha256(bundle.read_bytes()).hexdigest(),
            }
        self.remote_manifest.write_text(json.dumps(manifest))
        return manifest

    def fetch_all(self, url: str, destination: pathlib.Path, _token: str) -> None:
        name = url.rsplit("/", 1)[-1]
        source = self.remote_manifest if name == "manifest.json" else self.directory / name
        destination.write_bytes(source.read_bytes())

    def test_publishes_three_modules_and_reuses_unchanged_item_bundle(self):
        self.publish_all("first")
        with unittest.mock.patch.object(watcher, "fetch", side_effect=self.fetch_all):
            self.poll()
        self.assertEqual((self.current / "items/item.db_").read_bytes(), self.database_bytes)
        self.assertTrue((self.current / "songs/assets/song.wav").is_file())
        self.assertTrue((self.current / "previews/manifest.json").is_file())
        self.assertTrue((self.current / "items" / self.package_name).is_file())
        self.publish_all("second")
        with unittest.mock.patch.object(watcher, "fetch", side_effect=self.fetch_all) as fetch:
            self.poll()
        self.assertEqual([call.args[0] for call in fetch.call_args_list], [_MANIFEST_URL])
        self.assertEqual(self.current.resolve().name, "second")
        self.assertEqual((self.current / ".previous-1").resolve().name, "first")

    def test_invalid_last_module_preserves_entire_active_release(self):
        self.publish_all("good")
        with unittest.mock.patch.object(watcher, "fetch", side_effect=self.fetch_all):
            self.poll()
        active = self.current.resolve()
        token = self.restart_token.read_bytes()
        for reason in ("checksum", "unsafe_zip", "size"):
            with self.subTest(reason=reason):
                manifest = self.publish_all("bad-" + reason)
                module = manifest["modules"]["items"]
                if reason == "checksum":
                    module["sha256"] = "f" * 64
                elif reason == "size":
                    module["size"] += 1
                else:
                    with zipfile.ZipFile(self.directory / "items-bundle.zip", "w") as archive:
                        archive.writestr("../escape", b"bad")
                    module["sha256"] = hashlib.sha256((self.directory / "items-bundle.zip").read_bytes()).hexdigest()
                    module["size"] = (self.directory / "items-bundle.zip").stat().st_size
                self.remote_manifest.write_text(json.dumps(manifest))
                with (
                    unittest.mock.patch.object(watcher, "fetch", side_effect=self.fetch_all),
                    self.assertRaises(watcher.InvalidRelease),
                ):
                    self.poll()
                self.assertEqual(self.current.resolve(), active)
                self.assertEqual(self.restart_token.read_bytes(), token)
                self.assertEqual((self.current / "items/item.db_").read_bytes(), self.database_bytes)
                self.assertFalse((self.releases / manifest["revision"]).exists())

    def test_invalid_item_contents_never_activate_even_with_valid_bundle_checksum(self):
        self.publish_all("good")
        with unittest.mock.patch.object(watcher, "fetch", side_effect=self.fetch_all):
            self.poll()
        active = self.current.resolve()
        restart = self.restart_token.read_bytes()
        incomplete = self.directory / "missing-table.db"
        with contextlib.closing(sqlite3.connect(incomplete)) as database, database:
            database.execute("CREATE TABLE kg_item_m (item_id INTEGER)")
        for failure in (
            "empty",
            "truncated",
            "corrupt",
            "missing table",
            "missing metadata",
            "bad metadata",
            "missing package",
            "bad package",
            "wrong payload",
        ):
            with self.subTest(failure=failure):
                manifest = self.publish_all("invalid-" + failure.replace(" ", "-"))
                if failure in ("empty", "truncated", "corrupt", "missing table"):
                    content = {
                        "empty": b"",
                        "truncated": self.database_bytes[:100],
                        "corrupt": b"invalid SQLite",
                        "missing table": incomplete.read_bytes(),
                    }[failure]
                    files = self.item_files(content)
                else:
                    files = self.item_files()
                    if failure == "missing metadata":
                        del files["catalog_meta.json"]
                    elif failure == "bad metadata":
                        files["catalog_meta.json"] = b"invalid JSON"
                    elif failure == "missing package":
                        del files[self.package_name]
                    elif failure == "bad package":
                        files[self.package_name] = b"invalid ZIP"
                    elif failure == "wrong payload":
                        output = io.BytesIO()
                        with zipfile.ZipFile(output, "w") as archive:
                            archive.writestr("db/item/item.db_", b"x" * len(self.database_bytes))
                        files[self.package_name] = output.getvalue()
                bundle = self.directory / "items-bundle.zip"
                with zipfile.ZipFile(bundle, "w") as archive:
                    for name, content in files.items():
                        archive.writestr(name, content)
                manifest["modules"]["items"]["sha256"] = hashlib.sha256(bundle.read_bytes()).hexdigest()
                manifest["modules"]["items"]["size"] = bundle.stat().st_size
                self.remote_manifest.write_text(json.dumps(manifest))
                with (
                    unittest.mock.patch.object(watcher, "fetch", side_effect=self.fetch_all),
                    self.assertRaisesRegex(watcher.InvalidRelease, "Invalid items bundle"),
                ):
                    self.poll()
                self.assertEqual(self.current.resolve(), active)
                self.assertEqual(self.restart_token.read_bytes(), restart)
                self.assertEqual((self.current / "items/item.db_").read_bytes(), self.database_bytes)
                self.assertFalse((self.releases / manifest["revision"]).exists())

    def test_unreadable_item_archives_preserve_active_release(self):
        self.publish_all("good")
        original = (self.directory / "items-bundle.zip").read_bytes()
        with unittest.mock.patch.object(watcher, "fetch", side_effect=self.fetch_all):
            self.poll()
        active = self.current.resolve()
        restart = self.restart_token.read_bytes()
        for label, content in (("empty", b""), ("truncated", original[:30]), ("corrupt", b"not ZIP")):
            with self.subTest(label=label):
                manifest = self.publish_all("bad-archive-" + label)
                bundle = self.directory / "items-bundle.zip"
                bundle.write_bytes(content)
                manifest["modules"]["items"]["size"] = len(content)
                manifest["modules"]["items"]["sha256"] = hashlib.sha256(content).hexdigest()
                self.remote_manifest.write_text(json.dumps(manifest))
                with (
                    unittest.mock.patch.object(watcher, "fetch", side_effect=self.fetch_all),
                    self.assertRaises(zipfile.BadZipFile),
                ):
                    self.poll()
                self.assertEqual(self.current.resolve(), active)
                self.assertEqual(self.restart_token.read_bytes(), restart)
                self.assertEqual((self.current / "items/item.db_").read_bytes(), self.database_bytes)

    def test_complete_catalog_and_asset_requirements_before_activation(self):
        self.publish_all("good")
        with unittest.mock.patch.object(watcher, "fetch", side_effect=self.fetch_all):
            self.poll()
        active = self.current.resolve()
        restart = self.restart_token.read_bytes()
        png = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAQAAAACCAIAAADwyuo0AAAAC0lEQVR4nGNgwAUAABoAAbw84EEAAAAASUVORK5CYII="
        )
        for failure in (*item_bundle_fixtures.STRUCTURAL_FAILURES, *item_bundle_fixtures.ASSET_FAILURES):
            with self.subTest(failure=failure):
                directory = self.directory / failure
                item_bundle_fixtures.create_bundle(directory)
                if failure in item_bundle_fixtures.STRUCTURAL_FAILURES:
                    item_bundle_fixtures.break_structure(directory, failure)
                else:
                    item_bundle_fixtures.break_assets(directory, failure, png)
                manifest = self.publish_all("rejected-" + failure.replace(" ", "-"))
                bundle = self.directory / "items-bundle.zip"
                with zipfile.ZipFile(bundle, "w") as archive:
                    for path in sorted(directory.rglob("*")):
                        if path.is_file():
                            archive.write(path, path.relative_to(directory).as_posix())
                manifest["modules"]["items"]["sha256"] = hashlib.sha256(bundle.read_bytes()).hexdigest()
                manifest["modules"]["items"]["size"] = bundle.stat().st_size
                self.remote_manifest.write_text(json.dumps(manifest))
                with (
                    unittest.mock.patch.object(watcher, "fetch", side_effect=self.fetch_all),
                    self.assertRaises(watcher.InvalidRelease),
                ):
                    self.poll()
                self.assertEqual(self.current.resolve(), active)
                self.assertEqual(self.restart_token.read_bytes(), restart)

    def test_complete_catalog_with_icon_package_activates(self):
        directory = self.directory / "with-icons"
        item_bundle_fixtures.create_bundle(directory)
        png = base64.b64decode(
            "iVBORw0KGgoAAAANSUhEUgAAAAQAAAACCAIAAADwyuo0AAAAC0lEQVR4nGNgwAUAABoAAbw84EEAAAAASUVORK5CYII="
        )
        package, filename = item_bundle_fixtures.install_asset(directory, png)
        manifest = self.publish_all("with-icons")
        bundle = self.directory / "items-bundle.zip"
        with zipfile.ZipFile(bundle, "w") as archive:
            for path in directory.rglob("*"):
                if path.is_file():
                    archive.write(path, path.relative_to(directory).as_posix())
        manifest["modules"]["items"]["sha256"] = hashlib.sha256(bundle.read_bytes()).hexdigest()
        manifest["modules"]["items"]["size"] = bundle.stat().st_size
        self.remote_manifest.write_text(json.dumps(manifest))
        with unittest.mock.patch.object(watcher, "fetch", side_effect=self.fetch_all):
            self.poll()
        self.assertEqual((self.current / "items" / filename).read_bytes(), png)
        self.assertTrue((self.current / "items/client/update" / package.name).is_file())


class EventRecoveryTest(unittest.TestCase):
    def test_failed_initial_install_recovers_empty(self):
        root = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        (root / "current").symlink_to("releases/new")
        with unittest.mock.patch.object(
            watcher, "healthy", side_effect=[False, True]
        ) as health:
            self.assertFalse(
                watcher.finish_update(root, "new", None, root / "restart.token")
            )
            health.assert_called_with("empty")
        self.assertFalse((root / "current").is_symlink())
        self.assertEqual(
            json.loads((root / "event-status.json").read_bytes())["state"],
            "rolled_back",
        )

    def test_failed_upgrade_restores_healthy_revision(self):
        root = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        old = root / "releases/old"
        old.mkdir(parents=True)
        (root / "current").symlink_to("releases/new")
        with unittest.mock.patch.object(watcher, "healthy", side_effect=[False, True]):
            self.assertFalse(
                watcher.finish_update(root, "new", old, root / "restart.token")
            )
        self.assertEqual((root / "current").resolve(), old.resolve())
        self.assertIn("assets-revision=old", (root / "restart.token").read_text())
