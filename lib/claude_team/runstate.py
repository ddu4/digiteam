"""runtime's own files under `.team/run/` (personal, never committed; design §5):

- `down/<m>.json` {at, by}: written by `team down`; a send won't wake the member (design §7.2);
- `launch/<m>.json` {argv, plugin_root, plugin_version, launched_at, job_id, session_id, respawns}: how the member
  was launched (`argv` holds the flags, not the first prompt); `launch/<m>.card.md` is its card;
- `failed/<m>.json` {at, error}: a failed respawn; `wake` waits 5 minutes before trying again;
- `reseat/<m>.json` {at, assignment, old, new, launch}: a reseat in progress (`up`, `staff` and `--revive` refuse
  meanwhile; a re-run of `team reseat --yes` finishes it; `launch` is the new job's launch record);
- `compact/<m>.json` {at, pid, phase, job_id, session_id, focus}: `team compact` is running (contract A8); `wake`
  waits instead of respawning. It counts only while the member's lock is held and its pid exists (else stale);
- `locks/<m>.lock`: one team command acts on a member at a time (flock);
- `mail.jsonl`: one line per team send {at, from, to, msg_id, line}, appended by the PostToolUse hook.
"""
import fcntl
import json
import os
import time
from contextlib import contextmanager
from pathlib import Path

from .errors import Busy

BACKOFF_S = 300.0


def _read(path):
    try:
        with open(path) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else None
    except (OSError, ValueError):
        return None


def _write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=1) + "\n")
    os.replace(tmp, path)


class RunState:
    def __init__(self, run_dir, lock_wait=40.0):
        self.dir = Path(run_dir)
        self.lock_wait = lock_wait

    def _p(self, kind, member, suffix=".json"):
        return self.dir / kind / f"{member}{suffix}"

    # the mail log
    def append_mail(self, rec):
        """One O_APPEND write per line, so concurrent hooks don't interleave."""
        path = self.dir / "mail.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, (json.dumps(rec, ensure_ascii=False) + "\n").encode())
        finally:
            os.close(fd)

    # down records
    def down(self, member):
        return _read(self._p("down", member))

    def set_down(self, member, by, at):
        _write(self._p("down", member), {"at": at, "by": by})

    def clear_down(self, member):
        self._p("down", member).unlink(missing_ok=True)

    # launch records and cards
    def launch(self, member):
        return _read(self._p("launch", member))

    def write_launch(self, member, record):
        _write(self._p("launch", member), record)

    def card_path(self, member):
        return self._p("launch", member, ".card.md")

    def note_respawn(self, member, at):
        rec = self.launch(member)
        if rec is not None:
            rec.setdefault("respawns", []).append(at)
            self.write_launch(member, rec)

    # failed starts
    def failed(self, member):
        return _read(self._p("failed", member))

    def set_failed(self, member, error, at, epoch=None):
        _write(self._p("failed", member), {"at": at, "epoch": epoch if epoch is not None else time.time(),
                                           "error": error})

    def clear_failed(self, member):
        self._p("failed", member).unlink(missing_ok=True)

    def in_backoff(self, member, now=None):
        rec = self.failed(member)
        return bool(rec) and ((now or time.time()) - float(rec.get("epoch") or 0)) < BACKOFF_S

    # reseat in progress
    def reseating(self, member):
        return self._p("reseat", member).exists()

    def reseat_state(self, member):
        return _read(self._p("reseat", member))

    def start_reseat(self, member, state):
        _write(self._p("reseat", member), state)

    def update_reseat(self, member, **kw):
        _write(self._p("reseat", member), {**(self.reseat_state(member) or {}), **kw})

    def end_reseat(self, member):
        self._p("reseat", member).unlink(missing_ok=True)

    # compaction in progress
    def compacting(self, member):
        """The member's compact record while a `team compact` runs, else None. `team compact` holds the member's lock
        for its whole run, so a record is live only while that lock is held and its pid exists: a killed run leaves a
        stale record (a reused pid alone can't revive it). Readers never remove it; the next compaction replaces it."""
        rec = _read(self._p("compact", member))
        if not rec or not self.locked(member):
            return None
        try:
            os.kill(int(rec.get("pid")), 0)
        except PermissionError:
            return rec
        except (OSError, TypeError, ValueError):
            return None
        return rec

    def locked(self, member):
        """Whether some process holds `locks/<member>.lock` (a probe: a shared flock, released at once)."""
        path = self.dir / "locks" / f"{member}.lock"
        try:
            fd = os.open(path, os.O_RDONLY)
        except OSError:
            return False
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        finally:
            os.close(fd)  # closing drops the probe's shared lock
        return False

    def start_compact(self, member, rec):
        _write(self._p("compact", member), {**rec, "pid": os.getpid()})

    def update_compact(self, member, **kw):
        _write(self._p("compact", member), {**(_read(self._p("compact", member)) or {}), **kw})

    def end_compact(self, member):
        self._p("compact", member).unlink(missing_ok=True)

    @contextmanager
    def lock(self, member, wait=None):
        """Hold `locks/<member>.lock` (flock) while acting on the member. The kernel drops it when the holder exits,
        so a dead holder never blocks and a slow live one is never broken."""
        path = self.dir / "locks" / f"{member}.lock"
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            end = time.monotonic() + (self.lock_wait if wait is None else wait)
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= end:
                        holder = path.read_text().strip() or "?"
                        comp = self.compacting(member)
                        if comp:
                            raise Busy(f"{member} is busy: `team compact` (pid {comp.get('pid')}, since "
                                       f"{comp.get('at')}) is compacting it; retry after it finishes")
                        raise Busy(f"{member} is busy: another team command (pid {holder}) is acting on it")
                    time.sleep(0.2)
            os.ftruncate(fd, 0)
            os.write(fd, str(os.getpid()).encode())
            yield
        finally:
            os.close(fd)
