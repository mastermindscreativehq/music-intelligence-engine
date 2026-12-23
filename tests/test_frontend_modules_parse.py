"""Every frontend ES module must parse.

The console is a set of native ES modules with no build step, so one syntax
error in any module (a stray parenthesis in views/dashboard.js once slipped
through) stops the whole app from starting, on every page. Most frontend
modules are never imported by a test, so parse each one here.
"""

from __future__ import annotations

import shutil
import subprocess
import unittest
from pathlib import Path

FRONTEND_JS = Path(__file__).resolve().parent.parent / "frontend" / "js"


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class FrontendModulesParse(unittest.TestCase):

    def test_every_module_parses_as_an_es_module(self):
        modules = sorted(FRONTEND_JS.rglob("*.js"))
        self.assertGreater(len(modules), 10, "frontend modules not found")
        for path in modules:
            with self.subTest(module=str(path.relative_to(FRONTEND_JS))):
                proc = subprocess.run(
                    ["node", "--input-type=module", "--check"],
                    input=path.read_bytes(), capture_output=True, timeout=60)
                self.assertEqual(
                    proc.returncode, 0,
                    proc.stderr.decode("utf-8", "replace")[:800])

    def test_the_check_rejects_a_syntax_error(self):
        proc = subprocess.run(["node", "--input-type=module", "--check"],
                              input=b"export const a = (1));\n",
                              capture_output=True, timeout=60)
        self.assertNotEqual(proc.returncode, 0)


if __name__ == "__main__":
    unittest.main()
