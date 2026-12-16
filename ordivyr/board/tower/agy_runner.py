"""ToS-safe runner for the unmodified `agy` CLI. Never reads or forwards OAuth/token storage; the child inherits
only an allowlisted environment so each user authenticates under their own account (agy's own login)."""
from __future__ import annotations
import os, shutil, subprocess
from pathlib import Path

# HOME/XDG are passed through so agy finds ITS OWN per-user login; we never open those files ourselves.
ENV_ALLOW = ("PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "TERM", "TMPDIR", "SHELL",
             "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME", "XDG_RUNTIME_DIR")


class AgyError(RuntimeError):
    pass


def clean_env(environ=None):
    e = os.environ if environ is None else environ
    return {k: e[k] for k in ENV_ALLOW if k in e}


class AgyRunner:
    def __init__(self, binary=None, environ=None):
        self.binary = shutil.which("agy") if binary is None else binary
        self._environ = environ

    def _require(self):
        if not self.binary:
            raise AgyError("agy binary not found on PATH")
        return self.binary

    @staticmethod
    def _cwd(room_dir):
        p = Path(room_dir)
        if not p.is_dir():
            raise AgyError(f"room directory does not exist: {p}")
        return str(p)

    def version(self, timeout=15):
        r = subprocess.run([self._require(), "--version"], capture_output=True, text=True, timeout=timeout,
                           env=clean_env(self._environ))
        if r.returncode:
            raise AgyError(r.stderr.strip() or f"agy --version exit {r.returncode}")
        return r.stdout.strip()

    def headless(self, room_dir, task, timeout=600):
        """Automated elevator trigger: `agy -p "<task>"` in the room directory. Returns CompletedProcess."""
        if not isinstance(task, str) or not task.strip():
            raise AgyError("task must be a non-empty string")
        return subprocess.run([self._require(), "-p", task], cwd=self._cwd(room_dir), capture_output=True,
                              text=True, timeout=timeout, env=clean_env(self._environ))

    def acp(self, room_dir):
        """Interactive stdio room: `agy acp`. Returns an open Popen with stdin/stdout pipes; caller owns it."""
        return subprocess.Popen([self._require(), "acp"], cwd=self._cwd(room_dir), stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                env=clean_env(self._environ))
