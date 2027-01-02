"""Daemon lifecycle: start / stop / status / foreground.

This module owns ``.sov/daemon.json`` — the on-disk handshake file that
declares "a sovereignty daemon is running on this project root, here is its
port + token + pid." See spec §6 / §8 of ``docs/v2.1-daemon-ipc.md``.

Contracts pinned by Wave 3 tests:

* ``start_daemon`` refuses if a live daemon already runs in this project
  root (``DaemonAlreadyRunningError``). It auto-cleans a stale
  ``.sov/daemon.json`` whose pid is dead or no longer a ``sov_daemon``
  process (pid recycle), then proceeds.
* The token is a fresh ``secrets.token_urlsafe(32)`` per start; it is held
  in memory by the running daemon AND persisted to ``.sov/daemon.json``
  so CLI clients can read it. The seed (``XRPL_SEED`` / ``--signer-file``)
  is **never** written to disk — pinned by ``test_daemon_seed_leak.py``.
* ``run_foreground`` runs uvicorn in the current process; SIGINT (Ctrl-C)
  exits cleanly. Handshake is written after bind / ``server.started``
  and removed on exit.
* ``stop_daemon`` reads the handshake, sends SIGTERM (``terminate()`` on
  Windows), polls ``os.kill(pid, 0)`` until exit (max 10s), removes the
  handshake on success.
* ``daemon_status`` returns a ``DaemonStatus`` enum: ``RUNNING`` (pid
  alive AND still a ``sov_daemon`` process), ``STALE`` (handshake
  present, pid dead or recycled onto a non-daemon process), or ``NONE``
  (no handshake). ``daemon_info`` is the companion that returns the
  parsed handshake dict for RUNNING / STALE statuses.

The detached-background spawn uses ``subprocess.Popen`` with
``start_new_session=True`` on POSIX and ``DETACHED_PROCESS |
CREATE_NEW_PROCESS_GROUP`` on Windows so the spawned process survives the
parent CLI exiting. Settings, port, token, network, readonly, and seed
sourcing are passed via env vars — argv would expose the token in
``ps`` output.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import secrets
import signal
import socket
import subprocess
import sys
import time
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any

from sov_engine.io_utils import atomic_write_text, save_root

DAEMON_FILE_NAME = "daemon.json"
DAEMON_SCHEMA_VERSION = 1
IPC_VERSION = 1

# How long ``start_daemon`` waits for the spawned subprocess to become
# ready: handshake written AND ``GET /health`` 200. Covers Python import +
# uvicorn bind + signal-handler install on a fresh interpreter. Any longer
# suggests the subprocess died; surface that rather than hang.
_START_HANDSHAKE_TIMEOUT_SECONDS = 10.0
_START_HANDSHAKE_POLL_INTERVAL_SECONDS = 0.05
_START_HEALTH_PROBE_TIMEOUT_SECONDS = 0.25

# How long ``stop_daemon`` polls for pid exit before raising. SIGTERM on a
# uvicorn process typically completes in <100ms; 10s is the safety cap so
# a hung daemon doesn't deadlock the operator's CLI.
_STOP_POLL_TIMEOUT_SECONDS = 10.0
_STOP_POLL_INTERVAL_SECONDS = 0.05


class DaemonStatus(StrEnum):
    """3-state lifecycle status. Mirrors the spec §8 vocabulary.

    ``RUNNING`` — handshake present, pid alive, and identity is ``sov_daemon``.
    ``STALE`` — handshake present, pid dead, or live pid is not ``sov_daemon``
    (kernel recycled the pid after a crash).
    ``NONE`` — no handshake file in this project root.
    """

    RUNNING = "running"
    STALE = "stale"
    NONE = "none"


class DaemonAlreadyRunningError(RuntimeError):
    """Raised by ``start_daemon`` when a live daemon already runs here.

    The CLI translates this to the structured-error code ``DAEMON_PORT_BUSY``
    so operators see "daemon already running on port X — `sov daemon stop`
    first" rather than a raw exception.
    """


def daemon_file_path() -> Path:
    """Return ``.sov/daemon.json`` — repo-root-level (NOT per-game).

    The daemon serves all games in a project root; the handshake lives at
    the persistence root rather than under any one ``games/<id>/`` subtree.
    """
    return save_root() / DAEMON_FILE_NAME


def _now_iso() -> str:
    """ISO-8601 UTC with ``Z`` suffix and second precision.

    Same shape as the proof envelope's ``timestamp_utc`` and the
    pending-anchor ``added_iso`` — keeps the on-disk serialization style
    uniform across the persistence layer.
    """
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _pid_alive(pid: int) -> bool:
    """Return True if a process with ``pid`` is alive on this OS.

    Windows: calls ``_pid_alive_windows(pid)`` (``OpenProcess`` +
    ``GetExitCodeProcess`` == ``STILL_ACTIVE``) directly. Never calls
    ``os.kill(pid, 0)`` on Windows because ``signal.CTRL_C_EVENT == 0`` on
    Win32, causing ``os.kill(pid, 0)`` to invoke
    ``GenerateConsoleCtrlEvent(CTRL_C_EVENT, pid)`` and broadcast a real
    Ctrl-C interrupt into the caller's console session.

    POSIX: ``os.kill(pid, 0)`` raises ``ProcessLookupError`` if the pid is
    dead, ``PermissionError`` if it's alive but owned by a different user
    (treat as alive — we only care about liveness, not ownership).
    """
    if pid <= 0:
        return False
    if sys.platform == "win32":
        return _pid_alive_windows(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # Process exists but is owned by another user — counts as alive
        # for our "is something there" check.
        return True
    except OSError:
        return False
    return True


def _pid_alive_windows(pid: int) -> bool:  # pragma: no cover - windows only
    """Windows liveness probe via ``ctypes`` ``OpenProcess``.

    Primary liveness check on Windows (avoiding ``os.kill(pid, 0)``, which
    broadcasts ``CTRL_C_EVENT`` on Win32): a process handle can be opened
    with ``PROCESS_QUERY_LIMITED_INFORMATION`` and its exit code is
    ``STILL_ACTIVE`` (259).
    """
    try:
        import ctypes
        from ctypes import wintypes
    except ImportError:
        return False

    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    STILL_ACTIVE = 259
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined,unused-ignore]
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return False
    try:
        exit_code = wintypes.DWORD()
        ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
        if not ok:
            return False
        return exit_code.value == STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def _read_handshake() -> dict[str, Any] | None:
    """Read ``.sov/daemon.json`` and return the parsed dict, or None.

    Returns None on missing file, unreadable file, or malformed JSON —
    callers treat any of those as "no daemon" and proceed. A WARNING is
    not logged here; ``daemon_status`` is the right surface for operators
    to see drift, and it consumes this function.
    """
    path = daemon_file_path()
    if not path.exists():
        return None
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    return data


def _write_handshake(info: dict[str, Any]) -> None:
    """Atomically persist the daemon handshake document.

    Uses ``sov_engine.io_utils.atomic_write_text`` with ``mode=0o600`` so
    a crash mid-write leaves a ``.tmp`` sibling, never a half-written
    ``daemon.json``. Same atomic-write convention as state, season,
    anchors, pending-anchors.

    DAEMON-002: ``daemon.json`` carries the bearer token that gates every
    daemon endpoint. The ``mode=0o600`` kwarg lands the chmod via the
    helper's own internal post-rename chmod so the bearer token is never
    briefly world-readable (no race window between os.replace and
    os.chmod). Windows file modes don't map to POSIX bits — the helper
    skips the chmod there silently.
    """
    path = daemon_file_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(
        path,
        json.dumps(info, indent=2, ensure_ascii=False, sort_keys=True) + "\n",
        mode=0o600,
    )


def _remove_handshake() -> None:
    """Best-effort removal of ``.sov/daemon.json`` on clean exit.

    Idempotent: a missing file is not an error. Any other OSError is
    swallowed silently — the next ``sov daemon start`` will see a stale
    pid via ``daemon_status`` and auto-clean.
    """
    path = daemon_file_path()
    with contextlib.suppress(OSError):
        path.unlink(missing_ok=True)


def daemon_status() -> DaemonStatus:
    """Return the lifecycle status for the current project root.

    ``RUNNING`` — handshake present, ``pid`` alive, and the pid still
    names a ``sov_daemon`` process (same identity helper as ``stop_daemon``).
    ``STALE`` — handshake present, ``pid`` dead, or pid live but not a
    ``sov_daemon`` process (kernel recycled the pid after a crash).
    ``NONE`` — no handshake file.

    Companion ``daemon_info()`` returns the parsed handshake dict (or
    None) for callers that need to surface port / network / readonly
    flags alongside the status.
    """
    info = _read_handshake()
    if info is None:
        return DaemonStatus.NONE
    pid = info.get("pid")
    if not isinstance(pid, int) or not _pid_alive(pid):
        return DaemonStatus.STALE
    # Recycled pid is not a live daemon: start_daemon auto-cleans STALE.
    if not _is_sov_daemon_pid(pid):
        return DaemonStatus.STALE
    return DaemonStatus.RUNNING


def daemon_info() -> dict[str, Any] | None:
    """Return the parsed ``.sov/daemon.json`` dict, or None.

    Companion to ``daemon_status``. Returns the same dict for both
    RUNNING and STALE statuses so the CLI can report "daemon at port
    47823 (stale)" without re-reading the file. Returns None when
    the handshake is missing or unreadable — same NONE state as
    ``daemon_status``.
    """
    return _read_handshake()


# Bind addresses that keep the daemon on the local machine.
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


def _claim_free_port() -> int:
    """Bind to ``127.0.0.1:0`` to claim a free port from the kernel.

    The socket is closed before returning; the kernel keeps the port
    reservable for a brief window (TIME_WAIT etc.), and uvicorn binds
    to it next. Race: if another process snags the port between our
    close and uvicorn's bind, uvicorn surfaces an OSError and the spawn
    fails fast — operator can re-run.
    """
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = int(sock.getsockname()[1])
    return port


def _generate_token() -> str:
    """Return a fresh 256-bit URL-safe base64 bearer token.

    ``secrets.token_urlsafe(32)`` returns a 43-char URL-safe string. The
    token is the only auth credential — see ``sov_daemon.auth``. New
    token at every daemon start; never reused; never persisted beyond
    the lifetime of ``.sov/daemon.json``.
    """
    return secrets.token_urlsafe(32)


# DAEMON-010: minimal env allowlist for the spawned daemon. Anything outside
# this set is dropped before ``Popen`` so unrelated secrets (``GITHUB_TOKEN``,
# ``AWS_*``, ``OPENAI_API_KEY``) in the operator's shell never reach the
# daemon's ``/proc/<pid>/environ`` view. ``XRPL_SEED`` (or the named
# ``--seed-env`` var) is forwarded explicitly when seed loading is on.
_SUBPROCESS_ENV_ALLOWLIST = frozenset(
    {
        "PATH",
        "HOME",
        "USER",
        "LOGNAME",
        "TMPDIR",
        "TEMP",
        "TMP",
        "LANG",
        "LC_ALL",
        "PYTHONPATH",
        "PYTHONHOME",
        "VIRTUAL_ENV",
        "SOV_LOG_LEVEL",
        "SOV_XRPL_NETWORK",
        "SOV_DAEMON_LOG_FORMAT",
        # Windows essentials so the spawned interpreter can resolve runtime libs.
        "SYSTEMROOT",
        "SYSTEMDRIVE",
        "WINDIR",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "PROGRAMDATA",
        "PROGRAMFILES",
        "PROGRAMFILES(X86)",
        "COMSPEC",
        "PATHEXT",
    }
)


def _build_subprocess_env(
    *,
    port: int,
    token: str,
    network: str,
    readonly: bool,
    seed_env: str | None,
    signer_file: Path | None,
) -> dict[str, str]:
    """Build the env dict for the spawned ``python -m sov_daemon`` process.

    Token + port + readonly are passed via ``SOV_DAEMON_*`` env vars; this
    keeps the token out of ``ps`` output. The seed source is forwarded if
    given: ``SOV_DAEMON_SEED_ENV`` names the env var to read at startup
    (e.g. ``XRPL_SEED``), or ``SOV_DAEMON_SIGNER_FILE`` names a file path.

    DAEMON-010: rather than ``os.environ.copy()`` (which leaks every secret
    in the operator's shell into the daemon's environ), we build the child
    env from a minimal allowlist plus the explicit ``SOV_DAEMON_*`` keys.
    The named seed var is forwarded only when ``seed_env`` is set — a
    ``--signer-file`` daemon never carries the env seed at all.

    Spec §9: ``readonly=True`` skips seed load. Do not set
    ``SOV_DAEMON_SEED_ENV``, do not forward ``XRPL_SEED`` / ``seed_env``,
    and do not set ``SOV_DAEMON_SIGNER_FILE``. The default Tauri spawn is
    readonly; the child environ must not hold signing material.
    """
    env = {k: v for k, v in os.environ.items() if k in _SUBPROCESS_ENV_ALLOWLIST}
    env["SOV_DAEMON_PORT"] = str(port)
    env["SOV_DAEMON_TOKEN"] = token
    env["SOV_DAEMON_NETWORK"] = network
    env["SOV_DAEMON_READONLY"] = "1" if readonly else "0"
    if readonly:
        return env
    if seed_env:
        env["SOV_DAEMON_SEED_ENV"] = seed_env
        # Forward only the named seed var, nothing else from the parent shell.
        if seed_env in os.environ:
            env[seed_env] = os.environ[seed_env]
    if signer_file is not None:
        env["SOV_DAEMON_SIGNER_FILE"] = str(signer_file)
    return env


def _spawn_detached(env: dict[str, str]) -> int:
    """Spawn ``python -m sov_daemon`` detached from the parent. Returns pid.

    POSIX: ``start_new_session=True`` puts the child in its own session
    so a SIGHUP to the parent's terminal doesn't reach it. The spawned
    process itself does an ``os.fork()`` at startup and the parent of
    that fork exits immediately — so the actual daemon process is
    re-parented to init/launchd and is properly reaped when it exits.
    Without that, the daemon would linger as a zombie under the CLI's
    parent (until pytest / the user's shell exited), and stop_daemon's
    pid-alive check would falsely return True.

    The pid we wait for is the post-fork daemon pid, which the daemon
    writes into ``.sov/daemon.json`` (``info["pid"]``); the
    ``Popen``-returned pid is the intermediate parent that exits in
    milliseconds.

    Windows: ``DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP`` plays the
    detachment role; Windows process accounting handles the rest.
    """
    cmd = [sys.executable, "-m", "sov_daemon"]
    popen_kwargs: dict[str, Any] = {
        "env": env,
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if sys.platform == "win32":
        popen_kwargs["creationflags"] = (  # pragma: no cover - windows only
            subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
        )
    else:
        popen_kwargs["start_new_session"] = True
        # Tell the child to do an ``os.fork()`` at startup so the
        # post-fork daemon is re-parented to init/launchd.
        env["SOV_DAEMON_DOUBLE_FORK"] = "1"
    proc = subprocess.Popen(cmd, **popen_kwargs)
    if sys.platform != "win32":
        # Reap the intermediate parent process. The post-fork daemon
        # writes its real pid to ``.sov/daemon.json`` and is reaped by
        # init.
        try:
            proc.wait(timeout=_START_HANDSHAKE_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            # Intermediate parent didn't exit; surface as a spawn
            # failure rather than leaking a Popen handle.
            proc.kill()
            raise RuntimeError(
                "daemon intermediate-parent process did not exit; spawn aborted."
            ) from None
    return int(proc.pid)


def _health_endpoint_ok(port: int, token: str) -> bool:
    """Return True if ``GET http://127.0.0.1:<port>/health`` is 200.

    Used by ``_wait_for_handshake`` so ``start_daemon`` does not return
    until the listening socket is bound and signal handlers are
    installed. Bypasses HTTP proxies so a shell ``HTTP_PROXY`` cannot
    intercept the localhost probe.
    """
    import urllib.error
    import urllib.request

    url = f"http://127.0.0.1:{int(port)}/health"
    request = urllib.request.Request(
        url,
        headers={"Authorization": f"Bearer {token}"},
        method="GET",
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=_START_HEALTH_PROBE_TIMEOUT_SECONDS) as resp:
            return int(getattr(resp, "status", 0) or 0) == 200
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError, ValueError):
        return False


def _wait_for_handshake() -> dict[str, Any]:
    """Poll until handshake exists AND ``GET /health`` returns 200.

    Returns the parsed handshake dict on success. The dict's ``pid``
    field names the actual running daemon (post-fork on POSIX, the
    Popen pid on Windows). Handshake-on-disk is not readiness: uvicorn
    writes the file from ``startup()`` after bind, and this wait also
    requires a successful health probe so ``start_daemon`` return
    implies the process can accept connections.

    Raises ``RuntimeError`` if ready-state is not reached within
    ``_START_HANDSHAKE_TIMEOUT_SECONDS``. Caller is responsible for
    distinguishing "subprocess died" from "handshake-write timeout"
    by checking ``_pid_alive(info['pid'])`` after the call returns.
    """
    deadline = time.monotonic() + _START_HANDSHAKE_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        info = _read_handshake()
        # Accept any well-formed handshake — the post-fork daemon
        # writes it, so the pid we'd compare against here isn't known
        # ahead of time on POSIX.
        if info is not None and isinstance(info.get("pid"), int):
            port = info.get("port")
            token = info.get("token")
            if (
                isinstance(port, int)
                and isinstance(token, str)
                and token
                and _health_endpoint_ok(port, token)
            ):
                return info
        time.sleep(_START_HANDSHAKE_POLL_INTERVAL_SECONDS)
    raise RuntimeError(
        f"daemon did not become ready (handshake + GET /health) within "
        f"{_START_HANDSHAKE_TIMEOUT_SECONDS:.0f}s. "
        "Check the `python -m sov_daemon` import path is reachable; "
        "run `sov daemon status` to inspect any partial state."
    )


def start_daemon(
    network: str = "testnet",
    *,
    readonly: bool = False,
    seed_env: str | None = "XRPL_SEED",
    signer_file: Path | None = None,
) -> dict[str, Any]:
    """Spawn a detached daemon for this project root.

    Returns ``{"port": int, "token": str, "pid": int}`` on success.

    Refuses (raises ``DaemonAlreadyRunningError``) when a live daemon
    already runs in this project root. Auto-cleans a stale handshake
    whose pid is dead or no longer names a ``sov_daemon`` process
    (pid recycle), then proceeds.

    The seed source for anchoring is named — never embedded — in the
    spawn env: ``seed_env`` names an env var the child reads, or
    ``signer_file`` points at a file the child reads. ``readonly=True``
    skips seed loading entirely. Mainnet and testnet are both selected
    via ``network``.
    """
    status = daemon_status()
    if status is DaemonStatus.RUNNING:
        existing = daemon_info() or {}
        port_value = existing.get("port", "?")
        raise DaemonAlreadyRunningError(
            f"daemon already running on port {port_value} — `sov daemon stop` first."
        )
    if status is DaemonStatus.STALE:
        _remove_handshake()

    port = _claim_free_port()
    token = _generate_token()

    env = _build_subprocess_env(
        port=port,
        token=token,
        network=network,
        readonly=readonly,
        seed_env=seed_env,
        signer_file=signer_file,
    )
    _spawn_detached(env)

    try:
        info = _wait_for_handshake()
    except RuntimeError:
        # Best-effort cleanup so the next start sees no stale handshake.
        _remove_handshake()
        raise

    return {
        "port": int(info.get("port", port)),
        "token": str(info.get("token", token)),
        "pid": int(info["pid"]),
    }


def stop_daemon() -> bool:
    """Stop the daemon for this project root. Returns True on success.

    Reads ``.sov/daemon.json``, sends SIGTERM (POSIX) or ``terminate()``
    (Windows) to the recorded pid, polls ``os.kill(pid, 0)`` until exit
    (max 10s). Removes the handshake file on success.

    Returns False if no handshake exists. Raises ``RuntimeError`` if the
    pid does not exit within the polling deadline (operator should
    investigate / SIGKILL by hand).
    """
    info = _read_handshake()
    if info is None:
        return False
    pid = info.get("pid")
    if not isinstance(pid, int):
        _remove_handshake()
        return False

    if not _pid_alive(pid):
        # Stale handshake; nothing to stop, but remove the file so the
        # next status call returns NONE rather than STALE.
        _remove_handshake()
        return True

    # DAEMON-004: soft pid-recycle check. If the pid is alive but no longer
    # names a sov daemon process (recycled mid-CLI), refuse to signal it
    # and clear the handshake so the next status call returns NONE.
    if not _is_sov_daemon_pid(pid):
        _remove_handshake()
        raise RuntimeError(
            f"pid {pid} from .sov/daemon.json no longer points at a sov_daemon "
            "process (likely recycled). Removed stale handshake."
        )

    try:
        if sys.platform == "win32":
            # _spawn_detached() launches the daemon with DETACHED_PROCESS |
            # CREATE_NEW_PROCESS_GROUP (no console). Calling
            # os.kill(pid, signal.CTRL_BREAK_EVENT) invokes
            # GenerateConsoleCtrlEvent, which can broadcast CTRL_BREAK_EVENT
            # into the caller's own console group instead of a detached child.
            # DAEMON-004 above already verified `pid` belongs to sov_daemon,
            # so terminate only that verified process handle directly.
            _terminate_windows(pid)
        else:
            os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        _remove_handshake()
        return True

    deadline = time.monotonic() + _STOP_POLL_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            _remove_handshake()
            return True
        time.sleep(_STOP_POLL_INTERVAL_SECONDS)

    # DAEMON-C-012 (Wave 11): cross-platform kill hint. ``kill -9`` is
    # POSIX-only; Windows operators get ``taskkill /F /PID`` instead so
    # the recovery command actually runs on the host they're on.
    if sys.platform == "win32":
        kill_hint = f"taskkill /F /PID {pid}"
    else:
        kill_hint = f"kill -9 {pid}"
    raise RuntimeError(
        f"daemon pid {pid} did not exit within "
        f"{_STOP_POLL_TIMEOUT_SECONDS:.0f}s after SIGTERM. "
        f"Investigate or kill by hand: {kill_hint}"
    )


def _identity_mentions_sov_daemon(image: str | None, cmdline: str | None) -> bool:
    """Return True if image path or command line names ``sov_daemon``.

    Fail-closed on mismatch: a live python.exe whose command line is
    ``python -c "import time; time.sleep(60)"`` is not a sovereignty
    daemon. The spawn path is ``python -m sov_daemon``, so the marker
    is the module name, not the interpreter image.
    """
    blob = f"{image or ''} {cmdline or ''}".lower()
    return "sov_daemon" in blob


def _windows_process_image_name(pid: int) -> str | None:  # pragma: no cover - windows only
    """Return the Win32 image path via ``QueryFullProcessImageNameW``."""
    try:
        import ctypes
        from ctypes import wintypes
    except ImportError:
        return None

    process_query_limited_information = 0x1000
    win_dll = getattr(ctypes, "WinDLL", None)
    if win_dll is None:
        return None
    kernel32 = win_dll("kernel32", use_last_error=True)
    handle = kernel32.OpenProcess(process_query_limited_information, False, int(pid))
    if not handle:
        return None
    try:
        query = kernel32.QueryFullProcessImageNameW
        query.restype = wintypes.BOOL
        query.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD),
        ]
        size = wintypes.DWORD(32768)
        buf = ctypes.create_unicode_buffer(size.value)
        ok = query(handle, 0, buf, ctypes.byref(size))
        if not ok:
            return None
        name = buf.value
        return name or None
    except (OSError, ValueError, AttributeError):
        return None
    finally:
        kernel32.CloseHandle(handle)


def _windows_process_command_line(pid: int) -> str | None:  # pragma: no cover - windows only
    """Return the process command line via ``NtQueryInformationProcess``.

    ``ProcessCommandLineInformation`` (class 60) is available on Windows
    10+. Fail-closed (None) when the probe cannot run — ``stop_daemon``
    then refuses to signal the pid.
    """
    try:
        import ctypes
        from ctypes import wintypes
    except ImportError:
        return None

    class _UnicodeString(ctypes.Structure):
        _fields_ = [
            ("Length", wintypes.USHORT),
            ("MaximumLength", wintypes.USHORT),
            ("Buffer", wintypes.LPWSTR),
        ]

    process_query_limited_information = 0x1000
    process_command_line_information = 60
    status_success = 0x0

    win_dll = getattr(ctypes, "WinDLL", None)
    if win_dll is None:
        return None
    ntdll = win_dll("ntdll", use_last_error=True)
    kernel32 = win_dll("kernel32", use_last_error=True)
    nt_query = ntdll.NtQueryInformationProcess
    nt_query.restype = ctypes.c_long
    nt_query.argtypes = [
        wintypes.HANDLE,
        ctypes.c_ulong,
        ctypes.c_void_p,
        ctypes.c_ulong,
        ctypes.POINTER(ctypes.c_ulong),
    ]

    handle = kernel32.OpenProcess(process_query_limited_information, False, int(pid))
    if not handle:
        return None
    try:
        size = ctypes.c_ulong(0)
        nt_query(handle, process_command_line_information, None, 0, ctypes.byref(size))
        if size.value == 0:
            return None
        buf = ctypes.create_string_buffer(size.value)
        status = nt_query(
            handle,
            process_command_line_information,
            buf,
            size,
            ctypes.byref(size),
        )
        if (status & 0xFFFFFFFF) != status_success:
            return None
        unicode_s = _UnicodeString.from_buffer_copy(buf)
        if not unicode_s.Buffer or unicode_s.Length == 0:
            return None
        text = ctypes.wstring_at(unicode_s.Buffer, unicode_s.Length // 2)
        return text or None
    except (OSError, ValueError, AttributeError, TypeError):
        return None
    finally:
        kernel32.CloseHandle(handle)


def _is_sov_daemon_pid_windows(pid: int) -> bool:
    """Windows DAEMON-004: image or command line must contain ``sov_daemon``."""
    image = _windows_process_image_name(pid)
    cmdline = _windows_process_command_line(pid)
    if image is None and cmdline is None:
        return False
    return _identity_mentions_sov_daemon(image, cmdline)


def _is_sov_daemon_pid(pid: int) -> bool:
    """DAEMON-004: soft check the pid still names a sov_daemon process.

    Pid recycling is a real (if narrow) race: between ``_pid_alive(pid)``
    returning True and the SIGTERM landing, the original daemon could
    exit and the kernel could recycle its pid to an unrelated process —
    a shell, a build, anything the operator is currently running. The
    SIGTERM would then land on the wrong target.

    We don't try to be perfectly safe — that would require holding a
    handle to the daemon process across the whole CLI lifetime, which is
    out of scope. Instead we read the process's command line via
    ``/proc/<pid>/cmdline`` (Linux), ``QueryFullProcessImageNameW`` +
    ``NtQueryInformationProcess`` (Windows), or ``ps -p <pid> -o
    command=`` (Mac) and verify it names the daemon before signalling.
    ``False`` means "definitely not the daemon — refuse to signal."

    Linux fail-closed on ``/proc`` OSError. Windows fail-closed when the
    image/command-line probe fails or the identity does not contain
    ``sov_daemon``. Mac / other POSIX fail-open if ``ps`` is missing so a
    missing utility doesn't block legitimate stops.
    """
    if sys.platform == "linux":
        try:
            cmdline = Path(f"/proc/{pid}/cmdline").read_bytes()
        except OSError:
            return False
        # Match Windows: ``sov_daemon`` module, not substring ``sov``
        # (a venv path under .../sovereignty/.venv/bin/python would match).
        return b"sov_daemon" in cmdline.lower()
    if sys.platform == "win32":
        return _is_sov_daemon_pid_windows(pid)
    # Mac / BSD / other POSIX: ps is the cross-platform fallback.
    try:
        out = subprocess.check_output(
            ["ps", "-o", "command=", "-p", str(pid)],
            timeout=1,
        ).decode("utf-8", errors="replace")
    except (subprocess.SubprocessError, FileNotFoundError, OSError):
        # Fail-OPEN: ps unavailable or returned nonzero. Don't block a
        # legitimate stop on a missing utility.
        return True
    return "sov_daemon" in out.lower()


def _terminate_windows(pid: int) -> None:  # pragma: no cover - windows only
    """Windows stop path: ``TerminateProcess`` via ``ctypes``.

    Terminates only the verified daemon PID handle directly without
    broadcasting ``CTRL_BREAK_EVENT`` into the caller's console session.
    """
    try:
        import ctypes
    except ImportError:
        return
    PROCESS_TERMINATE = 0x0001
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined,unused-ignore]
    handle = kernel32.OpenProcess(PROCESS_TERMINATE, False, pid)
    if not handle:
        return
    try:
        kernel32.TerminateProcess(handle, 0)
    finally:
        kernel32.CloseHandle(handle)


def run_foreground(
    network: str = "testnet",
    *,
    readonly: bool = False,
    seed_env: str | None = "XRPL_SEED",
    signer_file: Path | None = None,
    port: int | None = None,
    token: str | None = None,
    log_format: str = "human",
    host: str = "127.0.0.1",
) -> None:
    """Run uvicorn in the current process. Blocks until SIGINT / SIGTERM.

    Writes ``.sov/daemon.json`` after the listening socket is bound
    (uvicorn ``startup()``, ``server.started``) and removes it on exit
    (clean shutdown via SIGINT, SIGTERM, or uvicorn lifespan completion).

    ``port`` and ``token`` may be supplied (the detached spawn passes
    them via env vars and re-uses the parent-claimed port); when None,
    a free port is claimed and a fresh token is generated. This is the
    sole entry point reachable from ``python -m sov_daemon``.

    ``readonly=True`` drops seed sources so a readonly audit daemon
    never holds signing material (spec §9).

    ``log_format`` selects the daemon's stderr log format:
    - ``"human"`` (default) keeps the legacy human-readable form.
    - ``"json"`` swaps in ``JsonLineFormatter`` so each emit is one
      structured JSON line (DAEMON-B-013 / Target D).

    ``host`` is the bind address. It stays ``127.0.0.1`` for every
    CLI and desktop spawn. The container image is the one caller that
    widens it (``SOV_DAEMON_HOST=0.0.0.0`` inside the container's own
    network namespace; the operator publishes the port to the host's
    loopback). The bearer token still gates every request.
    """
    import logging

    import uvicorn

    from sov_daemon.server import build_app

    # DAEMON-003: validate ``network`` at the daemon-startup boundary so
    # operators see a fail-fast SystemExit instead of a generic 500
    # ``INVALID_NETWORK`` on the first anchor write. ``XRPLNetwork(value)``
    # raises ``ValueError`` for typos (``testnetz``) and unknown values;
    # we coerce back to the canonical lowercase form so the rest of the
    # daemon sees one normalized string.
    from sov_transport.xrpl_internals import XRPLNetwork

    try:
        network = str(XRPLNetwork(network).value)
    except ValueError as exc:
        valid = ", ".join(n.value for n in XRPLNetwork)
        raise SystemExit(
            f"invalid SOV_DAEMON_NETWORK / --network: {network!r}; valid: {valid}"
        ) from exc

    if readonly:
        seed_env = None
        signer_file = None

    if port is None:
        port = _claim_free_port()
    if token is None:
        token = _generate_token()

    started_iso = _now_iso()
    info: dict[str, Any] = {
        "schema_version": DAEMON_SCHEMA_VERSION,
        "pid": os.getpid(),
        "port": port,
        "token": token,
        "network": network,
        "readonly": readonly,
        "ipc_version": IPC_VERSION,
        "started_iso": started_iso,
    }

    started_monotonic = time.monotonic()

    app = build_app(
        network=network,
        readonly=readonly,
        token=token,
        seed_env=seed_env,
        signer_file=signer_file,
        started_monotonic=started_monotonic,
    )

    # DAEMON-B-013: optionally swap the stderr handler's formatter for the
    # JSON-lines variant. Default stays human-readable so a developer
    # tailing the log doesn't get JSON soup. Applied to both ``sov_daemon``
    # and ``sov_engine`` loggers — the daemon process emits through both.
    if log_format == "json":
        from sov_daemon.log_fields import JsonLineFormatter

        json_formatter = JsonLineFormatter()
        # ``logging.basicConfig`` may not have been called yet (uvicorn
        # installs its own handlers later); we ensure both target loggers
        # have at least one stderr handler, then swap formatters.
        for logger_name in ("sov_daemon", "sov_engine"):
            target_logger = logging.getLogger(logger_name)
            if not target_logger.handlers:
                handler = logging.StreamHandler()
                target_logger.addHandler(handler)
            for h in target_logger.handlers:
                h.setFormatter(json_formatter)

    # We do NOT install our own SIGTERM/SIGINT handlers — uvicorn installs
    # its own that flip ``server.should_exit`` and run the lifespan
    # shutdown hook in ``server.py::build_app``. That hook calls
    # ``broadcast_shutdown(app)`` which fires the ``daemon.shutdown`` SSE
    # event. The handshake-removal happens in the ``finally`` block below
    # — guaranteed to run on clean exit, signal-driven exit, or crash.
    #
    # DAEMON-B-009: explicit resource limits replace uvicorn's unbounded
    # defaults. localhost-bound ≠ unbounded-trust — a buggy webview or
    # stale Tauri tab can still DoS the daemon. Body-cap is applied via
    # ``MaxBodySizeMiddleware`` wrapped onto the app below.
    from sov_daemon.server import MaxBodySizeMiddleware

    config = uvicorn.Config(
        MaxBodySizeMiddleware(app, max_bytes=1_048_576),  # 1 MiB body cap
        host=host,
        port=port,
        log_level=os.environ.get("SOV_LOG_LEVEL", "warning").lower(),
        access_log=False,
        # uvicorn >= 0.27 understands lifespan; we use it to schedule the
        # state-change polling task in events.py.
        lifespan="on",
        limit_concurrency=64,
        limit_max_requests=10_000,
        timeout_keep_alive=5,
        h11_max_incomplete_event_size=16384,
    )
    server = uvicorn.Server(config)
    # Handshake after bind: uvicorn installs signal handlers in
    # ``capture_signals()`` wrapping ``serve()``, then ``startup()`` binds
    # the socket and sets ``server.started``. Writing earlier made
    # ``daemon_status`` report running while ``GET /health`` still
    # ECONNREFUSED, and SIGTERM in that window skipped lifespan cleanup.
    orig_startup = getattr(server, "startup", None)
    if orig_startup is not None:

        async def _startup_then_handshake(sockets: Any = None) -> None:
            await orig_startup(sockets=sockets)
            if getattr(server, "started", False):
                _write_handshake(info)

        server.startup = _startup_then_handshake  # type: ignore[method-assign]
    try:
        server.run()
    finally:
        _remove_handshake()


def run_foreground_from_env() -> None:
    """Entry point for the spawned ``python -m sov_daemon`` subprocess.

    Reads ``SOV_DAEMON_*`` env vars set by the parent ``start_daemon``
    call and dispatches into ``run_foreground``. Falls back to defaults
    for direct ``python -m sov_daemon`` invocations (test/dev use).

    ``SOV_DAEMON_LOG_FORMAT`` opts the daemon into structured JSON-lines
    logging when set to ``"json"`` (DAEMON-B-013).
    """
    port_env = os.environ.get("SOV_DAEMON_PORT")
    token_env = os.environ.get("SOV_DAEMON_TOKEN")
    network = os.environ.get("SOV_DAEMON_NETWORK", "testnet")
    readonly = os.environ.get("SOV_DAEMON_READONLY", "0") == "1"
    log_format = os.environ.get("SOV_DAEMON_LOG_FORMAT", "human").lower()
    # Container-only knob. Deliberately absent from
    # ``_SUBPROCESS_ENV_ALLOWLIST`` so ``sov daemon start`` spawns can never
    # inherit a widened bind from the operator's shell.
    host = os.environ.get("SOV_DAEMON_HOST", "127.0.0.1") or "127.0.0.1"
    if host not in _LOOPBACK_HOSTS:
        logging.getLogger("sov_daemon").warning(
            "SOV_DAEMON_HOST=%s binds beyond loopback; publish the port to "
            "127.0.0.1 on the host (e.g. `-p 127.0.0.1:47823:47823`).",
            host,
        )

    port = int(port_env) if port_env else None
    token = token_env if token_env else None
    if readonly:
        # Spec §9: readonly skips seed load. Do not default
        # SOV_DAEMON_SEED_ENV to XRPL_SEED — that would re-bind the
        # child's seed source even when the parent omitted it.
        seed_env = None
        signer_file = None
    else:
        seed_env = os.environ.get("SOV_DAEMON_SEED_ENV", "XRPL_SEED")
        signer_file_env = os.environ.get("SOV_DAEMON_SIGNER_FILE")
        signer_file = Path(signer_file_env) if signer_file_env else None

    run_foreground(
        network=network,
        readonly=readonly,
        seed_env=seed_env,
        signer_file=signer_file,
        port=port,
        token=token,
        log_format=log_format,
        host=host,
    )


__all__ = [
    "DAEMON_FILE_NAME",
    "DAEMON_SCHEMA_VERSION",
    "IPC_VERSION",
    "DaemonAlreadyRunningError",
    "DaemonStatus",
    "daemon_file_path",
    "daemon_info",
    "daemon_status",
    "run_foreground",
    "run_foreground_from_env",
    "start_daemon",
    "stop_daemon",
]
