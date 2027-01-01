"""Exercise npps4-ctl.py container lifecycle and image resolution with a mock Docker CLI."""

import contextlib
import importlib.util
import json
import os
import pathlib
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[1]
DOCKER_MOCK = r"""import json
import os
import pathlib
import sys

args = sys.argv[1:]
log = pathlib.Path(os.environ["MOCK_DOCKER_LOG"])
with log.open("a", encoding="utf-8") as output:
    output.write(json.dumps(args) + "\n")

if args[:2] == ["compose", "version"]:
    sys.exit(0)
if args[:2] == ["load", "-i"]:
    print(os.environ.get("MOCK_LOAD_OUTPUT", "Loaded image: npps4:loaded\n"))
    sys.exit(int(os.environ.get("MOCK_LOAD_EXIT", "0")))
if args[:2] == ["image", "inspect"]:
    target = args[2] if len(args) > 2 else ""
    if target == "npps4-tunnel:local" and os.environ.get("MOCK_TUNNEL_MISSING"):
        sys.exit(1)
    if os.environ.get("MOCK_IMAGE_MISSING") and target != "npps4-tunnel:local":
        sys.exit(1)
    sys.exit(0)
if not args or args[0] != "compose":
    sys.exit(2)
arguments = args[1:]
if arguments[:1] == ["--profile"]:
    arguments = arguments[2:]
op = arguments[0]
failure = os.environ.get("MOCK_FAILURE", "")
if op == "up" and failure == f"up-{arguments[-1]}":
    sys.exit(1)
if op == "pull" and failure == f"pull-{arguments[-1]}":
    sys.exit(1)
if op == "build" and failure == "build":
    sys.exit(1)
if op == "ps" and "--quiet" in arguments:
    print("111111111111abcdef")
if op == "up" and arguments[-1] == "tunnel":
    runtime = pathlib.Path("runtime")
    runtime.mkdir(exist_ok=True)
    url = "https://new.trycloudflare.com"
    (runtime / "tunnel-url.txt").write_text(url + "\n", encoding="utf-8")
    (runtime / "tunnel-state.json").write_text(
        json.dumps({"status": "ready", "url": url, "container_id": "111111111111"}), encoding="utf-8"
    )
"""


def _load_ctl():
    spec = importlib.util.spec_from_file_location("npps4_ctl_ctrl", ROOT / "npps4-ctl.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ctl = _load_ctl()


def _setup_deploy_dir(directory: pathlib.Path) -> None:
    (directory / "keys").mkdir(parents=True, exist_ok=True)
    (directory / "keys" / "server_private_key.pem").write_bytes(b"PRIVATE-KEY")
    (directory / "config").mkdir(parents=True, exist_ok=True)
    lines = ["[main]", 'server_private_key = "/keys/server_private_key.pem"', "[static_assets]"]
    lines.extend(f'{k} = "{v}"' for k, v in ctl.EXPECTED_STATIC_ASSETS.items())
    (directory / "config" / "config.toml").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (directory / ".env").write_text("SERVER_IMAGE=ghcr.io/example/npps4:v1.0.0\n", encoding="utf-8")

    # Minimal valid staging resources and admin-web.
    db_file = directory / "tmp.sqlite"
    with contextlib.closing(sqlite3.connect(db_file)) as db:
        db.execute("CREATE TABLE meta (id INTEGER PRIMARY KEY)")
        db.commit()
    db_bytes = db_file.read_bytes()
    db_file.unlink()
    for rel in ctl.RESOURCE_DATABASES:
        p = directory / "resources" / "staging" / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(db_bytes)
    ctl.use_asset(directory, "resources", "staging")
    web = directory / "admin-web" / "staging"
    web.mkdir(parents=True)
    (web / "index.html").write_text("<html></html>", encoding="utf-8")
    ctl.use_asset(directory, "admin-web", "staging")


class ControlScriptTest(unittest.TestCase):
    def setUp(self):
        self.directory = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        _setup_deploy_dir(self.directory)
        self.archive = self.directory / "npps4-staging.tar.gz"
        self.archive.write_bytes(b"fake-archive")
        self.bin = self.directory / "bin"
        self.bin.mkdir()
        mock_py = self.bin / "docker_mock.py"
        mock_py.write_text(DOCKER_MOCK, encoding="utf-8")
        if os.name == "nt":
            wrapper = self.bin / "docker.cmd"
            wrapper.write_text(f'@"{sys.executable}" "{mock_py}" %*\r\n', encoding="utf-8")
        else:
            wrapper = self.bin / "docker"
            wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{mock_py}" "$@"\n', encoding="utf-8")
            wrapper.chmod(0o755)
        self.log = self.directory / "docker.jsonl"
        self.env = dict(
            os.environ,
            PATH=str(self.bin) + os.pathsep + os.environ["PATH"],
            MOCK_DOCKER_LOG=str(self.log),
        )

    def calls(self) -> list[list[str]]:
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines() if line]

    def run_ctl(self, *args: str, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        env = dict(self.env)
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [sys.executable, str(ROOT / "npps4-ctl.py"), *args],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    def run_ctl_inprocess(self, *args: str, extra_env: dict[str, str] | None = None) -> int:
        env = dict(self.env)
        if extra_env:
            env.update(extra_env)
        with mock.patch.dict(os.environ, env, clear=True):
            return ctl.run(args, deploy_dir=self.directory)

    def test_reload_command_is_removed(self):
        result = self.run_ctl("reload")
        self.assertNotEqual(result.returncode, 0)

    def test_start_pulls_missing_and_starts_in_order(self):
        code = self.run_ctl_inprocess("start")
        self.assertEqual(code, 0)
        calls = self.calls()
        pull_calls = [c for c in calls if "pull" in c]
        self.assertEqual([c[-1] for c in pull_calls], ["npps4", "caddy"])
        for c in pull_calls:
            self.assertEqual(c[c.index("--policy") + 1], "missing")
        up_calls = [c for c in calls if "up" in c]
        self.assertEqual([c[-1] for c in up_calls], ["npps4", "admin-api", "caddy"])
        for c in up_calls:
            self.assertIn("--pull", c)
            self.assertEqual(c[c.index("--pull") + 1], "never")
            self.assertIn("--wait", c)

    def test_force_pull_uses_policy_always(self):
        code = self.run_ctl_inprocess("restart", "--pull")
        self.assertEqual(code, 0)
        pull_calls = [c for c in self.calls() if "pull" in c]
        self.assertEqual([c[c.index("--policy") + 1] for c in pull_calls], ["always", "always"])

    def test_image_file_precedence_and_load_validation(self):
        (self.directory / ".env").write_text(
            f"SERVER_IMAGE=ghcr.io/example/npps4:v1.0.0\nSERVER_IMAGE_FILE={self.archive}\n",
            encoding="utf-8",
        )
        # Named image load succeeds and skips remote pull for npps4.
        code = self.run_ctl_inprocess("start", "--image-file", str(self.archive))
        self.assertEqual(code, 0)
        calls = self.calls()
        self.assertIn(["load", "-i", str(self.archive)], calls)
        pull_targets = [c[-1] for c in calls if "pull" in c]
        self.assertEqual(pull_targets, ["caddy"])

        # Image ID load also succeeds.
        self.log.unlink()
        image_id = "sha256:" + "a" * 64
        code = self.run_ctl_inprocess(
            "start",
            extra_env={"MOCK_LOAD_OUTPUT": f"Loaded image ID: {image_id}\n"},
        )
        self.assertEqual(code, 0)

        # 0 loaded images fails closed before stopping consumers.
        self.log.unlink()
        code = self.run_ctl_inprocess("start", extra_env={"MOCK_LOAD_OUTPUT": "nothing here\n"})
        self.assertEqual(code, 1)
        self.assertFalse(any("stop" in c for c in self.calls()))

        # Multiple loaded images fails closed.
        self.log.unlink()
        code = self.run_ctl_inprocess(
            "start",
            extra_env={"MOCK_LOAD_OUTPUT": "Loaded image: a:1\nLoaded image: b:2\n"},
        )
        self.assertEqual(code, 1)
        self.assertFalse(any("stop" in c for c in self.calls()))

    def test_image_ref_checks_locally_unless_pull_is_passed(self):
        code = self.run_ctl_inprocess("start", "--image", "npps4:local-dev")
        self.assertEqual(code, 0)
        self.assertIn(["image", "inspect", "npps4:local-dev"], self.calls())
        self.assertEqual([c[-1] for c in self.calls() if "pull" in c], ["caddy"])

        self.log.unlink()
        code = self.run_ctl_inprocess(
            "start", "--image", "npps4:missing", extra_env={"MOCK_IMAGE_MISSING": "1"}
        )
        self.assertEqual(code, 1)
        self.assertFalse(any("stop" in c for c in self.calls()))

        self.log.unlink()
        code = self.run_ctl_inprocess("start", "--image", "npps4:remote", "--pull")
        self.assertEqual(code, 0)
        self.assertEqual([c[-1] for c in self.calls() if "pull" in c], ["npps4", "caddy"])

    def test_preflight_failure_skips_docker_load_and_stop(self):
        (self.directory / "keys" / "server_private_key.pem").write_bytes(b"")
        code = self.run_ctl_inprocess("start", "--image-file", str(self.archive))
        self.assertEqual(code, 1)
        self.assertEqual(self.calls(), [])

    def test_up_failure_stops_consumers_and_tunnel_mode_waits_for_url(self):
        code = self.run_ctl_inprocess("start", extra_env={"MOCK_FAILURE": "up-caddy"})
        self.assertEqual(code, 1)
        stop_calls = [c for c in self.calls() if "stop" in c]
        self.assertEqual(len(stop_calls), 2)

        self.log.unlink()
        code = self.run_ctl_inprocess(
            "start",
            "--use-temporary-url",
            extra_env={"MOCK_TUNNEL_MISSING": "1"},
        )
        self.assertEqual(code, 0)
        self.assertTrue(any("build" in c and c[-1] == "tunnel" for c in self.calls()))
        self.assertEqual(self.run_ctl_inprocess("url"), 0)

    def test_sudo_flag_supported_before_and_after_subcommand_on_posix_only(self):
        seen: list[list[str]] = []

        def fake_run(cmd, **kwargs):
            seen.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

        if os.name == "posix":
            with mock.patch.object(ctl.subprocess, "run", side_effect=fake_run), mock.patch.object(
                ctl.shutil, "which", return_value="/usr/bin/tool"
            ):
                self.assertEqual(self.run_ctl_inprocess("--sudo", "stop"), 0)
                self.assertEqual(self.run_ctl_inprocess("stop", "--sudo"), 0)
            self.assertTrue(all(cmd[0] == "sudo" and cmd[1].startswith("--preserve-env=") for cmd in seen))
            self.assertTrue(all("ACTIVE_RESOURCES_DIR" in cmd[1] for cmd in seen))

        with mock.patch.object(ctl.os, "name", "nt"):
            self.assertEqual(self.run_ctl_inprocess("--sudo", "stop"), 1)

    def test_logs_and_status_accept_service_and_follow(self):
        self.assertEqual(self.run_ctl_inprocess("logs", "admin-api", "-f"), 0)
        self.assertEqual(
            self.calls()[-1],
            ["compose", "--profile", "temp-tunnel", "logs", "--follow", "admin-api"],
        )
        self.assertEqual(self.run_ctl_inprocess("status"), 0)

    def test_assets_pull_passes_no_progress_flag(self):
        with mock.patch.object(ctl, "pull_asset") as pull_mock:
            self.assertEqual(self.run_ctl_inprocess("assets", "pull", "resources", "--no-progress"), 0)
            self.assertEqual(pull_mock.call_count, 1)
            self.assertFalse(pull_mock.call_args.kwargs["show_progress"])

            pull_mock.reset_mock()
            self.assertEqual(self.run_ctl_inprocess("assets", "pull", "admin-web"), 0)
            self.assertEqual(pull_mock.call_count, 1)
            self.assertTrue(pull_mock.call_args.kwargs["show_progress"])


if __name__ == "__main__":
    unittest.main()
