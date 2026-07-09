import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from coding_agent_eval_harness.harness import (
    DEFAULT_TASK_TIMEOUT_SECONDS,
    WorkspaceBoundaryError,
    load_fixture,
    run_fixture,
)


class EvalHarnessTest(unittest.TestCase):
    def test_load_fixture_accepts_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixture = Path(tmp) / "fixture.json"
            fixture.write_text(
                json.dumps(
                    {
                        "name": "demo",
                        "tasks": [
                            {
                                "name": "writes file",
                                "commands": [
                                    {
                                        "args": [
                                            sys.executable,
                                            "-c",
                                            "from pathlib import Path; Path('done.txt').write_text('ok')",
                                        ]
                                    }
                                ],
                                "expect": {"files": ["done.txt"], "exit_code": 0},
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            loaded = load_fixture(fixture)

        self.assertEqual(loaded.name, "demo")
        self.assertEqual(loaded.tasks[0].name, "writes file")

    def test_load_fixture_accepts_simple_yaml(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixture = Path(tmp) / "fixture.yaml"
            fixture.write_text(
                """
name: yaml-demo
tasks:
  - name: ok
    commands:
      - args: ["python", "-c", "print('ready')"]
    expect:
      exit_code: 0
      stdout_contains: ["ready"]
""".strip(),
                encoding="utf-8",
            )

            loaded = load_fixture(fixture)

        self.assertEqual(loaded.name, "yaml-demo")
        self.assertEqual(loaded.tasks[0].expect["stdout_contains"], ["ready"])

    def test_run_fixture_scores_expected_files_exit_code_and_stdout(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixture = Path(tmp) / "fixture.json"
            fixture.write_text(
                json.dumps(
                    {
                        "name": "demo",
                        "tasks": [
                            {
                                "name": "good",
                                "commands": [
                                    {
                                        "args": [
                                            sys.executable,
                                            "-c",
                                            "from pathlib import Path; Path('done.txt').write_text('ok'); print('success')",
                                        ]
                                    }
                                ],
                                "expect": {
                                    "files": ["done.txt"],
                                    "exit_code": 0,
                                    "stdout_contains": ["success"],
                                },
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            result = run_fixture(fixture)

        self.assertEqual(result.passed, 1)
        self.assertEqual(result.failed, 0)
        self.assertEqual(result.tasks[0].score, 3)
        self.assertTrue(result.tasks[0].passed)

    def test_run_fixture_reports_failures_without_network(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixture = Path(tmp) / "fixture.json"
            fixture.write_text(
                json.dumps(
                    {
                        "name": "demo",
                        "tasks": [
                            {
                                "name": "bad",
                                "commands": [{"args": [sys.executable, "-c", "print('no file')"]}],
                                "expect": {"files": ["missing.txt"], "exit_code": 0},
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            result = run_fixture(fixture)

        self.assertEqual(result.passed, 0)
        self.assertEqual(result.failed, 1)
        self.assertIn("missing.txt", " ".join(result.tasks[0].failures))

    def test_run_fixture_scores_stderr_contains(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixture = Path(tmp) / "fixture.json"
            fixture.write_text(
                json.dumps(
                    {
                        "name": "demo",
                        "tasks": [
                            {
                                "name": "stderr",
                                "commands": [
                                    {
                                        "args": [
                                            sys.executable,
                                            "-c",
                                            "import sys; print('warn', file=sys.stderr)",
                                        ]
                                    }
                                ],
                                "expect": {"exit_code": 0, "stderr_contains": ["warn"]},
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            result = run_fixture(fixture)

        self.assertEqual(result.passed, 1)
        self.assertEqual(result.tasks[0].score, 2)

    def test_run_fixture_scores_file_contains_assertions(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixture = Path(tmp) / "fixture.json"
            fixture.write_text(
                json.dumps(
                    {
                        "name": "demo",
                        "tasks": [
                            {
                                "name": "writes expected content",
                                "commands": [
                                    {
                                        "args": [
                                            sys.executable,
                                            "-c",
                                            "from pathlib import Path; Path('report.md').write_text('# Result\\nstatus: ok\\n')",
                                        ]
                                    }
                                ],
                                "expect": {"file_contains": {"report.md": ["# Result", "status: ok"]}},
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            result = run_fixture(fixture)

        self.assertEqual(result.passed, 1)
        self.assertEqual(result.tasks[0].score, 2)

    def test_run_fixture_reports_missing_file_for_content_assertions(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixture = Path(tmp) / "fixture.json"
            fixture.write_text(
                json.dumps(
                    {
                        "name": "demo",
                        "tasks": [
                            {
                                "name": "missing content",
                                "commands": [{"args": [sys.executable, "-c", "print('ready')"]}],
                                "expect": {"file_contains": {"report.md": "status: ok"}},
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            result = run_fixture(fixture)

        self.assertEqual(result.failed, 1)
        self.assertIn("Missing file for content assertion", result.tasks[0].failures[0])

    def test_run_fixture_reports_timeout_as_task_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixture = Path(tmp) / "fixture.json"
            fixture.write_text(
                json.dumps(
                    {
                        "name": "demo",
                        "tasks": [
                            {
                                "name": "timeout",
                                "commands": [
                                    {
                                        "args": [sys.executable, "-c", "import time; time.sleep(2)"],
                                        "timeout": 0.1,
                                    }
                                ],
                                "expect": {"exit_code": 0},
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            result = run_fixture(fixture)

        self.assertEqual(result.failed, 1)
        self.assertEqual(result.tasks[0].exit_code, 124)
        self.assertTrue(result.tasks[0].timed_out)
        self.assertTrue(result.tasks[0].failures[0].startswith("TIMEOUT:"))
        self.assertIn("timed out", result.tasks[0].stderr)

    def test_task_timeout_is_cumulative_across_commands(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixture = Path(tmp) / "fixture.json"
            fixture.write_text(
                json.dumps(
                    {
                        "name": "demo",
                        "tasks": [
                            {
                                "name": "cumulative timeout",
                                "timeout": 0.2,
                                "commands": [
                                    {
                                        "args": [
                                            sys.executable,
                                            "-c",
                                            "import time; time.sleep(0.08)",
                                        ]
                                    },
                                    {
                                        "args": [
                                            sys.executable,
                                            "-c",
                                            "import time; time.sleep(2)",
                                        ]
                                    },
                                ],
                                "expect": {"exit_code": 0},
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            result = run_fixture(fixture)

        self.assertEqual(result.failed, 1)
        self.assertTrue(result.tasks[0].timed_out)
        self.assertEqual(result.tasks[0].exit_code, 124)

    def test_timeout_terminates_child_process_tree(self):
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "orphan-marker.txt"
            child_code = (
                "from pathlib import Path; import time; time.sleep(0.6); "
                f"Path({str(marker)!r}).write_text('orphan', encoding='utf-8')"
            )
            parent_code = (
                "import subprocess, sys, time\n"
                f"subprocess.Popen([sys.executable, '-c', {child_code!r}])\n"
                "time.sleep(5)\n"
            )
            fixture = Path(tmp) / "fixture.json"
            fixture.write_text(
                json.dumps(
                    {
                        "name": "process-tree",
                        "tasks": [
                            {
                                "name": "tree timeout",
                                "timeout": 0.15,
                                "commands": [{"args": [sys.executable, "-c", parent_code]}],
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            result = run_fixture(fixture)
            time.sleep(0.8)

        self.assertTrue(result.tasks[0].timed_out)
        self.assertFalse(marker.exists())

    def test_default_task_timeout_is_positive(self):
        self.assertGreater(DEFAULT_TASK_TIMEOUT_SECONDS, 0)

    def test_cli_timeout_override_is_reported_in_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixture = Path(tmp) / "fixture.json"
            fixture.write_text(
                json.dumps(
                    {
                        "name": "demo",
                        "tasks": [
                            {
                                "name": "cli timeout",
                                "timeout": 5,
                                "commands": [
                                    {
                                        "args": [
                                            sys.executable,
                                            "-c",
                                            "import time; time.sleep(2)",
                                        ]
                                    }
                                ],
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            env = os.environ.copy()
            env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
            result = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "coding_agent_eval_harness",
                    str(fixture),
                    "--timeout",
                    "0.1",
                    "--json",
                ],
                check=False,
                text=True,
                capture_output=True,
                env=env,
            )

        parsed = json.loads(result.stdout)
        self.assertEqual(result.returncode, 1)
        self.assertTrue(parsed["tasks"][0]["timed_out"])
        self.assertTrue(parsed["tasks"][0]["failures"][0].startswith("TIMEOUT:"))

    def test_working_directory_created_by_prior_command_is_allowed(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixture = Path(tmp) / "fixture.json"
            fixture.write_text(
                json.dumps(
                    {
                        "name": "dynamic-cwd",
                        "tasks": [
                            {
                                "name": "create cwd",
                                "commands": [
                                    {
                                        "args": [
                                            sys.executable,
                                            "-c",
                                            "from pathlib import Path; Path('nested').mkdir()",
                                        ]
                                    },
                                    {
                                        "cwd": "nested",
                                        "args": [
                                            sys.executable,
                                            "-c",
                                            "from pathlib import Path; Path('done.txt').write_text('ok')",
                                        ],
                                    },
                                ],
                                "expect": {"files": ["nested/done.txt"]},
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            result = run_fixture(fixture)

        self.assertEqual(result.passed, 1)

    def test_rejects_command_working_directory_outside_workspace(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixture = Path(tmp) / "fixture.json"
            fixture.write_text(
                json.dumps(
                    {
                        "name": "unsafe-cwd",
                        "tasks": [
                            {
                                "name": "escape",
                                "commands": [
                                    {
                                        "cwd": str(Path(tmp).parent),
                                        "args": [sys.executable, "-c", "print('must not run')"],
                                    }
                                ],
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            with self.assertRaises(WorkspaceBoundaryError):
                run_fixture(fixture)

    def test_rejects_expectation_path_outside_workspace(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixture = Path(tmp) / "fixture.json"
            fixture.write_text(
                json.dumps(
                    {
                        "name": "unsafe-expectation",
                        "tasks": [
                            {
                                "name": "escape",
                                "commands": [{"args": [sys.executable, "-c", "print('ok')"]}],
                                "expect": {"files": ["..\\outside.txt"]},
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            with self.assertRaises(WorkspaceBoundaryError):
                run_fixture(fixture)

    def test_cli_outputs_json_summary(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixture = Path(tmp) / "fixture.json"
            fixture.write_text(
                json.dumps(
                    {
                        "name": "demo",
                        "tasks": [
                            {
                                "name": "ok",
                                "commands": [{"args": [sys.executable, "-c", "print('ready')"]}],
                                "expect": {"exit_code": 0, "stdout_contains": ["ready"]},
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            env = os.environ.copy()
            env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1] / "src")
            result = subprocess.run(
                [sys.executable, "-m", "coding_agent_eval_harness", str(fixture), "--json"],
                check=True,
                text=True,
                capture_output=True,
                env=env,
            )

        parsed = json.loads(result.stdout)
        self.assertEqual(parsed["passed"], 1)
        self.assertEqual(parsed["failed"], 0)


if __name__ == "__main__":
    unittest.main()
