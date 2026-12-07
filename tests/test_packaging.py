"""Exercise the console entry point, license and skill in both distributions."""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import tarfile
import unittest
import zipfile
from email import message_from_bytes
from pathlib import Path


class TestPackaging(unittest.TestCase):
    @unittest.skipUnless(importlib.util.find_spec("build"), "requires the development build tools")
    def test_install_skill_from_wheel(self) -> None:
        repo = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source"
            source.mkdir()
            for name in ("pyproject.toml", "README.md", "MANIFEST.in", "LICENSE"):
                shutil.copy2(repo / name, source / name)
            for name in ("src", "skills", "bin", "docs"):
                shutil.copytree(repo / name, source / name, symlinks=True,
                                ignore=shutil.ignore_patterns("__pycache__", "*.egg-info"))
            build = subprocess.run(
                [sys.executable, "-m", "build", "--no-isolation"],
                cwd=source, capture_output=True, text=True, timeout=60,
            )
            self.assertEqual(build.returncode, 0, build.stderr)
            wheel = next((source / "dist").glob("*.whl"))
            expected_license = (repo / "LICENSE").read_bytes()
            with tarfile.open(next((source / "dist").glob("*.tar.gz"))) as archive:
                root_name = archive.getnames()[0].split("/")[0]
                entry = archive.getmember(f"{root_name}/bin/batonrun")
                self.assertTrue(entry.mode & 0o111)
                self.assertEqual(archive.extractfile(entry).read(), (repo / "bin/batonrun").read_bytes())
                self.assertEqual(archive.extractfile(f"{root_name}/LICENSE").read(), expected_license)
                guide = "docs/cli-guide.md"
                self.assertEqual(archive.extractfile(f"{root_name}/{guide}").read(), (repo / guide).read_bytes())
            with zipfile.ZipFile(wheel) as archive:
                metadata_path, = (name for name in archive.namelist() if name.endswith(".dist-info/METADATA"))
                metadata = message_from_bytes(archive.read(metadata_path))
                self.assertEqual(metadata.get("License-Expression"), "MIT")
                self.assertIn("LICENSE", metadata.get_all("License-File", []))
                license_path = metadata_path.rsplit("/", 1)[0] + "/licenses/LICENSE"
                self.assertEqual(archive.read(license_path), expected_license)
            home = root / "profile"
            env = dict(os.environ, HOME=str(home), PYTHONPATH=str(wheel))
            result = subprocess.run(
                [sys.executable, "-m", "batonrun", "install-skill", "--target", "all", "--json"],
                cwd=root, env=env, capture_output=True, text=True, timeout=10,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            installed = json.loads(result.stdout)["installed"]
            self.assertEqual(len(installed), 4)
            expected = (repo / "skills/batonrun-leader/SKILL.md").read_bytes()
            for target in map(Path, installed):
                self.assertTrue(target.is_relative_to(home))
                self.assertEqual(target.read_bytes(), expected)
