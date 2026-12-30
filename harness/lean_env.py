"""
One `import Mathlib` per Lean server, shared by every theorem checked on it.

Problems carry their own `import Mathlib` header, and sending that header with
every command makes the REPL load Mathlib again each time and keep every copy.
That costs minutes per theorem and grows memory until the machine kills the
run. Here the header is run once and later commands start from its environment.
"""

from __future__ import annotations

from lean_interact import Command
from lean_interact.interface import LeanError

HEADER = "import Mathlib"


class MathlibEnv:
    def __init__(self, server, header: str = HEADER):
        self._server = server
        self._header = header
        self._env = None

    def run(self, text: str, timeout: float):
        """Run a file that starts with the header, without re-importing it.

        A restarted server has no environments; it answers "Unknown
        environment", and the header is then run again once.
        """
        if not text.startswith(self._header + "\n"):
            return self._server.run(Command(cmd=text), timeout=timeout)
        body = text[len(self._header):].lstrip("\n")
        for _ in range(2):
            if self._env is None:
                resp = self._server.run(Command(cmd=self._header), timeout=timeout)
                if isinstance(resp, LeanError) or any(
                        getattr(m, "severity", None) == "error" for m in resp.messages or []):
                    raise RuntimeError("could not run %r: %s" % (self._header, resp))
                self._env = resp.env
            resp = self._server.run(Command(cmd=body, env=self._env), timeout=timeout)
            if isinstance(resp, LeanError) and "unknown environment" in (resp.message or "").lower():
                self._env = None
                continue
            return resp
        raise RuntimeError("Lean lost its environment twice in a row")

    def forget(self) -> None:
        """Call after the server restarted."""
        self._env = None
