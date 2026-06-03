"""Deterministic coding-agent task fixture runner."""

from .harness import EvalResult, Fixture, TaskResult, load_fixture, run_fixture

__all__ = ["__version__", "EvalResult", "Fixture", "TaskResult", "load_fixture", "run_fixture"]
from ._version import __version__
