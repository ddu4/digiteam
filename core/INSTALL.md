# Install & verify

> Vendored upstream docs: these lines install capsule-team from its own marketplace (`ddu4/capsule`), which may not be public.
> In digiteam, `core/` ships inside the plugin: install digiteam instead (its README).

Requires Python 3.11+, git and bash. No third-party packages.
An optional presenter seat sets up its own video tools in a venv it owns (README "Presenter seat").

## Copilot CLI / Copilot app

```bash
copilot plugin marketplace add ddu4/capsule
copilot plugin install capsule-team@capsule
```

Restart the app (or start a new session), then in any session:

```
/team
```

It answers with the `create` usage. The plugin also contributes the **team-builder** canvas
(`extensions/team-builder`); `/team create` opens it. If opening fails with
`No canvas "team-builder" is registered`, enable `plugin:capsule-team:team-builder` in the app's extension
settings (it is listed under `extensions.disabledExtensions` in `~/.copilot/settings.json`) and reload.

Optional: install the `capsule-mem` plugin from the same marketplace as well, so linked threads can be
harvested into seats (capsule 0.20+). Send one prompt in any session after installing it, so its hook
writes `~/.copilot/capsule/bin/capsule`.

```bash
copilot plugin install capsule-mem@capsule
```

## Live local install (development)

To try a working copy without publishing, add your clone as a local directory marketplace. A local
directory marketplace is loaded live from the directory, never copied:

```bash
copilot plugin marketplace add /path/to/your/clone
copilot plugin install capsule-team@capsule
```

Edits take effect in the next session.

## Claude Code

```
/plugin marketplace add ddu4/capsule
/plugin install capsule-team@capsule
```

Claude Code has no canvas and no `create_session`. `/team create` builds the draft through five questions,
applies it, and prints the supervisor kickoff for you to start the session yourself.

## Verify without creating a team

```bash
ROOT=~/.copilot/installed-plugins/capsule/capsule-team   # a live local install: /path/to/your/clone/plugins/capsule-team
python3 "$ROOT/scripts/team_cli.py" create preflight --folder "$PWD"
python3 "$ROOT/scripts/team_cli.py" create sessions --limit 5
```

The first prints the folder's git state, repo mode, sharing mode and whether capsule is installed. The
second lists your five most recent sessions. Both are read-only.
