## Supervisor: the team CLI

- `<root>/.team/bin/team status` shows every member's state (`working`, `needs_input`, `idle`, `stopped`, `down`,
  `removed`, …) and the open assignments; `team doctor` explains problems.
- `team staff <seat> --assignment A-<nnn>` launches one member and records its ids. Staffing spends tokens: only
  with the human's approval.
- `team down <member>` stops a member on purpose: sends to it are refused until `team up <member>`.
  `team up` respawns stopped or failed members. A removed member (`team down --rm`) comes back only with
  `team up <member> --revive`, and only when the human asks for it.
