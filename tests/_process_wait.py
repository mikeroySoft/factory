"""Wait for an owned child without consuming its exit status."""

import os
import select
import sys
import time
from contextlib import closing
from subprocess import PIPE, Popen, TimeoutExpired


def wait_for_child_exit(pid: int) -> None:
    """Leave the exited child available for its owner's later wait."""
    if hasattr(os, "waitid"):
        os.waitid(os.P_PID, pid, os.WEXITED | os.WNOWAIT)
        return
    if sys.platform != "darwin" or not hasattr(select, "kqueue"):
        raise NotImplementedError("Non-reaping child wait requires os.waitid or Darwin kqueue")

    deadline = time.monotonic() + 5
    event = select.kevent(pid, filter=select.KQ_FILTER_PROC, flags=select.KQ_EV_ADD,
                          fflags=select.KQ_NOTE_EXIT)
    with closing(select.kqueue()) as queue:
        try:
            queue.control([event], 0, 0)
        except ProcessLookupError:
            # Darwin no longer registers exit events for an already exited PID.
            pass
        else:
            if not queue.control(None, 1, max(0, deadline - time.monotonic())):
                raise TimeoutError(f"Child {pid} did not post an exit event")

    # NOTE_EXIT can precede the zombie state. Use the real Popen even when a
    # caller patches subprocess.Popen; only reap ps, never the observed child.
    while (remaining := deadline - time.monotonic()) > 0:
        with Popen(["/bin/ps", "-o", "state=", "-p", str(pid)], stdout=PIPE) as ps:
            try:
                state, _ = ps.communicate(timeout=remaining)
            except TimeoutExpired:
                ps.kill()
                raise
        if state.lstrip().startswith(b"Z"):
            return
        time.sleep(0.01)
    raise TimeoutError(f"Child {pid} did not become a zombie")
