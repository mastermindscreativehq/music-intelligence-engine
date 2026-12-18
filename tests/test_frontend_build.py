"""The Vercel build ships every module the app imports (audit M9).

The build script used to copy a hand-maintained file list, and a view missing
from it broke production at least four times. The script now walks the
frontend tree; this test runs it on a temporary copy and fails if any
relative ``import ... from "./x.js"`` in the built output points at a file
that is not there, or if a page or script in the source is not shipped.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

FRONTEND = Path(__file__).resolve().parents[1] / "frontend"
IMPORT = re.compile(r"""(?:import|export)\s[^"']*?from\s+["'](\.{1,2}/[^"']+)["']""")


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class FrontendBuildShipsEverything(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls._tmp.name) / "frontend"
        shutil.copytree(FRONTEND, cls.root,
                        ignore=shutil.ignore_patterns("dist", "node_modules"))
        result = subprocess.run(
            ["node", str(cls.root / "scripts" / "inject-config.mjs")],
            capture_output=True, text=True, timeout=120,
            env={**os.environ, "MIE_API_BASE_URL": "https://api.example.test"})
        cls.build_output = result.stdout + result.stderr
        cls.returncode = result.returncode
        cls.dist = cls.root / "dist"

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def test_build_succeeds(self):
        self.assertEqual(self.returncode, 0, self.build_output)

    def test_every_source_asset_is_shipped(self):
        for path in self.root.rglob("*"):
            rel = path.relative_to(self.root)
            if rel.parts[0] in ("dist", "scripts") or not path.is_file():
                continue
            if path.suffix in (".html", ".css", ".js"):
                with self.subTest(asset=str(rel)):
                    self.assertTrue((self.dist / rel).is_file())

    def test_every_relative_import_resolves_in_dist(self):
        for module in self.dist.rglob("*.js"):
            for target in IMPORT.findall(module.read_text(encoding="utf-8")):
                resolved = (module.parent / target).resolve()
                with self.subTest(module=module.name, imports=target):
                    self.assertTrue(resolved.is_file(), f"{module} -> {target}")

    def test_api_origin_is_substituted(self):
        config = (self.dist / "js" / "config.js").read_text(encoding="utf-8")
        self.assertNotIn("__MIE_API_BASE_URL__", config)
        self.assertIn("https://api.example.test", config)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
