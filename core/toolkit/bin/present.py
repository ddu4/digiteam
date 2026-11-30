#!/usr/bin/env python3
"""present.py: the presenter seat's readiness check (standard library only).

  present.py check [--seat S] [--json]      what the seat can make now and what is missing, with the fix

It installs nothing, logs in nowhere and calls no service. HTML pages, slides and diagrams need no tools;
video needs ffmpeg and Manim in the seat's venv (`.team/seats/<seat>/venv`); narration goes through
`bin/tts.py say` and needs `[tts]` in team.toml: a url plus either `entra_resource` with az on
PATH, or `key_env` naming a set env var. Exit 0 when video and narration are both ready, 1 otherwise (the
report says what works). Copied as-is into every team.
"""
import argparse, ipaddress, json, os, platform, re, shutil, subprocess, sys, urllib.parse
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

TEAM = Path(__file__).resolve().parent.parent
ROOT = TEAM.parent
TOML = TEAM / "team.toml"
SKILLS = ["html-artifacts", "html-slides", "archify", "docking"]
VENV_PY = "3.12"  # Manim builds on 3.12; the newest Python may have no wheels for its C extensions yet


def die(msg):
    sys.exit(f"present: {msg}")


def cfg():
    import tomllib
    try:
        return tomllib.loads(TOML.read_text())
    except FileNotFoundError:
        return {}
    except tomllib.TOMLDecodeError as e:
        die(f"team.toml: {e}")


def seat_name(c, given=None):
    if given:
        return given
    return next((s["name"] for s in c.get("seat", []) if s.get("role") == "presenter" and s.get("name")), "presenter")


def run(cmd, timeout=30, env=None):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env)
        return r.returncode, (r.stdout or "") + (r.stderr or "")
    except (OSError, subprocess.TimeoutExpired) as e:
        return 127, str(e)


def first_line(text):
    return next((l.strip() for l in text.splitlines() if l.strip()), "")


def brew_prefix():
    # <prefix>/bin/brew; not resolved: on Intel macOS and Linuxbrew it links into <prefix>/Homebrew
    b = shutil.which("brew")
    return str(Path(b).parent.parent) if b else None


def pkg_env():
    """pkg-config sees Homebrew's .pc files (the Manim build needs them; uv's build env may not)."""
    env = dict(os.environ)
    bp = brew_prefix()
    if bp:
        env["PKG_CONFIG_PATH"] = os.pathsep.join(x for x in (f"{bp}/lib/pkgconfig", env.get("PKG_CONFIG_PATH")) if x)
    return env


def system_fix(pkgs):
    """The command a human runs to install system packages (the seat never runs it)."""
    if sys.platform == "darwin":
        names = {"ffmpeg": "ffmpeg", "cairo": "cairo", "pango": "pango", "pkg-config": "pkg-config",
                 "uv": "uv", "latex": "--cask mactex-no-gui"}
        if not brew_prefix():
            return "install Homebrew (https://brew.sh), then: brew install " + " ".join(names[p] for p in pkgs)
        cask = [names[p] for p in pkgs if names[p].startswith("--cask")]
        plain = [names[p] for p in pkgs if not names[p].startswith("--cask")]
        cmds = (["brew install " + " ".join(plain)] if plain else []) + [f"brew install {c}" for c in cask]
        return " && ".join(cmds)
    names = {"ffmpeg": "ffmpeg", "cairo": "libcairo2-dev", "pango": "libpango1.0-dev", "pkg-config": "pkg-config",
             "uv": None, "latex": "texlive-latex-extra"}
    apt = [names[p] for p in pkgs if names.get(p)]
    out = [f"sudo apt-get install -y {' '.join(apt)} (Debian/Ubuntu; use your distro's package names otherwise)"] if apt else []
    if "uv" in pkgs:
        out.append("uv: `pipx install uv` or your package manager")
    return "; ".join(out)


def tts_url_ok(url):
    """The rule bin/tts.py enforces: https, or plain http only to a loopback host."""
    u = urllib.parse.urlsplit(url)
    if u.scheme == "https" and u.hostname:
        return True
    if u.scheme != "http":
        return False
    if u.hostname == "localhost":
        return True
    try:
        return ipaddress.ip_address(u.hostname or "").is_loopback
    except ValueError:
        return False


def venv_python(venv):
    return venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")


def rel(p):
    try:
        return str(Path(p).relative_to(ROOT))
    except ValueError:
        return str(p)


def find_skill(name):
    home = Path.home()
    pats = [home / ".copilot/skills" / name, home / ".claude/skills" / name, home / ".agents/skills" / name]
    for p in pats:
        if (p / "SKILL.md").is_file():
            return str(p)
    for base in (home / ".copilot/installed-plugins", home / ".copilot/local-marketplace", home / ".claude/plugins"):
        if base.is_dir():
            for hit in base.glob(f"**/skills/{name}/SKILL.md"):
                return str(hit.parent)
    return None


def ignored(path):
    rc, _ = run(["git", "-C", str(ROOT), "rev-parse", "--is-inside-work-tree"], timeout=10)
    if rc:
        return None  # not under git: nothing to ignore
    rc, _ = run(["git", "-C", str(ROOT), "check-ignore", "-q", "--no-index", str(path)], timeout=10)
    return rc == 0


def check(seat=None):
    c = cfg()
    name = seat_name(c, seat)
    venv = TEAM / "seats" / name / "venv"
    tts = c.get("tts") or {}
    items = []

    def add(key, need, ok, detail, fix=""):
        items.append({"item": key, "need": need, "ok": bool(ok), "detail": detail, "fix": "" if ok else fix})

    # video: ffmpeg with the encoders and filters the pipeline uses
    ff = shutil.which("ffmpeg")
    if ff:
        _, v = run([ff, "-hide_banner", "-version"])
        _, enc = run([ff, "-hide_banner", "-encoders"])
        _, flt = run([ff, "-hide_banner", "-filters"])
        miss = [x for x, src in (("libx264", enc), ("aac", enc), ("mov_text", enc), ("loudnorm", flt),
                                 ("ebur128", flt)) if not re.search(rf"\b{x}\b", src)]
        add("ffmpeg", "video", not miss, first_line(v)[:80] + (f"; missing {', '.join(miss)}" if miss else ""),
            "an ffmpeg build with libx264, aac, loudnorm (Homebrew's has them): ask the human")
    else:
        add("ffmpeg", "video", False, "not on PATH", system_fix(["ffmpeg"]) + "  (ask the human)")
    add("ffprobe", "video", shutil.which("ffprobe"), shutil.which("ffprobe") or "not on PATH",
        "comes with ffmpeg: " + system_fix(["ffmpeg"]))

    # Manim in the seat's venv
    vpy = venv_python(venv)
    manim_ver = None
    if vpy.exists():
        rc, pv = run([str(vpy), "-c", "import sys; print('%d.%d.%d' % sys.version_info[:3])"])
        pyver = first_line(pv) if rc == 0 else "?"
        rc, mv = run([str(vpy), "-c", "import manim; print(manim.__version__)"], timeout=120)
        manim_ver = first_line(mv) if rc == 0 else None
        add("venv", "video", pyver != "?", f"{rel(venv)} (Python {pyver})",
            f"the venv's Python does not run: delete {rel(venv)} and create it again")
        bp = brew_prefix()
        install = (f"PKG_CONFIG_PATH={bp}/lib/pkgconfig " if bp else "") + f"uv pip install --python {rel(vpy)} manim"
        add("manim", "video", manim_ver, f"Manim {manim_ver}" if manim_ver else "not importable in the venv",
            f"{install}  (inside the venv; if the build fails on Python {pyver}, recreate the venv with "
            f"Python {VENV_PY})")
    else:
        add("venv", "video", False, f"{rel(venv)} missing",
            f"uv venv --python {VENV_PY} {rel(venv)}  (if uv has to download Python {VENV_PY}, it goes to uv's "
            "cache outside the venv: ask the supervisor first; without uv: "
            f"python{VENV_PY} -m venv {rel(venv)})")
        add("manim", "video", False, "no venv yet", "create the venv first")

    # build deps for installing Manim (pycairo builds against cairo); not needed once Manim is installed
    pc = shutil.which("pkg-config")
    if manim_ver:
        add("build deps", "setup", True, "not needed: Manim is installed")
    elif not pc:
        add("pkg-config", "setup", False, "not on PATH (installing Manim builds pycairo, which finds cairo with it)",
            system_fix(["pkg-config", "cairo"]) + "  (ask the human)")
    else:
        env = pkg_env()
        has = {mod: run([pc, "--exists", mod], env=env)[0] == 0 for mod in ("cairo", "pangocairo")}
        add("cairo", "setup", has["cairo"], "found by pkg-config" if has["cairo"] else "not found by pkg-config",
            system_fix(["cairo"]) + "  (ask the human)")
        add("pango", "optional", has["pangocairo"], "found by pkg-config" if has["pangocairo"] else
            "not found (needed only if ManimPango has no wheel for the venv's Python and builds from source)",
            system_fix(["pango"]) + "  (only if the Manim install fails on ManimPango; ask the human)")
    uv = shutil.which("uv")
    add("uv", "setup", uv or manim_ver, uv or ("not needed: Manim is installed" if manim_ver else "not on PATH"),
        system_fix(["uv"]) + "  (ask the human), or use python -m venv and pip")

    # narration: bin/tts.py with team.toml [tts] (README "Text to speech"); checked without logging in
    url = str(tts.get("url") or "").strip()
    add("tts url", "narration", tts_url_ok(url), url or "[tts] url is empty",
        "the supervisor adds [tts] to team.toml (README \"Text to speech\"; https, plain http only for localhost)")
    key_env, app = str(tts.get("key_env") or ""), str(tts.get("entra_resource") or "")
    login = tts.get("login", "auto")
    tools = [t for t in ("az",) if login in ("auto", t) and shutil.which(t)]
    if key_env and os.environ.get(key_env):
        add("tts auth", "narration", True, f"api-key from ${key_env} (set)")
    elif app:
        add("tts auth", "narration", tools, f"Entra token via {tools[0]} (the first call may open a browser sign-in)"
            if tools else f"no {'az' if login == 'auto' else login} on PATH",
            "the human installs the Azure CLI and runs `az login`")
    else:
        add("tts auth", "narration", False, "[tts] has no entra_resource" + (f"; ${key_env} not set" if key_env else ""),
            "the supervisor sets [tts] entra_resource (token login), or key_env and the human exports that variable")

    # optional
    tex = shutil.which("latex") or shutil.which("pdflatex")
    add("latex", "optional", tex, tex or "not on PATH (only Manim MathTex/Tex need it)",
        system_fix(["latex"]) + "  (only if you need MathTex; ask the human)")
    for sk in SKILLS:
        where = find_skill(sk)
        add(f"skill:{sk}", "optional", where, where or "not found in the usual places (the session's skill list "
            "is authoritative)", "optional: install it if the human wants it")
    for what, path in (("venv", venv / "x"), ("videos", TEAM / "out" / "present" / "x.mp4")):
        ig = ignored(path)
        if ig is not None:
            add(f"git-ignore:{what}", "setup", ig, f"{rel(path.parent if what == 'venv' else path.parent / '*.mp4')} "
                + ("ignored" if ig else "NOT ignored"),
                f"ask the supervisor to ignore {'.team/**/venv/' if what == 'venv' else '.team/out/present/**/*.mp4'} "
                "(.gitignore or .git/info/exclude)")

    ok = lambda need: all(i["ok"] for i in items if i["need"] == need)
    video, narration = ok("video"), ok("narration")
    summary = {"seat": name, "platform": f"{platform.system()} {platform.machine()}",
               "html_slides_diagrams": True, "video": video, "narration": narration,
               "ready": video and narration}
    return summary, items


def cmd_check(a):
    summary, items = check(a.seat)
    if a.json:
        print(json.dumps({"summary": summary, "items": items}, indent=1))
    else:
        print(f"presenter readiness for seat '{summary['seat']}' ({summary['platform']})")
        for i in items:
            mark = "ok  " if i["ok"] else ("-   " if i["need"] == "optional" else "MISS")
            print(f"  {mark} {i['need']:<9} {i['item']:<20} {i['detail']}")
            if i["fix"]:
                print(f"       fix: {i['fix']}")
        print("can make: HTML pages, slides, diagrams"
              + (", silent video" if summary["video"] else "")
              + (", narrated video" if summary["ready"] else "")
              + ("" if summary["narration"] else "; narration not ready (see the tts lines)"))
        print("ready" if summary["ready"] else "not ready: fix the MISS lines (system installs go to the human)")
    sys.exit(0 if summary["ready"] else 1)


def main():
    ap = argparse.ArgumentParser(description="presenter seat: readiness check")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("check", help="what the seat can make now and what is missing")
    p.add_argument("--seat")
    p.add_argument("--json", action="store_true")
    p.set_defaults(fn=cmd_check)
    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
