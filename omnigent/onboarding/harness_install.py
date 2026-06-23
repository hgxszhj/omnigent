"""Harness CLI install + auth operations — shared by ``run`` and ``configure``.

A coding harness is "ready" along two independent axes:

- **configured** — a usable model credential serves its family (resolved via
  :func:`omnigent.onboarding.provider_config.default_provider_for_harness`
  over the ambient-merged config). That lives in the provider layer.
- **installed** — the harness's CLI binary is on ``PATH``. This module owns
  that axis, mirroring how ``ucode`` checks (``shutil.which(binary)``) and the
  npm packages it installs.

``omnigent setup --no-internal-beta`` uses this to mark an uninstalled harness and
offer to ``npm install`` it; the first-run ``omnigent run`` flow uses the
same map so the two surfaces never disagree about what the machine can launch.

This module also owns the per-harness **CLI binary name**, so it is the natural
home for driving each harness's own *subscription login/logout* commands
(:func:`harness_login` / :func:`harness_logout`) — letting ``configure
harnesses`` be the single place a user signs in or out of Claude / Codex rather
than running ``codex login`` / ``claude auth login`` by hand.

The "is the CLI logged in?" verdict (:func:`harness_cli_logged_in`) asks the
CLI itself (``claude auth status`` / ``codex login status``) rather than
reading a credential file, because the file location is **platform-specific**
— Claude Code stores its OAuth tokens in the macOS Keychain (not
``~/.claude/.credentials.json``) on macOS, so a file check would falsely report
"not logged in" right after a successful ``claude auth login``. The CLI's own
status command reads wherever it actually stored the credential, so login
verification is correct on every platform. (Ambient detection in
:mod:`omnigent.onboarding.ambient` is file-based and subprocess-free on
Linux; on macOS it reuses :func:`harness_cli_logged_in` as a Keychain fallback
when the credentials file is absent — see ``ambient._claude_login_detected``.)
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass

from omnigent.onboarding.provider_config import ANTHROPIC_FAMILY, OPENAI_FAMILY

# Pi is not a configure-menu family (the menu is Claude + Codex), but the
# first-run ``run`` flow falls back to it, so it has install metadata too.
PI_KEY = "pi"

# Qwen Code uses npm installation and has login/logout commands similar to
# other coding CLIs. The binary name is ``qwen``.
QWEN_KEY = "qwen"

# Cursor authenticates against its own backend (``cursor-agent login`` /
# ``CURSOR_API_KEY``) with no provider/gateway credential, and ships via a curl
# installer rather than npm — so it carries an ``install_hint``, not a ``package``.
CURSOR_KEY = "cursor"


@dataclass(frozen=True)
class HarnessInstallSpec:
    """Install + auth metadata for one coding-harness CLI.

    :param display: Human name shown in menus, e.g. ``"Claude"``.
    :param binary: The CLI executable name looked up on ``PATH``, e.g.
        ``"claude"``.
    :param package: The npm package that provides the binary, e.g.
        ``"@anthropic-ai/claude-code"``; ``None`` for a CLI not installed via
        npm (use *install_hint* instead).
    :param login_args: Argv (after *binary*) for the harness's own interactive
        subscription login, e.g. ``("auth", "login", "--claudeai")`` for Claude
        or ``("login",)`` for Codex; ``None`` when the harness has no login
        command (e.g. Pi).
    :param logout_args: Argv (after *binary*) for the harness's logout, e.g.
        ``("auth", "logout")`` / ``("logout",)``; ``None`` when none exists.
    :param status_args: Argv (after *binary*) for the harness's "am I logged
        in?" status command, e.g. ``("auth", "status")`` (Claude, prints JSON
        with a ``loggedIn`` field) / ``("login", "status")`` (Codex, exits 0
        when logged in); ``None`` when the harness has no status command.
    :param install_hint: Shell command shown to the user to install the CLI
        when it has no npm *package* (e.g. cursor-agent's curl installer);
        ``None`` for npm-installable harnesses.
    :param login_status_key: The boolean field in the status command's JSON
        output that reports login state, e.g. ``"isAuthenticated"`` for
        cursor-agent. ``None`` falls back to ``"loggedIn"``, then the exit code.
    """

    display: str
    binary: str
    package: str | None
    login_args: tuple[str, ...] | None = None
    logout_args: tuple[str, ...] | None = None
    status_args: tuple[str, ...] | None = None
    install_hint: str | None = None
    login_status_key: str | None = None


# Keyed by harness family (Claude=anthropic, Codex=openai) plus the pi
# fallback. Binaries/packages mirror ucode's ``TOOL_SPECS`` so the two tools
# install the same thing. Login/logout argv use each CLI's first-class auth
# subcommands (``claude auth login --claudeai`` / ``codex login``), so the user
# can sign in to a subscription from ``configure harnesses`` directly.
_HARNESS_INSTALL: dict[str, HarnessInstallSpec] = {
    ANTHROPIC_FAMILY: HarnessInstallSpec(
        "Claude",
        "claude",
        "@anthropic-ai/claude-code",
        login_args=("auth", "login", "--claudeai"),
        logout_args=("auth", "logout"),
        status_args=("auth", "status"),
    ),
    OPENAI_FAMILY: HarnessInstallSpec(
        "Codex",
        "codex",
        "@openai/codex",
        login_args=("login",),
        logout_args=("logout",),
        status_args=("login", "status"),
    ),
    PI_KEY: HarnessInstallSpec("Pi", "pi", "@earendil-works/pi-coding-agent"),
    QWEN_KEY: HarnessInstallSpec(
        "Qwen Code",
        "qwen",
        "@qwen-code/qwen-code",
        # NB: deliberately no login/logout/status args. Qwen *removed* its
        # ``auth`` subcommand and has no CLI login — ``qwen login`` doesn't
        # exist and ``qwen auth status`` prints "auth has been removed" and
        # exits 0 (which would make harness_cli_logged_in falsely report a
        # login via its exit-code fallback). Auth is via OpenAI-compatible env
        # vars or the interactive ``/auth`` command; the setup wizard handles
        # that in ``_manage_qwen_harness``. Leaving these None keeps
        # harness_login/logout/cli_logged_in no-ops for qwen.
    ),
    CURSOR_KEY: HarnessInstallSpec(
        "Cursor",
        "cursor-agent",
        package=None,
        login_args=("login",),
        logout_args=("logout",),
        status_args=("status", "--format", "json"),
        install_hint="curl https://cursor.com/install -fsS | bash",
        login_status_key="isAuthenticated",
    ),
}


# Maps an executor *harness identifier* (the value the runtime resolves from a
# spec's ``executor.config["harness"]`` / ``executor.type``) to its
# :data:`_HARNESS_INSTALL` family key. Only the CLI-backed harnesses appear
# here — the ones that cannot launch without a binary on ``PATH``:
# ``claude-native`` wraps the ``claude`` CLI, ``codex-native`` the ``codex``
# CLI, ``pi`` / ``pi-native`` the ``pi`` CLI, ``qwen`` / ``qwen-code`` the
# ``qwen`` CLI, and ``cursor-native`` / ``native-cursor`` the ``cursor-agent``
# CLI (the native Cursor TUI, installed via Cursor's curl installer rather than
# npm — see its ``install_hint``).
# SDK-based harnesses run in-process and are deliberately absent, so they
# resolve to "no CLI required": ``claude-sdk``, ``codex``, ``openai-agents-sdk``,
# and the SDK ``cursor`` harness (which drives the ``cursor-sdk`` Python package
# over its own bundled bridge, NOT the ``cursor-agent`` CLI).
_HARNESS_NAME_TO_KEY: dict[str, str] = {
    "claude-native": ANTHROPIC_FAMILY,
    "codex-native": OPENAI_FAMILY,
    PI_KEY: PI_KEY,
    "pi-native": PI_KEY,
    "cursor-native": CURSOR_KEY,
    "native-cursor": CURSOR_KEY,
    QWEN_KEY: QWEN_KEY,
    "qwen-code": QWEN_KEY,
}


def required_cli_for_harness(harness: str) -> HarnessInstallSpec | None:
    """Return the CLI a harness needs on ``PATH`` to launch, or ``None``.

    :param harness: An executor harness identifier, e.g. ``"pi"``,
        ``"claude-native"``, ``"codex-native"``, or an SDK harness like
        ``"claude-sdk"``.
    :returns: The :class:`HarnessInstallSpec` whose ``binary`` must be on
        ``PATH`` for *harness* to start; ``None`` for SDK-based / unknown
        harnesses that need no CLI binary.
    """
    key = _HARNESS_NAME_TO_KEY.get(harness)
    return _HARNESS_INSTALL.get(key) if key is not None else None


def missing_harness_cli(harness: str) -> HarnessInstallSpec | None:
    """Return a harness's required CLI spec when that CLI is absent from ``PATH``.

    Combines :func:`required_cli_for_harness` with the same
    ``shutil.which`` probe :func:`harness_cli_installed` uses, so the
    verdict matches what the harness's own launch will see (both read the
    process ``PATH``). Used by sub-agent dispatch to fail loud *before*
    spawning a worker whose harness can never boot here, instead of letting
    the missing binary surface as a lazy, generic turn failure.

    :param harness: An executor harness identifier, e.g. ``"pi"`` or
        ``"claude-native"``.
    :returns: The :class:`HarnessInstallSpec` for a CLI-backed harness whose
        ``binary`` is not on ``PATH``; ``None`` when the harness needs no CLI
        (SDK-based / unknown) or the required binary is present.
    """
    spec = required_cli_for_harness(harness)
    if spec is None:
        return None
    if shutil.which(spec.binary) is not None:
        return None
    return spec


def harness_setup_hint(harness: str | None) -> str:
    """Return actionable remediation when *harness* can't launch on a machine.

    Most CLI harnesses (``claude``/``codex``/``pi``) install via npm and a
    model credential, both of which ``omnigent setup`` handles — so they route
    there. But a harness whose CLI ships out-of-band (``cursor-agent``, via
    Cursor's own curl installer rather than npm — it carries an ``install_hint``
    and no ``package``) is **not** installed by ``omnigent setup``: pointing a
    native-Cursor user there is a dead end, since setup only configures the
    SDK-based ``cursor`` harness (``cursor-sdk`` + ``CURSOR_API_KEY``). For
    those, name the vendor installer and the CLI's own login instead.

    :param harness: An executor harness identifier, e.g. ``"cursor-native"``,
        ``"claude-native"``, or ``"codex"``; ``None`` falls back to the
        ``omnigent setup`` hint.
    :returns: A remediation clause for the "harness not configured" message,
        e.g. ``"install the cursor-agent CLI on that machine with `curl
        https://cursor.com/install -fsS | bash`, then run `cursor-agent
        login`"`` for native Cursor, or the ``omnigent setup`` hint otherwise.
    """
    spec = required_cli_for_harness(harness or "")
    if spec is not None and spec.package is None and spec.install_hint:
        login = ""
        if spec.login_args:
            login = f", then run `{spec.binary} {' '.join(spec.login_args)}`"
        return f"install the {spec.binary} CLI on that machine with `{spec.install_hint}`{login}"
    return "run `omnigent setup` on that machine to install the CLI and set a default credential"


def harness_install_spec(key: str) -> HarnessInstallSpec | None:
    """Return the install spec for a family/harness key, or ``None``.

    :param key: A harness family (``"anthropic"`` / ``"openai"``) or
        :data:`PI_KEY` (``"pi"``).
    :returns: The :class:`HarnessInstallSpec`, or ``None`` for an unknown key
        (e.g. a gateway-only family with no dedicated CLI).
    """
    return _HARNESS_INSTALL.get(key)


def harness_cli_installed(key: str) -> bool:
    """Return whether the harness's CLI binary is on ``PATH``.

    "Installed" is deliberately the CLI binary (``shutil.which``), matching
    ucode and the npm install-prompt UX — even though the SDK-based
    ``claude-sdk`` harness can run without the ``claude`` CLI.

    :param key: A harness family (``"anthropic"`` / ``"openai"``) or
        :data:`PI_KEY`.
    :returns: ``True`` when the CLI is on ``PATH``; ``False`` when it isn't or
        the key has no associated CLI.
    """
    spec = _HARNESS_INSTALL.get(key)
    if spec is None:
        return False
    return shutil.which(spec.binary) is not None


# The user-owned npm prefix a global install is redirected into when npm's
# default prefix isn't writable. ``~/.local`` is chosen because its ``bin``
# subdir is the conventional user bin dir — already on ``PATH`` for most shells,
# and the very location Claude Code's own native installer targets — so the
# linked CLI resolves without extra PATH surgery in the common case.
def _user_npm_prefix() -> str:
    """Return the user-owned npm prefix (``~/.local``) to fall back to."""
    return os.path.expanduser(os.path.join("~", ".local"))


def user_npm_prefix_bin_dir() -> str:
    """Return the bin dir a fallback ``--prefix`` install links the CLI into.

    ``~/.local/bin`` — where :func:`harness_install_command` redirects a global
    install when npm's default prefix isn't writable. Callers use it to tell the
    user to add the dir to ``PATH`` if the freshly installed CLI isn't resolved.
    """
    return os.path.join(_user_npm_prefix(), "bin")


def _npm_global_prefix_writable() -> bool:
    """Return whether ``npm install -g`` can write without ``sudo`` (no EACCES).

    npm installs a global package's files under ``<prefix>/lib/node_modules``
    and links its bin into ``<prefix>/bin``, where ``<prefix>`` is ``npm prefix
    -g`` (e.g. ``/usr/local`` or a Homebrew/nvm dir). When that prefix is owned
    by root — the default on many systems — ``npm install -g`` fails with an
    ``EACCES`` permission error, the exact trap Anthropic's docs warn about
    (don't ``sudo`` it). Probing the real write targets lets the install
    redirect into a user-owned prefix *before* hitting that error.

    Conservative on uncertainty: if the prefix can't be determined (npm absent
    or the probe errors) it returns ``True`` so the caller attempts an ordinary
    global install rather than needlessly diverting a working setup (nvm,
    Docker-root, an owned Homebrew prefix).
    """
    try:
        result = subprocess.run(
            ["npm", "prefix", "-g"],
            check=False,
            timeout=30,
            capture_output=True,
            text=True,
        )
    except (OSError, subprocess.TimeoutExpired):
        return True
    prefix = result.stdout.strip()
    if not prefix:
        return True
    # Both targets must be writable; check the nearest existing ancestor of each
    # (npm creates the leaf dirs itself, so a missing leaf isn't a blocker).
    for parts in (("lib", "node_modules"), ("bin",)):
        probe = os.path.join(prefix, *parts)
        while probe and not os.path.exists(probe):
            parent = os.path.dirname(probe)
            if parent == probe:
                break
            probe = parent
        if not probe or not os.access(probe, os.W_OK):
            return False
    return True


def harness_install_command(key: str) -> list[str]:
    """Return the argv that installs the harness CLI, e.g. ``npm install -g …``.

    The CLI needs a *global* install, so the command keeps ``-g``. But for the
    **Claude** harness (:data:`ANTHROPIC_FAMILY` — the one in the reported issue),
    when npm's default global prefix isn't writable (a root-owned ``/usr/local``
    &c., where a bare ``npm install -g`` dies with ``EACCES``), it appends
    ``--prefix <user dir>`` to redirect the install into a user-owned prefix
    (``~/.local``) — the npm-blessed way to avoid the permission error without
    ``sudo``, which Anthropic's docs explicitly tell users not to use. Setups
    whose global prefix is already writable (nvm, Docker-root, an owned Homebrew
    prefix), and the other harnesses (Codex, Pi), get the unchanged bare command.

    :param key: A harness family or :data:`PI_KEY`.
    :returns: The install command, e.g.
        ``["npm", "install", "-g", "@anthropic-ai/claude-code"]`` (writable
        prefix) or, for Claude on an unwritable prefix, with ``["--prefix",
        "/Users/you/.local"]`` appended.
    :raises KeyError: If *key* has no install spec (caller should gate on
        :func:`harness_install_spec`).
    :raises ValueError: If *key* has a spec but no npm ``package`` (a CLI
        installed out-of-band, e.g. cursor-agent); show its ``install_hint``.
    """
    package = _HARNESS_INSTALL[key].package
    if package is None:
        raise ValueError(f"{key!r} has no npm package; show its install_hint instead")
    cmd = ["npm", "install", "-g", package]
    if key == ANTHROPIC_FAMILY and not _npm_global_prefix_writable():
        cmd += ["--prefix", _user_npm_prefix()]
    return cmd


def install_harness_cli(key: str) -> bool:
    """Install the harness CLI via npm; return whether it landed on ``PATH``.

    Shells out to :func:`harness_install_command` and re-checks
    :func:`harness_cli_installed`. Surfaces npm's own output (no capture) so a
    failing install is visible. Requires ``npm`` on ``PATH``.

    When npm's default global prefix isn't writable the command redirects into a
    user-owned prefix (see :func:`harness_install_command`), so the install
    succeeds without ``sudo``. That fallback links the CLI into
    :func:`user_npm_prefix_bin_dir` (``~/.local/bin``); if that dir isn't on
    ``PATH`` the post-install :func:`harness_cli_installed` check returns
    ``False`` even though the binary is on disk — callers can detect that case
    and prompt the user to add the dir to ``PATH``.

    :param key: A harness family or :data:`PI_KEY`.
    :returns: ``True`` when the CLI is on ``PATH`` after the install attempt
        (including the no-op case where npm reports success but the binary is
        present), ``False`` if npm is missing or the install failed.
    :raises KeyError: If *key* has no install spec.
    """
    spec = _HARNESS_INSTALL.get(key)
    if spec is not None and spec.package is None:
        # Non-npm CLI (e.g. cursor-agent): no auto-install; caller shows install_hint.
        return False
    if shutil.which("npm") is None:
        return False
    cmd = harness_install_command(key)
    try:
        subprocess.run(cmd, check=False, timeout=300)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return harness_cli_installed(key)


def harness_cli_logged_in(key: str) -> bool:
    """Return whether the harness CLI itself reports a usable login.

    Asks the CLI's own status command (``claude auth status`` /
    ``codex login status``) instead of reading a credential file, because the
    file location is platform-specific — Claude Code stores its tokens in the
    macOS Keychain rather than ``~/.claude/.credentials.json`` on macOS, so a
    file check would falsely report "not logged in" right after a successful
    ``claude auth login``. The status command reads wherever the CLI actually
    stored the credential, so this is correct on every platform.

    Two output shapes are handled: a CLI that prints a JSON object with a
    ``loggedIn`` boolean (Claude) is read structurally; otherwise the process
    exit code is used (Codex prints a human-readable line and exits ``0`` only
    when logged in).

    :param key: A harness family, ``"anthropic"`` (Claude) or ``"openai"``
        (Codex).
    :returns: ``True`` when the CLI reports a usable login; ``False`` when the
        key has no status command, the CLI binary is missing, the status
        process failed to spawn, or the CLI reports no login.
    """
    spec = _HARNESS_INSTALL.get(key)
    if spec is None or spec.status_args is None:
        return False
    if shutil.which(spec.binary) is None:
        return False
    try:
        result = subprocess.run(
            [spec.binary, *spec.status_args],
            check=False,
            timeout=30,
            capture_output=True,
            text=True,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    # Prefer the CLI's structured verdict when it emits one (Claude prints a
    # JSON ``{"loggedIn": ...}``); otherwise fall back to the exit code (Codex
    # prints a human line and exits 0 only when logged in).
    try:
        payload = json.loads(result.stdout)
    except (json.JSONDecodeError, ValueError):
        return result.returncode == 0
    status_key = spec.login_status_key or "loggedIn"
    if isinstance(payload, dict) and status_key in payload:
        return bool(payload[status_key])
    return result.returncode == 0


def harness_login(key: str) -> bool:
    """Run the harness CLI's interactive subscription login; return logged-in state.

    Lets ``configure harnesses`` be the single place to sign in: when the user
    picks "Claude / Codex — subscription" we drive the harness's own login
    command (``claude auth login --claudeai`` / ``codex login``) **in the
    foreground** (inheriting stdio so the OAuth / device-code prompts and any
    browser URL reach the user), then confirm via :func:`harness_cli_logged_in`.
    If the CLI is already logged in this is a no-op that returns ``True``
    immediately (no redundant re-auth).

    :param key: A harness family, ``"anthropic"`` (Claude) or ``"openai"``
        (Codex).
    :returns: ``True`` when the harness CLI is logged in after the attempt
        (including the already-logged-in short-circuit); ``False`` when the key
        has no login command, the CLI binary is missing, the login process
        failed to spawn, or the user did not complete the login.
    """
    spec = _HARNESS_INSTALL.get(key)
    if spec is None or spec.login_args is None:
        return False
    if shutil.which(spec.binary) is None:
        return False
    if harness_cli_logged_in(key):
        return True
    try:
        # Open /dev/tty explicitly so the child process sees a real TTY even
        # when the parent's stdio is piped (e.g. launched via `uv tool run` or
        # another wrapper). The Claude CLI checks isatty() and skips opening the
        # browser when it returns false, which strands the login until it times
        # out. Fall back to inherited stdio when /dev/tty can't be opened (a
        # headless run with no controlling terminal).
        tty_fd = None
        kwargs: dict = {"check": False, "timeout": 600}
        if not sys.stdin.isatty():
            try:
                tty_fd = os.open("/dev/tty", os.O_RDWR)
                kwargs["stdin"] = tty_fd
                kwargs["stdout"] = tty_fd
                kwargs["stderr"] = tty_fd
            except OSError:
                pass
        try:
            subprocess.run([spec.binary, *spec.login_args], **kwargs)
        finally:
            if tty_fd is not None:
                os.close(tty_fd)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return harness_cli_logged_in(key)


def harness_logout(key: str) -> bool:
    """Run the harness CLI's logout; return whether it is now logged out.

    Drives the harness's own logout command (``claude auth logout`` /
    ``codex logout``) so removing a subscription from ``configure harnesses``
    actually signs the user out of the standalone CLI — otherwise the
    credential persists and ambient detection re-adopts the subscription on the
    next ``configure`` open.

    :param key: A harness family, ``"anthropic"`` (Claude) or ``"openai"``
        (Codex).
    :returns: ``True`` when the harness CLI is logged out after the attempt;
        ``False`` when the key has no logout command, the binary is missing, the
        process failed to spawn, or a login still resolves afterward.
    """
    spec = _HARNESS_INSTALL.get(key)
    if spec is None or spec.logout_args is None:
        return False
    if shutil.which(spec.binary) is None:
        return False
    try:
        subprocess.run([spec.binary, *spec.logout_args], check=False, timeout=60)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return not harness_cli_logged_in(key)
