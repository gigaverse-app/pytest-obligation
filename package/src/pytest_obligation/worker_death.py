import sys
from collections.abc import Callable, Collection, Iterator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from types import FrameType
from typing import TypeVar

_HARNESS_FRAME_PREFIXES = (
    "pytest_obligation.worker_death",
    "pytest_obligation.crash_histories",
    "pytest_obligation.integrations.django.commits",
    "pytest_obligation.integrations.django.writes",
)

_NON_USER_FRAME_PREFIXES = (
    "django",
    "psycopg",
    "psycopg2",
    "pytest_obligation",
    "_pytest",
    "pytest",
    "pluggy",
    "contextlib",
    "importlib",
    "threading",
    "concurrent",
    "asyncio",
    "unittest",
    "runpy",
)


def module_in_packages(module: str, prefixes: Collection[str]) -> bool:
    """Return True when ``module`` equals or lives beneath one of ``prefixes``."""
    return any(module == prefix or module.startswith(f"{prefix}.") for prefix in prefixes)


def _format_frame(frame: FrameType, module: str) -> str:
    location = module if module and module != "__main__" else Path(frame.f_code.co_filename).name
    return f"{location}:{frame.f_lineno} in {frame.f_code.co_name}"


def capture_call_site(
    production_packages: Collection[str] = (),
    *,
    skip_prefixes: Collection[str] = (),
) -> str | None:
    """Return ``module:line in func`` for the innermost production frame, or ``None``.

    Uses ``sys._getframe`` rather than ``inspect.stack`` so call-site capture
    avoids disk reads and stays cheap enough to run on every observed commit.
    """
    getframe = getattr(sys, "_getframe", None)
    if getframe is None:
        return None
    frame: FrameType | None = getframe(1)
    fallback: str | None = None
    while frame is not None:
        module = str(frame.f_globals.get("__name__", ""))
        if (
            production_packages
            and module
            and not module_in_packages(module, _HARNESS_FRAME_PREFIXES)
            and not module_in_packages(module, skip_prefixes)
            and module_in_packages(module, production_packages)
        ):
            return _format_frame(frame, module)
        if (
            fallback is None
            and module
            and not module_in_packages(module, _NON_USER_FRAME_PREFIXES)
            and not module_in_packages(module, skip_prefixes)
        ):
            fallback = _format_frame(frame, module)
        frame = frame.f_back
    return fallback


class WorkerDied(BaseException):
    """A worker died: nothing it would have done next happens. A BaseException, so ordinary error handling cannot swallow it."""


class CallbackFailed(Exception):  # noqa: N818 - named for what happened, like WorkerDied
    """
    An after-commit callback failed, as a real one does: a bug, a timeout, a provider error.

    An ordinary ``Exception``, unlike :class:`WorkerDied`: the process lives on,
    so what happens next is the framework's and the application's own error
    handling. Django, for one, skips every later non-robust callback of the same
    commit and re-raises; a ``robust=True`` callback's failure is logged instead.
    """


class ReceiverFailed(Exception):  # noqa: N818 - named for what happened, like WorkerDied
    """
    A signal receiver failed, as a real one does: a bug, or the backend it reports to unreachable.

    An ordinary ``Exception``: the process lives on. What happens next is the
    framework's own dispatch and the sender's error handling. Django's
    ``Signal.send`` propagates it to the sender and skips the receivers after
    it; ``send_robust`` logs it and carries on.
    """


def refuse_dead_worker(dead: bool, message: str) -> None:
    """Fence operations regardless of how a host records death."""
    if dead:
        raise WorkerDied(message)


class CommitWorker:
    """Count a client's durable writes and fence every later operation after death."""

    def __init__(self, kill_after: int | None, *, on_death: Callable[[], None] | None = None) -> None:
        self._on_death = on_death
        self._kill_after = kill_after
        self.commits = 0
        self.dead = False
        self.commit_provenance: dict[int, str] = {}

    def committed(self, provenance: str | None = None) -> None:
        self.commits += 1
        if provenance:
            self.commit_provenance[self.commits] = provenance
        if self.commits == self._kill_after:
            suffix = f" ({provenance})" if provenance else ""
            self.kill_now(f"worker died right after commit {self.commits}{suffix}")

    def kill_now(self, reason: str) -> None:
        self.dead = True
        if self._on_death is not None:
            self._on_death()
        raise WorkerDied(reason)

    def refuse_if_dead(self) -> None:
        refuse_dead_worker(self.dead, "the worker is dead; its connection sends nothing more")


class LostCommitReplies:
    """Count acknowledged commits and lose one reply using the adapter's driver error."""

    def __init__(self, lose_at: int | None, failure: Callable[[int], Exception]) -> None:
        self._lose_at = lose_at
        self._failure = failure
        self.count = 0
        self.failure: Exception | None = None

    def committed(self) -> None:
        self.count += 1
        if self.count == self._lose_at:
            self.failure = self._failure(self.count)
            raise self.failure


_Replies = TypeVar("_Replies", bound=LostCommitReplies)


def counted_worker_killer(
    watch: Callable[[Callable[[], None], Callable[[], None]], AbstractContextManager[object]],
) -> Callable[[int | None], AbstractContextManager[CommitWorker]]:
    """Kill a worker after its n-th acknowledged commit, refusing its later commands through the body."""

    @contextmanager
    def killer(kill_after: int | None) -> Iterator[CommitWorker]:
        worker = CommitWorker(kill_after)
        with watch(worker.refuse_if_dead, worker.committed):
            yield worker

    return killer


def counted_reply_breaker(
    watch: Callable[[Callable[[], None], Callable[[], None]], AbstractContextManager[object]],
    replies_factory: Callable[[int | None], _Replies],
) -> Callable[[int | None], AbstractContextManager[_Replies]]:
    """Keep the observer installed through the body, restoring it even when the reply is lost."""

    @contextmanager
    def breaker(lose_at: int | None) -> Iterator[_Replies]:
        replies = replies_factory(lose_at)
        with watch(lambda: None, replies.committed):
            yield replies

    return breaker
