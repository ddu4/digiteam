#!/usr/bin/env python3
"""tts.py: text to speech for team demos and presenter seats (standard library only).

  tts.py say "text" -o out.mp3 [--voice V] [--speed S] [--instructions I] [--no-cache]

A line already spoken with the same url, model, voice, speed and instructions is copied from the cache
(`cache_dir`, default ~/.cache/team-tts; outside .team/ so it is never committed) instead of calling the
endpoint again. A response that is not audio (by Content-Type, else by its first bytes) is refused and
nothing is written.

Endpoint comes from team.toml [tts] (an OpenAI-style /audio/speech URL):
  url            full speech URL, including api-version; https only (http for localhost); redirects are not
                 followed, so the token never goes to another host
  entra_resource Entra app id; the bearer token is issued for this app (no key to hand out)
  login          "auto" (default) or "az": `az account get-access-token --resource <entra_resource>`
  key_env        optional env var holding an api-key; used instead of a token when that var is set
  model, voice, speed, instructions   request defaults
  cache_dir      where spoken lines are cached (default ~/.cache/team-tts)
The token and the key are never printed. Copied as-is into every team.
"""
import argparse, hashlib, ipaddress, json, os, shutil, subprocess, sys, urllib.error, urllib.parse, urllib.request
from pathlib import Path

if sys.version_info < (3, 11) and not os.environ.get("TEAM_PY_REEXEC"):
    # an older python3 is first on PATH: rerun under an installed 3.11+ (tomllib) when there is one
    import shutil as _sh
    for _c in ("python3.14", "python3.13", "python3.12", "python3.11", "/opt/homebrew/bin/python3", "/usr/local/bin/python3"):
        _p = _sh.which(_c)
        if _p and subprocess.run([_p, "-c", "import tomllib"], capture_output=True).returncode == 0:
            os.environ["TEAM_PY_REEXEC"] = "1"
            os.execv(_p, [_p, os.path.abspath(__file__), *sys.argv[1:]])
    sys.exit(f"{os.path.basename(__file__)} needs Python 3.11+ (tomllib); this is {sys.version.split()[0]}. "
             "Install one, e.g. brew install python@3.12.")
import tomllib

TEAM = Path(__file__).resolve().parent.parent


def _loopback(host):
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host or "").is_loopback
    except ValueError:
        return False


def load_cfg():
    p = TEAM / "team.toml"
    cfg = tomllib.loads(p.read_text()).get("tts", {}) if p.is_file() else {}
    if not cfg.get("url"):
        sys.exit("tts: no [tts] url in .team/team.toml; see the plugin README (Text to speech).")
    u = urllib.parse.urlsplit(cfg["url"])
    if not (u.scheme == "https" or (u.scheme == "http" and _loopback(u.hostname))):
        sys.exit("tts: [tts] url must be https (plain http only for localhost); the token would travel in clear.")
    return cfg


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib copies request headers (the bearer token or api-key) onto a redirect, even to another host."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _az_token(app):
    try:
        # Only the public app id goes on the command line; the token comes back on captured stdout.
        r = subprocess.run(
            ["az", "account", "get-access-token", "--resource", app, "--query", "accessToken", "-o", "tsv"],
            capture_output=True, text=True, timeout=60)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return None
    return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else None


def auth_headers(cfg):
    key_env = cfg.get("key_env")
    if key_env and os.environ.get(key_env):
        return {"api-key": os.environ[key_env]}
    app = cfg.get("entra_resource")
    if not app:
        sys.exit("tts: set [tts] entra_resource, or key_env with that env var exported.")
    login = cfg.get("login", "auto")
    if login not in ("auto", "az"):
        sys.exit(f"tts: [tts] login must be auto or az (got {login!r}).")
    tok = _az_token(app)
    if not tok:
        sys.exit("tts: no Entra token; install the Azure CLI and run `az login` (with --tenant if needed), then retry.")
    return {"Authorization": "Bearer " + tok}

AUDIO_MAGIC = (b"ID3", b"\xff\xfb", b"\xff\xf3", b"\xff\xf2", b"\xff\xf1", b"\xff\xf9", b"RIFF", b"OggS",
               b"fLaC", b"\x1aE\xdf\xa3")


def is_audio(ctype, data):
    ct = (ctype or "").split(";")[0].strip().lower()
    if ct.startswith("audio/"):
        return True
    if ct and ct != "application/octet-stream":
        return False
    return data.startswith(AUDIO_MAGIC) or data[4:8] == b"ftyp"


def cache_path(cfg, body):
    root = Path(os.path.expanduser(cfg.get("cache_dir") or "~/.cache/team-tts"))
    key = json.dumps({"url": cfg["url"], **body}, sort_keys=True, ensure_ascii=False)
    return root / (hashlib.sha256(key.encode()).hexdigest()[:32] + ".audio")


def say(cfg, text, out, voice=None, speed=None, instructions=None, cache=True):
    body = {"model": cfg.get("model", "gpt-4o-mini-tts"), "input": text, "voice": voice or cfg.get("voice", "alloy")}
    if speed or cfg.get("speed"):
        body["speed"] = float(speed or cfg["speed"])
    if instructions or cfg.get("instructions"):
        body["instructions"] = instructions or cfg["instructions"]
    cp = cache_path(cfg, body)
    if cache and cp.is_file() and cp.stat().st_size:
        Path(out).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(cp, out)
        print(f"{out} {cp.stat().st_size}B (cached)")
        return
    req = urllib.request.Request(cfg["url"], data=json.dumps(body).encode(),
                                 headers={**auth_headers(cfg), "Content-Type": "application/json"})
    try:
        with urllib.request.build_opener(_NoRedirect).open(req, timeout=120) as r:
            data, ctype = r.read(), r.headers.get("Content-Type")
    except urllib.error.HTTPError as e:
        where = f" (redirect to {e.headers.get('Location')} not followed)" if 300 <= e.code < 400 else ""
        sys.exit(f"tts: HTTP {e.code}{where}: {e.read()[:300].decode('utf-8', 'replace')}")
    except (urllib.error.URLError, TimeoutError) as e:
        sys.exit(f"tts: request to {cfg['url']} failed: {getattr(e, 'reason', e)}")
    if not data or not is_audio(ctype, data):
        sys.exit(f"tts: the response is not audio (Content-Type {ctype or 'none'}, {len(data)}B): "
                 f"{data[:200].decode('utf-8', 'replace')!r}; nothing written")
    Path(out).parent.mkdir(parents=True, exist_ok=True)
    Path(out).write_bytes(data)
    try:  # --no-cache skips the lookup only; a fresh result still refreshes the cache
        cp.parent.mkdir(parents=True, exist_ok=True)
        tmp = cp.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_bytes(data)
        os.replace(tmp, cp)
    except OSError as e:
        print(f"tts: could not update audio cache: {e}", file=sys.stderr)
    print(f"{out} {len(data)}B")


def main():
    ap = argparse.ArgumentParser(prog="tts.py")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("say")
    s.add_argument("text")
    s.add_argument("-o", "--out", required=True)
    s.add_argument("--voice")
    s.add_argument("--speed")
    s.add_argument("--instructions")
    s.add_argument("--no-cache", action="store_true", help="always call the endpoint (the result still refreshes the cache)")
    a = ap.parse_args()
    say(load_cfg(), a.text, a.out, a.voice, a.speed, a.instructions, cache=not a.no_cache)


if __name__ == "__main__":
    main()
