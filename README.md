# coding-agent-eval-harness

`coding-agent-eval-harness` runs deterministic task fixtures for coding-agent workflows.

Fixture files can be JSON or simple YAML. Each task runs commands in a temporary work directory, then scores expected exit codes, files, and stdout substrings.

## 0.1.1 Highlights

- Timed-out commands are now recorded as deterministic task failures with exit code 124.
- Fixtures can assert `stderr_contains` for tools that report diagnostics on stderr.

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
        "files": ["done.txt"]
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
