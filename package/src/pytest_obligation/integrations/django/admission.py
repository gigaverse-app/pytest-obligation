"""Fault injection after a real admission write, without supplying its transaction."""

from collections.abc import Callable, Collection, Iterator
from contextlib import ExitStack, contextmanager
from typing import Any

from django.db import DEFAULT_DB_ALIAS, connections

from pytest_obligation.integrations.django.writes import validate_database_aliases


class AdmissionInterrupted(RuntimeError):
    """The deliberate failure injected after both halves of admission exist."""


@contextmanager
def interrupt_after_statement(
    matches: Callable[[str], bool],
    checkpoint: Callable[[], None],
    *,
    aliases: Collection[str] | None = None,
) -> Iterator[None]:
    """Interrupt after the first matching SQL statement succeeds on the watched connection(s).

    Defaults to Django's ``default`` database alias; pass ``aliases=(...)`` to
    observe admission writes across multiple database aliases. The caller
    identifies the final partial write, usually the obligation INSERT. The
    proof's checkpoint reads through the same connection, so it sees the real
    uncommitted rows. This scope only removes instrumentation on exit:
    production must own commit/rollback, and assertion failures must escape
    unchanged.
    """
    resolved = (
        (DEFAULT_DB_ALIAS,)
        if aliases is None
        else validate_database_aliases(aliases, context="interrupt_after_statement")
    )

    reached = False

    def execute(run: Callable[..., Any], sql: str, params: Any, many: bool, context: Any) -> Any:
        nonlocal reached
        result = run(sql, params, many, context)
        if not reached and matches(sql):
            reached = True  # Checkpoint queries must not recursively fire the fault.
            checkpoint()
            raise AdmissionInterrupted("interrupted after the real admission write")
        return result

    with ExitStack() as stack:
        for alias in resolved:
            stack.enter_context(connections[alias].execute_wrapper(execute))
        yield
