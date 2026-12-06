"""Safe subprocess execution: argv arrays, finite timeouts, no shell."""

from __future__ import annotations

import errno
import os
import signal
import subprocess
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Mapping, Protocol, Sequence

from .errors import ValidationError
from .ids import canonical_json, sha256_text

DEFAULT_ENV_KEYS = (
    "PATH",
    "HOME",
    "USER",
    "LANG",
    "LC_ALL",
    "TMPDIR",
    "SystemRoot",
    "PYTHONPATH",
    "PYTHONHASHSEED",
    "VIRTUAL_ENV",
    "CI",
)


@dataclass(frozen=True)
class CommandResult:
    argv: tuple[str, ...]
    cwd: str
    returncode: int
    stdout: str
    stderr: str
    timed_out: bool
    started_at: str
    ended_at: str
    duration_seconds: float
    truncated: bool = False
    cancelled: bool = False
    descendants_stopped: bool = True
    descendants_terminated: bool = False
    process_group_isolated: bool = True

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.timed_out and not self.cancelled


class CommandRunner(Protocol):
    def run(
        self,
        argv: Sequence[str],
        *,
        cwd: str,
        timeout: float = 300.0,
        env: Mapping[str, str] | None = None,
        input_text: str | None = None,
        cancel_event: threading.Event | None = None,
        on_start=None,
    ) -> CommandResult: ...


def _safe_base_environment() -> dict[str, str]:
    return {key: os.environ[key] for key in DEFAULT_ENV_KEYS if key in os.environ}


def _group_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError as exc:
        return exc.errno != errno.ESRCH
    return True


def _signal_group(pgid: int, signum: int) -> None:
    try:
        os.killpg(pgid, signum)
    except (ProcessLookupError, PermissionError, OSError):
        pass


def _wait_group_gone(pgid: int, timeout: float) -> bool:
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        if not _group_alive(pgid):
            return True
        if time.monotonic() >= deadline:
            return not _group_alive(pgid)
        time.sleep(0.02)


def _reap_parent(process: subprocess.Popen, timeout: float = 2.0) -> None:
    if process.poll() is not None:
        return
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            process.kill()
        except OSError:
            pass
        try:
            process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            pass


def _terminate_group(process: subprocess.Popen, pgid: int) -> bool:
    """Terminate a private process group and wait for it to disappear."""
    if not _group_alive(pgid):
        _reap_parent(process)
        return True
    _signal_group(pgid, signal.SIGTERM)
    _reap_parent(process, timeout=0.5)
    if _group_alive(pgid):
        _signal_group(pgid, signal.SIGKILL)
    _reap_parent(process, timeout=2.0)
    if _wait_group_gone(pgid, 2.0):
        return True
    _signal_group(pgid, signal.SIGKILL)
    return _wait_group_gone(pgid, 1.0)


def _stop_direct(process: subprocess.Popen) -> bool:
    """Stop only the direct child when process-group control is unavailable."""
    try:
        process.terminate()
    except OSError:
        pass
    try:
        process.wait(timeout=0.5)
        return True
    except subprocess.TimeoutExpired:
        try:
            process.kill()
        except OSError:
            pass
        try:
            process.wait(timeout=2.0)
            return True
        except subprocess.TimeoutExpired:
            return False


def _drain_descendants(
    process: subprocess.Popen, pgid: int, grace: float
) -> tuple[bool, bool]:
    """Wait briefly for descendants, then stop any that remain in the group."""
    if _wait_group_gone(pgid, grace):
        return True, False
    return _terminate_group(process, pgid), True


def _read_stream(
    stream, sink: bytearray, overflow: list[bool], limit: int
) -> None:
    total = 0
    try:
        while True:
            chunk = stream.read(65536)
            if not chunk:
                break
            total += len(chunk)
            room = limit - len(sink)
            if room > 0:
                sink.extend(chunk[:room])
    except (OSError, ValueError):
        pass
    finally:
        if total > limit:
            overflow[0] = True
        try:
            stream.close()
        except OSError:
            pass


def _write_input(stream, data: bytes) -> None:
    try:
        if data:
            stream.write(data)
            stream.flush()
    except (BrokenPipeError, OSError, ValueError):
        pass
    finally:
        try:
            stream.close()
        except OSError:
            pass


class SubprocessRunner:
    """Run commands without a shell and capture bounded output.

    On POSIX each command starts in a private session/process group. Timeouts,
    cancellation, and successful-parent-exit all stop remaining descendants and
    wait for the group to disappear before returning. Platforms without group
    control stop only the direct child and report that no tree containment was
    proven.
    """

    def __init__(
        self,
        *,
        max_output_bytes: int = 1_000_000,
        descendant_grace_seconds: float = 0.2,
    ) -> None:
        if max_output_bytes <= 0:
            raise ValidationError("max_output_bytes must be positive")
        self.max_output_bytes = max_output_bytes
        self.descendant_grace_seconds = max(0.0, descendant_grace_seconds)

    def run(
        self,
        argv: Sequence[str],
        *,
        cwd: str,
        timeout: float = 300.0,
        env: Mapping[str, str] | None = None,
        input_text: str | None = None,
        cancel_event: threading.Event | None = None,
        on_start=None,
    ) -> CommandResult:
        command = [str(item) for item in argv]
        if not command or any(not item for item in command):
            raise ValidationError("command argv must contain non-empty arguments")
        if timeout <= 0:
            raise ValidationError("command timeout must be finite and positive")
        if not os.path.isdir(cwd):
            raise ValidationError(f"command cwd is not a directory: {cwd}")
        environment = _safe_base_environment()
        if env:
            environment.update({str(key): str(value) for key, value in env.items()})
        started = datetime.now(timezone.utc)
        started_monotonic = time.monotonic()
        timed_out = False
        cancelled = False
        descendants_stopped = True
        descendants_terminated = False
        process_group_isolated = os.name == "posix"
        process: subprocess.Popen | None = None
        readers: list[threading.Thread] = []
        writer: threading.Thread | None = None
        stdout_data = bytearray()
        stderr_data = bytearray()
        stdout_overflow = [False]
        stderr_overflow = [False]

        popen_kwargs: dict = {"shell": False, "close_fds": True}
        if os.name == "posix":
            popen_kwargs["start_new_session"] = True
        elif os.name == "nt":
            popen_kwargs["creationflags"] = getattr(
                subprocess, "CREATE_NEW_PROCESS_GROUP", 0
            )

        try:
            try:
                process = subprocess.Popen(
                    command,
                    cwd=cwd,
                    env=environment,
                    stdin=(
                        subprocess.PIPE
                        if input_text is not None
                        else subprocess.DEVNULL
                    ),
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    **popen_kwargs,
                )
            except FileNotFoundError:
                return self._result(
                    command,
                    cwd,
                    returncode=127,
                    stdout=b"",
                    stderr=f"[pearcontrib] command not found: {command[0]}\n".encode(),
                    timed_out=False,
                    cancelled=False,
                    started=started,
                    started_monotonic=started_monotonic,
                    descendants_stopped=True,
                    descendants_terminated=False,
                    process_group_isolated=process_group_isolated,
                )
            except OSError as exc:
                return self._result(
                    command,
                    cwd,
                    returncode=126,
                    stdout=b"",
                    stderr=f"[pearcontrib] command could not start: {exc}\n".encode(),
                    timed_out=False,
                    cancelled=False,
                    started=started,
                    started_monotonic=started_monotonic,
                    descendants_stopped=True,
                    descendants_terminated=False,
                    process_group_isolated=process_group_isolated,
                )

            if on_start is not None:
                on_start(process)
            for stream, sink, overflow in (
                (process.stdout, stdout_data, stdout_overflow),
                (process.stderr, stderr_data, stderr_overflow),
            ):
                if stream is None:
                    continue
                thread = threading.Thread(
                    target=_read_stream,
                    args=(stream, sink, overflow, self.max_output_bytes),
                    daemon=True,
                )
                thread.start()
                readers.append(thread)
            if input_text is not None and process.stdin is not None:
                writer = threading.Thread(
                    target=_write_input,
                    args=(process.stdin, input_text.encode("utf-8")),
                    daemon=True,
                )
                writer.start()

            pgid = process.pid if process_group_isolated else None
            deadline = started_monotonic + timeout
            returncode: int | None = None
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    cancelled = True
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    break
                try:
                    returncode = process.wait(timeout=min(0.05, remaining))
                    break
                except subprocess.TimeoutExpired:
                    continue

            if timed_out or cancelled:
                if pgid is not None:
                    descendants_stopped = _terminate_group(process, pgid)
                else:
                    _stop_direct(process)
                    # Without a controllable process group we cannot prove that
                    # descendants stopped, so callers must not claim containment.
                    descendants_stopped = False
                returncode = 124 if timed_out else 130
            else:
                returncode = (
                    process.returncode if process.returncode is not None else 0
                )
                if pgid is not None:
                    descendants_stopped, descendants_terminated = _drain_descendants(
                        process, pgid, self.descendant_grace_seconds
                    )
                else:
                    # The direct child exited; this platform offers no
                    # process-tree containment claim (see process_group_isolated).
                    descendants_stopped = True

            for thread in readers:
                thread.join(timeout=5.0)
            if writer is not None:
                writer.join(timeout=5.0)
            for stream in (process.stdout, process.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
            for thread in readers:
                if thread.is_alive():
                    thread.join(timeout=0.2)
        finally:
            if process is not None and process.poll() is None:
                if process_group_isolated:
                    _terminate_group(process, process.pid)
                else:
                    _stop_direct(process)

        if timed_out:
            stderr_data.extend(b"\n[pearcontrib] command timed out\n")
        elif cancelled:
            stderr_data.extend(b"\n[pearcontrib] command cancelled\n")
        if not descendants_stopped:
            stderr_data.extend(
                b"\n[pearcontrib] could not confirm descendant processes stopped\n"
            )
        elif descendants_terminated:
            stderr_data.extend(
                b"\n[pearcontrib] lingering descendant processes were stopped\n"
            )
        return self._result(
            command,
            cwd,
            returncode=returncode,
            stdout=bytes(stdout_data),
            stderr=bytes(stderr_data),
            timed_out=timed_out,
            cancelled=cancelled,
            started=started,
            started_monotonic=started_monotonic,
            descendants_stopped=descendants_stopped,
            descendants_terminated=descendants_terminated,
            process_group_isolated=process_group_isolated,
            output_overflow=stdout_overflow[0] or stderr_overflow[0],
        )

    def _result(
        self,
        command: Sequence[str],
        cwd: str,
        *,
        returncode: int,
        stdout: bytes,
        stderr: bytes,
        timed_out: bool,
        cancelled: bool,
        started: datetime,
        started_monotonic: float,
        descendants_stopped: bool,
        descendants_terminated: bool,
        process_group_isolated: bool,
        output_overflow: bool = False,
    ) -> CommandResult:
        ended = datetime.now(timezone.utc)
        ended_monotonic = time.monotonic()
        truncated = output_overflow or len(stdout) + len(stderr) > self.max_output_bytes
        if truncated:
            half = self.max_output_bytes // 2
            stdout = stdout[:half]
            stderr = stderr[: self.max_output_bytes - len(stdout)]
        return CommandResult(
            argv=tuple(command),
            cwd=os.path.abspath(cwd),
            returncode=returncode,
            stdout=stdout.decode("utf-8", errors="replace"),
            stderr=stderr.decode("utf-8", errors="replace"),
            timed_out=timed_out,
            started_at=started.isoformat(timespec="microseconds"),
            ended_at=ended.isoformat(timespec="microseconds"),
            duration_seconds=ended_monotonic - started_monotonic,
            truncated=truncated,
            cancelled=cancelled,
            descendants_stopped=descendants_stopped,
            descendants_terminated=descendants_terminated,
            process_group_isolated=process_group_isolated,
        )


def environment_fingerprint_payload(environment: Mapping[str, str], extra_keys: Sequence[str] = ()) -> dict[str, str]:
    keys = sorted(set(DEFAULT_ENV_KEYS) | set(extra_keys))
    return {key: environment.get(key, "") for key in keys}


def environment_override_fingerprint(overrides: Mapping[str, str] | None) -> str:
    """Hash override values without exposing their contents in receipts."""
    payload = {
        str(key): sha256_text(str(value))
        for key, value in sorted((overrides or {}).items())
    }
    return sha256_text(canonical_json(payload))
