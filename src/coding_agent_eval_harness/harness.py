from __future__ import annotations

import argparse
import json
import math
import tempfile
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from ._execution import (
    BoundedCapture,
    WorkspaceBoundaryError,
    copy_source,
    resolve_workspace_path,
    retain_workdir,
    run_command,
)
from ._version import __version__

DEFAULT_TASK_TIMEOUT_SECONDS = 60.0
MAX_COPY_BYTES = 64 * 1024 * 1024
MAX_OUTPUT_BYTES = 1024 * 1024


@dataclass(frozen=True)
class FixtureTask:
    name: str
    commands: list[dict[str, Any]]
    expect: dict[str, Any]
    timeout: float | str | int | None = None


@dataclass(frozen=True)
class Fixture:
    name: str
    tasks: list[FixtureTask]


@dataclass(frozen=True)
class TaskResult:
    name: str
    passed: bool
    score: int
    max_score: int
    exit_code: int
    stdout: str
    stderr: str
    failures: list[str]
    timed_out: bool = False


@dataclass(frozen=True)
class EvalResult:
    fixture: str
    passed: int
    failed: int
    score: int
    max_score: int
    tasks: list[TaskResult]


def _parse_scalar(value: str) -> Any:
    value = value.strip()
    if not value:
        return ""
    if value in {"[]", "{}"}:
        return [] if value == "[]" else {}
    if value.lower() in {"true", "false"}:
        return value.lower() == "true"
    if value.lstrip("-").isdigit():
        return int(value)
    if (value.startswith('"') and value.endswith('"')) or (value.startswith("'") and value.endswith("'")):
        return value[1:-1]
    if value.startswith("[") and value.endswith("]"):
        return [_parse_scalar(part.strip()) for part in value[1:-1].split(",") if part.strip()]
    return value


def _minimal_yaml_load(text: str) -> dict[str, Any]:
    # Purpose-built for simple fixture YAML: name plus a list of task mappings.
    root: dict[str, Any] = {}
    tasks: list[dict[str, Any]] = []
    current_task: dict[str, Any] | None = None
    current_command: dict[str, Any] | None = None
    in_commands = False
    in_expect = False
    for raw_line in text.splitlines():
        if not raw_line.strip() or raw_line.lstrip().startswith("#"):
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        line = raw_line.strip()
        if indent == 0 and line.startswith("name:"):
            root["name"] = _parse_scalar(line.split(":", 1)[1])
        elif indent == 0 and line == "tasks:":
            root["tasks"] = tasks
        elif indent == 2 and line.startswith("- "):
            current_task = {"commands": [], "expect": {}}
            tasks.append(current_task)
            in_commands = False
            in_expect = False
            rest = line[2:]
            if rest:
                key, value = rest.split(":", 1)
                current_task[key.strip()] = _parse_scalar(value)
        elif current_task is not None and indent == 4 and line.startswith("name:"):
            current_task["name"] = _parse_scalar(line.split(":", 1)[1])
        elif current_task is not None and indent == 4 and line.startswith("timeout:"):
            current_task["timeout"] = _parse_scalar(line.split(":", 1)[1])
        elif current_task is not None and indent == 4 and line == "commands:":
            in_commands = True
            in_expect = False
        elif current_task is not None and indent == 4 and line == "expect:":
            in_commands = False
            in_expect = True
        elif current_task is not None and in_commands and indent == 6 and line.startswith("- "):
            current_command = {}
            current_task["commands"].append(current_command)
            rest = line[2:]
            if rest and ":" in rest:
                key, value = rest.split(":", 1)
                current_command[key.strip()] = _parse_scalar(value)
        elif current_command is not None and in_commands and indent == 8 and ":" in line:
            key, value = line.split(":", 1)
            current_command[key.strip()] = _parse_scalar(value)
        elif current_task is not None and in_expect and indent == 6 and ":" in line:
            key, value = line.split(":", 1)
            current_task["expect"][key.strip()] = _parse_scalar(value)
    return root


def load_fixture(path: str | Path) -> Fixture:
    fixture_path = Path(path)
    text = fixture_path.read_text(encoding="utf-8")
    if fixture_path.suffix.lower() == ".json":
        data = json.loads(text)
    elif fixture_path.suffix.lower() in {".yaml", ".yml"}:
        data = _minimal_yaml_load(text)
    else:
        raise ValueError("Fixture must be .json, .yaml, or .yml")
    if not isinstance(data, dict):
        raise ValueError("Fixture root must be an object.")
    raw_tasks = data.get("tasks", [])
    if not isinstance(raw_tasks, list):
        raise ValueError("Fixture tasks must be a list.")
    tasks: list[FixtureTask] = []
    for index, item in enumerate(raw_tasks):
        if not isinstance(item, dict):
            raise ValueError(f"Fixture task {index + 1} must be an object.")
        raw_commands = item.get("commands", [])
        raw_expect = item.get("expect", {})
        if not isinstance(raw_commands, list):
            raise ValueError(f"Fixture task {index + 1} commands must be a list.")
        if not isinstance(raw_expect, dict):
            raise ValueError(f"Fixture task {index + 1} expect must be an object.")
        tasks.append(
            FixtureTask(
                name=str(item.get("name", f"task-{index + 1}")),
                commands=list(raw_commands),
                expect=dict(raw_expect),
                timeout=item.get("timeout"),
            )
        )
    return Fixture(name=str(data.get("name", fixture_path.stem)), tasks=tasks)


def _validate_timeout(value: Any, field: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{field} must be a positive finite number of seconds.")
    try:
        seconds = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field} must be a positive finite number of seconds.") from exc
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError(f"{field} must be a positive finite number of seconds.")
    return seconds


def _parse_timeout_argument(value: str) -> float:
    try:
        return _validate_timeout(value, "--timeout")
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _format_seconds(seconds: float) -> str:
    return f"{seconds:g}"


def _validate_task_paths(task: FixtureTask, workdir: Path) -> None:
    for index, command in enumerate(task.commands):
        if not isinstance(command, dict):
            raise ValueError(f"Task {task.name!r} command {index} must be an object.")
        cwd = command.get("cwd", ".")
        field = f"task {task.name!r} command {index} cwd"
        if not isinstance(cwd, str):
            raise WorkspaceBoundaryError(f"{field} must be a string path.")
        resolve_workspace_path(workdir, cwd, field)

    expect = task.expect
    expected_files = expect.get("files", [])
    if not isinstance(expected_files, list):
        raise ValueError(f"Task {task.name!r} expect.files must be a list.")
    for index, expected_file in enumerate(expected_files):
        field = f"task {task.name!r} expect.files[{index}]"
        if not isinstance(expected_file, str):
            raise WorkspaceBoundaryError(f"{field} must be a string path.")
        resolve_workspace_path(workdir, expected_file, field)

    file_contains = expect.get("file_contains", {})
    if not isinstance(file_contains, dict):
        raise ValueError(f"Task {task.name!r} expect.file_contains must be an object.")
    for relative_path in file_contains:
        field = f"task {task.name!r} expect.file_contains path"
        if not isinstance(relative_path, str):
            raise WorkspaceBoundaryError(f"{field} must be a string path.")
        resolve_workspace_path(workdir, relative_path, field)


def _run_task(
    task: FixtureTask,
    source: Path | None,
    keep_workdir: bool,
    timeout_override: float | None,
) -> TaskResult:
    with tempfile.TemporaryDirectory(prefix="coding-agent-eval-") as tmp:
        workdir = Path(tmp)
        copy_source(source, workdir, MAX_COPY_BYTES)
        _validate_task_paths(task, workdir)

        task_timeout = (
            timeout_override
            if timeout_override is not None
            else _validate_timeout(
                task.timeout if task.timeout is not None else DEFAULT_TASK_TIMEOUT_SECONDS,
                f"task {task.name!r} timeout",
            )
        )
        deadline = time.monotonic() + task_timeout
        stdout_capture = BoundedCapture(MAX_OUTPUT_BYTES, "stdout")
        stderr_capture = BoundedCapture(MAX_OUTPUT_BYTES, "stderr")
        status_messages: list[str] = []
        exit_code = 0
        timed_out = False
        timeout_description: str | None = None

        for index, command in enumerate(task.commands):
            if not isinstance(command, dict):
                exit_code = 2
                status_messages.append(f"Task {task.name!r} command {index} must be an object.")
                break
            args = command.get("args")
            if not isinstance(args, list) or not args:
                exit_code = 2
                status_messages.append("Command is missing non-empty args list.")
                break

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                exit_code = 124
                timed_out = True
                timeout_description = (
                    f"task exceeded {_format_seconds(task_timeout)} seconds"
                )
                status_messages.append(
                    f"Task timed out after {_format_seconds(task_timeout)} seconds."
                )
                break

            command_timeout = remaining
            has_command_timeout = command.get("timeout") is not None
            if has_command_timeout:
                command_timeout = min(
                    remaining,
                    _validate_timeout(command["timeout"], f"task {task.name!r} command {index} timeout"),
                )

            cwd_value = command.get("cwd", ".")
            if not isinstance(cwd_value, str):
                exit_code = 2
                status_messages.append(
                    f"Task {task.name!r} command {index} cwd must be a string path."
                )
                break
            try:
                cwd = resolve_workspace_path(
                    workdir,
                    cwd_value,
                    f"task {task.name!r} command {index} cwd",
                    must_exist=True,
                    must_be_directory=True,
                )
                outcome = run_command(
                    [str(arg) for arg in args],
                    cwd,
                    command_timeout,
                    stdout_capture,
                    stderr_capture,
                )
            except (WorkspaceBoundaryError, OSError) as exc:
                exit_code = 2
                status_messages.append(f"Command could not run: {exc}")
                break

            exit_code = outcome.return_code
            if outcome.timed_out:
                timed_out = True
                if has_command_timeout and command_timeout < remaining:
                    timeout_description = (
                        f"command exceeded {_format_seconds(command_timeout)} seconds"
                    )
                    status_messages.append(
                        f"Command timed out after {_format_seconds(command_timeout)} seconds."
                    )
                else:
                    timeout_description = (
                        f"task exceeded {_format_seconds(task_timeout)} seconds"
                    )
                    status_messages.append(
                        f"Task timed out after {_format_seconds(task_timeout)} seconds."
                    )
                break
            if exit_code != 0:
                break

        stdout = stdout_capture.text()
        stderr = stderr_capture.text()
        if status_messages:
            if stderr and not stderr.endswith("\n"):
                stderr += "\n"
            stderr += "\n".join(status_messages) + "\n"
        if keep_workdir:
            retain_workdir(workdir, task.name, MAX_COPY_BYTES)
        return _score_task(
            task,
            workdir,
            exit_code,
            stdout,
            stderr,
            timed_out=timed_out,
            timeout_seconds=task_timeout,
            timeout_description=timeout_description,
        )


def _score_task(
    task: FixtureTask,
    workdir: Path,
    exit_code: int,
    stdout: str,
    stderr: str,
    *,
    timed_out: bool = False,
    timeout_seconds: float = DEFAULT_TASK_TIMEOUT_SECONDS,
    timeout_description: str | None = None,
) -> TaskResult:
    failures: list[str] = []
    score = 0
    max_score = 0
    expect = task.expect
    if timed_out:
        description = timeout_description or f"task exceeded {_format_seconds(timeout_seconds)} seconds"
        failures.append(f"TIMEOUT: {description}.")
    if "exit_code" in expect:
        max_score += 1
        if exit_code == int(expect["exit_code"]):
            score += 1
        else:
            failures.append(f"Expected exit code {expect['exit_code']}, got {exit_code}.")
    for expected_file in expect.get("files", []):
        max_score += 1
        try:
            expected_path = resolve_workspace_path(
                workdir,
                expected_file,
                f"task {task.name!r} expected file",
            )
        except WorkspaceBoundaryError as exc:
            failures.append(f"Rejected expected file {expected_file!r}: {exc}")
            continue
        if expected_path.exists():
            score += 1
        else:
            failures.append(f"Missing expected file: {expected_file}")
    for substring in expect.get("stdout_contains", []):
        max_score += 1
        if str(substring) in stdout:
            score += 1
        else:
            failures.append(f"stdout did not contain: {substring}")
    for substring in expect.get("stderr_contains", []):
        max_score += 1
        if str(substring) in stderr:
            score += 1
        else:
            failures.append(f"stderr did not contain: {substring}")
    file_contains = expect.get("file_contains", {})
    if isinstance(file_contains, dict):
        for relative_path, substrings in file_contains.items():
            checks = substrings if isinstance(substrings, list) else [substrings]
            for substring in checks:
                max_score += 1
                try:
                    file_path = resolve_workspace_path(
                        workdir,
                        relative_path,
                        f"task {task.name!r} file content expectation",
                        must_exist=True,
                    )
                except FileNotFoundError:
                    failures.append(f"Missing file for content assertion: {relative_path}")
                    continue
                except (NotADirectoryError, WorkspaceBoundaryError) as exc:
                    failures.append(f"Rejected file content expectation {relative_path!r}: {exc}")
                    continue
                if not file_path.is_file():
                    failures.append(f"Missing file for content assertion: {relative_path}")
                    continue
                content = file_path.read_text(encoding="utf-8", errors="replace")
                if str(substring) in content:
                    score += 1
                else:
                    failures.append(f"{relative_path} did not contain: {substring}")
    passed = not failures
    return TaskResult(
        task.name,
        passed,
        score,
        max_score,
        exit_code,
        stdout,
        stderr,
        failures,
        timed_out=timed_out,
    )


def run_fixture(
    path: str | Path,
    source: str | Path | None = None,
    keep_workdir: bool = False,
    timeout: float | None = None,
) -> EvalResult:
    fixture = load_fixture(path)
    source_path = Path(source) if source else None
    timeout_override = _validate_timeout(timeout, "timeout") if timeout is not None else None
    task_results = [
        _run_task(task, source_path, keep_workdir, timeout_override) for task in fixture.tasks
    ]
    passed = sum(1 for task in task_results if task.passed)
    failed = len(task_results) - passed
    score = sum(task.score for task in task_results)
    max_score = sum(task.max_score for task in task_results)
    return EvalResult(fixture.name, passed, failed, score, max_score, task_results)


def _format_text(result: EvalResult) -> str:
    lines = [
        "Coding Agent Eval Harness",
        f"Fixture: {result.fixture}",
        f"Passed: {result.passed}",
        f"Failed: {result.failed}",
        f"Score: {result.score}/{result.max_score}",
        "",
    ]
    for task in result.tasks:
        mark = "TIMEOUT" if task.timed_out else "PASS" if task.passed else "FAIL"
        lines.append(f"- {mark}: {task.name} ({task.score}/{task.max_score})")
        for failure in task.failures:
            lines.append(f"  - {failure}")
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run deterministic coding-agent evaluation fixtures.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("fixture", help="Path to a JSON/YAML fixture.")
    parser.add_argument("--source", help="Optional source directory copied into each task workdir.")
    parser.add_argument("--json", action="store_true", help="Emit JSON summary.")
    parser.add_argument("--keep-workdir", action="store_true", help="Copy each temp workdir into the current directory.")
    parser.add_argument(
        "--timeout",
        "--task-timeout",
        dest="timeout",
        type=_parse_timeout_argument,
        metavar="SECONDS",
        help=(
            "Maximum execution time for each task; overrides task fixture values "
            f"(default: {DEFAULT_TASK_TIMEOUT_SECONDS:g} seconds)."
        ),
    )
    args = parser.parse_args(argv)

    result = run_fixture(
        args.fixture,
        args.source,
        args.keep_workdir,
        timeout=args.timeout,
    )
    if args.json:
        print(json.dumps(asdict(result), indent=2, sort_keys=True))
    else:
        print(_format_text(result), end="")
    return 0 if result.failed == 0 else 1
