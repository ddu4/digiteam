"""The environment of every `claude` process the plugin starts (design §7.4; contracts A-E1, inv. 7).

The daemon keeps the environment of whichever call started it and hands it to every seat of every team
(spikes C1, E1). So no plugin call passes its own environment through. It starts from an allow-list:
system and locale names, plus the non-secret names that select Claude's provider and models, plus the
names the human lists in team.toml `[claude] env_pass`. Terminal-control channels and team-specific
names are never passed, even when listed.
"""
import re

# System and locale, and where Claude keeps its config (another config dir is another daemon and roster).
SYSTEM_NAMES = frozenset({"HOME", "USER", "LOGNAME", "SHELL", "PATH", "TMPDIR", "LANG", "LANGUAGE", "TZ",
                          "__CF_USER_TEXT_ENCODING", "CLAUDE_CONFIG_DIR"})
SYSTEM_PREFIXES = ("LC_",)

# Non-secret provider, gateway and model selectors (Claude Code's own names). Credentials are not here: a
# human who wants one passed lists it in env_pass, and the daemon check warns about it. Only these names may
# travel in a launch's `--settings env`, which the daemon stores in clear (spikes row 4); a gateway key goes
# through Claude's `apiKeyHelper` setting instead (a helper path, not the secret).
PROVIDER_NAMES = frozenset({
    "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY", "ANTHROPIC_BASE_URL",
    "AWS_PROFILE", "AWS_REGION", "AWS_DEFAULT_REGION",
    "CLOUD_ML_REGION", "ANTHROPIC_VERTEX_PROJECT_ID",
    "ANTHROPIC_MODEL", "ANTHROPIC_SMALL_FAST_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL",
    "ANTHROPIC_DEFAULT_SONNET_MODEL", "ANTHROPIC_DEFAULT_HAIKU_MODEL",
})

# Terminal and editor control channels (design §7.4): any holder can drive the human's terminal.
TERMINAL_CONTROL_PREFIXES = ("CMUX_", "NVIM", "ZELLIJ")
TERMINAL_CONTROL_NAMES = frozenset({
    "CMUX_SOCKET_CAPABILITY", "CMUX_SOCKET_PASSWORD", "CMUX_SOCKET_PATH", "CMUX_SOCKET", "CMUX_WORKSPACE_ID",
    "CMUX_SURFACE_ID", "CMUX_TAB_ID", "ITERM2_COOKIE", "ITERM2_KEY", "KITTY_LISTEN_ON", "WEZTERM_UNIX_SOCKET",
    "ALACRITTY_SOCKET", "NVIM", "NVIM_LISTEN_ADDRESS", "VSCODE_IPC_HOOK_CLI", "ZELLIJ", "ZELLIJ_SESSION_NAME",
    "ZELLIJ_PANE_ID",
})

# Team state never travels in the environment (core--runtime inv. 7).
TEAM_PREFIXES = ("CLAUDE_TEAM_",)
TEAM_NAMES = frozenset({"TEAM_PY_REEXEC"})

# Names that Claude and launchd add to the daemon themselves (spikes M0 setup): not a leak.
DAEMON_OWN_NAMES = frozenset({"AI_AGENT", "COREPACK_ENABLE_AUTO_PIN", "INVOCATION_ID", "LAUNCHCTL_ENV_REEXEC",
                              "NoDefaultCurrentDirectoryInExePath", "XPC_FLAGS", "XPC_SERVICE_NAME"})

NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
SECRET_SHAPED = re.compile(r"TOKEN|KEY|SECRET|PASSWORD|PASSWD|CREDENTIAL", re.I)


def is_terminal_control(name):
    return name in TERMINAL_CONTROL_NAMES or name.startswith(TERMINAL_CONTROL_PREFIXES)


def is_team_name(name):
    return name in TEAM_NAMES or name.startswith(TEAM_PREFIXES)


def never_passed(name):
    """A name no `claude` call gets, whatever team.toml says."""
    return is_terminal_control(name) or is_team_name(name)


def allowed(name, env_pass=()):
    if never_passed(name):
        return False
    return (name in SYSTEM_NAMES or name.startswith(SYSTEM_PREFIXES) or name in PROVIDER_NAMES
            or name in env_pass)


def is_secret_shaped(name):
    return bool(SECRET_SHAPED.search(name))


def claude_env(base, env_pass=(), extra=None):
    """The environment for a `claude` process: the allow-listed part of `base`, then `extra` (set by the
    caller on purpose, e.g. a test's CLAUDE_CONFIG_DIR). `extra` can't re-add a never-passed name."""
    env = {k: v for k, v in base.items() if allowed(k, env_pass)}
    for k, v in (extra or {}).items():
        if never_passed(k):
            raise ValueError(f"{k} may not be passed to claude (terminal control or team state)")
        env[k] = v
    return env


def dropped_names(base, env_pass=()):
    """Names of `base` that claude_env drops (doctor prints these; never values)."""
    return sorted(k for k in base if not allowed(k, env_pass))


def settings_env_problems(env):
    """Why a launch's `--settings env` is unsafe: it is stored in clear in the job's state.json, so it may hold
    only non-secret provider selectors."""
    out = []
    for n in env:
        if is_secret_shaped(n):
            out.append(f"{n} looks like a secret: --settings is stored in clear (use apiKeyHelper or a profile)")
        elif n not in PROVIDER_NAMES:
            out.append(f"{n} is not a provider selector, so it may not travel in --settings env")
    return out


def env_pass_problems(env_pass):
    """Why a team.toml `[claude] env_pass` list is unusable, one line per problem."""
    out = []
    for n in env_pass:
        if not isinstance(n, str) or not NAME_RE.match(n):
            out.append(f"env_pass entry {n!r} is not an environment variable name")
        elif never_passed(n):
            out.append(f"env_pass entry {n} is never passed (terminal control or team state)")
    return out


def daemon_env_findings(names, env_pass=()):
    """The daemon check (contract A-E1) over the daemon's env names.

    Returns {"refuse": [...], "secret_shaped": [...], "unexpected": [...]}: terminal-control names refuse
    staffing; secret-shaped names and names outside the allow-list, env_pass and the daemon's own names warn.
    """
    refuse = sorted(n for n in names if is_terminal_control(n))
    secret = sorted(n for n in names if not is_terminal_control(n) and is_secret_shaped(n))
    unexpected = sorted(n for n in names if not is_terminal_control(n) and not allowed(n, env_pass)
                        and n not in DAEMON_OWN_NAMES and n not in secret)
    return {"refuse": refuse, "secret_shaped": secret, "unexpected": unexpected}
