"""Run a trusted hook command with a JSON context on POSIX."""
import json
import os
import signal
import subprocess


def run_rule(command, context, timeout, *, capture_stderr=False):
    """Return (exit code, stdout, stderr); kill the process group before raising TimeoutExpired."""
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE if capture_stderr else None,
                          text=True, start_new_session=True) as process:
        try:
            out, err = process.communicate(json.dumps(context), timeout=timeout)
        except subprocess.TimeoutExpired:
            os.killpg(process.pid, signal.SIGKILL)
            # Popen.__exit__ closes our pipes and reaps the child; do not wait for pipe EOF.
            raise
        return process.returncode, out, err
