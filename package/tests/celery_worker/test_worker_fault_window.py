"""Drive the run controller through the ordering that two real chord headers can produce."""

from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

from pytest_obligation.integrations import celery_worker


@pytest.mark.parametrize(
    "publish_at", [0.02, None, 0.06], ids=["last-header-publish", "missing-publish", "late-publish"]
)
def test_worker_samples_the_requested_fault_independently_of_task_completion(monkeypatch, publish_at):
    # The first header has completed before the parent starts observing. Move
    # virtual time so every poll sees the same ordering on fast and slow runners.
    elapsed = 0.0
    marker: Path | None = None
    state = "first header finished"

    def advance(seconds):
        nonlocal elapsed, state
        elapsed += seconds
        if publish_at is not None and elapsed >= publish_at and state == "first header finished":
            assert marker is not None
            marker.touch()
            state = "body publish refused"

    @contextmanager
    def worker(_app, **kwargs):
        nonlocal marker
        marker = kwargs["marker"]
        assert marker is not None
        celery_worker._ran(marker).touch()
        yield

    def settled(_handle):
        nonlocal state
        # A settlement query can span both the refusal and the worker's handling of it.
        advance(0.1)
        state = "settled"
        return True

    monkeypatch.setattr(celery_worker, "running_worker", worker)
    monkeypatch.setattr(celery_worker, "time", SimpleNamespace(monotonic=lambda: elapsed, sleep=advance))
    history = celery_worker.worker_history(
        name="two headers",
        app="test:app",
        task="header",
        send=lambda: "chord",
        observe=lambda _: state,
        settled=settled,
        initial="pending",
        expected="settled",
        quiet=0,
        timeout=0.05,
    )
    fault = "the broker refused the task's link"
    if publish_at is None:
        assert history.run(fault) == ("chord", 0)
    elif publish_at > 0.05:
        with pytest.raises(AssertionError, match="after its observation window"):
            history.run(fault)
    else:
        assert history.run(fault) == ("chord", 1, "body publish refused")
