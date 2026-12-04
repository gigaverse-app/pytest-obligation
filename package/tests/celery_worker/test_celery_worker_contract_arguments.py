"""
A Celery worker contract binds its histories as ObligationContract does (process_handoffs=, handoff_gaps=).

The one-history form (history=, gap=) is deprecated: it still binds, and warns. Building a history
starts no worker, so these run anywhere.
"""

import pytest

from pytest_obligation.contract import ObligationContractDesignError
from pytest_obligation.integrations.celery_worker import worker_contract, worker_history
from pytest_obligation.process_histories import ProcessHistory


def history(name: str) -> ProcessHistory[str, str]:
    return worker_history(
        name=name,
        app="any:app",
        task="any.task",
        send=lambda: "task id",
        observe=lambda _task_id: "done",
        initial="pending",
        expected="done",
        settled=lambda _task_id: True,
    )


TASK = history("a task")
CHORD = history("a chord")


def test_histories_and_their_gaps_are_the_contracts_own() -> None:
    contract = worker_contract(name="several", process_handoffs=(TASK, CHORD), handoff_gaps={"a chord": "it diverges"})
    assert contract.process_handoffs == (TASK, CHORD)
    assert contract.handoff_gaps == {"a chord": "it diverges"}


def test_the_deprecated_one_history_form_still_binds_and_warns() -> None:
    with pytest.warns(DeprecationWarning, match=r"process_handoffs=\(history,\)"):
        contract = worker_contract(name="one", history=TASK, gap="it diverges")
    assert contract.process_handoffs == (TASK,)
    assert contract.handoff_gaps == {"a task": "it diverges"}


@pytest.mark.parametrize(
    ("arguments", "refusal"),
    [
        ({"history": TASK, "process_handoffs": (CHORD,)}, "not both"),
        ({"history": TASK, "handoff_gaps": {"a task": "it diverges"}}, "not both"),
        ({"process_handoffs": (TASK,), "gap": "it diverges"}, "declare gaps in handoff_gaps"),
        ({}, "at least one history"),
    ],
    ids=["history-and-process-handoffs", "history-and-handoff-gaps", "gap-without-history", "none"],
)
@pytest.mark.filterwarnings("ignore::DeprecationWarning")
def test_a_mixed_binding_is_refused_in_words(arguments: dict[str, object], refusal: str) -> None:
    with pytest.raises(AssertionError, match=refusal):
        worker_contract(name="refused", **arguments)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("arguments", "refusal"),
    [
        ({"process_handoffs": (TASK, history("a task"))}, "handoff history names must be unique"),
        ({"process_handoffs": (TASK,), "handoff_gaps": {"a chain": "it diverges"}}, "handoff_gaps name no declared"),
    ],
    ids=["same-name", "unknown-gap"],
)
def test_the_contracts_own_design_checks_cover_several_histories(arguments: dict[str, object], refusal: str) -> None:
    with pytest.raises(ObligationContractDesignError, match=refusal):
        worker_contract(name="refused", **arguments)  # type: ignore[arg-type]


def test_worker_preserves_none_observed_before_in_run_recovery(monkeypatch):
    from contextlib import contextmanager

    from pytest_obligation.integrations import celery_worker

    @contextmanager
    def marked_worker(app, *, marker, **kwargs):
        marker.touch()
        yield

    observations = iter([None, "settled"])
    monkeypatch.setattr(celery_worker, "running_worker", marked_worker)
    history = worker_history(
        name="nullable receipt",
        app="test:app",
        task="send",
        send=lambda: "job",
        observe=lambda _: next(observations),
        settled=lambda _: True,
        initial=None,
        expected="settled",
        quiet=0,
    )
    assert history.run("task_prerun") == ("job", 1, None)
    assert history.observe("job") == "settled"


def test_worker_history_skips_redundant_recovery_worker_only_on_clean_empty_baseline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from contextlib import contextmanager
    from types import SimpleNamespace

    from pytest_obligation.integrations import celery_worker

    starts: list[str | None] = []
    queues_empty = True
    exit_code = 0

    @contextmanager
    def fake_worker(_app, *, fault=None, marker=None, **_kwargs):
        starts.append(fault)
        if fault is not None and marker is not None:
            marker.touch()
        yield SimpleNamespace(returncode=exit_code, poll=lambda: exit_code)

    monkeypatch.setattr(celery_worker, "running_worker", fake_worker)
    monkeypatch.setattr(celery_worker, "_broker_queues_empty", lambda *_args, **_kwargs: queues_empty)

    baseline = worker_history(
        name="clean baseline",
        app="test:app",
        task="send",
        send=lambda: "job-1",
        observe=lambda _: "done",
        settled=lambda _: True,
        initial="pending",
        expected="done",
        quiet=0,
    )
    # Clean baseline with empty queues: recover() skips spawning a redundant second worker.
    assert baseline.run(None) == ("job-1", 0)
    baseline.recover("job-1")
    assert starts == [None]

    # Fault run: recover() ALWAYS spawns a real recovery worker.
    starts.clear()
    assert baseline.run("task_prerun") == ("job-1", 1, "done")
    baseline.recover("job-1")
    assert starts == ["task_prerun", None]

    # Non-zero exit code even without an injected fault: recover() spawns a real recovery worker.
    starts.clear()
    exit_code = 1
    assert baseline.run(None) == ("job-1", 0)
    baseline.recover("job-1")
    assert starts == [None, None]
    exit_code = 0

    # Baseline leaving a message queued: recover() spawns a real recovery worker.
    starts.clear()
    queues_empty = False
    assert baseline.run(None) == ("job-1", 0)
    baseline.recover("job-1")
    assert starts == [None, None]

    # Custom recovery callback: recover() ALWAYS spawns a real recovery worker and invokes it.
    starts.clear()
    queues_empty = True
    recovered: list[str] = []
    with_recovery = worker_history(
        name="with sweep",
        app="test:app",
        task="send",
        send=lambda: "job-2",
        observe=lambda _: "done",
        settled=lambda _: True,
        recovery=recovered.append,
        initial="pending",
        expected="done",
        quiet=0,
    )
    assert with_recovery.run(None) == ("job-2", 0)
    with_recovery.recover("job-2")
    assert starts == [None, None]
    assert recovered == ["job-2"]


def test_idle_reuses_single_broker_connection_across_quiet_window(monkeypatch: pytest.MonkeyPatch) -> None:
    from contextlib import contextmanager
    from types import SimpleNamespace

    from pytest_obligation.integrations import celery_worker

    connections_opened = 0
    polls = 0
    now = 0.0

    @contextmanager
    def fake_connection():
        nonlocal connections_opened
        connections_opened += 1
        yield SimpleNamespace(default_channel=object())

    fake_app = SimpleNamespace(
        conf=SimpleNamespace(task_default_queue="celery"),
        connection_for_read=fake_connection,
    )

    def fake_idle(_app, _conn, _node, _queues) -> bool:
        nonlocal polls
        polls += 1
        return True

    def fake_sleep(seconds: float) -> None:
        nonlocal now
        now += seconds

    monkeypatch.setattr(celery_worker, "_load_application", lambda _app: fake_app)
    monkeypatch.setattr(celery_worker, "_worker_idle_on_connection", fake_idle)
    monkeypatch.setattr(celery_worker.time, "monotonic", lambda: now)
    monkeypatch.setattr(celery_worker.time, "sleep", fake_sleep)

    settled = celery_worker._idle("test:app", "worker@test", (), idle_for=0.6)
    assert settled("handle") is True
    assert connections_opened == 1
    assert polls >= 3
