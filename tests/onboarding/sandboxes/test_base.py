"""
Tests for the shared :class:`~omnigent.onboarding.sandboxes.base.SandboxLauncher`
defaults — the provider-agnostic behaviour every ``base-impl`` launcher
(modal / e2b / islo / cwsandbox / daytona) inherits unchanged.

The focus is :meth:`SandboxLauncher.run_background`, the default detach path
``_start_host_in_sandbox`` drives for those providers. It is exercised here
through a minimal recording launcher (rather than per-provider) because the
behaviour under test lives wholly in the base class.
"""

from __future__ import annotations

import shlex
from typing import ClassVar

from omnigent.onboarding.sandboxes.base import RemoteCommandResult, SandboxLauncher


class _RecordingLauncher(SandboxLauncher):
    """
    Minimal concrete launcher that records the command its base
    :meth:`run_background` default hands to :meth:`run`.

    It deliberately does NOT override ``run_background`` — that is the shared
    code under test — and implements only the three abstract primitives.
    """

    provider: ClassVar[str] = "recording"

    def __init__(self) -> None:
        self.run_commands: list[str] = []

    def prepare(self) -> None:
        """No preflight needed for the recorder."""

    def provision(self, name: str) -> str:
        """Return a fixed id; provisioning is irrelevant to these tests."""
        return "sb-rec"

    def run(self, sandbox_id: str, command: str, *, check: bool = True) -> RemoteCommandResult:
        """Record the command and report success."""
        self.run_commands.append(command)
        return RemoteCommandResult(returncode=0, stdout="launched\n", stderr="")


def test_run_background_wraps_env_prefixed_command_in_bash_lc() -> None:
    """
    The default backgrounds the command through ``bash -lc`` so a leading
    ``ENV=val`` prefix is applied by the shell as an environment assignment.

    Regression guard for the latent bug the kubernetes PR surfaced: the old
    ``setsid nohup {command}`` made ``nohup`` exec the leading ``ENV=val`` as
    its program (exit 127). ``_start_host_in_sandbox`` always passes such a
    command (``OMNIGENT_HOST_ID=… omnigent host …``), so every base-impl
    provider hit this. Asserting the whole env-prefixed command is a SINGLE
    ``bash -lc`` argument (and that ``nohup`` execs ``bash``, not the
    assignment) pins the fix: a revert to ``nohup {command}`` makes the
    leading token ``OMNIGENT_HOST_ID=h`` instead of ``bash``.
    """
    launcher = _RecordingLauncher()
    inner_command = "OMNIGENT_HOST_ID=h omnigent host --server https://s.example.com"

    launcher.run_background("sb-rec", inner_command, log_path="/tmp/oa-host.log")

    [emitted] = launcher.run_commands
    assert emitted.startswith("setsid nohup bash -lc ")
    assert emitted.endswith("> /tmp/oa-host.log 2>&1 < /dev/null & echo launched")
    # The env assignment + program are one quoted argument to ``bash -lc`` —
    # nohup execs ``bash``, never the assignment.
    tokens = shlex.split(emitted)
    assert tokens[:4] == ["setsid", "nohup", "bash", "-lc"]
    assert tokens[4] == inner_command


def test_run_background_prepends_secret_env_with_quoting() -> None:
    """
    ``secret_env`` is prepended as ``KEY=<shlex-quoted value>`` ahead of the
    command, INSIDE the ``bash -lc`` argument, so the shell exports it and a
    value with spaces / shell metacharacters survives intact (never word-split
    and never exec'd by ``nohup`` as a program).
    """
    launcher = _RecordingLauncher()

    launcher.run_background(
        "sb-rec",
        "OMNIGENT_HOST_ID=h omnigent host --server https://s.example.com",
        log_path="/tmp/oa-host.log",
        secret_env={"OMNIGENT_HOST_TOKEN": "oa_live tok&en"},
    )

    [emitted] = launcher.run_commands
    tokens = shlex.split(emitted)
    assert tokens[:4] == ["setsid", "nohup", "bash", "-lc"]
    # Parse the single ``-lc`` argument the way the login shell will: the
    # secret's space + ``&`` must stay quoted so it remains ONE env assignment
    # (a regression dropping the quoting would word-split it into a bogus argv),
    # followed by the inline host id, then the host invocation.
    assert shlex.split(tokens[4]) == [
        "OMNIGENT_HOST_TOKEN=oa_live tok&en",
        "OMNIGENT_HOST_ID=h",
        "omnigent",
        "host",
        "--server",
        "https://s.example.com",
    ]


def test_run_background_reports_launched() -> None:
    """The default returns the recorded command's result (``launched``)."""
    launcher = _RecordingLauncher()

    result = launcher.run_background("sb-rec", "omnigent host --server https://s.example.com")

    assert result.returncode == 0
    assert result.stdout == "launched\n"
