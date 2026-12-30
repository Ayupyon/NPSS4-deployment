"""Exercise release preflight, token safety, health gating, and HTTP routing."""

import contextlib
import importlib.util
import io
import json
import os
import pathlib
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.error
import urllib.request
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]


def load_module(name, path):
    if sys.platform == "win32":
        fake = types.ModuleType("fcntl")
        fake.LOCK_SH, fake.LOCK_EX, fake.LOCK_NB = 1, 2, 4
        fake.flock = lambda *args: None
        with mock.patch.dict(sys.modules, {"fcntl": fake}):
            return load_python(name, path)
    return load_python(name, path)


def load_python(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


init = load_module("deployment_init", ROOT / "docker/entrypoint-assets-init.py")


class ComposeEntrypointTest(unittest.TestCase):
    """Check the real service definition used by compose run with flags."""

    expected_entrypoint = [
        "/usr/bin/tini", "-g", "--",
        "/opt/venv/bin/python", "/deploy/entrypoint-assets-init.py",
    ]

    def test_yaml_keeps_initializer_in_entrypoint(self):
        source = (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
        match = re.search(
            r"(?ms)^  assets-init:\s*\n(.*?)(?=^  [^\s][^:\n]*:\s*\n|\Z)",
            source,
        )
        self.assertIsNotNone(match, "assets-init service is missing")
        section = match.group(1)
        entrypoints = re.findall(r"(?m)^    entrypoint:\s*(.+)$", section)
        commands = re.findall(r"(?m)^    command:\s*(.+)$", section)
        self.assertEqual(len(entrypoints), 1)
        self.assertEqual(len(commands), 1)
        self.assertEqual(json.loads(entrypoints[0]), self.expected_entrypoint)
        # An empty command prevents the image's default CMD from being inherited.
        self.assertEqual(json.loads(commands[0]), [])

    def test_compose_renders_initializer_entrypoint(self):
        binary = os.environ.get("COMPOSE_TEST_BINARY")
        if binary:
            compose = [binary]
        elif shutil.which("docker"):
            compose = [shutil.which("docker"), "compose"]
            version = subprocess.run(compose + ["version"], capture_output=True, text=True, encoding="utf-8", check=False)
            if version.returncode:
                self.skipTest("Docker Compose plugin is not available")
        elif shutil.which("docker-compose"):
            compose = [shutil.which("docker-compose")]
        else:
            self.skipTest("Compose executable is not available")

        for label, extra in (
            ("explicit", {
                "BASE_ASSETS_REPO": "",
                "WEB_REPO": "",
                "STATIC_ASSETS_DIR": "release_cache",
                "ALLOW_ONLINE_INSTALL": "false",
                "GITHUB_TOKEN": "",
            }),
            ("minimal", {}),
        ):
            with self.subTest(case=label):
                environment = {
                    key: value
                    for key, value in os.environ.items()
                    if key not in (
                        "BASE_ASSETS_REPO", "WEB_REPO", "STATIC_ASSETS_DIR",
                        "ALLOW_ONLINE_INSTALL", "GITHUB_TOKEN",
                        "CADDY_BIND_HOST", "CADDY_HOST_PORT", "CADDY_PORT",
                    )
                }
                environment.update(
                    SERVER_IMAGE="registry.invalid/server:v1.2.3",
                    BASE_ASSETS_TAG="v59.4.0-resources",
                    WEB_TAG="v1.2.3",
                    **extra,
                )
                result = subprocess.run(
                    compose + ["-f", "docker-compose.yml", "config", "--format", "json"],
                    cwd=ROOT, env=environment, capture_output=True, text=True, encoding="utf-8", check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                rendered = json.loads(result.stdout)
                services = rendered["services"]
                init_service = services["assets-init"]
                self.assertEqual(init_service.get("entrypoint"), self.expected_entrypoint)
                self.assertEqual(init_service.get("command"), [])
                targets = {vol["target"] for vol in init_service.get("volumes", [])}
                self.assertIn("/srv/release-cache", targets)
                self.assertNotIn("/srv/offline", targets)
                self.assertFalse(services["npps4"].get("ports"))
                caddy_ports = services["caddy"].get("ports", [])
                self.assertEqual(len(caddy_ports), 1)
                self.assertEqual(str(caddy_ports[0].get("published")), "8080")
                self.assertEqual(int(caddy_ports[0].get("target")), 8080)
                self.assertEqual(caddy_ports[0].get("host_ip"), "127.0.0.1")


def _make_valid_base_release(tree_dir, tag):
    release = tree_dir / "releases" / tag
    release.mkdir(parents=True, exist_ok=True)
    for filename in init.RESOURCE_DATABASES:
        db_path = release / filename
        db_path.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.closing(sqlite3.connect(db_path)) as db:
            db.execute("CREATE TABLE IF NOT EXISTS meta (id INTEGER PRIMARY KEY)")
            db.commit()
    preview_rel = "images/ab/" + "ab" * 32 + ".webp"
    preview_path = release / "previews" / preview_rel
    preview_path.parent.mkdir(parents=True, exist_ok=True)
    preview_path.write_bytes(b"webp")
    shards = [{"bundle": "previews-shard-000.zip", "size": 10, "sha256": "0" * 64, "files": [preview_rel]}]
    (release / "previews" / "manifest.json").write_text(json.dumps({"shards": shards}), encoding="utf-8")
    modules = {name: {"bundle": f"{name}-bundle.zip", "size": 10, "sha256": "0" * 64} for name in init.RESOURCE_MODULES}
    modules["previews"]["shards"] = shards
    (release / "manifest.json").write_text(
        json.dumps({"schema_version": 2, "release_tag": tag, "modules": modules}),
        encoding="utf-8",
    )
    return release


def _make_valid_web_release(tree_dir, tag):
    release = tree_dir / "releases" / tag
    release.mkdir(parents=True, exist_ok=True)
    (release / "index.html").write_text("<html></html>", encoding="utf-8")
    return release


class SelectionTest(unittest.TestCase):
    def setUp(self):
        self.cache = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        patch = mock.patch.object(init, "CACHE", self.cache)
        patch.start()
        self.addCleanup(patch.stop)
        self.environment = {
            "SERVER_IMAGE": "registry.invalid/project/server:v1.2.3",
            "BASE_ASSETS_TAG": "v59.4.0-resources",
            "WEB_TAG": "v2.3.4",
            "BASE_ASSETS_REPO": "",
            "WEB_REPO": "",
            "ALLOW_ONLINE_INSTALL": "true",
            "GITHUB_TOKEN": "private-secret",
        }

    def test_remote_defaults_and_exact_versions(self):
        sources = init.validate_selection(self.environment)
        self.assertEqual(sources["BASE_ASSETS"], ("--repo", "Ayupyon/NPPS4-base-assets"))
        self.assertEqual(sources["WEB"], ("--repo", "Ayupyon/NPPS4-web-management-frontend"))
        custom = dict(self.environment, BASE_ASSETS_REPO="sample/base", WEB_REPO="sample/web")
        sources = init.validate_selection(custom)
        self.assertEqual(sources["BASE_ASSETS"], ("--repo", "sample/base"))
        self.assertEqual(sources["WEB"], ("--repo", "sample/web"))
        for name, values in {
            "SERVER_IMAGE": ("registry.invalid/server:latest", "registry.invalid/server:v1.2.3-rc1", "registry.invalid/server:master"),
            "BASE_ASSETS_TAG": ("v59.4.0", "v59.4.0-resources-extra", "latest"),
            "WEB_TAG": ("v2.3.4-rc1", "latest", "v2.03.4"),
            "ALLOW_ONLINE_INSTALL": ("yes", "1", "invalid"),
        }.items():
            for value in values:
                with self.subTest(name=name, value=value):
                    environment = dict(self.environment, **{name: value})
                    with self.assertRaises(ValueError):
                        init.validate_selection(environment)

    def test_offline_dir_resolution_and_empty_dir_handling(self):
        base_offline = self.cache / "offline" / "base-assets"
        web_offline = self.cache / "offline" / "web"
        base_offline.mkdir(parents=True)
        web_offline.mkdir(parents=True)
        # Empty offline directories are treated as absent.
        sources = init.validate_selection(self.environment)
        self.assertEqual(sources["BASE_ASSETS"], ("--repo", "Ayupyon/NPPS4-base-assets"))
        self.assertEqual(sources["WEB"], ("--repo", "Ayupyon/NPPS4-web-management-frontend"))
        with self.assertRaisesRegex(ValueError, "ALLOW_ONLINE_INSTALL=true"):
            init.validate_selection(dict(self.environment, ALLOW_ONLINE_INSTALL="false"))

        (base_offline / "manifest.json").write_text("{}", encoding="utf-8")
        (web_offline / "web-management-dist.zip").write_bytes(b"zip")
        sources = init.validate_selection(dict(self.environment, ALLOW_ONLINE_INSTALL="false"))
        self.assertEqual(sources["BASE_ASSETS"], ("--from-dir", str(base_offline)))
        self.assertEqual(sources["WEB"], ("--from-dir", str(web_offline)))

    def test_installed_releases_reused_when_online_disabled(self):
        base_release = _make_valid_base_release(self.cache / "base-assets", "v59.4.0-resources")
        web_release = _make_valid_web_release(self.cache / "web", "v2.3.4")
        sources = init.validate_selection(dict(self.environment, ALLOW_ONLINE_INSTALL="false"))
        self.assertEqual(sources["BASE_ASSETS"], ("installed", str(base_release.resolve())))
        self.assertEqual(sources["WEB"], ("installed", str(web_release.resolve())))

    def test_corrupted_installed_releases_fail_loudly(self):
        for case in ("missing_db", "bad_sqlite", "missing_preview", "tag_mismatch", "symlink", "missing_index"):
            with self.subTest(case=case):
                cache = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
                base_release = _make_valid_base_release(cache / "base-assets", "v59.4.0-resources")
                web_release = _make_valid_web_release(cache / "web", "v2.3.4")
                if case == "missing_db":
                    (base_release / "units/unit.db_").unlink()
                elif case == "bad_sqlite":
                    (base_release / "items/item.db_").write_bytes(b"not sqlite")
                elif case == "missing_preview":
                    preview = next((base_release / "previews/images").rglob("*.webp"))
                    preview.unlink()
                elif case == "tag_mismatch":
                    manifest = json.loads((base_release / "manifest.json").read_text(encoding="utf-8"))
                    manifest["release_tag"] = "v1.0.0-resources"
                    (base_release / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
                elif case == "symlink":
                    (web_release / "extra-link").symlink_to(web_release / "index.html")
                elif case == "missing_index":
                    (web_release / "index.html").unlink()
                with self.assertRaises(ValueError):
                    init.validate_selection(self.environment, cache=cache)

    def test_symlink_or_file_offline_dirs_rejected(self):
        other = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.cache / "offline").symlink_to(other)
        with self.assertRaisesRegex(ValueError, "symlink"):
            init.validate_selection(self.environment)
        (self.cache / "offline").unlink()
        (self.cache / "offline").mkdir()
        (self.cache / "offline" / "web").write_text("not a dir", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "directory"):
            init.validate_selection(self.environment)

    def test_invalid_slug_rejected(self):
        for slug in ("broken", "../bad", "a/..", "https://invalid"):
            with self.subTest(slug=slug), self.assertRaises(ValueError):
                init.validate_selection(dict(self.environment, WEB_REPO=slug))


class ConfigurationTest(unittest.TestCase):
    def setUp(self):
        self.directory = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.keys = self.directory / "keys"
        self.keys.mkdir()
        self.key = self.keys / "private.pem"
        self.key.write_bytes(b"unique")
        self.default = self.directory / "default.pem"
        self.default.write_bytes(b"bundled")
        self.config = self.directory / "config.toml"
        self.make_config(self.key)

    def make_config(self, key):
        lines = ["[main]", f'server_private_key = "{key.as_posix()}"', 'server_private_key_password = "toml-password"', "[static_assets]"]
        lines.extend(f'{name} = "{value}"' for name, value in init.EXPECTED.items())
        self.config.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def fake_rsa(self):
        rsa = types.ModuleType("RSA")

        def import_key(data, passphrase=None):
            result = types.SimpleNamespace(n=1 if data == b"bundled" else 2, e=65537, has_private=lambda: data != b"public")
            if data == b"encrypted" and passphrase != "toml-password":
                raise ValueError("bad password")
            return result

        rsa.import_key = import_key
        cryptodome = types.ModuleType("Cryptodome")
        publickey = types.ModuleType("Cryptodome.PublicKey")
        publickey.RSA = rsa
        return {"Cryptodome": cryptodome, "Cryptodome.PublicKey": publickey, "Cryptodome.PublicKey.RSA": rsa}

    def validate(self):
        with mock.patch.dict(sys.modules, self.fake_rsa()), mock.patch.object(init.subprocess, "run") as run:
            init.validate_local_config(self.config, self.keys, self.default)
            self.assertIn("--validate-config", run.call_args.args[0])

    def test_valid_key_and_toml_password(self):
        self.key.write_bytes(b"encrypted")
        with mock.patch.dict(os.environ, {}, clear=True):
            self.validate()

    def test_bundled_private_key_even_if_renamed_is_rejected(self):
        self.key.write_bytes(b"bundled")
        with self.assertRaisesRegex(ValueError, "distinct"):
            self.validate()

    def test_public_key_and_escape_are_rejected(self):
        self.key.write_bytes(b"public")
        with self.assertRaisesRegex(ValueError, "private"):
            self.validate()
        self.make_config(self.default)
        with self.assertRaisesRegex(ValueError, "inside /keys"):
            self.validate()

    def test_missing_or_wrong_static_paths_rejected_before_fetcher(self):
        self.config.write_text('[main]\nserver_private_key = "' + self.key.as_posix() + '"\n')
        with mock.patch.object(init.subprocess, "run") as fetcher, self.assertRaises(ValueError):
            init.validate_local_config(self.config, self.keys, self.default)
        fetcher.assert_not_called()


class TokenAndInstallTest(unittest.TestCase):
    def setUp(self):
        self.directory = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.runtime = self.directory / "runtime"
        self.runtime.mkdir()
        self.patch_runtime = mock.patch.object(init, "RUNTIME", self.runtime)
        self.patch_runtime.start()
        self.addCleanup(self.patch_runtime.stop)

    def test_reload_preserves_compiler_generation(self):
        token = self.runtime / "restart.token"
        token.write_text("config=old\nassets-revision=r3-abc\nextra\n")
        init.update_token(reload_config=True)
        lines = token.read_text().splitlines()
        self.assertNotEqual(lines[0], "config=old")
        self.assertEqual(lines[1:], ["assets-revision=r3-abc", "extra"])

    def test_invalid_token_remains_unchanged(self):
        token = self.runtime / "restart.token"
        token.write_text("\nassets-revision=r3\n")
        with self.assertRaises(ValueError):
            init.update_token(reload_config=True)
        self.assertEqual(token.read_text(), "\nassets-revision=r3\n")

    def run_main(self, arguments, calls, sources=None, cache=None):
        if sources is None:
            sources = {"BASE_ASSETS": ("--repo", "sample/base"), "WEB": ("--repo", "sample/web")}
        environment = {"BASE_ASSETS_TAG": "v59.4.0-resources", "WEB_TAG": "v1.0.0", "NPPS_KEY_PASSWORD": ""}
        with mock.patch.dict(os.environ, environment, clear=True), \
             mock.patch.object(sys, "argv", ["initializer", *arguments]), \
             mock.patch.object(init, "validate_selection", return_value=sources) as select, \
             mock.patch.object(init, "validate_local_config") as validate, \
             mock.patch.object(init.subprocess, "run", side_effect=calls), \
             mock.patch.object(init, "CACHE", self.directory / "cache" if cache is None else cache):
            code = init.main()
            self.assertNotIn("NPPS_KEY_PASSWORD", os.environ)
            return code, select, validate

    def test_failure_leaves_cache_marker_and_stops_after_second_fetch(self):
        calls = mock.Mock(side_effect=[None, subprocess.CalledProcessError(1, ["fetch"])])
        code, _, _ = self.run_main([], calls)
        self.assertEqual(code, 1)
        self.assertEqual(calls.call_count, 2)
        self.assertTrue((self.runtime / "release-in-progress").exists())
        self.assertFalse((self.runtime / "restart.token").exists())

    def test_success_calls_two_fetchers_and_removes_marker(self):
        calls = mock.Mock()
        code, _, _ = self.run_main([], calls)
        self.assertEqual(code, 0)
        self.assertEqual(calls.call_count, 2)
        self.assertIn("resources", calls.call_args_list[0].args[0])
        self.assertIn("web", calls.call_args_list[1].args[0])
        self.assertIn("--keep", calls.call_args_list[0].args[0])
        self.assertFalse((self.runtime / "release-in-progress").exists())
        self.assertTrue((self.runtime / "restart.token").read_text().splitlines()[0])

    def test_installed_releases_activate_and_update_previous_without_fetch(self):
        cache = self.directory / "cache"
        base_old = _make_valid_base_release(cache / "base-assets", "v59.3.0-resources")
        base_new = _make_valid_base_release(cache / "base-assets", "v59.4.0-resources")
        web_new = _make_valid_web_release(cache / "web", "v1.0.0")
        (cache / "base-assets" / "current").symlink_to(pathlib.Path("releases") / base_old.name)
        (cache / "web" / "current").symlink_to(pathlib.Path("releases") / web_new.name)
        calls = mock.Mock()
        sources = {
            "BASE_ASSETS": ("installed", str(base_new.resolve())),
            "WEB": ("installed", str(web_new.resolve())),
        }
        code, _, _ = self.run_main([], calls, sources=sources, cache=cache)
        self.assertEqual(code, 0)
        calls.assert_not_called()
        self.assertEqual((cache / "base-assets" / "current").resolve(), base_new.resolve())
        self.assertEqual((cache / "base-assets" / ".previous-1").resolve(), base_old.resolve())
        self.assertEqual((cache / "web" / "current").resolve(), web_new.resolve())
        self.assertFalse((cache / "web" / ".previous-1").exists())
        self.assertFalse((self.runtime / "release-in-progress").exists())
        self.assertTrue((self.runtime / "restart.token").read_text().splitlines()[0])

    def test_mixed_installed_and_fetched_mode(self):
        cache = self.directory / "cache"
        base_new = _make_valid_base_release(cache / "base-assets", "v59.4.0-resources")
        calls = mock.Mock()
        sources = {
            "BASE_ASSETS": ("installed", str(base_new.resolve())),
            "WEB": ("--repo", "sample/web"),
        }
        code, _, _ = self.run_main([], calls, sources=sources, cache=cache)
        self.assertEqual(code, 0)
        self.assertEqual(calls.call_count, 1)
        self.assertIn("web", calls.call_args_list[0].args[0])
        self.assertEqual((cache / "base-assets" / "current").resolve(), base_new.resolve())
        self.assertFalse((self.runtime / "release-in-progress").exists())

    def test_reload_never_checks_offline_sources(self):
        code, select, validate = self.run_main(["--reload"], mock.Mock())
        self.assertEqual(code, 0)
        select.assert_not_called()
        validate.assert_called_once()


class HealthGateTest(unittest.TestCase):
    def test_rejects_old_process_even_if_upstream_reports_new_revision(self):
        with mock.patch.dict(os.environ, {"NPPS4_START_TOKEN": "config=one\nassets-revision=old"}):
            gate = load_python("health_gate", ROOT / "docker/health-gate.py")
        with tempfile.TemporaryDirectory() as temporary:
            gate.TOKEN = pathlib.Path(temporary) / "restart.token"
            gate.TOKEN.write_bytes(b"config=one\nassets-revision=old\n")
            response = mock.MagicMock()
            response.__enter__.return_value.status = 200
            response.__enter__.return_value.read.return_value = b'{"revision":"new"}'
            server = gate.http.server.ThreadingHTTPServer(("127.0.0.1", 0), gate.Handler)
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            self.addCleanup(worker.join, 2)
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            address = f"http://127.0.0.1:{server.server_port}/event-health"
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with mock.patch.object(gate.urllib.request, "urlopen", return_value=response):
                with opener.open(address) as result:
                    self.assertEqual(result.status, 200)
                gate.TOKEN.write_bytes(b"config=one\nassets-revision=new\n")
                with self.assertRaises(urllib.error.HTTPError) as failure:
                    opener.open(address)
                self.assertEqual(failure.exception.code, 503)
            # Apply keeps /event-health open while gating /server_info.json.
            gate.TOKEN.write_bytes(b"config=one\nassets-revision=old\n")
            def upstream(url, timeout):
                if url.endswith("/server_info.json"):
                    raise urllib.error.HTTPError(url, 503, "checking", {}, None)
                return response
            with mock.patch.object(gate.urllib.request, "urlopen", side_effect=upstream):
                with opener.open(address) as result:
                    self.assertEqual(result.status, 200)
                with self.assertRaises(urllib.error.HTTPError) as failure:
                    opener.open(address.replace("/event-health", "/ready"))
                self.assertEqual(failure.exception.code, 503)


class CaddyRoutingTest(unittest.TestCase):
    def test_public_paths_fallback_and_update_marker(self):
        binary = os.environ.get("CADDY_TEST_BINARY")
        if not binary:
            candidate = ROOT.parent / "tools" / ("caddy.exe" if os.name == "nt" else "caddy")
            binary = str(candidate) if candidate.exists() else shutil.which("caddy")
        if not binary:
            self.skipTest("Caddy executable not available")
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = pathlib.Path(temporary)
            for relative, content in {
                "compiled/current/items/assets/card.png": b"current",
                "compiled/.previous-1/items/assets/old.png": b"previous",
                "release-cache/base-assets/current/items/assets/base.png": b"base",
                "release-cache/base-assets/current/items/assets/card.png": b"base-card",
                "compiled/current/items/assets/private.sqlite": b"private",
                "compiled/current/events/client/private.json": b"private",
                "release-cache/web/current/index.html": b"web",
                "release-cache/web/current/assets/app.js": b"script",
            }.items():
                path = root / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(content)
            (root / "runtime").mkdir()
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                tunnel_port = sock.getsockname()[1]
            config = (ROOT / "docker/Caddyfile").read_text(encoding="utf-8")
            config = config.replace("auto_https off", "auto_https off\n    admin off")
            config = config.replace("/srv/release-cache/web/current", (root / "release-cache/web/current").as_posix())
            config = config.replace("root /srv", "root " + root.as_posix())
            config = config.replace("root * /srv", "root * " + root.as_posix())
            path = root / "Caddyfile"
            path.write_text(config, encoding="utf-8")
            environment = dict(os.environ, CADDY_PORT=str(port), CADDY_TUNNEL_PORT=str(tunnel_port))
            process = subprocess.Popen([binary, "run", "--config", str(path)], env=environment, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                def get(path):
                    try:
                        with opener.open(f"http://127.0.0.1:{port}" + path, timeout=2) as response:
                            return response.status, response.read()
                    except urllib.error.HTTPError as error:
                        return error.code, error.read()
                for _ in range(100):
                    try:
                        if get("/__caddy_health")[0] == 200:
                            break
                    except OSError:
                        time.sleep(0.05)
                else:
                    self.fail("Caddy did not start")
                for path, expected in (
                    ("/game-assets/items/assets/card.png", b"current"),
                    ("/game-assets/items/assets/old.png", b"previous"),
                    ("/game-assets/items/assets/base.png", b"base"),
                    ("/admin/", b"web"),
                ):
                    self.assertEqual(get(path), (200, expected), path)
                for path in ("/game-assets/items/assets/private.sqlite", "/game-assets/events/client/private.json", "/game-assets/items/assets/missing.png", "/admin/assets/missing.js", "/admin/.git/config"):
                    self.assertEqual(get(path)[0], 404, path)
                (root / "runtime/release-in-progress").write_text("incomplete")
                self.assertEqual(get("/game-assets/items/assets/card.png")[0], 503)
                self.assertEqual(get("/admin/")[0], 503)
            finally:
                process.terminate()
                process.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
