"""`team watch` (design §7.6, M2): the team's status in cmux, with no model and no `claude` of its own.

Every interval it runs `team status --json` (cmux.fetch_status: the shim, the allow-listed env), then
- sets each tab's `seat` pill from the member's state (`compacting` from that problem, design §7.5) and a `seat_note` pill with
  the other problem codes verbatim, only when they change (cmux's socket is rate-limited);
- notifies: a banner when a member starts waiting for the human, a quiet one (`--desktop false`) when a working member
  goes idle;
- reconciles the tabs fully on its first good round (replacing tabs whose wrapper is gone, e.g. after a
  cmux restart), then only for members without a tab it has opened before (a new staffing, a failed open);
- writes `.team/run/status.json`: {"status": <last good v1 document>, "watch": {pid, started_at, updated_at,
  interval_s, status_s, last_error, pills}} (design §5; runtime never reads it).
After 3 failed rounds in a row every pill shows `unknown`. The interval stretches to twice the time `team status`
took when that is longer. One watch per team (`run/cmux/watch.lock`).
"""
import os
import sys
import time
from datetime import datetime, timezone

from . import cmux as cm
from . import config
from .errors import OK, TeamError

UNKNOWN_AFTER = 3


def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class Watch:
    def __init__(self, root, team, cmux, fetch, interval, *, clock=time.time, out=None):
        self.root, self.team, self.cmux, self.fetch, self.interval = root, team, cmux, fetch, interval
        self.clock, self.out = clock, out or sys.stdout
        self.pills, self.notes, self.states = {}, {}, {}
        self.last_good, self.failures, self.last_error, self.status_s = None, 0, None, 0.0
        self.started_at, self.rounds, self.full_done = iso(clock()), 0, False

    def say(self, msg):
        print(f"[{time.strftime('%H:%M:%S')}] {msg}", file=self.out, flush=True)

    def _anchor_hint(self, tabs):
        mine = os.environ.get("CMUX_WORKSPACE_ID")
        name = cm.tab_name(self.team.name, "supervisor")
        return mine if any(t.uuid == mine and t.name == name and t.custom for t in tabs) else None

    def tick(self):
        t0 = time.monotonic()
        try:
            doc = self.fetch()
            self.last_good, self.failures, self.last_error = doc, 0, None
        except TeamError as e:
            doc, self.failures, self.last_error = None, self.failures + 1, cm.clean(str(e), 300)
        self.status_s = time.monotonic() - t0
        tabs = self.cmux.workspaces()
        if tabs is None:
            self.last_error = "can't read cmux's workspace list"
        else:
            if doc is not None and self._reconcile(doc, tabs):
                tabs = self.cmux.workspaces() or tabs  # the new tabs get their pills this round
            self._show(doc, tabs)
        self.rounds += 1
        self.write()

    def _reconcile(self, doc, tabs):
        """True when it opened a tab."""
        view = cm.read_json(cm.cmux_dir(self.root) / "view.json") or {}
        known = set(view.get("known") or ())
        if self.full_done and all(e["member"] in known for e in doc["members"] if e.get("staffed")):
            return False
        with cm.flock(cm.cmux_dir(self.root) / "reconcile.lock") as got:
            if not got:  # `team view` is reconciling right now
                self.full_done = True
                return False
            try:
                rep = cm.reconcile(self.root, self.team, self.cmux, doc, anchor=self._anchor_hint(tabs),
                                   full=not self.full_done, tabs=tabs)
            except TeamError as e:
                self.last_error = cm.clean(str(e), 300)
                return False
        self.full_done = True
        for m in rep.opened + rep.reopened:
            self.say(f"opened a tab for {m}")
        if rep.errors:
            self.last_error = cm.clean("; ".join(rep.errors), 300)
        return bool(rep.opened or rep.reopened)

    def _entries(self, doc):
        if doc is None and self.failures >= UNKNOWN_AFTER:
            src = None
        else:
            src = doc or self.last_good
        by = {e["member"]: e for e in (src or {}).get("members") or ()}
        for m in self.team.members():
            yield by.get(m) or {"member": m, "state": "unknown", "problems": []}, doc is not None

    def _show(self, doc, tabs):
        view = cm.read_json(cm.cmux_dir(self.root) / "view.json") or {}
        hints = view.get("workspaces") or {}
        owned = {*hints.values(), self._anchor_hint(tabs)} - {None}  # reconcile recorded the team's own tabs
        for entry, live in self._entries(doc):
            m = entry["member"]
            tab = cm.find_tab(tabs, cm.tab_name(self.team.name, m), {hints.get(m)}, owned=owned)
            if not tab:
                continue
            ws = tab.uuid
            pill = cm.pill_for(entry)
            if self.pills.get(m) != (ws, pill):
                try:
                    self.cmux.set_status(ws, cm.STATUS_KEY, *pill)
                    self.pills[m] = (ws, pill)
                except TeamError as e:
                    self.last_error = cm.clean(str(e), 300)
            note = cm.note_for(entry)
            if self.notes.get(m) != (ws, note):
                try:
                    if note:
                        self.cmux.set_status(ws, cm.NOTE_KEY, note, "exclamationmark.triangle", "#FF9500", 40)
                    elif m in self.notes:
                        self.cmux.clear_status(ws, cm.NOTE_KEY)
                    self.notes[m] = (ws, note)
                except TeamError as e:
                    self.last_error = cm.clean(str(e), 300)
            if live:
                self._notify(m, ws, entry)

    def _notify(self, m, ws, entry):
        prev, cur = self.states.get(m), entry.get("state")
        self.states[m] = cur
        if prev is not None and prev != cur:
            self.say(f"{m}: {prev} → {cur}")
        try:
            if cur == "needs_input" and prev != "needs_input":
                self.cmux.notify(ws, cm.clean(f"{self.team.name}: {m} needs you", 60),
                                 cm.clean(entry.get("waiting_for") or "input needed"))
            elif prev == "working" and cur == "idle":
                self.cmux.notify(ws, cm.clean(f"{self.team.name}: {m} is idle", 60), "its turn ended", desktop=False)
        except TeamError as e:
            self.last_error = cm.clean(str(e), 300)

    def write(self):
        cm.write_json(cm.cmux_dir(self.root).parent / "status.json", {
            "status": self.last_good,
            "watch": {"pid": os.getpid(), "started_at": self.started_at, "updated_at": iso(self.clock()),
                      "interval_s": self.interval, "status_s": round(self.status_s, 3), "last_error": self.last_error,
                      "pills": {m: p[1][0] for m, p in self.pills.items()}},
        })


def run_watch(root, *, interval=2.0, once=False, cmux=None, fetch=None, out=None, sleep=time.sleep):
    out = out or sys.stdout
    team = config.load_team(root)
    with cm.flock(cm.watch_lock(root)) as got:
        if not got:
            print(f"team watch: already running for team {team.name}", file=out)
            return OK
        cmux = cmux or cm.Cmux()
        w = Watch(root, team, cmux, fetch or (lambda: cm.fetch_status(root, team.env_pass)), interval, out=out)
        w.say(f"team watch: {team.name}, every {interval:g} s; Ctrl-C stops it (the team keeps running)")
        try:
            while True:
                t0 = time.monotonic()
                try:
                    w.tick()
                except TeamError as e:  # e.g. cmux refused: keep the pane readable, try again next round
                    w.last_error = cm.clean(str(e), 300)
                    w.say(f"problem: {w.last_error}")
                    if once:
                        raise
                if once:
                    return OK
                sleep(max(0.2, max(interval, 2 * w.status_s) - (time.monotonic() - t0)))
        except KeyboardInterrupt:
            return OK
