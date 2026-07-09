# Security Review 2026-07

## Scope

This review covers fixture loading, task command execution, timeout handling, process cleanup, source copying, and
expectation scoring in `coding-agent-eval-harness` as of July 2026.

## Executive Summary

The harness now bounds each task with a positive finite timeout, reports timeouts separately from ordinary failures,
and terminates the timed-out process group where the operating system provides a safe containment primitive. Task
working directories and expectation paths are validated against the temporary fixture workspace before execution and
again before expectation reads.

This is a process runner, not a security sandbox. Fixtures execute arbitrary local commands and must be trusted. Für
untrusted code, use a separate container or VM with an independently enforced policy for filesystem, network, CPU,
memory, and credentials.

## Findings And Disposition

### SR-01: Unbounded task execution and orphaned descendants

- **Severity:** High for unattended or CI execution
- **Status:** Fixed
- **Evidence:** `src/coding_agent_eval_harness/harness.py:23-25,220-327` and
  `src/coding_agent_eval_harness/_execution.py:337-403`
- **Impact:** A fixture could run indefinitely, and a timed-out child could remain alive after the parent process was
  terminated.
- **Remediation:** Tasks default to 60 seconds, accept a positive task-level `timeout`, and can be overridden with
  `--timeout`. POSIX commands start a new session and are terminated with `os.killpg(..., SIGKILL)`. Windows commands
  are placed in a Job Object configured with kill-on-close and terminated as a unit when the API is available.
- **Residual risk:** A child that deliberately escapes the POSIX session, or a Windows environment that refuses Job
  Object creation, cannot be fully contained with the Python standard library alone. The runner falls back to killing
  the direct process and documents that fixtures are trusted inputs.

### SR-02: Working-directory and expectation path traversal

- **Severity:** High for fixtures that handle sensitive host files
- **Status:** Fixed
- **Evidence:** `src/coding_agent_eval_harness/_execution.py:86-125` and
  `src/coding_agent_eval_harness/harness.py:190-217,354-407`
- **Impact:** Relative parent traversal, absolute paths, or symlinks could make a command execute outside its task
  workspace or make scoring read a host file.
- **Remediation:** Paths must be relative, contain no parent component or control character, resolve below the task
  workspace, and pass the same check immediately before use. Missing expected files remain valid assertions, so
  validation does not require them to exist.
- **Residual risk:** A hostile process can race a path after validation. The harness reduces this risk by resolving at
  the point of use, but complete race-free protection requires OS-specific no-follow file APIs and a stronger sandbox.

### SR-03: Arbitrary command execution by design

- **Severity:** High when fixture provenance is untrusted
- **Status:** Accepted design risk
- **Evidence:** `src/coding_agent_eval_harness/_execution.py:337-356`
- **Impact:** A fixture command can access any resource available to the invoking user, including network services,
  credentials, and files outside the temporary workspace.
- **Remediation:** Commands use an argument vector with `shell=False`; the package does not claim to sandbox command
  behavior. `SECURITY.md` requires trusted fixtures, and callers should run untrusted evaluations in a dedicated
  container or VM with least privilege.
- **Residual risk:** The package cannot enforce container, network, credential, CPU, or memory policy itself.

### SR-04: Resource exhaustion through copying and captured output

- **Severity:** Medium
- **Status:** Mitigated
- **Evidence:** `src/coding_agent_eval_harness/_execution.py:16-20,38-83` and
  `src/coding_agent_eval_harness/harness.py:23-25,226-241`
- **Impact:** Very large source trees or command output could consume disk or memory and destabilize the host process.
- **Remediation:** Source copying is bounded to 64 MiB and 100,000 entries. stdout and stderr capture is bounded to
  1 MiB per task and explicitly marked when truncated.
- **Residual risk:** The OS still controls process CPU, memory, network, and filesystem usage. Use external resource
  limits for hostile workloads.

## Verification

The focused suite includes timeout, cumulative deadline, child-process-tree, CLI override, dynamic working-directory,
and path-boundary tests. The release validation commands for this review are:

```text
python -m unittest discover -s tests
python -m ruff check .
python -m bandit -r src
python -m pip_audit
python -m build --sdist --wheel
```
