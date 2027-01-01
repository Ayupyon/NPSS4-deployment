"""Tests for host asset management, preflight checks, Compose layout, and Caddy routing."""

import contextlib
import errno
import hashlib
import importlib.util
import io
import json
import os
import pathlib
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
