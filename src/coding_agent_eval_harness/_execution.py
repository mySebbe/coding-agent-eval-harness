from __future__ import annotations

import ctypes
import os
import re
import shutil
import signal
import subprocess  # nosec B404 - launching commands is this package's explicit purpose.
import threading
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import BinaryIO

MAX_COPY_ENTRIES = 100_000
_COPY_CHUNK_BYTES = 64 * 1024
_OUTPUT_CHUNK_BYTES = 64 * 1024
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000


class WorkspaceBoundaryError(ValueError):
    """Raised when a harness-managed path leaves its permitted root."""


class CopyLimitError(ValueError):
    """Raised when a source or retained workdir exceeds its copy budget."""


@dataclass(frozen=True)
class CommandOutcome:
    return_code: int
    timed_out: bool
    duration_seconds: float


class BoundedCapture:
    def __init__(self, limit: int, stream_name: str) -> None:
        self._limit = limit
        self._stream_name = stream_name
        self._buffer = bytearray()
        self._lock = threading.Lock()
        self.truncated = False

    def append(self, chunk: bytes) -> None:
        with self._lock:
            remaining = self._limit - len(self._buffer)
            if remaining > 0:
                self._buffer.extend(chunk[:remaining])
            if len(chunk) > remaining:
                self.truncated = True

    def text(self) -> str:
        with self._lock:
            captured = bytes(self._buffer)
            truncated = self.truncated
        text = captured.decode("utf-8", errors="replace")
        if truncated:
            marker = f"\n[{self._stream_name} truncated after {self._limit} bytes]\n"
            return text + marker
        return text


@dataclass
class _CopyBudget:
    byte_limit: int
    bytes_used: int = 0
    entries_used: int = 0

    def consume_entry(self, source: Path) -> None:
        self.entries_used += 1
        if self.entries_used > MAX_COPY_ENTRIES:
            raise CopyLimitError(
                f"Copy contains more than {MAX_COPY_ENTRIES} filesystem entries: {source}"
            )

    def consume_bytes(self, count: int, source: Path) -> None:
        self.bytes_used += count
        if self.bytes_used > self.byte_limit:
            raise CopyLimitError(
                f"Copy exceeds the {self.byte_limit}-byte limit while reading: {source}"
            )


def _has_parent_reference(value: str) -> bool:
    return ".." in PurePosixPath(value.replace("\\", "/")).parts or ".." in PureWindowsPath(
        value
    ).parts


def validate_relative_path(value: str, field: str) -> str:
    if not value:
        raise WorkspaceBoundaryError(f"{field} must not be empty.")
    if "\x00" in value or any(ord(character) < 32 for character in value):
        raise WorkspaceBoundaryError(f"{field} contains a control character.")
    windows_path = PureWindowsPath(value)
    posix_path = PurePosixPath(value)
    if windows_path.is_absolute() or windows_path.drive or posix_path.is_absolute():
        raise WorkspaceBoundaryError(f"{field} must be relative to the task workspace: {value!r}")
    if _has_parent_reference(value):
        raise WorkspaceBoundaryError(f"{field} must not contain '..': {value!r}")
    return value


def resolve_workspace_path(
    root: Path,
    value: str,
    field: str,
    *,
    must_exist: bool = False,
    must_be_directory: bool = False,
) -> Path:
    validate_relative_path(value, field)
    resolved_root = root.resolve(strict=True)
    candidate = (resolved_root / value).resolve(strict=False)
    if not candidate.is_relative_to(resolved_root):
        raise WorkspaceBoundaryError(
            f"{field} resolves outside the task workspace: {value!r}"
        )
    if must_exist and not candidate.exists():
        raise FileNotFoundError(f"{field} does not exist: {value!r}")
    if must_be_directory and not candidate.is_dir():
        raise NotADirectoryError(f"{field} is not a directory: {value!r}")
    return candidate


def _copy_regular_file(source: Path, destination: Path, budget: _CopyBudget) -> None:
    with source.open("rb") as source_file, destination.open("xb") as destination_file:
        while chunk := source_file.read(_COPY_CHUNK_BYTES):
            budget.consume_bytes(len(chunk), source)
            destination_file.write(chunk)
    shutil.copystat(source, destination, follow_symlinks=False)


def _copy_symlink(
    source: Path,
    destination: Path,
    source_root: Path,
    destination_root: Path,
) -> None:
    try:
        resolved_target = source.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise WorkspaceBoundaryError(f"Copy contains an invalid symlink: {source}") from exc
    if not resolved_target.is_relative_to(source_root):
        raise WorkspaceBoundaryError(f"Copy symlink resolves outside its source root: {source}")
    relative_target = resolved_target.relative_to(source_root)
    destination_target = destination_root / relative_target
    rewritten_target = os.path.relpath(destination_target, destination.parent)
    destination.symlink_to(rewritten_target, target_is_directory=resolved_target.is_dir())


def _copy_tree_contents(
    source_root: Path,
    destination_root: Path,
    budget: _CopyBudget,
) -> None:
    def copy_directory(source_directory: Path, destination_directory: Path) -> None:
        with os.scandir(source_directory) as entries:
            for entry in entries:
                source = Path(entry.path)
                destination = destination_directory / entry.name
                budget.consume_entry(source)
                try:
                    resolved = source.resolve(strict=True)
                except (OSError, RuntimeError) as exc:
                    raise WorkspaceBoundaryError(f"Copy contains an invalid path: {source}") from exc
                if not resolved.is_relative_to(source_root):
                    raise WorkspaceBoundaryError(f"Copy path resolves outside its source root: {source}")
                is_junction = bool(getattr(source, "is_junction", lambda: False)())
                if entry.is_symlink():
                    _copy_symlink(source, destination, source_root, destination_root)
                elif is_junction:
                    raise WorkspaceBoundaryError(f"Copy contains an unsupported junction: {source}")
                elif entry.is_dir(follow_symlinks=False):
                    destination.mkdir()
                    copy_directory(source, destination)
                    shutil.copystat(source, destination, follow_symlinks=False)
                elif entry.is_file(follow_symlinks=False):
                    _copy_regular_file(source, destination, budget)
                else:
                    raise WorkspaceBoundaryError(f"Copy contains a special filesystem entry: {source}")

    copy_directory(source_root, destination_root)


def copy_source(source: Path | None, destination: Path, max_copy_bytes: int) -> None:
    if source is None:
        return
    try:
        resolved_source = source.resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise FileNotFoundError(source) from exc
    budget = _CopyBudget(max_copy_bytes)
    if resolved_source.is_dir():
        _copy_tree_contents(resolved_source, destination, budget)
    elif resolved_source.is_file():
        budget.consume_entry(resolved_source)
        _copy_regular_file(resolved_source, destination / resolved_source.name, budget)
    else:
        raise WorkspaceBoundaryError(f"Source is not a regular file or directory: {source}")


def _safe_task_slug(task_name: str) -> str:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", task_name).strip(".-_")[:64]
    return slug or "task"


def retain_workdir(workdir: Path, task_name: str, max_copy_bytes: int) -> Path:
    output_root = Path.cwd().resolve(strict=True)
    base_name = f"{_safe_task_slug(task_name)}-workdir"
    candidate = output_root / base_name
    suffix = 1
    while True:
        try:
            candidate.mkdir()
            break
        except FileExistsError:
            suffix += 1
            candidate = output_root / f"{base_name}-{suffix}"
    try:
        _copy_tree_contents(workdir.resolve(strict=True), candidate, _CopyBudget(max_copy_bytes))
    except Exception:
        shutil.rmtree(candidate)
        raise
    return candidate


def _drain_stream(stream: BinaryIO, capture: BoundedCapture) -> None:
    try:
        while chunk := stream.read(_OUTPUT_CHUNK_BYTES):
            capture.append(chunk)
    except (OSError, ValueError):
        return


def _create_windows_kill_job(process: subprocess.Popen[bytes]) -> int | None:
    if os.name != "nt":
        return None
    from ctypes import wintypes

    class IoCounters(ctypes.Structure):
        _fields_ = [
            ("ReadOperationCount", ctypes.c_ulonglong),
            ("WriteOperationCount", ctypes.c_ulonglong),
            ("OtherOperationCount", ctypes.c_ulonglong),
            ("ReadTransferCount", ctypes.c_ulonglong),
            ("WriteTransferCount", ctypes.c_ulonglong),
            ("OtherTransferCount", ctypes.c_ulonglong),
        ]

    class BasicLimitInformation(ctypes.Structure):
        _fields_ = [
            ("PerProcessUserTimeLimit", ctypes.c_longlong),
            ("PerJobUserTimeLimit", ctypes.c_longlong),
            ("LimitFlags", wintypes.DWORD),
            ("MinimumWorkingSetSize", ctypes.c_size_t),
            ("MaximumWorkingSetSize", ctypes.c_size_t),
            ("ActiveProcessLimit", wintypes.DWORD),
            ("Affinity", ctypes.c_size_t),
            ("PriorityClass", wintypes.DWORD),
            ("SchedulingClass", wintypes.DWORD),
        ]

    class ExtendedLimitInformation(ctypes.Structure):
        _fields_ = [
            ("BasicLimitInformation", BasicLimitInformation),
            ("IoInfo", IoCounters),
            ("ProcessMemoryLimit", ctypes.c_size_t),
            ("JobMemoryLimit", ctypes.c_size_t),
            ("PeakProcessMemoryUsed", ctypes.c_size_t),
            ("PeakJobMemoryUsed", ctypes.c_size_t),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel32.CreateJobObjectW.restype = wintypes.HANDLE
    kernel32.SetInformationJobObject.argtypes = [
        wintypes.HANDLE,
        ctypes.c_int,
        ctypes.c_void_p,
        wintypes.DWORD,
    ]
    kernel32.SetInformationJobObject.restype = wintypes.BOOL
    kernel32.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel32.AssignProcessToJobObject.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    job = kernel32.CreateJobObjectW(None, None)
    if not job:
        return None
    limits = ExtendedLimitInformation()
    limits.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    configured = kernel32.SetInformationJobObject(
        job,
        _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
        ctypes.byref(limits),
        ctypes.sizeof(limits),
    )
    process_handle = wintypes.HANDLE(int(process._handle))  # type: ignore[attr-defined]
    if not configured or not kernel32.AssignProcessToJobObject(job, process_handle):
        kernel32.CloseHandle(job)
        return None
    return int(job)


def _terminate_process_tree(process: subprocess.Popen[bytes], windows_job: int | None) -> None:
    if os.name == "nt" and windows_job is not None:
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        kernel32.TerminateJobObject.restype = wintypes.BOOL
        kernel32.TerminateJobObject(wintypes.HANDLE(windows_job), 1)
    elif os.name == "posix":
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except (PermissionError, ProcessLookupError):
            pass
    if process.poll() is None:
        try:
            process.kill()
        except ProcessLookupError:
            pass


def _close_windows_job(windows_job: int | None) -> None:
    if os.name != "nt" or windows_job is None:
        return
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    kernel32.CloseHandle(wintypes.HANDLE(windows_job))


def run_command(
    args: list[str],
    cwd: Path,
    timeout: float,
    stdout_capture: BoundedCapture,
    stderr_capture: BoundedCapture,
) -> CommandOutcome:
    started = time.monotonic()
    creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) if os.name == "nt" else 0
    process = subprocess.Popen(  # nosec B603 - validated argv is intentionally executed without a shell.
        args,
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        shell=False,
        close_fds=True,
        start_new_session=os.name == "posix",
        creationflags=creationflags,
    )
    windows_job = _create_windows_kill_job(process)
    stdout_stream = process.stdout
    stderr_stream = process.stderr
    if stdout_stream is None or stderr_stream is None:
        _terminate_process_tree(process, windows_job)
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        _close_windows_job(windows_job)
        raise RuntimeError("Command output pipes were not created.")
    readers = [
        threading.Thread(
            target=_drain_stream,
            args=(stdout_stream, stdout_capture),
            name=f"eval-stdout-{process.pid}",
            daemon=True,
        ),
        threading.Thread(
            target=_drain_stream,
            args=(stderr_stream, stderr_capture),
            name=f"eval-stderr-{process.pid}",
            daemon=True,
        ),
    ]
    for reader in readers:
        reader.start()

    timed_out = False
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
    finally:
        # The process group/job is isolated at creation time, so a timeout can
        # terminate descendants without signalling the harness itself.
        if timed_out or process.poll() is None:
            _terminate_process_tree(process, windows_job)
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            process.wait()
        _close_windows_job(windows_job)

    for reader in readers:
        reader.join(timeout=2)
    for stream in (stdout_stream, stderr_stream):
        if not stream.closed:
            stream.close()
    for reader in readers:
        reader.join(timeout=0.2)

    return CommandOutcome(
        return_code=124 if timed_out else int(process.returncode),
        timed_out=timed_out,
        duration_seconds=time.monotonic() - started,
    )
