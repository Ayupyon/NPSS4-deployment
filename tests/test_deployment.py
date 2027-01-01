"""Tests for host asset management, preflight checks, Compose layout, and Caddy routing."""

import contextlib
import errno
import hashlib
import http.client
import importlib.util
import io
import json
import os
import pathlib
import random
import shutil
import socket
import sqlite3
import stat
import subprocess
import tempfile
import time
import unittest
import urllib.request
import zipfile
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]


def _load_ctl():
    spec = importlib.util.spec_from_file_location("npps4_ctl", ROOT / "npps4-ctl.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ctl = _load_ctl()


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _make_sqlite_bytes() -> bytes:
    with tempfile.NamedTemporaryFile(suffix=".sqlite", delete=False) as tmp:
        path = pathlib.Path(tmp.name)
    try:
        with contextlib.closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE meta (id INTEGER PRIMARY KEY)")
            db.commit()
        return path.read_bytes()
    finally:
        path.unlink(missing_ok=True)


def _zip_bytes(entries: list[tuple[str, bytes, int | None]]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, data, mode in entries:
            info = zipfile.ZipInfo(name)
            if mode is not None:
                info.create_system = 3
                info.external_attr = mode << 16
            archive.writestr(info, data)
    return buffer.getvalue()


def _make_offline_resources(directory: pathlib.Path, tag: str, webp_bytes: bytes = b"RIFFwebp") -> pathlib.Path:
    directory.mkdir(parents=True, exist_ok=True)
    db_bytes = _make_sqlite_bytes()
    webp_sha = _sha256(webp_bytes)
    preview_rel = f"images/{webp_sha[:2]}/{webp_sha}.webp"
    shard_bytes = _zip_bytes([(preview_rel, webp_bytes, None)])
    shards = [
        {
            "bundle": "previews-shard-000.zip",
            "size": len(shard_bytes),
            "sha256": _sha256(shard_bytes),
            "files": [preview_rel],
        }
    ]
    module_payloads = {
        "units": _zip_bytes([("unit.db_", db_bytes, None), ("unit_catalog.sqlite", db_bytes, None)]),
        "items": _zip_bytes([("item.db_", db_bytes, None)]),
        "songs": _zip_bytes([("live.db_", db_bytes, None)]),
        "events": _zip_bytes([("event_catalog.sqlite", db_bytes, None)]),
        "previews": _zip_bytes([("manifest.json", json.dumps({"shards": shards}).encode("utf-8"), None)]),
    }
    modules = {}
    checksums = []
    for name, content in module_payloads.items():
        filename = f"{name}-bundle.zip"
        (directory / filename).write_bytes(content)
        modules[name] = {"bundle": filename, "size": len(content), "sha256": _sha256(content)}
        checksums.append(f"{_sha256(content)}  {filename}")
    modules["previews"]["shards"] = shards
    (directory / "previews-shard-000.zip").write_bytes(shard_bytes)
    checksums.append(f"{_sha256(shard_bytes)}  previews-shard-000.zip")

    manifest_bytes = json.dumps({"schema_version": 2, "release_tag": tag, "modules": modules}).encode("utf-8")
    (directory / "manifest.json").write_bytes(manifest_bytes)
    checksums.append(f"{_sha256(manifest_bytes)}  manifest.json")
    (directory / "SHA256SUMS").write_text("\n".join(checksums) + "\n", encoding="utf-8")
    return directory


def _make_offline_web(directory: pathlib.Path, *, index_html: bytes = b"<html>/admin/assets/a.js</html>") -> pathlib.Path:
    directory.mkdir(parents=True, exist_ok=True)
    zip_data = _zip_bytes([("index.html", index_html, None), ("assets/a.js", b"console.log(1)", None)])
    (directory / "web-management-dist.zip").write_bytes(zip_data)
    manifest = {
        "revision": "a" * 40,
        "built_at": "2026-12-31T00:00:00Z",
        "base_path": "/admin/",
        "filename": "web-management-dist.zip",
        "sha256": _sha256(zip_data),
    }
    manifest_bytes = json.dumps(manifest).encode("utf-8")
    (directory / "manifest.json").write_bytes(manifest_bytes)
    (directory / "SHA256SUMS").write_text(
        f"{_sha256(zip_data)}  web-management-dist.zip\n{_sha256(manifest_bytes)}  manifest.json\n",
        encoding="utf-8",
    )
    return directory


def _make_staging_resources(tree_dir: pathlib.Path, *, release_tag: str | None = "v99.0.0-custom") -> pathlib.Path:
    staging = tree_dir / "staging"
    db_bytes = _make_sqlite_bytes()
    for rel in ctl.RESOURCE_DATABASES:
        path = staging / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(db_bytes)
    if release_tag is not None:
        (staging / "manifest.json").write_text(
            json.dumps({"schema_version": 2, "release_tag": release_tag}), encoding="utf-8"
        )
    return staging


def _write_valid_host_config(deploy_dir: pathlib.Path) -> pathlib.Path:
    (deploy_dir / "keys").mkdir(parents=True, exist_ok=True)
    key_path = deploy_dir / "keys" / "server_private_key.pem"
    key_path.write_bytes(b"FAKE-PRIVATE-KEY")
    config_dir = deploy_dir / "config"
    config_dir.mkdir(parents=True, exist_ok=True)
    lines = ["[main]", 'server_private_key = "/keys/server_private_key.pem"', "[static_assets]"]
    lines.extend(f'{key} = "{value}"' for key, value in ctl.EXPECTED_STATIC_ASSETS.items())
    config_path = config_dir / "config.toml"
    config_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return config_path


class ComposeConfigTest(unittest.TestCase):
    def test_compose_renders_new_architecture(self):
        binary = shutil.which("docker")
        if not binary:
            self.skipTest("Docker is not installed")
        version = subprocess.run([binary, "compose", "version"], capture_output=True, text=True, check=False)
        if version.returncode != 0:
            self.skipTest("Docker Compose plugin is not available")
        env = dict(
            os.environ,
            SERVER_IMAGE="npps4:staging",
            ACTIVE_RESOURCES_DIR="./resources/staging",
            ACTIVE_ADMIN_WEB_DIR="./admin-web/staging",
        )
        result = subprocess.run(
            [binary, "compose", "-f", "docker-compose.yml", "config", "--format", "json"],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        rendered = json.loads(result.stdout)
        services = rendered["services"]
        self.assertNotIn("assets-init", services)
        self.assertNotIn("release_cache", rendered.get("volumes", {}))
        self.assertIn("compiled_assets", rendered.get("volumes", {}))
        self.assertNotIn("network_mode", services["admin-api"])
        self.assertNotIn("EVENT_STOP_FILE", services["npps4"].get("environment", {}))
        self.assertNotIn("EVENT_STOP_FILE", services["admin-api"].get("environment", {}))
        self.assertFalse(services["npps4"].get("ports"))
        health_cmd = " ".join(services["npps4"]["healthcheck"]["test"])
        self.assertIn("http://127.0.0.1:51376/server_info.json", health_cmd)
        self.assertIn("http://127.0.0.1:51376/event-health", health_cmd)

        npps4_mounts = {v["target"]: v for v in services["npps4"]["volumes"]}
        admin_mounts = {v["target"]: v for v in services["admin-api"]["volumes"]}
        caddy_mounts = {v["target"]: v for v in services["caddy"]["volumes"]}
        self.assertTrue(npps4_mounts["/runtime/compiled"]["read_only"])
        self.assertFalse(admin_mounts["/runtime/compiled"].get("read_only", False))
        self.assertTrue(caddy_mounts["/srv/compiled"]["read_only"])
        self.assertIn("/srv/resources", caddy_mounts)
        self.assertIn("/srv/admin-web", caddy_mounts)
        self.assertNotIn("/srv/runtime", caddy_mounts)
        self.assertEqual(len(services["caddy"]["ports"]), 1)

    def test_compose_bypasses_proxy_for_internal_services_and_healthchecks(self):
        binary = shutil.which("docker")
        if not binary:
            self.skipTest("Docker is not installed")
        version = subprocess.run([binary, "compose", "version"], capture_output=True, text=True, check=False)
        if version.returncode != 0:
            self.skipTest("Docker Compose plugin is not available")
        env = dict(
            os.environ,
            SERVER_IMAGE="npps4:staging",
            ACTIVE_RESOURCES_DIR="./resources/staging",
            ACTIVE_ADMIN_WEB_DIR="./admin-web/staging",
            HTTP_PROXY="http://172.17.0.1:7890",
            http_proxy="http://172.17.0.1:7890",
            HTTPS_PROXY="http://172.17.0.1:7890",
            https_proxy="http://172.17.0.1:7890",
            ALL_PROXY="socks5://172.17.0.1:7890",
            all_proxy="socks5://172.17.0.1:7890",
            FTP_PROXY="http://172.17.0.1:7890",
            ftp_proxy="http://172.17.0.1:7890",
            NO_PROXY="localhost,127.0.0.1",
            no_proxy="localhost,127.0.0.1",
        )
        result = subprocess.run(
            [binary, "compose", "-f", "docker-compose.yml", "--profile", "temp-tunnel", "config", "--format", "json"],
            cwd=ROOT,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        services = json.loads(result.stdout)["services"]
        proxy_keys = (
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "ALL_PROXY",
            "FTP_PROXY",
            "NO_PROXY",
            "http_proxy",
            "https_proxy",
            "all_proxy",
            "ftp_proxy",
            "no_proxy",
        )
        caddy_env = services["caddy"]["environment"]
        for key in proxy_keys:
            self.assertIn(key, caddy_env, f"caddy missing {key}")
            self.assertEqual(caddy_env[key], "", f"caddy did not clear {key}")

        for service_name in ("npps4", "admin-api"):
            service_env = services[service_name]["environment"]
            for key in proxy_keys:
                self.assertNotIn(key, service_env, f"{service_name} unexpectedly defines {key}")

        caddy_health = " ".join(services["caddy"]["healthcheck"]["test"])
        self.assertIn("wget -Y off -qO /dev/null http://127.0.0.1:$$CADDY_PORT/__caddy_health", caddy_health)

        npps4_health = " ".join(services["npps4"]["healthcheck"]["test"])
        self.assertIn("--noproxy '*' --output /dev/null http://127.0.0.1:51376/server_info.json", npps4_health)
        self.assertIn("--noproxy '*' --output /dev/null http://127.0.0.1:51376/event-health", npps4_health)

        admin_health = " ".join(services["admin-api"]["healthcheck"]["test"])
        self.assertIn("--noproxy '*' --output /dev/null http://127.0.0.1:$$ADMIN_API_PORT/api/v1/health", admin_health)

        tunnel_env = services["tunnel"]["environment"]
        for key in (
            "HTTP_PROXY",
            "HTTPS_PROXY",
            "ALL_PROXY",
            "NO_PROXY",
            "http_proxy",
            "https_proxy",
            "all_proxy",
            "no_proxy",
        ):
            self.assertEqual(tunnel_env[key], env[key], f"tunnel did not preserve {key}")


class AssetsManagementTest(unittest.TestCase):
    def setUp(self):
        self.root = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.deploy = self.root / "deploy"
        self.deploy.mkdir()

    def test_offline_pull_normalizes_version_dedups_webps_and_writes_metadata(self):
        src1 = _make_offline_resources(self.root / "src1", "v59.4.0-resources", webp_bytes=b"shared-webp")
        src2 = _make_offline_resources(self.root / "src2", "v59.5.0-resources", webp_bytes=b"shared-webp")

        with mock.patch.object(ctl.subprocess, "run") as docker_mock:
            d1 = ctl.pull_asset(self.deploy, "resources", from_dir=src1, version="v59.4.0-resources")
            d2 = ctl.pull_asset(self.deploy, "resources", from_dir=src2)
            docker_mock.assert_not_called()

        self.assertEqual((self.deploy / "resources" / ".gitignore").read_text(encoding="utf-8"), "*\n")
        self.assertEqual(d1["active"], "v59.4.0")
        self.assertEqual(d1["release_tag"], "v59.4.0-resources")
        self.assertEqual(d1["source"], "offline")
        self.assertEqual(d2["active"], "v59.5.0")
        self.assertEqual(d2["release_tag"], "v59.5.0-resources")
        # Both versions retained; matching preview WebP shares inode on POSIX.
        self.assertTrue((self.deploy / "resources" / "v59.4.0").is_dir())
        self.assertTrue((self.deploy / "resources" / "v59.5.0").is_dir())
        webp_sha = _sha256(b"shared-webp")
        rel = f"previews/images/{webp_sha[:2]}/{webp_sha}.webp"
        p1 = self.deploy / "resources" / "v59.4.0" / rel
        p2 = self.deploy / "resources" / "v59.5.0" / rel
        if os.name == "posix":
            self.assertEqual(p1.stat().st_ino, p2.stat().st_ino)
        self.assertEqual(p1.read_bytes(), p2.read_bytes())

    def test_hardlink_fallback_copies_on_exdev(self):
        src1 = _make_offline_resources(self.root / "src1", "v59.4.0-resources", webp_bytes=b"copy-webp")
        src2 = _make_offline_resources(self.root / "src2", "v59.5.0-resources", webp_bytes=b"copy-webp")
        ctl.pull_asset(self.deploy, "resources", from_dir=src1)
        with mock.patch.object(ctl.os, "link", side_effect=OSError(errno.EXDEV, "cross-device")):
            ctl.pull_asset(self.deploy, "resources", from_dir=src2)
        webp_sha = _sha256(b"copy-webp")
        rel = f"previews/images/{webp_sha[:2]}/{webp_sha}.webp"
        self.assertEqual((self.deploy / "resources" / "v59.5.0" / rel).read_bytes(), b"copy-webp")

    def test_no_activate_and_reuse_existing_verified_version(self):
        src1 = _make_offline_resources(self.root / "src1", "v59.4.0-resources")
        src2 = _make_offline_resources(self.root / "src2", "v59.5.0-resources")
        ctl.pull_asset(self.deploy, "resources", from_dir=src1)
        ctl.pull_asset(self.deploy, "resources", from_dir=src2, activate=False)
        current = json.loads((self.deploy / "resources" / "current.json").read_text(encoding="utf-8"))
        self.assertEqual(current["active"], "v59.4.0")

        # Re-pulling existing valid version skips extraction/source reading.
        with mock.patch.object(ctl, "_install_resources_into") as install_mock:
            ctl.pull_asset(self.deploy, "resources", version="v59.4.0")
            install_mock.assert_not_called()

        # Corrupt existing version fails closed instead of overwriting.
        (self.deploy / "resources" / "v59.4.0" / "items" / "item.db_").write_bytes(b"corrupt")
        with self.assertRaises(ctl.ControlError):
            ctl.pull_asset(self.deploy, "resources", from_dir=src1, version="v59.4.0")

    def test_admin_web_offline_requires_version_and_validates_bundle(self):
        web_src = _make_offline_web(self.root / "web-src")
        with self.assertRaisesRegex(ctl.ControlError, "--version"):
            ctl.pull_asset(self.deploy, "admin-web", from_dir=web_src)
        descriptor = ctl.pull_asset(self.deploy, "admin-web", version="v1.2.3", from_dir=web_src)
        self.assertEqual(descriptor["active"], "v1.2.3")
        self.assertEqual(descriptor["release_tag"], "v1.2.3")
        self.assertEqual((self.deploy / "admin-web" / ".gitignore").read_text(encoding="utf-8"), "*\n")
        self.assertTrue((self.deploy / "admin-web" / "v1.2.3" / "index.html").is_file())

    def test_zip_security_rejects_traversal_symlink_duplicate_and_collision(self):
        for bad_entries in (
            [("../escape.txt", b"x", None)],
            [("link", b"target", stat.S_IFLNK | 0o777)],
            [("dup.txt", b"a", None), ("dup.txt", b"b", None)],
            [("file", b"x", None), ("file/child", b"y", None)],
        ):
            with self.subTest(entries=bad_entries):
                zpath = self.root / "bad.zip"
                zpath.write_bytes(_zip_bytes(bad_entries))
                target = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory()))
                with self.assertRaises(ctl.ControlError):
                    ctl._extract_zip(zpath, target)

    def test_github_latest_validation_and_redirect_strips_auth(self):
        for bad_release in (
            {"tag_name": "v0.6.1-client-base", "draft": False, "prerelease": False, "assets": []},
            {"tag_name": "v59.4.0", "draft": False, "prerelease": False, "assets": []},
            {"tag_name": "v59.4.0-resources", "draft": True, "prerelease": False, "assets": []},
            {"tag_name": "v59.4.0-resources", "draft": False, "prerelease": True, "assets": []},
            {"tag_name": "v59.4.0-resources", "assets": []},
        ):
            with (
                self.subTest(release=bad_release),
                mock.patch.object(ctl, "_http_get_json", return_value=bad_release),
                self.assertRaises(ctl.ControlError),
            ):
                ctl._AssetSource(
                    from_dir=None,
                    repo="Ayupyon/NPPS4-base-assets",
                    release_tag=None,
                    target="resources",
                    downloads=self.root,
                    env={},
                )

        # Cross-host redirect strips Authorization; HTTP redirect is rejected.
        handler = ctl._SafeRedirectHandler()
        req = urllib.request.Request(
            "https://api.github.com/repos/a/b/releases/assets/1",
            headers={"Authorization": "Bearer secret"},
        )
        redirected = handler.redirect_request(
            req, None, 302, "Found", {}, "https://objects.githubusercontent.com/file.zip"
        )
        self.assertIsNotNone(redirected)
        self.assertNotIn("Authorization", redirected.headers)
        self.assertNotIn("Authorization", redirected.unredirected_hdrs)
        with self.assertRaisesRegex(ctl.ControlError, "insecure redirect"):
            handler.redirect_request(req, None, 302, "Found", {}, "http://insecure.example/file.zip")

    def test_proxy_bypass_helper(self):
        self.assertTrue(ctl._proxy_bypassed("localhost", "localhost,127.0.0.1"))
        self.assertTrue(ctl._proxy_bypassed("::1", "localhost,127.0.0.1,::1"))
        self.assertTrue(ctl._proxy_bypassed("::1", "[::1]:8080"))
        self.assertTrue(ctl._proxy_bypassed("api.github.com", ".github.com"))
        self.assertFalse(ctl._proxy_bypassed("api.github.com", "localhost,127.0.0.1,::1"))
        self.assertTrue(ctl._proxy_bypassed("anything.test", "*"))

    def test_utility_env_handles_empty_server_image_and_symlink_image_file_rejected(self):
        (self.deploy / ".env").write_text("SERVER_IMAGE=\nSERVER_IMAGE_FILE=missing.tar\n", encoding="utf-8")
        util_env = ctl._compose_env_for_utility(self.deploy)
        self.assertEqual(util_env["SERVER_IMAGE"], "npps4:local")

        real_tar = self.root / "real.tar"
        real_tar.write_bytes(b"tar")
        link_tar = self.deploy / "link.tar"
        link_tar.symlink_to(real_tar)
        with self.assertRaisesRegex(ctl.ControlError, "symlink"):
            ctl._resolve_image_plan(self.deploy, {"SERVER_IMAGE_FILE": "link.tar"}, image_file=None, image_ref=None, force_pull=False)
        with self.assertRaisesRegex(ctl.ControlError, "symlink"):
            ctl._resolve_image_plan(self.deploy, {}, image_file=link_tar, image_ref=None, force_pull=False)

    def test_staging_use_list_and_prune_protect_active_and_staging(self):
        src1 = _make_offline_resources(self.root / "src1", "v59.1.0-resources")
        src2 = _make_offline_resources(self.root / "src2", "v59.2.0-resources")
        src3 = _make_offline_resources(self.root / "src3", "v59.3.0-resources")
        ctl.pull_asset(self.deploy, "resources", from_dir=src1)
        ctl.pull_asset(self.deploy, "resources", from_dir=src2)
        ctl.pull_asset(self.deploy, "resources", from_dir=src3)
        for name, ts in (("v59.1.0", 1000), ("v59.2.0", 2000), ("v59.3.0", 3000)):
            os.utime(self.deploy / "resources" / name, (ts, ts))

        # Relaxed release_tag allowed in resources/staging.
        _make_staging_resources(self.deploy / "resources", release_tag="custom-dev-tag")
        staging_desc = ctl.use_asset(self.deploy, "resources", "staging")
        self.assertEqual(staging_desc["active"], "staging")
        self.assertIsNone(staging_desc["release_tag"])
        self.assertEqual(staging_desc["source"], "staging")

        # Keep 1 formal version while staging is active -> keeps v59.3.0 AND staging.
        pruned = ctl.prune_assets(self.deploy, "resources", keep=1)
        self.assertEqual(sorted(pruned["resources"]), ["v59.1.0", "v59.2.0"])
        self.assertTrue((self.deploy / "resources" / "v59.3.0").is_dir())
        self.assertTrue((self.deploy / "resources" / "staging").is_dir())

        # Re-add v59.1.0, activate it, prune keep=1 -> active v59.1.0 is protected over newer v59.3.0.
        ctl.pull_asset(self.deploy, "resources", from_dir=src1)
        os.utime(self.deploy / "resources" / "v59.1.0", (500, 500))
        ctl.use_asset(self.deploy, "resources", "v59.1.0")
        pruned2 = ctl.prune_assets(self.deploy, "resources", keep=1)
        self.assertEqual(pruned2["resources"], ["v59.3.0"])
        self.assertTrue((self.deploy / "resources" / "v59.1.0").is_dir())
        self.assertTrue((self.deploy / "resources" / "staging").is_dir())

        # Listing includes both active and staging.
        listing = ctl.list_assets(self.deploy)
        self.assertEqual(listing["resources"]["active"], "v59.1.0")
        self.assertIn("staging", listing["resources"]["versions"])

        # Corrupt staging SQLite fails closed.
        (self.deploy / "resources" / "staging" / "items" / "item.db_").write_bytes(b"bad")
        with self.assertRaises(ctl.ControlError):
            ctl.use_asset(self.deploy, "resources", "staging")


class HostPreflightTest(unittest.TestCase):
    def setUp(self):
        self.root = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.deploy = self.root / "deploy"
        self.deploy.mkdir()
        _write_valid_host_config(self.deploy)
        _make_staging_resources(self.deploy / "resources")
        ctl.use_asset(self.deploy, "resources", "staging")
        web_staging = self.deploy / "admin-web" / "staging"
        web_staging.mkdir(parents=True)
        (web_staging / "index.html").write_text("<html></html>", encoding="utf-8")
        ctl.use_asset(self.deploy, "admin-web", "staging")

    def test_valid_config_and_legacy_restart_token_ignored(self):
        cfg = self.deploy / "config" / "config.toml"
        cfg.write_text(cfg.read_text(encoding="utf-8") + 'restart_token_file = "/runtime/restart.token"\n', encoding="utf-8")
        dirs = ctl.validate_host_config(self.deploy, {})
        self.assertEqual(dirs["resources"], (self.deploy / "resources" / "staging").resolve())
        self.assertEqual(dirs["admin-web"], (self.deploy / "admin-web" / "staging").resolve())

    def test_wrong_static_assets_or_deprecated_keys_rejected(self):
        cfg = self.deploy / "config" / "config.toml"
        original = cfg.read_text(encoding="utf-8")
        cfg.write_text(original.replace("/srv/resources", "/srv/wrong"), encoding="utf-8")
        with self.assertRaises(ctl.ControlError):
            ctl.validate_host_config(self.deploy, {})

        cfg.write_text(original + 'dir = "old"\n', encoding="utf-8")
        with self.assertRaises(ctl.ControlError):
            ctl.validate_host_config(self.deploy, {})

        cfg.write_text(original, encoding="utf-8")
        with self.assertRaises(ctl.ControlError):
            ctl.validate_host_config(self.deploy, {"NPPS4_CONFIG_STATIC_ASSETS_GITHUB_REPO": "a/b"})

    def test_key_escape_and_empty_key_rejected(self):
        cfg = self.deploy / "config" / "config.toml"
        original = cfg.read_text(encoding="utf-8")
        cfg.write_text(original.replace("/keys/server_private_key.pem", "/etc/passwd"), encoding="utf-8")
        with self.assertRaises(ctl.ControlError):
            ctl.validate_host_config(self.deploy, {})

        cfg.write_text(original, encoding="utf-8")
        (self.deploy / "keys" / "server_private_key.pem").write_bytes(b"")
        with self.assertRaisesRegex(ctl.ControlError, "empty"):
            ctl.validate_host_config(self.deploy, {})


class _FakeProgressStream(io.StringIO):
    def __init__(self, *, tty: bool = True, encoding: str = "utf-8") -> None:
        super().__init__()
        self._tty = tty
        self._encoding = encoding

    @property
    def encoding(self) -> str:
        return self._encoding

    def isatty(self) -> bool:
        return self._tty


class _FakeHttpResponse:
    def __init__(
        self,
        data: bytes,
        *,
        headers: dict[str, str] | None = None,
        on_read=None,
        read_sizes: list[int] | None = None,
    ) -> None:
        self._stream = io.BytesIO(data)
        self.headers = {} if headers is None else dict(headers)
        self._on_read = on_read
        self._read_sizes = read_sizes
        self.status = 200

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def read(self, size: int = -1) -> bytes:
        if self._read_sizes is not None:
            self._read_sizes.append(size)
        chunk = self._stream.read(size)
        if self._on_read is not None and chunk:
            self._on_read(chunk)
        return chunk


class _FakeOpener:
    def __init__(
        self,
        payloads: dict[str, bytes],
        *,
        include_content_length: bool = True,
        headers_by_url: dict[str, dict[str, str]] | None = None,
        on_read=None,
    ) -> None:
        self.payloads = payloads
        self.include_content_length = include_content_length
        self.headers_by_url = headers_by_url or {}
        self.on_read = on_read
        self.requested_urls: list[str] = []
        self.read_sizes: list[int] = []

    def open(self, request, timeout: int = 300):
        url = request.full_url if hasattr(request, "full_url") else str(request)
        self.requested_urls.append(url)
        data = self.payloads[url]
        if url in self.headers_by_url:
            headers = self.headers_by_url[url]
        elif self.include_content_length:
            headers = {"Content-Length": str(len(data))}
        else:
            headers = {}
        callback = (lambda chunk: self.on_read(url, chunk)) if self.on_read is not None else None
        return _FakeHttpResponse(data, headers=headers, on_read=callback, read_sizes=self.read_sizes)


def _build_remote_release(
    directory: pathlib.Path,
    repo: str,
    tag: str,
    *,
    include_sizes: bool = True,
    omit_size_for: set[str] | None = None,
    skip_assets: set[str] | None = None,
) -> tuple[dict, dict[str, bytes], dict[str, str]]:
    omit = omit_size_for or set()
    skip = skip_assets or set()
    assets = []
    payloads: dict[str, bytes] = {}
    url_by_name: dict[str, str] = {}
    for index, path in enumerate(sorted(directory.iterdir()), start=1):
        if not path.is_file() or path.name in skip:
            continue
        url = f"https://api.github.com/repos/{repo}/releases/assets/{index}"
        data = path.read_bytes()
        entry: dict[str, object] = {"name": path.name, "url": url}
        if include_sizes and path.name not in omit:
            entry["size"] = len(data)
        assets.append(entry)
        payloads[url] = data
        url_by_name[path.name] = url
    release = {"tag_name": tag, "draft": False, "prerelease": False, "assets": assets}
    return release, payloads, url_by_name


class RemotePullProgressTest(unittest.TestCase):
    def setUp(self):
        self.root = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.deploy = self.root / "deploy"
        self.deploy.mkdir()

    def _stepping_clock(self, step: float = 0.2):
        current = [100.0]

        def monotonic() -> float:
            current[0] += step
            return current[0]

        return monotonic

    def test_remote_resources_pull_tty_unicode_logs_order_and_progress(self):
        webp = random.Random(0).randbytes(140 * 1024)
        src = _make_offline_resources(self.root / "res-src", "v59.4.0-resources", webp_bytes=webp)
        release, payloads, url_by_name = _build_remote_release(
            src, "Ayupyon/NPPS4-base-assets", "v59.4.0-resources"
        )
        opener = _FakeOpener(payloads)
        stdout = io.StringIO()
        stderr = _FakeProgressStream(tty=True, encoding="utf-8")

        with (
            mock.patch.object(ctl, "_http_get_json", return_value=release),
            mock.patch.object(ctl, "_build_url_opener", return_value=opener),
            mock.patch.object(ctl, "_sha256_file", side_effect=AssertionError("unexpected disk re-hash")),
            mock.patch.object(ctl.time, "monotonic", side_effect=self._stepping_clock(0.2)),
            mock.patch.object(ctl.shutil, "get_terminal_size", return_value=os.terminal_size((120, 24))),
            contextlib.redirect_stdout(stdout),
        ):
            descriptor = ctl.pull_asset(self.deploy, "resources", env={}, progress_stream=stderr)

        self.assertEqual(descriptor["active"], "v59.4.0")
        out = stdout.getvalue()
        err = stderr.getvalue()
        self.assertIn("[resources] Resolving release from Ayupyon/NPPS4-base-assets (latest)...", out)
        self.assertIn("[resources] Fetching release metadata...", out)
        self.assertIn(
            "[resources] Release v59.4.0-resources (Ayupyon/NPPS4-base-assets): 6 file(s) to download, total ",
            out,
        )
        listed = [line.strip().split()[1] for line in out.splitlines() if line.startswith("  - ")]
        self.assertEqual(
            listed,
            [
                "units-bundle.zip",
                "items-bundle.zip",
                "songs-bundle.zip",
                "events-bundle.zip",
                "previews-bundle.zip",
                "previews-shard-000.zip",
            ],
        )
        self.assertNotIn("SHA256SUMS", "\n".join(listed))
        self.assertNotIn("manifest.json", "\n".join(listed))
        self.assertNotIn("SHA256SUMS", err)
        self.assertNotIn("manifest.json", err)
        self.assertTrue(opener.read_sizes)
        self.assertTrue(all(size == ctl.DOWNLOAD_CHUNK_SIZE for size in opener.read_sizes))
        self.assertIn("[resources] Downloaded 6 file(s) (", out)
        self.assertIn("[resources] Extracting and validating release...", out)
        self.assertEqual(opener.requested_urls[0], url_by_name["SHA256SUMS"])
        self.assertEqual(opener.requested_urls[1], url_by_name["manifest.json"])

        self.assertIn("\r", err)
        self.assertIn("█", err)
        self.assertIn("░", err)
        self.assertIn("[1/6]", err)
        self.assertIn("[6/6]", err)
        self.assertIn("100.0%", err)
        self.assertIn("/s", err)
        self.assertIn("ETA ", err)
        self.assertTrue(err.endswith("\n"))

    def test_remote_resources_manifest_shard_order_and_extra_entry(self):
        src = _make_offline_resources(self.root / "res-multi", "v59.4.0-resources", webp_bytes=b"w0")
        webp1 = b"w1"
        sha1 = _sha256(webp1)
        rel1 = f"images/{sha1[:2]}/{sha1}.webp"
        shard1_bytes = _zip_bytes([(rel1, webp1, None)])
        (src / "previews-shard-001.zip").write_bytes(shard1_bytes)
        manifest = json.loads((src / "manifest.json").read_text(encoding="utf-8"))
        shard0 = manifest["modules"]["previews"]["shards"][0]
        shard1 = {
            "bundle": "previews-shard-001.zip",
            "size": len(shard1_bytes),
            "sha256": _sha256(shard1_bytes),
            "files": [rel1],
        }
        # Intentionally place shard-001 before shard-000 in manifest.
        manifest["modules"]["previews"]["shards"] = [shard1, shard0]
        previews_bundle = _zip_bytes(
            [("manifest.json", json.dumps({"shards": [shard1, shard0]}).encode("utf-8"), None)]
        )
        (src / "previews-bundle.zip").write_bytes(previews_bundle)
        manifest["modules"]["previews"]["size"] = len(previews_bundle)
        manifest["modules"]["previews"]["sha256"] = _sha256(previews_bundle)
        manifest_bytes = json.dumps(manifest).encode("utf-8")
        (src / "manifest.json").write_bytes(manifest_bytes)
        extra = b"extra-notes"
        (src / "notes.txt").write_bytes(extra)
        checksums = [
            f"{_sha256((src / name).read_bytes())}  {name}"
            for name in (
                "units-bundle.zip",
                "items-bundle.zip",
                "songs-bundle.zip",
                "events-bundle.zip",
                "previews-bundle.zip",
                "previews-shard-000.zip",
                "previews-shard-001.zip",
                "manifest.json",
                "notes.txt",
            )
        ]
        (src / "SHA256SUMS").write_text("\n".join(checksums) + "\n", encoding="utf-8")
        release, payloads, _ = _build_remote_release(
            src, "Ayupyon/NPPS4-base-assets", "v59.4.0-resources"
        )
        stdout = io.StringIO()
        stderr = _FakeProgressStream(tty=False, encoding="utf-8")
        with (
            mock.patch.object(ctl, "_http_get_json", return_value=release),
            mock.patch.object(ctl, "_build_url_opener", return_value=_FakeOpener(payloads)),
            mock.patch.object(ctl.time, "monotonic", side_effect=self._stepping_clock(0.2)),
            contextlib.redirect_stdout(stdout),
        ):
            ctl.pull_asset(self.root / "deploy-multi", "resources", env={}, progress_stream=stderr)
        listed = [line.strip().split()[1] for line in stdout.getvalue().splitlines() if line.startswith("  - ")]
        self.assertEqual(
            listed,
            [
                "units-bundle.zip",
                "items-bundle.zip",
                "songs-bundle.zip",
                "events-bundle.zip",
                "previews-bundle.zip",
                "previews-shard-001.zip",
                "previews-shard-000.zip",
                "notes.txt",
            ],
        )

    def test_sliding_window_speed_decays_with_fast_coalesced_chunks(self):
        clock = [0.0]

        def monotonic() -> float:
            return clock[0]

        stream = _FakeProgressStream(tty=True, encoding="utf-8")
        with mock.patch.object(ctl.time, "monotonic", side_effect=monotonic):
            progress = ctl._DownloadProgress("fast-then-slow.zip", 10 * 1024 * 1024, stream=stream, interactive=True)
            # 1.0s fast burst: 10 KiB every 0.01s (~1 MiB/s)
            for _ in range(100):
                clock[0] += 0.01
                progress.update(10 * 1024)
            fast_speed = progress._speed(clock[0])
            # 2.5s slow phase: 1 KiB every 0.01s (~100 KiB/s)
            for _ in range(250):
                clock[0] += 0.01
                progress.update(1 * 1024)
            slow_speed = progress._speed(clock[0])
            avg_speed = progress.downloaded / clock[0]
        self.assertGreater(len(progress.samples), 10)
        self.assertGreater(fast_speed, 800 * 1024)
        self.assertLess(slow_speed, 150 * 1024)
        self.assertLess(slow_speed, avg_speed * 0.5)

    def test_remote_admin_web_pull_tty_orders_zip_before_extra_files(self):
        src = _make_offline_web(self.root / "web-src")
        extra = b"release notes"
        (src / "notes.txt").write_bytes(extra)
        checksums_path = src / "SHA256SUMS"
        checksums_path.write_text(
            checksums_path.read_text(encoding="utf-8") + f"{_sha256(extra)}  notes.txt\n",
            encoding="utf-8",
        )
        release, payloads, _ = _build_remote_release(
            src, "Ayupyon/NPPS4-web-management-frontend", "v1.2.3"
        )
        opener = _FakeOpener(payloads)
        stdout = io.StringIO()
        stderr = _FakeProgressStream(tty=True, encoding="utf-8")

        with (
            mock.patch.object(ctl, "_http_get_json", return_value=release),
            mock.patch.object(ctl, "_build_url_opener", return_value=opener),
            mock.patch.object(ctl, "_sha256_file", side_effect=AssertionError("unexpected disk re-hash")),
            mock.patch.object(ctl.time, "monotonic", side_effect=self._stepping_clock(0.2)),
            mock.patch.object(ctl.shutil, "get_terminal_size", return_value=os.terminal_size((120, 24))),
            contextlib.redirect_stdout(stdout),
        ):
            descriptor = ctl.pull_asset(self.deploy, "admin-web", env={}, progress_stream=stderr)

        self.assertEqual(descriptor["active"], "v1.2.3")
        out = stdout.getvalue()
        listed = [line.strip().split()[1] for line in out.splitlines() if line.startswith("  - ")]
        self.assertEqual(listed, ["web-management-dist.zip", "notes.txt"])
        self.assertIn("[admin-web] Downloaded 2 file(s) (", out)
        self.assertIn("[admin-web] Extracting and validating release...", out)
        self.assertIn("[1/2] web-management-dist.zip", stderr.getvalue())
        self.assertIn("[2/2] notes.txt", stderr.getvalue())

    def test_progress_ascii_fallback_for_non_utf8_encodings(self):
        for encoding in ("ascii", "cp936", "gb18030"):
            with self.subTest(encoding=encoding):
                stream = _FakeProgressStream(tty=True, encoding=encoding)
                with (
                    mock.patch.object(ctl.time, "monotonic", side_effect=self._stepping_clock(0.2)),
                    mock.patch.object(ctl.shutil, "get_terminal_size", return_value=os.terminal_size((120, 24))),
                ):
                    progress = ctl._DownloadProgress(
                        "[admin-web] [1/1] web.zip", 1024, stream=stream, interactive=True
                    )
                    progress.update(512)
                    progress.finish()
                rendered = stream.getvalue()
                self.assertIn("#", rendered)
                self.assertIn("-", rendered)
                self.assertNotIn("█", rendered)
                self.assertNotIn("░", rendered)

    def test_non_tty_term_dumb_and_no_progress_degrade_cleanly(self):
        src = _make_offline_web(self.root / "web-src")
        release, payloads, _ = _build_remote_release(
            src, "Ayupyon/NPPS4-web-management-frontend", "v1.2.3"
        )
        cases = (
            ("non-tty", False, True, {}),
            ("term-dumb", True, True, {"TERM": "dumb"}),
            ("no-progress", True, False, {}),
        )
        for name, tty, show_progress, env in cases:
            with self.subTest(case=name):
                deploy = self.root / f"deploy-{name}"
                deploy.mkdir()
                opener = _FakeOpener(payloads)
                stdout = io.StringIO()
                stderr = _FakeProgressStream(tty=tty, encoding="utf-8")
                with (
                    mock.patch.object(ctl, "_http_get_json", return_value=release),
                    mock.patch.object(ctl, "_build_url_opener", return_value=opener),
                    mock.patch.object(ctl.time, "monotonic", side_effect=self._stepping_clock(0.2)),
                    contextlib.redirect_stdout(stdout),
                ):
                    ctl.pull_asset(
                        deploy,
                        "admin-web",
                        env=env,
                        show_progress=show_progress,
                        progress_stream=stderr,
                    )
                err = stderr.getvalue()
                out = stdout.getvalue()
                self.assertNotIn("\r", err)
                lines = [line for line in err.splitlines() if line]
                self.assertEqual(len(lines), 1)
                self.assertIn("[admin-web] [1/1] web-management-dist.zip", lines[0])
                self.assertIn(" in ", lines[0])
                self.assertIn("/s)", lines[0])
                self.assertIn("1 file(s) to download", out)
                self.assertIn("[admin-web] Downloaded 1 file(s) (", out)
                self.assertIn("[admin-web] Extracting and validating release...", out)

    def test_size_fallback_chain_and_indeterminate_mode(self):
        # Content-Length omitted, API size present -> uses API size for percentage.
        web_src = _make_offline_web(self.root / "web-api-size")
        release_api, payloads_api, _ = _build_remote_release(
            web_src, "Ayupyon/NPPS4-web-management-frontend", "v1.2.3", include_sizes=True
        )
        stdout = io.StringIO()
        stderr = _FakeProgressStream(tty=True, encoding="utf-8")
        with (
            mock.patch.object(ctl, "_http_get_json", return_value=release_api),
            mock.patch.object(
                ctl, "_build_url_opener", return_value=_FakeOpener(payloads_api, include_content_length=False)
            ),
            mock.patch.object(ctl.time, "monotonic", side_effect=self._stepping_clock(0.2)),
            contextlib.redirect_stdout(stdout),
        ):
            ctl.pull_asset(self.root / "d-api", "admin-web", env={}, progress_stream=stderr)
        self.assertIn("100.0%", stderr.getvalue())

        # Content-Length & API size omitted, manifest size present (resources) -> uses manifest size.
        res_src = _make_offline_resources(self.root / "res-manifest-size", "v59.4.0-resources")
        release_res, payloads_res, _ = _build_remote_release(
            res_src, "Ayupyon/NPPS4-base-assets", "v59.4.0-resources", include_sizes=False
        )
        stdout = io.StringIO()
        stderr = _FakeProgressStream(tty=True, encoding="utf-8")
        with (
            mock.patch.object(ctl, "_http_get_json", return_value=release_res),
            mock.patch.object(
                ctl, "_build_url_opener", return_value=_FakeOpener(payloads_res, include_content_length=False)
            ),
            mock.patch.object(ctl.time, "monotonic", side_effect=self._stepping_clock(0.2)),
            contextlib.redirect_stdout(stdout),
        ):
            ctl.pull_asset(self.root / "d-res", "resources", env={}, progress_stream=stderr)
        self.assertNotIn("unknown size", stdout.getvalue())
        self.assertIn("100.0%", stderr.getvalue())

        # Content-Length & API size omitted (admin-web) -> indeterminate mode.
        release_no_size, payloads_no_size, _ = _build_remote_release(
            web_src, "Ayupyon/NPPS4-web-management-frontend", "v1.2.3", include_sizes=False
        )
        stdout = io.StringIO()
        stderr = _FakeProgressStream(tty=True, encoding="utf-8")
        with (
            mock.patch.object(ctl, "_http_get_json", return_value=release_no_size),
            mock.patch.object(
                ctl, "_build_url_opener", return_value=_FakeOpener(payloads_no_size, include_content_length=False)
            ),
            mock.patch.object(ctl.time, "monotonic", side_effect=self._stepping_clock(0.2)),
            contextlib.redirect_stdout(stdout),
        ):
            ctl.pull_asset(self.root / "d-indet", "admin-web", env={}, progress_stream=stderr)
        self.assertIn("total size unknown", stdout.getvalue())
        self.assertIn("web-management-dist.zip (unknown size)", stdout.getvalue())
        self.assertNotIn("%", stderr.getvalue())
        self.assertNotIn("ETA", stderr.getvalue())
        self.assertIn("/s", stderr.getvalue())

        # Partial known sizes -> "total >= ... (some sizes unknown)".
        extra = b"extra"
        web_partial = _make_offline_web(self.root / "web-partial")
        (web_partial / "notes.txt").write_bytes(extra)
        checksums_path = web_partial / "SHA256SUMS"
        checksums_path.write_text(
            checksums_path.read_text(encoding="utf-8") + f"{_sha256(extra)}  notes.txt\n",
            encoding="utf-8",
        )
        release_partial, payloads_partial, _ = _build_remote_release(
            web_partial,
            "Ayupyon/NPPS4-web-management-frontend",
            "v1.2.3",
            omit_size_for={"notes.txt"},
        )
        stdout = io.StringIO()
        stderr = _FakeProgressStream(tty=False, encoding="utf-8")
        with (
            mock.patch.object(ctl, "_http_get_json", return_value=release_partial),
            mock.patch.object(ctl, "_build_url_opener", return_value=_FakeOpener(payloads_partial)),
            mock.patch.object(ctl.time, "monotonic", side_effect=self._stepping_clock(0.2)),
            contextlib.redirect_stdout(stdout),
        ):
            ctl.pull_asset(self.root / "d-partial", "admin-web", env={}, progress_stream=stderr)
        self.assertIn("total >= ", stdout.getvalue())
        self.assertIn("(some sizes unknown)", stdout.getvalue())

        # Content-Length overrides expected_size in _http_download.
        dest = self.root / "cl-override.bin"
        cl_opener = _FakeOpener({"https://api.github.com/file": b"abcd"}, include_content_length=True)
        cl_stream = _FakeProgressStream(tty=True, encoding="utf-8")
        with (
            mock.patch.object(ctl, "_build_url_opener", return_value=cl_opener),
            mock.patch.object(ctl.time, "monotonic", side_effect=self._stepping_clock(0.2)),
        ):
            ctl._http_download(
                "https://api.github.com/file",
                dest,
                {},
                expected_size=9999,
                label="cl-override.bin",
                emit_progress=True,
                interactive=True,
                progress_stream=cl_stream,
            )
        self.assertIn("4 B/4 B", cl_stream.getvalue())

    def test_content_length_edge_cases_and_zero_byte_download(self):
        bad_headers_cases = (
            {"Content-Length": "0"},
            {"Content-Length": "-1"},
            {"Content-Length": "abc"},
            {"Content-Length": "100, 100"},
            {"Content-Length": "9999", "Transfer-Encoding": "chunked"},
        )
        for index, headers in enumerate(bad_headers_cases):
            with self.subTest(headers=headers):
                dest = self.root / f"bad-cl-{index}.bin"
                opener = _FakeOpener(
                    {"https://api.github.com/file": b"abcd"},
                    headers_by_url={"https://api.github.com/file": headers},
                )
                stream = _FakeProgressStream(tty=True, encoding="utf-8")
                with (
                    mock.patch.object(ctl, "_build_url_opener", return_value=opener),
                    mock.patch.object(ctl.time, "monotonic", side_effect=self._stepping_clock(0.2)),
                ):
                    digest, downloaded, _ = ctl._http_download(
                        "https://api.github.com/file",
                        dest,
                        {},
                        expected_size=4,
                        label="file.bin",
                        emit_progress=True,
                        interactive=True,
                        progress_stream=stream,
                    )
                self.assertEqual(digest, _sha256(b"abcd"))
                self.assertEqual(downloaded, 4)
                self.assertIn("4 B/4 B", stream.getvalue())

        zero_dest = self.root / "empty.bin"
        zero_opener = _FakeOpener({"https://api.github.com/empty": b""})
        zero_stream = _FakeProgressStream(tty=True, encoding="utf-8")
        with (
            mock.patch.object(ctl, "_build_url_opener", return_value=zero_opener),
            mock.patch.object(ctl.time, "monotonic", side_effect=self._stepping_clock(0.2)),
        ):
            digest, downloaded, _ = ctl._http_download(
                "https://api.github.com/empty",
                zero_dest,
                {},
                expected_size=0,
                label="empty.bin",
                emit_progress=True,
                interactive=True,
                progress_stream=zero_stream,
            )
        self.assertEqual(digest, _sha256(b""))
        self.assertEqual(downloaded, 0)
        self.assertIn("0 B", zero_stream.getvalue())

    def test_http_download_cleanup_on_errors_and_existing_file(self):
        # HTTPError, mid-stream OSError, and IncompleteRead unlink partial file and raise ControlError.
        for label, error in (
            ("http-error", urllib.error.HTTPError("https://api.github.com/f", 502, "Bad Gateway", {}, None)),
            ("os-error", OSError("connection reset")),
            ("incomplete", http.client.IncompleteRead(b"ab", 10)),
        ):
            with self.subTest(case=label):
                dest = self.root / f"{label}.bin"

                def fail_on_read(_url: str, _chunk: bytes, exc=error) -> None:
                    raise exc

                opener = _FakeOpener({"https://api.github.com/f": b"abcdef"}, on_read=fail_on_read)
                stream = _FakeProgressStream(tty=True, encoding="utf-8")
                with (
                    mock.patch.object(ctl, "_build_url_opener", return_value=opener),
                    mock.patch.object(ctl.time, "monotonic", side_effect=self._stepping_clock(0.2)),
                    self.assertRaises(ctl.ControlError),
                ):
                    ctl._http_download(
                        "https://api.github.com/f",
                        dest,
                        {},
                        emit_progress=True,
                        interactive=True,
                        progress_stream=stream,
                    )
                self.assertFalse(dest.exists())

        # abort() raising OSError still unlinks partial file.
        dest_abort = self.root / "abort-error.bin"

        def fail_mid(_url: str, _chunk: bytes) -> None:
            raise OSError("boom")

        with (
            mock.patch.object(
                ctl,
                "_build_url_opener",
                return_value=_FakeOpener({"https://api.github.com/f": b"abcdef"}, on_read=fail_mid),
            ),
            mock.patch.object(ctl._DownloadProgress, "abort", side_effect=OSError("broken pipe")),
            self.assertRaises(ctl.ControlError),
        ):
            ctl._http_download(
                "https://api.github.com/f",
                dest_abort,
                {},
                emit_progress=True,
                interactive=True,
                progress_stream=_FakeProgressStream(tty=True),
            )
        self.assertFalse(dest_abort.exists())

        # Existing destination causing FileExistsError must NOT be deleted.
        existing = self.root / "already.bin"
        existing.write_bytes(b"keep-me")
        with (
            mock.patch.object(
                ctl,
                "_build_url_opener",
                return_value=_FakeOpener({"https://api.github.com/f": b"new-data"}),
            ),
            self.assertRaises(ctl.ControlError),
        ):
            ctl._http_download("https://api.github.com/f", existing, {})
        self.assertTrue(existing.exists())
        self.assertEqual(existing.read_bytes(), b"keep-me")

    def test_narrow_terminal_clamps_line_and_preserves_speed(self):
        # At cols=25 (width=24), full speed "128.0 KiB/s" must not have leading digits sliced.
        clock = [0.0]

        def monotonic() -> float:
            return clock[0]

        for cols, expected_token in ((50, "128.0 KiB/s"), (25, "128.0 KiB/s"), (15, "KiB/s")):
            with self.subTest(columns=cols):
                clock[0] = 0.0
                stream = _FakeProgressStream(tty=True, encoding="utf-8")
                with (
                    mock.patch.object(ctl.time, "monotonic", side_effect=monotonic),
                    mock.patch.object(
                        ctl.shutil, "get_terminal_size", return_value=os.terminal_size((cols, 24))
                    ),
                ):
                    progress = ctl._DownloadProgress(
                        "[resources] [6/8] previews-shard-000.zip",
                        1024 * 1024,
                        stream=stream,
                        interactive=True,
                    )
                    clock[0] = 1.0
                    progress.update(128 * 1024)
                    clock[0] = 2.0
                    progress.finish()
                frames = [part for part in stream.getvalue().rstrip("\n").split("\r") if part]
                self.assertTrue(frames)
                for frame in frames:
                    self.assertLessEqual(ctl._display_width(frame), cols - 1)
                self.assertIn(expected_token, frames[0])

        # cols == 0 falls back to 80.
        with mock.patch.object(ctl.shutil, "get_terminal_size", return_value=os.terminal_size((0, 0))):
            self.assertEqual(ctl._terminal_columns(_FakeProgressStream(tty=True)), 80)

        # CJK label clamps strictly by display width.
        cjk_stream = _FakeProgressStream(tty=True, encoding="utf-8")
        with (
            mock.patch.object(ctl.time, "monotonic", side_effect=self._stepping_clock(0.2)),
            mock.patch.object(ctl.shutil, "get_terminal_size", return_value=os.terminal_size((40, 24))),
        ):
            progress = ctl._DownloadProgress(
                "[resources] [1/1] 资源包测试文件.zip",
                1024 * 1024,
                stream=cjk_stream,
                interactive=True,
            )
            progress.update(256 * 1024)
            progress.finish()
        for frame in [part for part in cjk_stream.getvalue().rstrip("\n").split("\r") if part]:
            self.assertLessEqual(ctl._display_width(frame), 39)

    def test_fail_fast_missing_asset_and_streaming_sha256_mismatch(self):
        # Missing bulk asset fails before any archive download begins.
        res_src = _make_offline_resources(self.root / "res-missing", "v59.4.0-resources")
        release_missing, payloads_missing, url_by_name = _build_remote_release(
            res_src,
            "Ayupyon/NPPS4-base-assets",
            "v59.4.0-resources",
            skip_assets={"previews-shard-000.zip"},
        )
        opener_missing = _FakeOpener(payloads_missing)
        with (
            mock.patch.object(ctl, "_http_get_json", return_value=release_missing),
            mock.patch.object(ctl, "_build_url_opener", return_value=opener_missing),
            self.assertRaisesRegex(ctl.ControlError, "Missing GitHub release asset: previews-shard-000.zip"),
        ):
            ctl.pull_asset(self.root / "d-missing", "resources", env={}, progress_stream=_FakeProgressStream(tty=False))
        self.assertEqual(
            opener_missing.requested_urls,
            [url_by_name["SHA256SUMS"], url_by_name["manifest.json"]],
        )

        # Manifest SHA-256 mismatch against SHA256SUMS fails before bulk downloads.
        res_bad_manifest = _make_offline_resources(self.root / "res-bad-manifest", "v59.4.0-resources")
        manifest_data = json.loads((res_bad_manifest / "manifest.json").read_text(encoding="utf-8"))
        manifest_data["modules"]["units"]["sha256"] = "0" * 64
        bad_manifest_bytes = json.dumps(manifest_data).encode("utf-8")
        (res_bad_manifest / "manifest.json").write_bytes(bad_manifest_bytes)
        lines = []
        for line in (res_bad_manifest / "SHA256SUMS").read_text(encoding="utf-8").splitlines():
            if line.endswith("  manifest.json"):
                lines.append(f"{_sha256(bad_manifest_bytes)}  manifest.json")
            else:
                lines.append(line)
        (res_bad_manifest / "SHA256SUMS").write_text("\n".join(lines) + "\n", encoding="utf-8")
        rel_bm, payloads_bm, urls_bm = _build_remote_release(
            res_bad_manifest, "Ayupyon/NPPS4-base-assets", "v59.4.0-resources"
        )
        opener_bm = _FakeOpener(payloads_bm)
        with (
            mock.patch.object(ctl, "_http_get_json", return_value=rel_bm),
            mock.patch.object(ctl, "_build_url_opener", return_value=opener_bm),
            self.assertRaisesRegex(ctl.ControlError, "Manifest size or SHA-256 mismatch: units-bundle.zip"),
        ):
            ctl.pull_asset(self.root / "d-bm", "resources", env={}, progress_stream=_FakeProgressStream(tty=False))
        self.assertEqual(opener_bm.requested_urls, [urls_bm["SHA256SUMS"], urls_bm["manifest.json"]])

        # Corrupt first archive stops immediately before requesting later archives.
        res_corrupt = _make_offline_resources(self.root / "res-corrupt", "v59.4.0-resources")
        rel_c, payloads_c, urls_c = _build_remote_release(
            res_corrupt, "Ayupyon/NPPS4-base-assets", "v59.4.0-resources"
        )
        payloads_c[urls_c["units-bundle.zip"]] = b"corrupted-payload"
        opener_c = _FakeOpener(payloads_c)
        deploy_c = self.root / "d-corrupt"
        with (
            mock.patch.object(ctl, "_http_get_json", return_value=rel_c),
            mock.patch.object(ctl, "_build_url_opener", return_value=opener_c),
            self.assertRaisesRegex(ctl.ControlError, "SHA-256 mismatch for units-bundle.zip"),
        ):
            ctl.pull_asset(deploy_c, "resources", env={}, progress_stream=_FakeProgressStream(tty=False))
        self.assertEqual(
            opener_c.requested_urls,
            [urls_c["SHA256SUMS"], urls_c["manifest.json"], urls_c["units-bundle.zip"]],
        )
        self.assertFalse((deploy_c / "resources" / "v59.4.0").exists())

    def test_admin_web_fail_fast_checks(self):
        # Missing archive referenced in SHA256SUMS fails before download.
        web_src = _make_offline_web(self.root / "web-ff-missing")
        extra = b"notes"
        (web_src / "notes.txt").write_bytes(extra)
        checksums = (web_src / "SHA256SUMS").read_text(encoding="utf-8") + f"{_sha256(extra)}  notes.txt\n"
        (web_src / "SHA256SUMS").write_text(checksums, encoding="utf-8")
        rel_miss, payloads_miss, urls_miss = _build_remote_release(
            web_src,
            "Ayupyon/NPPS4-web-management-frontend",
            "v1.2.3",
            skip_assets={"notes.txt"},
        )
        opener_miss = _FakeOpener(payloads_miss)
        with (
            mock.patch.object(ctl, "_http_get_json", return_value=rel_miss),
            mock.patch.object(ctl, "_build_url_opener", return_value=opener_miss),
            self.assertRaisesRegex(ctl.ControlError, "Missing GitHub release asset: notes.txt"),
        ):
            ctl.pull_asset(self.root / "d-web-miss", "admin-web", env={}, progress_stream=_FakeProgressStream(tty=False))
        self.assertEqual(opener_miss.requested_urls, [urls_miss["SHA256SUMS"], urls_miss["manifest.json"]])

        # manifest.json mismatch against SHA256SUMS fails before downloading ZIP.
        web_bad_manifest = _make_offline_web(self.root / "web-ff-manifest")
        manifest = json.loads((web_bad_manifest / "manifest.json").read_text(encoding="utf-8"))
        manifest["sha256"] = "0" * 64
        bad_manifest = json.dumps(manifest).encode("utf-8")
        (web_bad_manifest / "manifest.json").write_bytes(bad_manifest)
        lines = [
            f"{_sha256(bad_manifest)}  manifest.json" if line.endswith("  manifest.json") else line
            for line in (web_bad_manifest / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
        ]
        (web_bad_manifest / "SHA256SUMS").write_text("\n".join(lines) + "\n", encoding="utf-8")
        rel_bm, payloads_bm, urls_bm = _build_remote_release(
            web_bad_manifest, "Ayupyon/NPPS4-web-management-frontend", "v1.2.3"
        )
        opener_bm = _FakeOpener(payloads_bm)
        with (
            mock.patch.object(ctl, "_http_get_json", return_value=rel_bm),
            mock.patch.object(ctl, "_build_url_opener", return_value=opener_bm),
            self.assertRaisesRegex(ctl.ControlError, "admin-web manifest sha256 does not match ZIP archive"),
        ):
            ctl.pull_asset(self.root / "d-web-bm", "admin-web", env={}, progress_stream=_FakeProgressStream(tty=False))
        self.assertEqual(opener_bm.requested_urls, [urls_bm["SHA256SUMS"], urls_bm["manifest.json"]])

        # Corrupt ZIP stops immediately before requesting trailing notes.txt.
        rel_c, payloads_c, urls_c = _build_remote_release(
            web_src, "Ayupyon/NPPS4-web-management-frontend", "v1.2.3"
        )
        payloads_c[urls_c["web-management-dist.zip"]] = b"corrupt-zip"
        opener_c = _FakeOpener(payloads_c)
        with (
            mock.patch.object(ctl, "_http_get_json", return_value=rel_c),
            mock.patch.object(ctl, "_build_url_opener", return_value=opener_c),
            self.assertRaisesRegex(ctl.ControlError, "SHA-256 mismatch for web-management-dist.zip"),
        ):
            ctl.pull_asset(self.root / "d-web-c", "admin-web", env={}, progress_stream=_FakeProgressStream(tty=False))
        self.assertEqual(
            opener_c.requested_urls,
            [urls_c["SHA256SUMS"], urls_c["manifest.json"], urls_c["web-management-dist.zip"]],
        )

    def test_keyboard_interrupt_cleans_partial_file_and_exits_130(self):
        webp_like = random.Random(1).randbytes(140 * 1024)
        src = _make_offline_web(self.root / "web-int", index_html=webp_like)
        release, payloads, urls = _build_remote_release(
            src, "Ayupyon/NPPS4-web-management-frontend", "v1.2.3"
        )
        reads = [0]

        def interrupt_on_second_chunk(url: str, _chunk: bytes) -> None:
            if url == urls["web-management-dist.zip"]:
                reads[0] += 1
                if reads[0] >= 2:
                    raise KeyboardInterrupt()

        opener = _FakeOpener(payloads, on_read=interrupt_on_second_chunk)
        stderr = _FakeProgressStream(tty=True, encoding="utf-8")
        with (
            mock.patch.object(ctl, "_http_get_json", return_value=release),
            mock.patch.object(ctl, "_build_url_opener", return_value=opener),
            mock.patch.object(ctl.time, "monotonic", side_effect=self._stepping_clock(0.2)),
            mock.patch.object(ctl, "load_effective_env", return_value={}),
            contextlib.redirect_stderr(stderr),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            code = ctl.run(["assets", "pull", "admin-web"], deploy_dir=self.deploy)

        self.assertEqual(code, 130)
        err = stderr.getvalue()
        self.assertIn("\r", err)
        self.assertTrue(err.endswith("\nnpps4-ctl: interrupted\n"))
        self.assertFalse((self.deploy / "admin-web" / "v1.2.3").exists())
        self.assertEqual(list((self.deploy / "admin-web").glob(".downloads-*")), [])

    def test_offline_pull_and_cache_reuse_emit_no_remote_progress(self):
        src = _make_offline_resources(self.root / "offline-res", "v59.4.0-resources")
        stdout = io.StringIO()
        stderr = _FakeProgressStream(tty=True, encoding="utf-8")
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            ctl.pull_asset(self.deploy, "resources", from_dir=src)
            ctl.pull_asset(self.deploy, "resources", version="v59.4.0")
        out = stdout.getvalue()
        err = stderr.getvalue()
        for forbidden in (
            "Resolving release",
            "Fetching release metadata",
            "to download",
            "Downloaded ",
            "Extracting and validating",
        ):
            self.assertNotIn(forbidden, out)
        self.assertNotIn("\r", err)
        self.assertNotIn("/s", err)


class CaddyRoutingTest(unittest.TestCase):
    def test_caddyfile_static_rules(self):
        text = (ROOT / "docker" / "Caddyfile").read_text(encoding="utf-8")
        self.assertIn("handle /event-health", text)
        self.assertIn("reverse_proxy admin-api:{$ADMIN_API_PORT:51377}", text)
        self.assertIn("try_files /compiled/current{path} /compiled/.previous-1{path} /resources{path} =404", text)
        self.assertIn("root * /srv/admin-web", text)
        self.assertNotIn("release-in-progress", text)
        self.assertNotIn("release-cache", text)

    def test_live_caddy_routing_and_event_health_block(self):
        binary = os.environ.get("CADDY_TEST_BINARY") or shutil.which("caddy")
        if not binary:
            self.skipTest("Caddy executable not available")
        with tempfile.TemporaryDirectory(dir=ROOT) as temporary:
            root = pathlib.Path(temporary)
            for relative, content in {
                "compiled/current/items/assets/card.png": b"current",
                "compiled/.previous-1/items/assets/old.png": b"previous",
                "resources/items/assets/base.png": b"base",
                "resources/items/assets/card.png": b"base-card",
                "compiled/current/items/assets/private.sqlite": b"private",
                "compiled/current/events/client/private.json": b"private",
                "admin-web/index.html": b"web",
                "admin-web/assets/app.js": b"script",
            }.items():
                path = root / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(content)
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                tunnel_port = sock.getsockname()[1]
            config = (ROOT / "docker/Caddyfile").read_text(encoding="utf-8")
            config = config.replace("auto_https off", "auto_https off\n    admin off")
            config = config.replace("/srv/admin-web", (root / "admin-web").as_posix())
            config = config.replace("root * /srv", "root * " + root.as_posix())
            path = root / "Caddyfile"
            path.write_text(config, encoding="utf-8")
            env = dict(os.environ, CADDY_PORT=str(port), CADDY_TUNNEL_PORT=str(tunnel_port))
            process = subprocess.Popen(
                [binary, "run", "--config", str(path)],
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            try:
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

                def get(route):
                    try:
                        with opener.open(f"http://127.0.0.1:{port}{route}", timeout=2) as resp:
                            return resp.status, resp.read()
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
                for route, expected in (
                    ("/game-assets/items/assets/card.png", b"current"),
                    ("/game-assets/items/assets/old.png", b"previous"),
                    ("/game-assets/items/assets/base.png", b"base"),
                    ("/admin/", b"web"),
                ):
                    self.assertEqual(get(route), (200, expected), route)
                for route in (
                    "/event-health",
                    "/event-health/check",
                    "/game-assets/items/assets/private.sqlite",
                    "/game-assets/events/client/private.json",
                    "/game-assets/items/assets/missing.png",
                    "/admin/assets/missing.js",
                    "/admin/.git/config",
                ):
                    self.assertEqual(get(route)[0], 404, route)
            finally:
                process.terminate()
                process.wait(timeout=5)


if __name__ == "__main__":
    unittest.main()
