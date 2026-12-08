"""A gather child that blocks, run as `python -I signal_gather_child.py <corpus> ...`.

It is the real `ietf_llm.gather.child.main` (the progress pipe, the exit codes), with
preflight and the stage bodies replaced: the gather leaves its pid in
`$SIG_DIR/child-<corpus>.pid`, then `$SIG_DIR/ready-<corpus>`, and sleeps until it is
signalled. `tests/test_mcp_signals.py` uses it to hold a gather open while it stops the
server, and reads the pid to check that the child did not outlive it.
"""

import os
import signal
import time

from ietf_llm.gather import child, sequencer

DIR = os.environ.get("SIG_DIR", "")


def _stages(args, verbosity, progress, note_fn, pre):  # type: ignore[no-untyped-def]
    progress("charter", 1, 2, None)
    if os.environ.get("SIG_CHILD_IGNORES_TERM"):
        # A stage stuck in a download: only SIGKILL ends it.
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    with open(os.path.join(DIR, f"child-{args.wg}.pid"), "w", encoding="utf-8") as pid:
        pid.write(str(os.getpid()))
    with open(os.path.join(DIR, f"ready-{args.wg}"), "w", encoding="utf-8"):
        pass
    time.sleep(120)
    raise AssertionError("the test never signalled the gather")


sequencer.preflight = lambda a, *r, **k: sequencer.Preflight(None, {}, False, False, a)
sequencer._gather_stages = _stages

if __name__ == "__main__":
    child.main()
