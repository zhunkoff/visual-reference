"""Regression checks for the build environment recipe and immutable image lock."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


SCRIPTS = Path(__file__).resolve().parent
LABEL = "io.github.zhunkoff.world-illustrated.build-env.recipe-sha256"
IMAGE = "ghcr.io/zhunkoff/world-illustrated-build-env@sha256:" + "a" * 64


class BuildImageTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.scripts = self.root / "scripts"
        self.scripts.mkdir()
        for name in ("build-image.sh", "build-env-recipe.sh"):
            shutil.copy(SCRIPTS / name, self.scripts)

        self.recipe = self.root / "build-env"
        self.recipe.mkdir()
        (self.recipe / "Dockerfile").write_text("FROM debian@sha256:example\n")
        (self.recipe / "debian.sources").write_text("URIs: http://snapshot/20261225T000000Z/\n")
        (self.recipe / ".dockerignore").write_text("image.lock\n.DS_Store\n**/.DS_Store\n")
        self.lock = self.recipe / "image.lock"
        self.lock.write_text(IMAGE + "\n")

        bin_directory = self.root / "bin"
        bin_directory.mkdir()
        docker = bin_directory / "docker"
        docker.write_text('''#!/usr/bin/env python3
import json
import os
from pathlib import Path
import sys

args = sys.argv[1:]
with open(os.environ["DOCKER_LOG"], "a") as log:
    log.write(json.dumps(args) + "\\n")
cached = Path(os.environ["DOCKER_CACHE"])
if args[:2] == ["image", "inspect"]:
    if not cached.exists():
        sys.exit(1)
    if "--format" in args:
        if os.environ.get("INSPECT_FAIL"):
            sys.exit(1)
        print(os.environ["IMAGE_METADATA"])
elif args[0] == "pull":
    if os.environ.get("PULL_FAIL"):
        sys.exit(1)
    cached.touch()
elif args[0] != "build":
    sys.exit(2)
''')
        docker.chmod(0o755)
        self.log = self.root / "docker.log"
        self.cache = self.root / "docker-cache"
        self.cache.touch()
        self.env = os.environ | {
            "PATH": f"{bin_directory}:{os.environ['PATH']}",
            "DOCKER_LOG": str(self.log),
            "DOCKER_CACHE": str(self.cache),
        }
        self.label = self.recipe_label()
        self.env["IMAGE_METADATA"] = "linux/amd64 " + self.label.split("=", 1)[1]

    def recipe_label(self):
        result = subprocess.run([self.scripts / "build-env-recipe.sh", "label"],
                                cwd=self.root, env=self.env, text=True, capture_output=True, check=True)
        return result.stdout.strip()

    def build(self):
        return subprocess.run([self.scripts / "build-image.sh"], cwd=self.root,
                              env=self.env, text=True, capture_output=True)

    def docker_calls(self):
        if not self.log.exists():
            return []
        return [json.loads(line) for line in self.log.read_text().splitlines()]

    def assert_rejected(self, result):
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(any(args[0] == "build" for args in self.docker_calls()))

    def test_recipe_label_excludes_generated_lock_and_macos_metadata(self):
        self.assertRegex(self.label, r"^" + LABEL.replace(".", r"\.") + r"=sha256:[0-9a-f]{64}$")
        self.lock.write_text("a different immutable reference\n")
        (self.recipe / ".DS_Store").write_bytes(b"metadata")
        self.assertEqual(self.recipe_label(), self.label)

    def test_recipe_label_uses_file_mode_instead_of_access_permissions(self):
        # A mounted filesystem can report executable access for files whose
        # executable mode bits are clear. Use the actual recorded mode bits.
        (self.recipe / "Dockerfile").chmod(0o644)
        (self.recipe / "debian.sources").chmod(0o755)
        manifest = hashlib.sha256()
        for path in sorted(self.recipe.iterdir()):
            if path == self.lock:
                continue
            manifest.update(f"./{path.name}\0".encode())
            manifest.update(b"executable\0" if path.stat().st_mode & 0o111 else b"file\0")
            manifest.update(hashlib.sha256(path.read_bytes()).hexdigest().encode() + b"\n")
        self.assertEqual(self.recipe_label(), f"{LABEL}=sha256:{manifest.hexdigest()}")

    def test_recipe_label_includes_additional_inputs_paths_and_executable_bits(self):
        dependency = self.recipe / "dependency.sh"
        dependency.write_text("#!/bin/sh\n")
        added = self.recipe_label()
        self.assertNotEqual(added, self.label)
        dependency.chmod(0o755)
        executable = self.recipe_label()
        self.assertNotEqual(executable, added)
        renamed = dependency.rename(self.recipe / "renamed.sh")
        self.assertNotEqual(self.recipe_label(), executable)
        renamed.unlink()
        self.assertEqual(self.recipe_label(), self.label)

    def test_recipe_label_includes_symlink_targets(self):
        dependency = self.recipe / "dependency"
        dependency.symlink_to("Dockerfile")
        first = self.recipe_label()
        dependency.unlink()
        dependency.symlink_to("debian.sources")
        self.assertNotEqual(self.recipe_label(), first)

    def test_recipe_label_is_independent_of_checkout_path_and_creation_order(self):
        other = self.root / "other-checkout"
        (other / "scripts").mkdir(parents=True)
        (other / "build-env").mkdir()
        script = shutil.copy(self.scripts / "build-env-recipe.sh", other / "scripts")
        for path in sorted(self.recipe.iterdir(), reverse=True):
            shutil.copy(path, other / "build-env")
        result = subprocess.run([script, "label"], cwd=other, env=self.env,
                                text=True, capture_output=True, check=True)
        self.assertEqual(result.stdout.strip(), self.label)

    def test_valid_cached_image_builds_using_exact_digest(self):
        result = self.build()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.docker_calls(), [
            ["image", "inspect", IMAGE],
            ["image", "inspect", "--format", '{{.Os}}/{{.Architecture}} {{index .Config.Labels "' + LABEL + '"}}', IMAGE],
            ["build", "--platform", "linux/amd64", "--build-arg", "BUILD_ENV_IMAGE=" + IMAGE,
             "--tag", "world-illustrated-build", "."],
        ])

    def test_missing_local_image_is_pulled_by_exact_digest_then_verified(self):
        self.cache.unlink()
        result = self.build()
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.docker_calls()
        self.assertEqual(calls[:2], [["image", "inspect", IMAGE], ["pull", "--platform", "linux/amd64", IMAGE]])
        self.assertEqual(calls[2][:3], ["image", "inspect", "--format"])
        self.assertEqual(calls[3][0], "build")

    def test_recipe_changes_reject_old_digest_before_building(self):
        for filename in ("Dockerfile", "debian.sources", ".dockerignore"):
            with self.subTest(filename=filename):
                path = self.recipe / filename
                original = path.read_bytes()
                path.write_bytes(original + b"\n# changed recipe\n")
                self.assertNotEqual(self.recipe_label(), self.label)
                result = self.build()
                self.assert_rejected(result)
                self.assertIn("does not match the current linux/amd64 recipe", result.stderr)
                path.write_bytes(original)

    def test_mismatched_recipe_is_rejected_after_pulling_image(self):
        self.cache.unlink()
        (self.recipe / "dependency.conf").write_text("new dependency\n")
        result = self.build()
        self.assert_rejected(result)
        self.assertIn("does not match", result.stderr)
        self.assertEqual(self.docker_calls()[:2], [
            ["image", "inspect", IMAGE], ["pull", "--platform", "linux/amd64", IMAGE],
        ])

    def test_missing_recipe_label_or_wrong_platform_is_rejected(self):
        for metadata in ("linux/amd64 <no value>", "linux/amd64 ",
                         "linux/arm64 " + self.label.split("=", 1)[1]):
            with self.subTest(metadata=metadata):
                self.env["IMAGE_METADATA"] = metadata
                result = self.build()
                self.assert_rejected(result)
                self.assertIn("does not match", result.stderr)

    def test_pull_and_inspection_failures_are_rejected(self):
        self.cache.unlink()
        self.env["PULL_FAIL"] = "1"
        self.assert_rejected(self.build())
        self.env.pop("PULL_FAIL")
        self.env["INSPECT_FAIL"] = "1"
        self.assert_rejected(self.build())

    def test_failed_recipe_input_checksum_rejects_build_before_docker(self):
        checksum = self.root / "bin/sha256sum"
        checksum.write_text('''#!/usr/bin/env python3
import hashlib
import sys

data = sys.stdin.buffer.read()
if data.startswith(b"image.lock\\n"):
    sys.exit(1)
print(hashlib.sha256(data).hexdigest() + "  -")
''')
        checksum.chmod(0o755)
        self.assert_rejected(self.build())
        self.assertEqual(self.docker_calls(), [])

    def test_invalid_lock_is_rejected_before_invoking_docker(self):
        for invalid in ("# pending\n", "ghcr.io/zhunkoff/world-illustrated-build-env:latest\n",
                        IMAGE + "\nextra\n"):
            with self.subTest(invalid=invalid):
                self.lock.write_text(invalid)
                self.assert_rejected(self.build())
                self.assertEqual(self.docker_calls(), [])


if __name__ == "__main__":
    unittest.main()
