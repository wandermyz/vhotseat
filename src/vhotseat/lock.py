"""The one lock per GPU, and the note its holder leaves in it.

Every switch, hold and gate takes this flock. The holder writes what it's doing
("switch strata", "hold comfy") into the file, so a caller that mustn't wait
for the lock can still decide what to do:

- A gate runs inside a workload's own load, which may be the very load a
  `switch` holding the lock is waiting on (how-it-works §4.1). It never waits;
  it reads the note.
- A `switch X` while a `hold X` owns the lock has nothing to do: the hold
  already put the GPU on X and keeps it there. Waiting would deadlock when the
  held command waits on the switch's caller (a ComfyUI job, whose guard runs
  `switch comfy`).
"""

import sys
from pathlib import Path

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl

from . import util


class Held:
    """The lock, taken. Leaving the `with` block clears the note and releases it.

    On Windows the note lives in a sidecar file: a byte-range lock makes the
    locked bytes unreadable to other processes, so the note can't share the
    lock file the way it does under flock."""

    def __init__(self, f, holder: str, note_path: Path | None = None):
        self._f = f
        self._note_path = note_path
        self.mark(holder)

    def mark(self, holder: str) -> None:
        if self._note_path is not None:
            self._note_path.write_text(holder, encoding="utf-8")
            return
        self._f.seek(0)
        self._f.truncate()
        self._f.write(holder)
        self._f.flush()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        try:
            self.mark("")
        finally:
            self._f.close()


class GpuLock:
    def __init__(self, path: Path):
        self.path = path
        # Bumped by every handover (see bump()); read without the lock.
        self.generation_path = path.with_name(path.stem + ".generation")

    def generation(self) -> int:
        """How many handovers this GPU has seen. A long-running gate (a proxy)
        caches "my workload owns the GPU" together with this number and skips the
        lock while it's unchanged: one small file read per request, no nvidia-smi,
        no HTTP. Any switch, hold or gate that makes room bumps it."""
        try:
            return int(self.generation_path.read_text(encoding="utf-8") or 0)
        except (OSError, ValueError):
            return 0

    def bump(self) -> int:
        """Called with the lock held, after the GPU changed hands (or might have)."""
        n = self.generation() + 1
        tmp = self.generation_path.with_suffix(".tmp")
        tmp.write_text(str(n), encoding="utf-8")
        tmp.replace(self.generation_path)
        return n

    def holder(self) -> str:
        """What the current holder is doing ("switch comfy", "hold comfy"), or ""
        when the lock is free (releasing it clears the note). A plain read: the
        lock isn't touched."""
        path = self.path.with_suffix(".holder") if sys.platform == "win32" else self.path
        try:
            return path.read_text(encoding="utf-8").strip()
        except OSError:
            return ""

    def try_take(self, holder: str) -> Held | str:
        """Take the lock if it's free; otherwise return the current holder's note."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        f = open(self.path, "a+")
        if sys.platform == "win32":
            # Lock one byte; msvcrt locks are released when the process dies,
            # like flock. The note goes to the sidecar (see Held).
            f.seek(0)
            try:
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                f.close()
                return self.holder()
            return Held(f, holder, note_path=self.path.with_suffix(".holder"))
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            f.seek(0)
            current = f.read().strip()
            f.close()
            return current
        return Held(f, holder)

    def take(self, holder: str, *, unless=None, on_wait=None, poll: float = 0.2) -> Held | None:
        """Wait for the lock. Returns None instead if, while waiting, `unless`
        is true of the current holder's note."""
        waiting = False
        while True:
            got = self.try_take(holder)
            if isinstance(got, Held):
                return got
            if unless is not None and unless(got):
                return None
            if not waiting and on_wait is not None:
                on_wait(got)
                waiting = True
            util.sleep(poll)
