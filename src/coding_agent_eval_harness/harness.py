from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from ._version import __version__


@dataclass(frozen=True)
class FixtureTask:
    name: str
    commands: list[dict[str, Any]]
    expect: dict[str, Any]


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
    tasks = [
        FixtureTask(
            name=str(item.get("name", f"task-{index + 1}")),
            commands=list(item.get("commands", [])),
            expect=dict(item.get("expect", {})),
        )
        for index, item in enumerate(data.get("tasks", []))
    ]
    return Fixture(name=str(data.get("name", fixture_path.stem)), tasks=tasks)


def _copy_source(source: Path | None, destination: Path) -> None:
    if source is None:
        return
    source = source.resolve()
    if not source.exists():
        raise FileNotFoundError(source)
    if source.is_dir():
        for item in source.iterdir():
            target = destination / item.name
            if item.is_dir():
                shutil.copytree(item, target)
            else:
                shutil.copy2(item, target)
    else:
        shutil.copy2(source, destination / source.name)


def _run_task(task: FixtureTask, source: Path | None, keep_workdir: bool) -> TaskResult:
    with tempfile.TemporaryDirectory(prefix="coding-agent-eval-") as tmp:
        workdir = Path(tmp)
        _copy_source(source, workdir)
        stdout_parts: list[str] = []
        stderr_parts: list[str] = []
        exit_code = 0
        for command in task.commands:
            args = command.get("args")
            if not isinstance(args, list) or not args:
                exit_code = 2
                stderr_parts.append("Command is missing non-empty args list.")
                break
            timeout = int(command.get("timeout", 30))
            try:
                completed = subprocess.run(
                    [str(arg) for arg in args],
                    cwd=workdir / str(command.get("cwd", ".")),
                    text=True,
                    capture_output=True,
                    timeout=timeout,
                )
                stdout_parts.append(completed.stdout)
                stderr_parts.append(completed.stderr)
                exit_code = completed.returncode
                if completed.returncode != 0:
                    break
            except subprocess.TimeoutExpired as exc:
                exit_code = 124
                stdout_parts.append(_coerce_output(exc.stdout))
                stderr_parts.append(_coerce_output(exc.stderr))
                stderr_parts.append(f"Command timed out after {timeout} seconds.")
                break
        if keep_workdir:
            saved = Path.cwd() / f"{task.name.replace(' ', '-')}-workdir"
            if saved.exists():
                shutil.rmtree(saved)
            shutil.copytree(workdir, saved)
        return _score_task(task, workdir, exit_code, "".join(stdout_parts), "".join(stderr_parts))


def _coerce_output(value: str | bytes | None) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return value


def _score_task(task: FixtureTask, workdir: Path, exit_code: int, stdout: str, stderr: str) -> TaskResult:
    failures: list[str] = []
    score = 0
    max_score = 0
    expect = task.expect
    if "exit_code" in expect:
        max_score += 1
        if exit_code == int(expect["exit_code"]):
            score += 1
        else:
            failures.append(f"Expected exit code {expect['exit_code']}, got {exit_code}.")
    for expected_file in expect.get("files", []):
        max_score += 1
        if (workdir / expected_file).exists():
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
            file_path = workdir / str(relative_path)
            for substring in checks:
                max_score += 1
                if not file_path.is_file():
                    failures.append(f"Missing file for content assertion: {relative_path}")
                    continue
                content = file_path.read_text(encoding="utf-8", errors="replace")
                if str(substring) in content:
                    score += 1
                else:
                    failures.append(f"{relative_path} did not contain: {substring}")
    passed = not failures
    return TaskResult(task.name, passed, score, max_score, exit_code, stdout, stderr, failures)


def run_fixture(path: str | Path, source: str | Path | None = None, keep_workdir: bool = False) -> EvalResult:
    fixture = load_fixture(path)
    source_path = Path(source) if source else None
    task_results = [_run_task(task, source_path, keep_workdir) for task in fixture.tasks]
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
        mark = "PASS" if task.passed else "FAIL"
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
    args = parser.parse_args(argv)

    result = run_fixture(args.fixture, args.source, args.keep_workdir)
    if args.json:
        print(json.dumps(asdict(result), indent=2, sort_keys=True))
    else:
        print(_format_text(result), end="")
    return 0 if result.failed == 0 else 1
