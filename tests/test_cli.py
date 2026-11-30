import ast
import os
import shutil
import subprocess
import sys
import unittest

from support import REPO, TempDir, make_team_root

TEAM = REPO / "bin" / "team"


def _old_python():
    p = "/usr/bin/python3"
    try:
        out = subprocess.run([p, "-c", "import sys; print(sys.version_info >= (3, 11))"], capture_output=True,
                             text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    return p if out == "False" else None


OLD_PYTHON = _old_python()


def run_team(*args, cwd=None, env=None):
    return subprocess.run([sys.executable, str(TEAM), *args], cwd=cwd, capture_output=True, text=True,
                          env={**os.environ, **(env or {})}, timeout=60)


class Entry(unittest.TestCase):
    def test_entry_parses_on_python_3_9(self):
        ast.parse(TEAM.read_text(), feature_version=(3, 9))

    def test_usage_error_is_2(self):
        self.assertEqual(run_team("nosuchverb").returncode, 2)
        self.assertEqual(run_team("staff", "core").returncode, 2)  # --assignment is required

    def test_no_team_root_is_4(self):
        with TempDir() as d:
            p = run_team("status", cwd=d, env={"CLAUDE_PROJECT_DIR": ""})
            self.assertEqual(p.returncode, 4, p.stderr)
            self.assertIn("no team root", p.stderr)

    def test_root_from_the_shim_argument(self):
        with TempDir() as d:
            root = make_team_root(d / "ctx")
            p = run_team("--root", str(root), "view", "command", cwd=d)
            self.assertEqual(p.returncode, 0, p.stderr)
            self.assertIn(str(root / ".team" / "bin" / "team"), p.stdout)

    @unittest.skipUnless(OLD_PYTHON, "needs a Python < 3.11 (macOS /usr/bin/python3)")
    def test_old_python_re_execs_with_team_python_given_by_name(self):
        name = os.path.basename(sys.executable)
        if not shutil.which(name):
            self.skipTest(f"{name} is not on PATH")
        p = subprocess.run([OLD_PYTHON, str(TEAM), "--version"], capture_output=True, text=True, timeout=60,
                           env={**os.environ, "TEAM_PYTHON": name})
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("team ", p.stdout)

    def test_version(self):
        p = run_team("--version")
        self.assertEqual(p.returncode, 0)
        self.assertRegex(p.stdout, r"\d+\.\d+\.\d+")


if __name__ == "__main__":
    unittest.main()
