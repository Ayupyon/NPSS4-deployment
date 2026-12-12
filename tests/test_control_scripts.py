"""Check image preparation and deployment failures without a Docker daemon."""

import json
import os
import pathlib
import shutil
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
MOCK_DOCKER = r"""#!/usr/bin/env python3
import json
import os
import pathlib
import sys

arguments = sys.argv[1:]
log = pathlib.Path(os.environ["MOCK_DOCKER_LOG"])
with log.open("a") as output:
    output.write(json.dumps(arguments) + "\n")

if arguments[:2] == ["image", "inspect"]:
    inspections = sum(
        json.loads(line)[:2] == ["image", "inspect"]
        for line in log.read_text().splitlines()
    )
    print("sha256:changed" if os.environ.get("MOCK_TAG_CHANGED") and inspections > 1
          else "sha256:candidate")
    sys.exit(0)
if arguments[0] == "run":
    sys.exit(1 if os.environ.get("MOCK_FAILURE") == "isolated-validation" else 0)
if arguments[0] != "compose":
    sys.exit(2)
arguments = arguments[1:]
if arguments[:1] == ["--profile"]:
    arguments = arguments[2:]
operation = arguments[0]
failure = "validation" if operation == "run" else operation
if failure == os.environ.get("MOCK_FAILURE"):
    sys.exit(1)
if operation == "config" and "--environment" in arguments:
    print("TUNNEL_READY_TIMEOUT=" + os.environ.get("MOCK_TUNNEL_TIMEOUT", "0"))
if operation == "ps" and "--quiet" in arguments:
    if "--all" in arguments:
        print("222222222222abcdef")
    elif os.environ.get("MOCK_TUNNEL_RUNNING"):
        print("111111111111abcdef")
if operation == "up":
    runtime = pathlib.Path("runtime")
    url = "https://new-tunnel.trycloudflare.com"
    (runtime / "tunnel-url.txt").write_text(url + "\n")
    (runtime / "tunnel-state.json").write_text(json.dumps({
        "status": "ready", "url": url, "container_id": "222222222222"
    }, indent=2) + "\n")
"""


class BashControlScriptTest(unittest.TestCase):
    """Exercise control commands with a recording Docker executable."""

    interpreter = "bash"
    script_name = "npps4-ctl.sh"
    control_options: tuple[str, ...] = ("--no-sudo",)

    def setUp(self) -> None:
        self.directory = pathlib.Path(
            self.enterContext(tempfile.TemporaryDirectory())
        ).resolve()
        shutil.copyfile(ROOT / self.script_name, self.directory / self.script_name)
        (self.directory / ".env").touch()
        (self.directory / "config").mkdir()
        (self.directory / "runtime").mkdir()
        self.binary_directory = self.directory / "bin"
        self.binary_directory.mkdir()
        docker = self.binary_directory / "docker"
        docker.write_text(MOCK_DOCKER)
        docker.chmod(0o755)
        self.log = self.directory / "docker.jsonl"
        self.environment = {
            **os.environ,
            "PATH": f"{self.binary_directory}{os.pathsep}{os.environ['PATH']}",
            "MOCK_DOCKER_LOG": str(self.log),
        }

    def run_control(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        """Run the copied script against the isolated deployment directory."""
        return subprocess.run(
            [
                self.interpreter,
                str(self.directory / self.script_name),
                *self.control_options,
                *arguments,
            ],
            env=self.environment,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )

    def calls(self) -> list[list[str]]:
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def operations(self) -> list[str]:
        return [call[3] if call[1] == "--profile" else call[1] for call in self.calls()]

    def test_start_prepares_images_before_starting_services(self) -> None:
        result = self.run_control("start")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            self.operations(), ["version", "config", "pull", "build", "stop", "up"]
        )
        self.assertIn(
            ["compose", "pull", "--policy", "always", "--ignore-buildable"],
            self.calls(),
        )
        self.assertIn(["compose", "build", "--pull"], self.calls())
        self.assertIn(
            ["compose", "up", "-d", "--no-build", "--pull", "never"], self.calls()
        )

    def test_existing_config_is_validated_before_restart_stops_services(self) -> None:
        (self.directory / "config/config.toml").write_text("[main]\n")
        result = self.run_control("restart")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            self.operations(),
            ["version", "config", "pull", "build", "run", "stop", "stop", "up"],
        )
        self.assertIn(
            [
                "compose",
                "run",
                "--rm",
                "--no-deps",
                "--pull",
                "never",
                "-T",
                "image-updater",
                "--validate-startup",
            ],
            self.calls(),
        )

    def test_preparation_failure_preserves_services_and_tunnel_url(self) -> None:
        (self.directory / "config/config.toml").write_text("[main]\n")
        url_file = self.directory / "runtime/tunnel-url.txt"
        for command in ("start", "restart"):
            for failure in ("config", "pull", "build", "validation"):
                with self.subTest(command=command, failure=failure):
                    self.log.write_text("")
                    url_file.write_text("https://old-tunnel.trycloudflare.com\n")
                    self.environment["MOCK_FAILURE"] = failure
                    result = self.run_control(command)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertNotIn("stop", self.operations())
                    self.assertNotIn("up", self.operations())
                    self.assertEqual(
                        url_file.read_text(), "https://old-tunnel.trycloudflare.com\n"
                    )
                    failed_operation = "run" if failure == "validation" else failure
                    self.assertEqual(self.operations()[-1], failed_operation)

    def test_tunnel_profile_applies_to_all_preparation_and_start_commands(self) -> None:
        (self.directory / "config/config.toml").write_text("[main]\n")
        self.environment["MOCK_TUNNEL_RUNNING"] = "1"
        result = self.run_control("start", "--use-temporary-url")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(
            "Temporary public URL: https://new-tunnel.trycloudflare.com", result.stdout
        )
        for call in self.calls()[1:]:
            self.assertEqual(call[:3], ["compose", "--profile", "temp-tunnel"])
        self.assertNotIn("stop", self.operations())

    def test_invalid_tunnel_timeout_fails_before_preparing_or_stopping(self) -> None:
        self.environment["MOCK_TUNNEL_TIMEOUT"] = "invalid"
        result = self.run_control("restart", "--use-temporary-url")
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("pull", self.operations())
        self.assertNotIn("stop", self.operations())

    def test_build_flag_remains_compatible(self) -> None:
        result = self.run_control("start", "--build")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.operations().count("build"), 1)


@unittest.skipUnless(shutil.which("pwsh"), "PowerShell is not installed")
class PowerShellControlScriptTest(BashControlScriptTest):
    """Apply the same deployment behavior checks to PowerShell."""

    interpreter = "pwsh"
    script_name = "npps4-ctl.ps1"
    control_options = ()


class StartupValidatorTest(unittest.TestCase):
    """Check candidate isolation, rejection, and tag changes under the lock."""

    def setUp(self) -> None:
        self.directory = pathlib.Path(
            self.enterContext(tempfile.TemporaryDirectory())
        ).resolve()
        self.log = self.directory / "docker.jsonl"
        for name, contents in (
            ("docker", MOCK_DOCKER),
            ("flock", "#!/bin/sh\nexit 0\n"),
        ):
            executable = self.directory / name
            executable.write_text(contents)
            executable.chmod(0o755)
        self.environment = {
            **os.environ,
            "PATH": f"{self.directory}{os.pathsep}{os.environ['PATH']}",
            "MOCK_DOCKER_LOG": str(self.log),
            "SERVER_IMAGE": "example.test/npps4:master",
            "IMAGE_POLL_INTERVAL": "120",
        }

    def validate(self) -> subprocess.CompletedProcess[str]:
        # Keep the production functions, with temporary host paths and no polling loop.
        definitions = (
            (ROOT / "docker/entrypoint-image-updater.sh")
            .read_text()
            .split("\ndiscover_project\n", 1)[0]
        )
        return subprocess.run(
            [
                "bash",
                "-c",
                definitions + "\nruntime=$1\nhost_project_dir=$1\nvalidate_startup\n",
                "validate",
                str(self.directory),
            ],
            env=self.environment,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )

    def test_validation_uses_isolated_candidate_image_and_readonly_mounts(self) -> None:
        result = self.validate()
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = [json.loads(line) for line in self.log.read_text().splitlines()]
        self.assertEqual([call[0] for call in calls], ["image", "run", "image"])
        candidate = calls[1]
        self.assertEqual(
            candidate[:7],
            ["run", "--rm", "--pull", "never", "--network", "none", "--env"],
        )
        self.assertIn("sha256:candidate", candidate)
        mounts = [
            candidate[index + 1]
            for index, argument in enumerate(candidate)
            if argument == "--mount"
        ]
        self.assertEqual(len(mounts), 3)
        self.assertTrue(all(mount.endswith(",readonly") for mount in mounts))

    def test_incompatible_candidate_aborts(self) -> None:
        self.environment["MOCK_FAILURE"] = "isolated-validation"
        result = self.validate()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("could not validate", result.stderr)

    def test_tag_change_during_validation_aborts(self) -> None:
        self.environment["MOCK_TAG_CHANGED"] = "1"
        result = self.validate()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("tag changed during validation", result.stderr)


if __name__ == "__main__":
    unittest.main()
