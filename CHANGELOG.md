# Changelog

All notable changes to `coding-agent-eval-harness` will be documented in this file.

The format is based on Keep a Changelog, and this project uses semantic versioning.

## [Unreleased]

- Added a safe 60-second default execution timeout for each task, with task-level values and a `--timeout` CLI override.
- Added distinct timeout reporting through `TaskResult.timed_out`, exit code `124`, JSON output, and text output.
- Terminate timed-out process groups on POSIX and Windows Job Objects when the platform permits it.
- Reject task working directories and expected file paths that leave the temporary fixture workspace.
- Added bounded source copying and captured output to reduce accidental resource exhaustion.

## [0.1.2] - 2026-07-06

- Updated GitHub Actions workflow dependencies to current major versions.
- Modernized package license metadata to avoid current Setuptools deprecation warnings.
- Added `expect.file_contains` scoring for deterministic file content assertions.
- Report missing files separately when content assertions cannot be evaluated.

## [0.1.1] - 2026-06-17

- Converted command timeouts into deterministic task results instead of harness crashes.
- Added `stderr_contains` expectations for fixture scoring.
- Fixed GitHub Actions workflow pins to supported action versions.

## [0.1.0] - 2026-06-03

- Initial open-source release with CLI, examples, tests, GitHub workflows, security policy, and contributor docs.
