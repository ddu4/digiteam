# M-<nnn>: <rotate | renew | salvage | decommission> <resource>
- **Seat**: access (+ owning seat <...>) · **Env**: <dev | stg | prod>
- **Resource**: <subscription / group / vault or resource> · **Item**: <secret / cert / key NAME>
- **Due**: <ISO> (expires <ISO>) · **Done**: <ISO> · **New expiry**: <ISO, verified read-only>
- **Runbook**: <knowledge id> · **Consumers**: <services reading it>
- **Status**: planned | waiting-approval | in-progress | done | blocked

## Plan (exact commands; each mutation needs approval; rollback)

## Approvals
- approved: <who, when> — <command>

## Verification (read-only: new expiry, consumer health by the owning seat)

## Command log
