"""Tests for toolkit/bin/present.py: the presenter seat's readiness check, with fake tools on a controlled
PATH, a fake venv and a fake HOME. Narration readiness reads team.toml [tts] (bin/tts.py, tested in
test_tts.py) without logging in or calling anything.

Run: python3 -W error::ResourceWarning -m unittest discover -s plugins/capsule-team/tests -p 'test_present.py' -v
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
PLUGIN = os.path.normpath(os.path.join(HERE, ".."))
sys.path.insert(0, os.path.join(PLUGIN, "scripts"))
import preflight as PF  # noqa: E402

KEY = "sk-test-SECRET-0123456789"
FFMPEG = """#!/bin/sh
case "$*" in
  *-encoders*) echo " V..... libx264  H.264"; echo " A..... aac  AAC"; echo " S..... mov_text  3GPP text" ;;
  *-filters*) echo " ... %s  A->A"; echo " ... ebur128  A->N" ;;
  *) echo "ffmpeg version 8.0-test Copyright" ;;
esac
"""
VENV_PY = """#!/bin/sh
case "$*" in
  *"import manim"*) echo "0.22.0" ;;
  *) exec "%s" "$@" ;;
esac
"""


def team_toml(seat="presenter", tts=None):
    lines = ['[team]', 'name = "demo"', '', '[[seat]]', 'name = "api"', 'role = "repo"', '',
             '[[seat]]', f'name = "{seat}"', 'role = "presenter"', '']
    if tts is not None:
        lines += ["[tts]"] + [f"{k} = {json.dumps(v)}" for k, v in tts.items()] + [""]
    return "\n".join(lines)


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = os.path.realpath(tempfile.mkdtemp())
        self.home = os.path.join(self.dir, "home")
        self.bin = os.path.join(self.dir, "fakebin")
        os.makedirs(os.path.join(self.dir, ".team", "bin"))
        os.makedirs(self.home)
        os.makedirs(self.bin)
        shutil.copy(os.path.join(PLUGIN, "toolkit", "bin", "present.py"), self.team("bin", "present.py"))
        self.write_toml()

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    def team(self, *p):
        return os.path.join(self.dir, ".team", *p)

    def write_toml(self, **kw):
        with open(self.team("team.toml"), "w") as f:
            f.write(team_toml(**kw))

    def tool(self, name, text):
        p = os.path.join(self.bin, name)
        with open(p, "w") as f:
            f.write(text)
        os.chmod(p, 0o755)

    def env(self, **extra):
        return {"PATH": self.bin, "HOME": self.home, **extra}

    def present(self, *args, env=None, input=None):
        return subprocess.run([sys.executable, self.team("bin", "present.py"), *args], capture_output=True,
                              text=True, cwd=self.dir, env=env or self.env(), input=input, timeout=60)


class Check(Base):
    def check(self, **env):
        r = self.present("check", "--json", env=self.env(**env))
        out = json.loads(r.stdout)
        return r.returncode, out["summary"], {i["item"]: i for i in out["items"]}

    def full_toolchain(self, seat="presenter", filters="loudnorm"):
        self.tool("ffmpeg", FFMPEG % filters)
        self.tool("ffprobe", "#!/bin/sh\nexit 0\n")
        self.tool("uv", "#!/bin/sh\nexit 0\n")
        vbin = self.team("seats", seat, "venv", "bin")
        os.makedirs(vbin)
        with open(os.path.join(vbin, "python"), "w") as f:
            f.write(VENV_PY % sys.executable)
        os.chmod(os.path.join(vbin, "python"), 0o755)

    def test_nothing_installed(self):
        rc, summary, items = self.check()
        self.assertEqual(rc, 1)
        self.assertEqual((summary["html_slides_diagrams"], summary["video"], summary["narration"], summary["ready"]),
                         (True, False, False, False))
        self.assertFalse(items["ffmpeg"]["ok"])
        self.assertIn("ask the human", items["ffmpeg"]["fix"])
        self.assertIn("uv venv --python 3.12 .team/seats/presenter/venv", items["venv"]["fix"])
        self.assertIn("ask the supervisor first", items["venv"]["fix"])  # uv may download Python outside the venv
        self.assertFalse(items["pkg-config"]["ok"])
        self.assertEqual(items["tts url"]["detail"], "[tts] url is empty")
        self.assertFalse(items["tts auth"]["ok"])
        self.assertFalse(any(k.startswith("git-ignore") for k in items))  # no git on PATH: nothing to check

    def test_ready_and_the_key_is_never_shown(self):
        self.full_toolchain()
        self.write_toml(tts={"url": "https://speech.example/v1/audio/speech", "key_env": "MY_TTS"})
        skill = os.path.join(self.home, ".copilot", "skills", "archify")
        os.makedirs(skill)
        open(os.path.join(skill, "SKILL.md"), "w").close()
        rc, summary, items = self.check(MY_TTS=KEY)
        self.assertEqual(rc, 0, items)
        self.assertTrue(summary["ready"])
        self.assertEqual(items["manim"]["detail"], "Manim 0.22.0")
        self.assertEqual(items["build deps"]["detail"], "not needed: Manim is installed")
        self.assertEqual(items["tts auth"]["detail"], "api-key from $MY_TTS (set)")
        self.assertTrue(items["skill:archify"]["ok"])
        self.assertFalse(items["skill:docking"]["ok"])  # optional: does not block readiness
        text = self.present("check", env=self.env(MY_TTS=KEY))
        self.assertEqual(text.returncode, 0)
        self.assertIn("narrated video", text.stdout)
        self.assertNotIn(KEY, text.stdout + text.stderr)

    def test_token_login_needs_az_and_never_runs_it(self):
        self.write_toml(tts={"url": "https://speech.example/v1/audio/speech", "entra_resource": "app-id"})
        _, summary, items = self.check()
        self.assertFalse(summary["narration"])
        self.assertEqual(items["tts auth"]["detail"], "no az on PATH")
        self.assertIn("Azure CLI", items["tts auth"]["fix"])
        ran = os.path.join(self.dir, "ran")
        self.tool("az", f"#!/bin/sh\ntouch {ran}\n")
        _, summary, items = self.check()
        self.assertTrue(items["tts auth"]["ok"])
        self.assertIn("via az", items["tts auth"]["detail"])
        self.assertFalse(os.path.exists(ran))  # check finds the tool, it does not log in
        self.write_toml(tts={"url": "https://speech.example/v1/audio/speech", "entra_resource": "app-id", "login": "az"})
        _, _, items = self.check()
        self.assertIn("via az", items["tts auth"]["detail"])
        self.write_toml(tts={"url": "http://speech.example/v1", "key_env": "MY_TTS"})
        _, _, items = self.check(MY_TTS=KEY)
        self.assertFalse(items["tts url"]["ok"])  # tts.py refuses plain http

    def test_video_without_narration_and_a_custom_seat_name(self):
        self.write_toml(seat="deck")
        self.full_toolchain(seat="deck")
        rc, summary, items = self.check()
        self.assertEqual(rc, 1)
        self.assertEqual((summary["seat"], summary["video"], summary["narration"]), ("deck", True, False))
        self.assertIn(".team/seats/deck/venv", items["venv"]["detail"])
        self.assertIn("silent video", self.present("check").stdout)

    def test_ffmpeg_without_loudnorm(self):
        self.full_toolchain(filters="volume")
        _, summary, items = self.check()
        self.assertFalse(items["ffmpeg"]["ok"])
        self.assertIn("missing loudnorm", items["ffmpeg"]["detail"])
        self.assertFalse(summary["video"])

    def test_git_ignore(self):
        git = shutil.which("git")
        if not git:
            self.skipTest("git not installed")
        os.symlink(git, os.path.join(self.bin, "git"))
        genv = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
        subprocess.run(["git", "init", "-q", self.dir], check=True, env={**os.environ, **genv})
        with open(os.path.join(self.dir, ".gitignore"), "w") as f:
            f.write("/*\n!/.gitignore\n!/.team/\n")  # a whitelist from before the presenter lines
        _, _, items = self.check(**genv)
        self.assertFalse(items["git-ignore:venv"]["ok"])
        self.assertFalse(items["git-ignore:videos"]["ok"])
        self.assertIn(".team/out/present/**/*.mp4", items["git-ignore:videos"]["fix"])
        with open(os.path.join(self.dir, ".gitignore"), "w") as f:
            f.write(PF.WHITELIST)  # what /team create writes now
        _, _, items = self.check(**genv)
        self.assertTrue(items["git-ignore:venv"]["ok"])
        self.assertTrue(items["git-ignore:videos"]["ok"])


def load(name):
    import importlib.util
    spec = importlib.util.spec_from_file_location(f"_{name}", os.path.join(PLUGIN, "toolkit", "bin", f"{name}.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Helpers(unittest.TestCase):
    def setUp(self):
        self.dir = os.path.realpath(tempfile.mkdtemp())
        self.path = os.environ.get("PATH", "")

    def tearDown(self):
        os.environ["PATH"] = self.path
        shutil.rmtree(self.dir, ignore_errors=True)

    def test_brew_prefix_does_not_follow_the_brew_symlink(self):
        # Intel macOS / Linuxbrew: <prefix>/bin/brew -> <prefix>/Homebrew/bin/brew
        prefix = os.path.join(self.dir, "usr", "local")
        real = os.path.join(prefix, "Homebrew", "bin")
        os.makedirs(real)
        os.makedirs(os.path.join(prefix, "bin"))
        with open(os.path.join(real, "brew"), "w") as f:
            f.write("#!/bin/sh\n")
        os.chmod(os.path.join(real, "brew"), 0o755)
        os.symlink(os.path.join(real, "brew"), os.path.join(prefix, "bin", "brew"))
        os.environ["PATH"] = os.path.join(prefix, "bin")
        P = load("present")
        self.assertEqual(P.brew_prefix(), prefix)
        self.assertTrue(P.pkg_env()["PKG_CONFIG_PATH"].startswith(os.path.join(prefix, "lib", "pkgconfig")))

    def test_tts_url_rule_matches_tts_py(self):
        P, T = load("present"), load("tts")
        T.TEAM = __import__("pathlib").Path(self.dir)
        for url in ("https://speech.example/v1", "http://localhost:8400/v1", "http://127.0.0.1:8400/v1",
                    "http://[::1]/v1", "http://localhost.example.com/v1", "http://speech.example/v1",
                    "ftp://speech.example/v1", "localhost/v1"):
            with open(os.path.join(self.dir, "team.toml"), "w") as f:
                f.write(f'[tts]\nurl = "{url}"\n')
            try:
                T.load_cfg()
                accepted = True
            except SystemExit:
                accepted = False
            self.assertEqual(P.tts_url_ok(url), accepted, url)


if __name__ == "__main__":
    unittest.main()
