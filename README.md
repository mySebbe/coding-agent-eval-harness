# coding-agent-eval-harness

`coding-agent-eval-harness` runs deterministic task fixtures for coding-agent workflows.

Fixture files can be JSON or simple YAML. Each task runs commands in a temporary work directory, then scores expected exit codes, files, and stdout substrings.

## 0.1.2 Highlights

- Fixtures can now assert file contents with `expect.file_contains`.
- A single expected file may require one or many substrings, making generated reports and code edits easier to verify.

## Execution Safety

Each task has a finite execution budget. The default is 60 seconds per task, including all of its commands. Set a
fixture-specific task budget with `timeout`, or override every task from the CLI with `--timeout`:

```json
{
  "name": "bounded task",
  "timeout": 30,
  "commands": [
    {"args": ["python", "-c", "print('ready')"]}
  ],
  "expect": {"exit_code": 0}
}
```

```bash
coding-agent-eval-harness fixture.json --timeout 10
```

The CLI value takes precedence over a task's fixture value. A command may still set its own shorter `timeout` as a
legacy per-command cap. Timed-out tasks use exit code `124`, set `timed_out` in JSON output, and are labelled
`TIMEOUT` in text output. Commands run without a shell in an isolated process group on POSIX or a Windows Job Object
when available.

Task `cwd` values and all paths under `expect.files` and `expect.file_contains` must remain relative to that task's
temporary workspace. Absolute paths, parent traversal, and symlinks resolving outside the workspace are rejected.

## JSON Fixture Example

```json
{
  "name": "demo",
  "tasks": [
    {
      "name": "write file",
      "commands": [
        {"args": ["python", "-c", "from pathlib import Path; Path('done.txt').write_text('ok')"]}
      ],
      "expect": {
        "exit_code": 0,
        "files": ["done.txt"],
        "file_contains": {"done.txt": "ok"}
      }
    }
  ]
}
```

## Usage

```bash
python -m coding_agent_eval_harness fixture.json
python -m coding_agent_eval_harness fixture.yaml --json
python -m coding_agent_eval_harness fixture.json --source ./starter-repo
```

Installed script:

```bash
coding-agent-eval-harness fixture.json --json
```

## Development

```bash
python -m unittest discover -s tests
```

No network calls are required by the test suite.
