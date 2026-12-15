"""CLI exit code mapping and guarded execution helper."""

from __future__ import annotations

import signal
from collections.abc import Callable, Generator
from contextlib import contextmanager
from typing import Final

from planner.kernel.error_codes import ErrorCategory
from planner.kernel.errors import PlannerError

__all__ = [
    "EXIT_OK",
    "EXIT_TERMINATED",
    "EXIT_USAGE",
    "Terminated",
    "exit_code_for",
    "run_guarded",
    "sigterm_unwinds",
]

EXIT_OK: Final = 0
EXIT_USAGE: Final = 2
EXIT_TERMINATED: Final = 143


class Terminated(BaseException):
    """Raised when SIGTERM asks the CLI to unwind cleanly."""


_CATEGORY_EXITS: Final[dict[ErrorCategory, int]] = {
    ErrorCategory.VALIDATION: 1,
    ErrorCategory.NOT_FOUND: 1,
    ErrorCategory.BACKEND: 3,
    ErrorCategory.WAITING: 4,
    ErrorCategory.FORBIDDEN: 5,
    ErrorCategory.UNAUTHENTICATED: 5,
    ErrorCategory.CONFLICT: 6,
    ErrorCategory.PRECONDITION: 6,
    ErrorCategory.CAPABILITY: 6,
    ErrorCategory.OUTCOME_UNKNOWN: 6,
    ErrorCategory.INTERNAL: 70,
}


def exit_code_for(error: PlannerError) -> int:
    """Map ``PlannerError.category`` to deterministic CLI exit code."""
    return _CATEGORY_EXITS.get(error.category, 70)


@contextmanager
def sigterm_unwinds() -> Generator[None]:
    previous = signal.getsignal(signal.SIGTERM)

    def _raise(_signum: int, _frame: object) -> None:
        raise Terminated

    try:
        signal.signal(signal.SIGTERM, _raise)
        yield
    finally:
        signal.signal(signal.SIGTERM, previous)


def run_guarded(
    fn: Callable[[], int],
    *,
    on_planner_error: Callable[[PlannerError], int],
    on_unexpected: Callable[[Exception], int],
) -> int:
    """Execute ``fn`` translating ``PlannerError`` and unexpected errors into exit codes."""
    try:
        return fn()
    except PlannerError as err:
        return on_planner_error(err)
    except Terminated:
        return EXIT_TERMINATED
    except KeyboardInterrupt:
        return 130
    except Exception as exc:  # noqa: BLE001 -- top-level CLI error boundary
        return on_unexpected(exc)
