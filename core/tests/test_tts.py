import http.server, json, os, socket, shutil, subprocess, sys, tempfile, threading, unittest
from pathlib import Path

PLUGIN = Path(__file__).resolve().parent.parent
TTS = PLUGIN / "toolkit" / "bin" / "tts.py"


class Handler(http.server.BaseHTTPRequestHandler):
    seen = []

    def do_POST(self):
        if self.path.startswith("/redirect"):
            Handler.seen.append({"redirected": True, "auth": self.headers.get("Authorization")})
            self.send_response(302)
            self.send_header("Location", "http://127.0.0.1:9/elsewhere")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        Handler.seen.append({"auth": self.headers.get("Authorization"), "key": self.headers.get("api-key"), "body": body})
        ctype, payload = {"/html": ("text/html", b"<html>login</html>"),
                          "/octet-text": ("application/octet-stream", b"{\"error\": \"x\"}"),
                          "/octet-mp3": ("application/octet-stream", b"ID3octet")}.get(
            self.path.split("?")[0], ("audio/mpeg", b"ID3fake"))
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, *a):
        pass


class TtsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        Handler.seen = []
        team = self.tmp / ".team"
        (team / "bin").mkdir(parents=True)
        shutil.copy(TTS, team / "bin" / "tts.py")
        url = f"http://127.0.0.1:{self.srv.server_port}/openai/deployments/x-tts/audio/speech"
        (team / "team.toml").write_text(
            f'[tts]\nurl = "{url}"\nentra_resource = "app-123"\nkey_env = "FAKE_TTS_KEY"\nvoice = "alloy"\nspeed = 1.1\n'
            f'cache_dir = "{self.tmp / "cache"}"\n')
        fake = self.tmp / "fakebin"
        fake.mkdir()
        (fake / "az").write_text('#!/bin/sh\n[ "$4" = "app-123" ] && echo tok-secret || exit 1\n')
        (fake / "az").chmod(0o755)
        self.env = {**os.environ, "PATH": f"{fake}:{os.environ['PATH']}"}
        self.env.pop("FAKE_TTS_KEY", None)
        self.tool = team / "bin" / "tts.py"

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        shutil.rmtree(self.tmp)

    def run_tts(self, env):
        return subprocess.run([sys.executable, str(self.tool), "say", "hi there", "-o", str(self.tmp / "o.mp3")],
                              capture_output=True, text=True, env=env)

    def test_bearer_token_from_az(self):
        r = self.run_tts(self.env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(Handler.seen[0]["auth"], "Bearer tok-secret")
        self.assertIsNone(Handler.seen[0]["key"])
        self.assertEqual(Handler.seen[0]["body"]["speed"], 1.1)
        self.assertEqual((self.tmp / "o.mp3").read_bytes(), b"ID3fake")
        self.assertNotIn("tok-secret", r.stdout + r.stderr)

    def set_login(self, login):
        toml = self.tool.parent.parent / "team.toml"
        toml.write_text(toml.read_text() + f'login = "{login}"\n')

    def test_explicit_az_login(self):
        self.set_login("az")
        r = self.run_tts(self.env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(Handler.seen[0]["auth"], "Bearer tok-secret")

    def test_unsupported_login_refused(self):
        self.set_login("unsupported")
        r = self.run_tts(self.env)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("login must be auto or az", r.stderr)
        self.assertEqual(Handler.seen, [])

    def set_url(self, url):
        toml = self.tool.parent.parent / "team.toml"
        lines = [l for l in toml.read_text().splitlines() if not l.startswith("url = ")]
        toml.write_text("\n".join(lines[:1] + [f'url = "{url}"'] + lines[1:]) + "\n")

    def test_plain_http_refused_except_localhost(self):
        self.set_url("http://tts.example.com/openai/deployments/x-tts/audio/speech")
        r = self.run_tts(self.env)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("must be https", r.stderr)
        self.assertEqual(Handler.seen, [])

    def test_connection_error_is_a_short_message(self):
        with socket.socket() as s:
            s.bind(("localhost", 0))
            port = s.getsockname()[1]
        self.set_url(f"http://localhost:{port}/closed")
        r = self.run_tts(self.env)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("tts: request to", r.stderr)
        self.assertNotIn("Traceback", r.stderr)

    def test_redirect_not_followed(self):
        self.set_url(f"http://127.0.0.1:{self.srv.server_port}/redirect")
        r = self.run_tts(self.env)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("HTTP 302", r.stderr)
        self.assertIn("not followed", r.stderr)
        self.assertEqual(len(Handler.seen), 1)
        self.assertNotIn("tok-secret", r.stdout + r.stderr)

    def test_unchanged_line_comes_from_cache(self):
        self.assertEqual(self.run_tts(self.env).returncode, 0)
        r = self.run_tts(self.env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("(cached)", r.stdout)
        self.assertEqual(len(Handler.seen), 1)
        self.assertEqual((self.tmp / "o.mp3").read_bytes(), b"ID3fake")
        r = subprocess.run([sys.executable, str(self.tool), "say", "other words", "-o", str(self.tmp / "p.mp3")],
                           capture_output=True, text=True, env=self.env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(len(Handler.seen), 2)
        r = subprocess.run([sys.executable, str(self.tool), "say", "hi there", "-o", str(self.tmp / "o.mp3"),
                            "--no-cache"], capture_output=True, text=True, env=self.env)
        self.assertNotIn("(cached)", r.stdout)
        self.assertEqual(len(Handler.seen), 3)
        self.assertFalse(list((self.tmp / "cache").glob("*.tmp")))

    def test_non_audio_response_refused(self):
        for path in ("/html", "/octet-text"):
            self.set_url(f"http://127.0.0.1:{self.srv.server_port}{path}")
            r = self.run_tts(self.env)
            self.assertNotEqual(r.returncode, 0)
            self.assertIn("not audio", r.stderr)
            self.assertFalse((self.tmp / "o.mp3").exists())
            self.assertFalse(list((self.tmp / "cache").glob("*.audio")) if (self.tmp / "cache").exists() else [])
        self.set_url(f"http://127.0.0.1:{self.srv.server_port}/octet-mp3")
        self.assertEqual(self.run_tts(self.env).returncode, 0)

    def test_key_env_wins_when_set(self):
        r = self.run_tts({**self.env, "FAKE_TTS_KEY": "k-secret"})
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(Handler.seen[0]["key"], "k-secret")
        self.assertIsNone(Handler.seen[0]["auth"])
        self.assertNotIn("k-secret", r.stdout + r.stderr)

    def test_missing_config_and_failed_login(self):
        (self.tool.parent.parent / "team.toml").write_text('[tts]\nurl = "http://127.0.0.1:1/x"\nentra_resource = "other"\n')
        r = self.run_tts(self.env)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("az login", r.stderr)
        (self.tool.parent.parent / "team.toml").write_text("[team]\nname = 'x'\n")
        r = self.run_tts(self.env)
        self.assertIn("no [tts] url", r.stderr)


if __name__ == "__main__":
    unittest.main()
