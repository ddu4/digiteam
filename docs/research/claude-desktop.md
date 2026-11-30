# Research: can a Claude Code team be shown in Claude Desktop without modifying the app?

Date: 2026-11-27. A read-only look, from Anthropic's public docs, the app's `Info.plist` and observed behaviour. No app
files, settings or data were changed. Outcome: the Desktop dashboard is **later** (design §10), and decision 4 (no Claude
cloud features) rules out the cloud routes below.

Labels: **[doc]** official docs (links at the end), **[plist]** the app's `Info.plist`, **[observed]** seen on this
machine, **[INFERRED]** reasoning, not tested.

## Environment

- Claude Desktop **6.28899.6**, bundle id `com.anthropic.claudefordesktop`; URL schemes `claude://` (and a Microsoft
  sign-in scheme). [plist]
- The Desktop Code tab runs its own copy of Claude Code (2.1.330 here). [doc, observed]
- The CLI was 2.1.252 at `~/.local/bin/claude` when this was written (`claude --version`). [observed]

## 1. The Desktop Code tab

- It lists the sessions the app runs itself (local, SSH, WSL), plus cloud and Remote Control sessions. Quoting the
  docs: *"Claude sees only the sessions the desktop app runs itself: local, SSH, and WSL … Claude doesn't see cloud
  sessions, or sessions you started from the terminal CLI or the VS Code extension."* [doc]
- Terminal sessions reach Desktop only by **moving** them: `/desktop` in the CLI, `claude --desktop` (2.1.285+), or
  Desktop's `/resume`. *"Claude saves your session and opens it in the desktop app, then exits the CLI"*, and Claude
  Code *"doesn't move a session that is open in another terminal or still running in the background."* So Desktop
  can't attach to a running seat. [doc]
- Desktop and the CLI share the transcript store: an imported session's transcript stays under
  `~/.claude/projects/<cwd slug>/<session id>.jsonl`. [observed]
- Agent teams are not available in Desktop (*"What's not available in Desktop"*). Subagents and workflows show only
  for the session in focus, in the Background tasks pane. [doc]
- Cross-session messaging lets a Desktop session message other local sessions, terminal and background ones included
  (Claude Code 2.1.224+). [doc]
- Deep links: `claude-cli://open?repo=&q=` opens a *new* terminal session; it can't reach an existing one. [doc]

## 2. Remote Control (cloud: excluded by decision 4)

- The documented way to see and steer a live CLI session from claude.ai, the mobile apps or Desktop: `claude
  --remote-control [name]`, one remote session per interactive process. [doc]
- It needs a claude.ai login (not API keys, Bedrock or a gateway), stores transcripts on Anthropic's servers while
  connected, and isn't available with `CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC`. [doc]
- A second input surface on a live seat would race with team mail: pion (the same team on Pi) found that input from
  a desktop window could start a turn mid-mail, drop messages sent during a turn, or answer open dialogs. [INFERRED
  from pion's design]

## 3. What not to do

- Don't write Desktop's own session or preference files to make seats appear: that modifies app data, its format is
  undocumented, and Desktop would treat the seats as sessions it runs.
- Don't import seats with `/desktop` as a "view": the seat leaves the terminal and the team.

## 4. Local options for a later dashboard (no app changes, no cloud)

- **A local MCP server with an MCP App** (`ui://` resource): configured in `claude_desktop_config.json` or installed as
  a `.mcpb` Desktop Extension. MCP Apps render in Desktop Chat and Cowork, and a view can poll its server's tools
  (`app.callServerTool`), so a live, read-only board over `team status --json` is feasible. Claude Code itself shows tool
  results as text, so the Code tab probably won't render it. [doc; INFERRED for the Code tab]
- **A local web page in the Code tab's Browser pane**, started as a preview server from `.claude/launch.json` or opened
  as a localhost URL. [doc]
- Cloud options (claude.ai artifacts, Claude Projects, Remote Control) are out under decision 4.

## Sources

- https://code.claude.com/docs/en/desktop
- https://code.claude.com/docs/en/remote-control
- https://code.claude.com/docs/en/cross-session-messaging
- https://code.claude.com/docs/en/agent-teams
- https://code.claude.com/docs/en/deep-links
- https://claude.com/docs/connectors/building/mcpb
- https://claude.com/docs/connectors/building/mcp-apps/getting-started
- https://blog.modelcontextprotocol.io/posts/2026-01-26-mcp-apps/
- The app's `Info.plist` (`/Applications/Claude.app/Contents/Info.plist`).
