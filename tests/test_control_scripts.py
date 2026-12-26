"""Exercise local control commands with a recording Docker executable."""

import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
DOCKER_MOCK = r"""import json
import os
import pathlib
import sys

args = sys.argv[1:]
log = pathlib.Path(os.environ["MOCK_DOCKER_LOG"])
with log.open("a", encoding="utf-8") as output:
    output.write(json.dumps(args) + "\n")
if args[:2] == ["image", "inspect"]:
    sys.exit(1 if os.environ.get("MOCK_TUNNEL_MISSING") else 0)
if not args or args[0] != "compose":
    sys.exit(2)
arguments = args[1:]
if arguments[:1] == ["--profile"]:
    arguments = arguments[2:]
operation = arguments[0]
failure = os.environ.get("MOCK_FAILURE", "")
if (operation == "config" and failure == "config") or (
    operation == "pull" and failure == "pull-" + arguments[-1]
) or (operation == "up" and failure == "up-" + arguments[-1]
) or (operation == "build" and failure == "build") or (
    operation == "run" and failure == "validation" and
    any(item in arguments for item in ("--validate-only", "--validate-config-only"))
) or (operation == "run" and failure == "install" and arguments[-1] == "assets-init") or (
    operation == "run" and failure == "reload" and arguments[-1] == "--reload"
):
    sys.exit(1)
if operation == "config" and "--environment" in arguments:
    print("TUNNEL_READY_TIMEOUT=2")
if operation == "ps" and "--quiet" in arguments:
    print("111111111111abcdef")
if operation == "up" and arguments[-1] == "tunnel":
    runtime = pathlib.Path("runtime")
    url = "https://new.trycloudflare.com"
    (runtime / "tunnel-url.txt").write_bytes((url + "\n").encode())
    (runtime / "tunnel-state.json").write_text(json.dumps({
        "status": "ready", "url": url, "container_id": "111111111111"
    }, indent=2))
"""


class ControlBehavior:
    interpreter = ""
    script_name = ""
    options = ()

    def setUp(self):
        self.directory = pathlib.Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        shutil.copyfile(ROOT / self.script_name, self.directory / self.script_name)
        (self.directory / ".env").touch()
        (self.directory / "runtime").mkdir()
        self.bin = self.directory / "bin"
        self.bin.mkdir()
        python_mock = self.bin / "docker_mock.py"
        python_mock.write_text(DOCKER_MOCK, encoding="utf-8")
        if os.name == "nt":
            command = self.bin / "docker.cmd"
            command.write_text(f'@"{sys.executable}" "{python_mock}" %*\r\n', encoding="utf-8")
        else:
            command = self.bin / "docker"
            command.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{python_mock}" "$@"\n', encoding="utf-8")
            command.chmod(0o755)
        self.log = self.directory / "docker.jsonl"
        self.environment = dict(os.environ, PATH=str(self.bin) + os.pathsep + os.environ["PATH"], MOCK_DOCKER_LOG=str(self.log))

    def run_control(self, *arguments):
        return subprocess.run(
            [self.interpreter, str(self.directory / self.script_name), *self.options, *arguments],
            capture_output=True, text=True, env=self.environment, timeout=20, check=False,
        )

    def calls(self):
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def operations(self):
        operations = []
        for call in self.calls():
            args = call[1:]
            if args[:1] == ["--profile"]:
                args = args[2:]
            operations.append(args[0])
        return operations

    def test_start_preflights_before_stopping_and_initializing(self):
        result = self.run_control("start")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.operations(), ["version", "pull", "config", "run", "pull", "stop", "run", "up", "up", "up"])
        calls = self.calls()
        self.assertIn("--policy", calls[1])
        self.assertEqual(calls[1][-1], "assets-init")
        self.assertIn("--validate-only", calls[3])
        self.assertEqual(calls[4][-1], "caddy")
        self.assertEqual(calls[5][-3:], ["caddy", "admin-api", "npps4"])
        self.assertEqual(calls[6][-1], "assets-init")
        self.assertIn("--force-recreate", calls[-2])
        for call in calls[-3:]:
            self.assertIn("--wait", call)
            self.assertEqual(call[call.index("--wait-timeout") + 1], "180")

    def test_preflight_failure_preserves_consumers_and_tunnel(self):
        url = self.directory / "runtime/tunnel-url.txt"
        for command in ("start", "restart", "reload"):
            with self.subTest(command=command):
                self.log.write_text("")
                url.write_text("https://old.trycloudflare.com\n")
                self.environment["MOCK_FAILURE"] = "validation"
                result = self.run_control(command)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("stop", self.operations())
                self.assertNotIn("up", self.operations())
                self.assertEqual(url.read_text().strip(), "https://old.trycloudflare.com")

    def test_missing_image_or_tunnel_build_failure_preserves_consumers(self):
        for failure in ("pull-assets-init", "pull-caddy", "build"):
            with self.subTest(failure=failure):
                self.log.write_text("")
                self.environment["MOCK_FAILURE"] = failure
                self.environment["MOCK_TUNNEL_MISSING"] = "1"
                result = self.run_control("restart", "--use-temporary-url")
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("stop", self.operations())
                self.assertNotIn("up", self.operations())

    def test_missing_tunnel_image_is_built_before_cutover(self):
        self.environment["MOCK_TUNNEL_MISSING"] = "1"
        result = self.run_control("start", "--use-temporary-url")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Temporary public URL: https://new.trycloudflare.com", result.stdout)
        self.assertLess(self.operations().index("build"), self.operations().index("stop"))

    def test_cached_tunnel_image_is_not_rebuilt(self):
        result = self.run_control("start", "--use-temporary-url")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("build", self.operations())

    def test_unready_service_fails_and_stops_consumers_before_tunnel(self):
        url = self.directory / "runtime/tunnel-url.txt"
        url.write_text("https://old.trycloudflare.com\n")
        self.environment["MOCK_FAILURE"] = "up-caddy"
        result = self.run_control("restart", "--use-temporary-url")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.operations().count("stop"), 2)
        up_calls = [call for call in self.calls() if "up" in call]
        self.assertEqual([call[-1] for call in up_calls], ["npps4", "admin-api", "caddy"])
        self.assertEqual(url.read_text().strip(), "https://old.trycloudflare.com")

    def test_second_release_failure_does_not_start_consumers(self):
        url = self.directory / "runtime/tunnel-url.txt"
        url.write_text("https://old.trycloudflare.com\n")
        self.environment["MOCK_FAILURE"] = "install"
        result = self.run_control("restart")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.operations()[-2:], ["stop", "run"])
        self.assertNotIn("up", self.operations())
        self.assertEqual(url.read_text().strip(), "https://old.trycloudflare.com")

    def test_reload_only_validates_local_config_and_requests_reload(self):
        result = self.run_control("reload")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.operations(), ["version", "config", "run", "run"])
        self.assertIn("--validate-config-only", self.calls()[-2])
        self.assertIn("--reload", self.calls()[-1])


@unittest.skipUnless(shutil.which("bash"), "Bash is not installed")
class BashControlTest(ControlBehavior, unittest.TestCase):
    interpreter = shutil.which("bash")
    script_name = "npps4-ctl.sh"
    options = ("--no-sudo",)


@unittest.skipUnless(shutil.which("pwsh"), "PowerShell is not installed")
class PowerShellControlTest(ControlBehavior, unittest.TestCase):
    interpreter = shutil.which("pwsh")
    script_name = "npps4-ctl.ps1"


if __name__ == "__main__":
    unittest.main()
