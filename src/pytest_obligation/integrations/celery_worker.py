"""
Celery worker integration: the application's real worker in a child process, failing at Celery's own stages.

A Celery worker runs each task in a pool child: the tracer runs the body,
publishes the task's links, stores its result, runs its hooks, and the parent
acknowledges the message. A test cannot die inside a pool child in process, so
these histories run the application's real worker, ``celery worker`` with the
prefork pool, as a child process of the test, and tell it where to fail
(:mod:`pytest_obligation.process_histories`). Recovery is what production does
after any failure: the worker starting again.

The faults are Celery's, the same for every application, applied to the first
execution of one named task:

Deaths (the pool child ``os._exit``\\ s; the worker's main process lives on and
sees the child lost):

* ``task_prerun`` — as the task starts, before its body runs;
* ``mark_as_done`` — the body ran and its links were published; the result
  was not stored yet;
* ``task_postrun`` — the result was stored as SUCCESS; the parent has not heard.

The same three stages are available with the pool child killed by the kernel
instead, ``task_prerun (SIGKILL)`` and so on (:data:`SIGKILL_DEATH_POINTS`), as
the OOM killer or ``kill -9`` would. Billiard reports a signal death through its
own path ("signal 9 (SIGKILL)" rather than "exitcode 1"). They are opt-in: pass
``death_points=DEATH_POINTS + SIGKILL_DEATH_POINTS``.

Failures the worker survives:

* ``the task's on_success hook raised`` — the ``Task.on_success`` hook raises
  instead of running, as a hook with a bug or an unreachable service would;
* ``the broker refused the task's link`` — the first signature the task's
  execution publishes (a link, a chain's next step) is refused with kombu's
  ``OperationalError``, as a broker that is down would.

And one real refusal, opt-in because it needs a Redis server of its own:

* ``the Redis broker was full`` (:data:`BROKER_FULL`) — once the task's body
  has run on its first execution, the broker's Redis server is set to
  ``maxmemory 1`` with ``noeviction``, so Redis itself refuses the writes that
  follow (the link's publish among them) and kombu raises its
  ``OperationalError``. ``maxmemory`` is server-wide, so the broker must not
  share its server with the result backend or anything the test reads. The
  test process restores the server once the run settles, or fails, before
  recovery starts. It needs ``broker_url`` and a server that allows ``CONFIG``.

:func:`worker_history` builds the process history; its observation is the
adopter's, typically the task's result state with what its links and errbacks
did. Each run with a fault is also observed the moment the fault happens: a
worker whose task is requeued when its pool child is lost (``task_acks_late``
with ``task_reject_on_worker_lost``) runs it again before the run ends, and
that recovery inside the run is what the verdict then sees. Helpers import Celery only in the child. POSIX only (see :func:`running_worker`).
"""

import importlib
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import warnings
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager, nullcontext
from pathlib import Path
from typing import Any, TypeVar
from urllib.parse import urlsplit
from uuid import uuid4

from pytest_obligation.contract import (
    Adoption,
    Decline,
    NotApplicable,
    ObligationContract,
    Profile,
)
from pytest_obligation.crash_histories import Findings
from pytest_obligation.helpers import wait_until
from pytest_obligation.integrations.task_queues import (
    application_admission,
    application_gate,
    replay_safety_is_the_functions,
    settled_by_one_worker,
    the_obligation_is_the,
)
from pytest_obligation.process_histories import (
    FAULT_MARKER_VARIABLE,
    FAULT_VARIABLE,
    ProcessHistory,
    fault_environment,
    fault_fires,
    fault_happened,
)

#: Where the pool child dies, exiting with ``os._exit(1)``: what every history runs by default.
DEATH_POINTS = ("task_prerun", "mark_as_done", "task_postrun")
_SIGKILL = " (SIGKILL)"
#: The same stages, the pool child killed by the kernel with SIGKILL, as the OOM killer would. Opt-in.
SIGKILL_DEATH_POINTS = tuple(f"{point}{_SIGKILL}" for point in DEATH_POINTS)
#: What fails while the worker lives on.
FAILURE_POINTS = ("the task's on_success hook raised", "the broker refused the task's link")
#: Opt-in: the broker's own Redis server refuses writes after the task's body ran. Needs ``broker_url``.
BROKER_FULL = "the Redis broker was full"

#: Which task the child fails; the fault itself travels in process_histories' protocol.
_TASK = "DUE_WORK_CELERY_TASK"
#: ``module:function`` the worker calls once it has loaded its tasks, before it forks its pool.
_SETUP = "DUE_WORK_CELERY_SETUP"
#: Marker file the worker creates on ``worker_ready`` so idle polling never burns inspect timeouts during boot.
_READY = "DUE_WORK_CELERY_READY"


@contextmanager
def running_worker(
    app: str,
    *,
    fault: str | None = None,
    task: str | None = None,
    marker: Path | None = None,
    ready: Path | None = None,
    env: Mapping[str, str] | None = None,
    log: Path | None = None,
    worker_args: Sequence[str] = (),
    worker_setup: str | None = None,
) -> Iterator[subprocess.Popen[bytes]]:
    """
    The application's worker, ``celery worker`` with one prefork child, running for the block.

    ``app`` is the Celery application as ``module:attribute``. When ``fault``
    names a death or failure point, the first execution of ``task`` fails there
    and ``marker`` is created. ``worker_setup``, as ``module:function``, is
    called in the worker once it has loaded its tasks and before it forks its
    pool child, so test doubles it installs reach the task: a filesystem
    storage in place of a cloud one, for example. On exit the worker gets a
    warm shutdown, as a deploy would, and is killed if it does not stop.

    POSIX only: the fault is installed in the worker's main process and reaches
    its pool child through ``fork``, and the warm shutdown is ``SIGTERM``.
    """
    assert sys.platform != "win32", (
        "the Celery worker histories need Celery's prefork pool, which does not run on Windows: billiard "
        "spawns the pool child, which inherits neither the fault installed in the worker's main process nor "
        "usable pool semaphores, so the task never settles. Run these histories on Linux or macOS"
    )
    environ = {
        **os.environ,
        **(env or {}),
        **fault_environment(fault, marker),
        _TASK: task or "",
        _SETUP: worker_setup or "",
        _READY: str(ready) if ready is not None else "",
    }
    output = open(log, "ab") if log is not None else subprocess.DEVNULL  # noqa: SIM115 - closed below
    command = [sys.executable, "-m", "pytest_obligation.integrations.celery_worker", app, *worker_args]
    process = subprocess.Popen(command, env=environ, stdout=output, stderr=subprocess.STDOUT)
    try:
        yield process
    finally:
        process.send_signal(signal.SIGTERM)
        try:
            process.wait(timeout=30)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
        if log is not None and not isinstance(output, int):
            output.close()


HandleT = TypeVar("HandleT")
ObservationT = TypeVar("ObservationT")


def worker_history(
    *,
    name: str,
    app: str,
    task: str,
    send: Callable[[], HandleT],
    observe: Callable[[HandleT], ObservationT],
    initial: ObservationT,
    expected: ObservationT | Callable[[HandleT], ObservationT],
    settled: Callable[[HandleT], bool] | None = None,
    death_points: Sequence[str] = DEATH_POINTS,
    failure_points: Sequence[str] = FAILURE_POINTS,
    quiet: float = 1.0,
    timeout: float = 60.0,
    env: Mapping[str, str] | Callable[[], Mapping[str, str]] | None = None,
    log: Path | None = None,
    findings: Findings | None = None,
    broker_url: str | None = None,
    worker_args: Sequence[str] = (),
    recovery: Callable[[HandleT], object] | None = None,
    worker_setup: str | None = None,
) -> ProcessHistory[HandleT, ObservationT]:
    """
    One task through the application's real worker, failing at each of Celery's stages, recovered by a restart.

    ``send`` publishes the task (with its links and error callbacks) and returns
    what ``observe`` reads. ``settled`` says when the work it started is done;
    each run then waits ``quiet`` seconds more for anything it published late.
    Without ``settled``, a run is done when the worker is idle: nothing queued
    for it, reserved, scheduled or running (:func:`worker_idle`). That also
    ends a run whose task was lost without recording anything, such as a task
    with ``ignore_result``. A run reports status 1 when its fault happened, so
    a stage the task never reached is caught as a history that was never
    interrupted. A faulted run waits up to ``timeout`` for its injection marker
    before checking settlement. A missing injection returns status zero after
    that window. A marker first seen during settlement or shutdown fails the run.
    ``broker_url`` is the worker's Redis broker, which :data:`BROKER_FULL` fills
    and the test process restores.

    ``env`` is added to the worker's environment; pass a callable to compute it
    each time a worker starts, for values only a running test knows, such as
    the name of its test database. ``worker_args`` go to ``celery worker``
    (``-Q`` for the queues it consumes, for example). ``recovery`` is what the
    application's deployment runs besides the worker, such as the recovery
    sweep its beat schedule publishes: it is called with the handle once the
    worker has started again, and recovery then waits for the work to settle.
    ``worker_setup`` goes to :func:`running_worker`: the test doubles the
    worker needs, installed in the worker itself.
    """
    deaths, failures = DEATH_POINTS + SIGKILL_DEATH_POINTS, (*FAILURE_POINTS, BROKER_FULL)
    unknown = set(death_points) - set(deaths) | set(failure_points) - set(failures)
    assert not unknown, f"{name}: no such Celery fault {sorted(unknown)}; the faults are {deaths + failures}"
    if BROKER_FULL in failure_points:
        assert broker_url is not None and urlsplit(broker_url).scheme in ("redis", "rediss"), (
            f"{name}: {BROKER_FULL!r} fills the broker's own Redis server, so it needs broker_url= naming a Redis "
            f"broker the test process can restore, on a server shared with nothing else; got {broker_url!r}"
        )

    node = _node_name(worker_args)
    arguments = tuple(worker_args) if node in worker_args else (*worker_args, "--hostname", node)
    # Without an explicit settled predicate, _idle continuously observes zero queued/active/reserved/scheduled
    # work across the full quiet window, so a second blind sleep(quiet) afterwards would only double-wait.
    is_settled = settled if settled is not None else _idle(app, node, arguments, idle_for=max(IDLE_FOR, quiet))

    def worker(
        fault: str | None = None,
        marker: Path | None = None,
        ready: Path | None = None,
        environment: Mapping[str, str] | None = None,
    ) -> AbstractContextManager[subprocess.Popen[bytes]]:
        resolved_env = environment if environment is not None else (env() if callable(env) else env)
        return running_worker(
            app,
            fault=fault,
            task=task,
            marker=marker,
            ready=ready,
            env=resolved_env,
            log=log,
            worker_args=arguments,
            worker_setup=worker_setup,
        )

    def wait_until_settled(handle: HandleT, process: subprocess.Popen[bytes], ready: Path, what: str) -> None:
        if settled is None:
            wait_until(
                lambda: ready.exists() or process.poll() is not None,
                timeout=timeout,
                what=f"{name}: worker did not become ready",
                poll=0.02,
            )
        wait_until(lambda: is_settled(handle), timeout=timeout, what=what, poll=0.05 if settled is not None else 0.2)
        if settled is not None:
            time.sleep(quiet)

    no_handle = object()
    clean_baseline_handle: HandleT | object = no_handle

    def run(fault: str | None) -> tuple[HandleT, int] | tuple[HandleT, int, ObservationT]:
        nonlocal clean_baseline_handle
        clean_baseline_handle = no_handle
        sampled: tuple[HandleT, int, ObservationT] | None = None
        run_env = env() if callable(env) else env
        with tempfile.TemporaryDirectory() as scratch:
            marker = Path(scratch) / "fault"
            ready = Path(scratch) / "ready"
            with worker(fault, marker, ready, environment=run_env) as process:
                # The broker is restored before the worker stops, whether the run settles or not.
                with broker_restored(broker_url) if fault == BROKER_FULL and broker_url else nullcontext():
                    handle = send()
                    if fault is not None:
                        # Only the injection marker identifies this boundary. In a chord
                        # an earlier header can finish before the last header publishes
                        # the body. Even a ready result can precede a task's postrun hook.
                        deadline = time.monotonic() + timeout
                        while not fault_happened(marker):
                            remaining = deadline - time.monotonic()
                            if remaining <= 0:
                                break
                            time.sleep(min(0.01, remaining))
                        else:
                            sampled = (handle, 1, observe(handle))
                    elif settled is None:
                        # An idle worker proves nothing until the task has run: the broker can hand a message
                        # to the worker before the worker's own state shows it.
                        wait_until(
                            lambda: _ran(marker).exists(),
                            timeout=timeout,
                            what=f"{name}: the task never ran",
                            poll=0.02,
                        )
                    wait_until_settled(handle, process, ready, f"{name}: the task did not settle")
            happened = fault_happened(marker)
            effective_broker_url = broker_url or (run_env.get("CELERY_BROKER_URL") if run_env else None)
            if (
                fault is None
                and recovery is None
                and process is not None
                and process.returncode == 0
                and _broker_queues_empty(app, arguments, broker_url=effective_broker_url)
            ):
                clean_baseline_handle = handle
        if sampled is not None:
            return sampled
        if fault is not None and happened:
            raise AssertionError(f"{name}: {fault!r} happened after its observation window")
        return handle, 0

    def recover(handle: HandleT) -> None:
        nonlocal clean_baseline_handle
        # When an unfaulted baseline run settled cleanly, exited 0, left every consumed queue
        # empty after shutdown restored any unacked messages, and declares no extra recovery
        # step, starting a second empty worker would only wait out an idle window.
        if recovery is None and clean_baseline_handle is not no_handle and clean_baseline_handle == handle:
            clean_baseline_handle = no_handle
            return
        clean_baseline_handle = no_handle
        # REAL PRODUCTION: the worker starting again, then running until the work is settled.
        with tempfile.TemporaryDirectory() as scratch:
            ready = Path(scratch) / "ready"
            with worker(ready=ready) as process:
                if recovery is not None:
                    # REAL PRODUCTION: what the deployment runs besides the worker, such as its recovery sweep.
                    recovery(handle)
                wait_until_settled(handle, process, ready, f"{name}: recovery did not settle")

    return ProcessHistory(
        name=name,
        initial=initial,
        expected=expected,
        run=run,
        observe=observe,
        recover=recover,
        death_points=tuple(death_points),
        failure_points=tuple(failure_points),
        findings=findings,
    )


def _ran(marker: Path) -> Path:
    """Evidence that at least one execution of the named task reached postrun."""
    return marker.with_name(f"{marker.name}.ran")


def _node_name(worker_args: Sequence[str]) -> str:
    """The worker's node name: the one ``worker_args`` gives with ``--hostname``/``-n``, else a fresh one."""
    for flag in ("--hostname", "-n"):
        if flag in worker_args:
            index = list(worker_args).index(flag)
            assert index + 1 < len(worker_args), f"{flag} needs a node name"
            given = worker_args[index + 1]
            assert "%" not in given, f"pass {flag} a literal node name, without % expansions; got {given!r}"
            return given
    return f"obligation-{uuid4().hex[:12]}@{socket.gethostname()}"


def _load_application(app: str) -> Any:
    module, _, attribute = app.partition(":")
    return getattr(importlib.import_module(module), attribute or "app")


def _queues(application: Any, worker_args: Sequence[str]) -> tuple[str, ...]:
    """The queues the worker consumes: ``-Q``/``--queues`` from ``worker_args``, else the app's default queue."""
    for flag in ("-Q", "--queues"):
        if flag in worker_args:
            return tuple(worker_args[list(worker_args).index(flag) + 1].split(","))
    return (application.conf.task_default_queue,)


def _queues_empty(channel: Any, queues: Sequence[str]) -> bool:
    from kombu.exceptions import ChannelError

    for queue in queues:
        try:
            if channel.queue_declare(queue=queue, passive=True).message_count:
                return False
        except ChannelError:
            # A queue never declared holds nothing.
            continue
    return True


def _broker_queues_empty(app: str, worker_args: Sequence[str], *, broker_url: str | None = None) -> bool:
    """Return True when every queue the worker consumes is empty after its process exited."""
    application = _load_application(app)
    queues = _queues(application, worker_args)
    with application.connection_for_read(url=broker_url) as connection:
        return _queues_empty(connection.default_channel, queues)


#: How long the worker must stay idle before a history without its own ``settled`` counts it settled.
IDLE_FOR = 1.0


def _idle(app: str, node: str, worker_args: Sequence[str], *, idle_for: float = IDLE_FOR) -> Callable[[Any], bool]:
    """``settled`` for a history that names none: the worker idle at every reading for ``idle_for`` seconds."""
    application = _load_application(app)
    queues = _queues(application, worker_args)

    def settled(_handle: Any) -> bool:
        # A message the broker has handed to the worker, but the worker has not read yet, shows nowhere: not in
        # the queue and not in the worker's state. Staying idle for a while is what rules it out.
        deadline = time.monotonic() + idle_for
        with application.connection_for_read() as connection:
            while _worker_idle_on_connection(application, connection, node, queues):
                if time.monotonic() >= deadline:
                    return True
                time.sleep(0.2)
        return False

    return settled


def _worker_idle_on_connection(application: Any, connection: Any, node: str, queues: Sequence[str]) -> bool:
    if not _queues_empty(connection.default_channel, queues):
        return False
    inspect = application.control.inspect(destination=[node], connection=connection, timeout=0.5, limit=1)
    for read in (inspect.active, inspect.reserved, inspect.scheduled):
        replies = read()
        if not replies or replies.get(node) != []:
            return False
    return True


def worker_idle(application: Any, node: str, queues: Sequence[str]) -> bool:
    """
    TEST PROCESS: the worker ``node`` has nothing left to do.

    None of ``queues`` holds a message, and the worker reports nothing reserved,
    scheduled (a retry waiting out its countdown) or running. A worker that does
    not answer yet, because it is still starting, is not idle. It reads the
    broker as ``application`` is configured, so the test process must use the
    worker's broker.
    """
    with application.connection_for_read() as connection:
        return _worker_idle_on_connection(application, connection, node, queues)


def broker_restored(broker_url: str) -> AbstractContextManager[None]:
    """
    TEST PROCESS: the broker's Redis server put back as it was when the block exits, however it exits.

    Reads ``maxmemory`` and ``maxmemory-policy`` before the block and sets them
    back after it, so the :data:`BROKER_FULL` fault never outlives its run.
    """
    import redis

    @contextmanager
    def restoring() -> Iterator[None]:
        server = redis.Redis.from_url(broker_url, decode_responses=True)
        try:
            saved = {key: str(server.config_get(key)[key]) for key in ("maxmemory", "maxmemory-policy")}
        except redis.ResponseError as error:
            raise AssertionError(
                f"{BROKER_FULL!r} sets maxmemory on the broker's Redis server, which refused CONFIG ({error}); "
                "run it against a Redis server you administer"
            ) from error
        try:
            yield
        finally:
            for key, value in saved.items():
                server.config_set(key, value)

    return restoring()


#: What Celery's worker does not promise, for any adopter's contract.
BROKER_REDELIVERS = (
    "Celery keeps no owed state of its own to sweep: a message the worker did not acknowledge is the broker's to "
    "redeliver (task_acks_late), and one it did acknowledge is settled"
)
BROKER_OWNS_LEASES = (
    "a task's lease is the broker's visibility timeout or connection, not a fenced claim Celery can check"
)
AT_LEAST_ONCE = "with task_acks_late a task whose worker died may run again; whether it reached its service is its own"
RESULTS_ARE_NOT_OWED = "stored results are the record of settled work, not work still owed"


def recovered_by_another(owner: str) -> str:
    """Profile A's reason when the application, not Celery, recovers what the worker lost."""
    return (
        f"what the worker loses is recovered by {owner}, whose own contract proves its recovery; these histories "
        "run it after the worker restarts and check that every failure converges"
    )


def worker_contract(
    *,
    name: str,
    process_handoffs: Sequence[ProcessHistory[Any, Any]] = (),
    handoff_gaps: Mapping[str, str] | None = None,
    history: ProcessHistory[Any, Any] | None = None,
    gap: str | None = None,
    fixtures: tuple[str, ...] = (),
    recovered_by: str | None = None,
    transactional: bool = False,
) -> ObligationContract:
    """
    Celery's contract with its worker: the adopter's work through the real worker, failing at each of Celery's stages.

    ``process_handoffs`` are :func:`worker_history` histories for the
    adopter's work (a task, a chain, a chord), and ``handoff_gaps`` declares
    what each one finds by history name, a strict xfail: the same fields, with
    the same meaning, as :class:`ObligationContract`'s. When a history carries
    its ``findings``, they are pinned history by history in the same run. The
    profiles Celery leaves to the broker or to the task are declined with the
    reason. ``recovered_by`` names what recovers the work besides the worker
    restarting, when its histories bind a ``recovery``: Profile A is then that
    recovery's, proven by its own contract, and not Celery's.
    ``transactional`` runs each case with real commits, for histories whose
    worker reads rows the test wrote, such as a Django database.

    ``history=`` and ``gap=`` are the deprecated one-history form; they still
    work, and warn. Pass ``process_handoffs=(history,)`` and
    ``handoff_gaps={history.name: gap}`` instead.
    """
    if history is not None:
        warnings.warn(
            "worker_contract(history=..., gap=...) is deprecated; pass process_handoffs=(history,) and "
            "handoff_gaps={history.name: gap}",
            DeprecationWarning,
            stacklevel=2,
        )
        assert not process_handoffs and handoff_gaps is None, (
            f"{name}: bind histories with process_handoffs= and handoff_gaps=, or one with the deprecated "
            "history= and gap=, not both"
        )
        process_handoffs = (history,)
        handoff_gaps = {history.name: gap} if gap is not None else {}
    else:
        assert gap is None, f"{name}: gap= belongs to the deprecated history=; declare gaps in handoff_gaps="
    assert process_handoffs, f"{name}: a Celery worker contract binds at least one history"
    # Unique history names and gaps that name a bound history are ObligationContract's own design checks.
    return ObligationContract(
        name=name,
        adoption=Adoption.LEGACY,
        profiles={
            Profile.A: Decline(recovered_by_another(recovered_by) if recovered_by else BROKER_REDELIVERS),
            Profile.B: Decline(BROKER_OWNS_LEASES),
            Profile.C: Decline(AT_LEAST_ONCE),
            Profile.D: NotApplicable(RESULTS_ARE_NOT_OWED),
            Profile.E: settled_by_one_worker("delivery"),
            Profile.F: the_obligation_is_the("message"),
            Profile.H: replay_safety_is_the_functions(
                "task", "Celery", runs_again="with task_acks_late, a redelivery after its worker was lost"
            ),
            Profile.J: Decline(
                "a task's retries are its own (self.retry, autoretry_for); a redelivery after a lost worker is "
                "not counted as one"
            ),
            Profile.G: application_gate("Celery"),
            Profile.I: application_admission("Celery"),
        },
        process_handoffs=tuple(process_handoffs),
        handoff_gaps=dict(handoff_gaps or {}),
        fixtures=fixtures,
        transactional=transactional,
    )


def _install(app: Any, fault: str, task: str) -> None:
    """FAULT INJECTION, in the worker process before it forks its pool."""
    from celery import signals
    from celery.canvas import Signature
    from kombu.exceptions import OperationalError

    from pytest_obligation.worker_death import ReceiverFailed

    def ours(name: str | None) -> bool:
        return name == task and fault_fires(fault)

    stage = fault.removesuffix(_SIGKILL)

    def die() -> None:
        if stage != fault:
            # The kernel kills the child, as the OOM killer would: billiard sees signal 9, not an exit status.
            os.kill(os.getpid(), signal.SIGKILL)
        os._exit(1)

    if stage == "task_prerun":

        def die_at_start(sender: Any = None, **_kwargs: Any) -> None:
            if ours(getattr(sender, "name", None)):
                die()

        signals.task_prerun.connect(die_at_start, weak=False)
    elif stage == "task_postrun":

        def die_after_store(sender: Any = None, **_kwargs: Any) -> None:
            if ours(getattr(sender, "name", None)):
                die()

        signals.task_postrun.connect(die_after_store, weak=False)
    elif stage == "mark_as_done":
        backend_class = type(app.backend)
        store = backend_class.mark_as_done

        def die_before_store(
            self: Any, task_id: str, result: Any, request: Any = None, *args: Any, **kwargs: Any
        ) -> Any:
            if ours(getattr(request, "task", None)):
                die()
            return store(self, task_id, result, request, *args, **kwargs)

        backend_class.mark_as_done = die_before_store
    elif fault == "the task's on_success hook raised":

        def on_success(*_args: Any, **_kwargs: Any) -> None:
            if fault_fires(fault):
                raise ReceiverFailed(f"the on_success hook of {task} failed")

        def install_on_success(**_kwargs: Any) -> None:
            type(app.tasks[task]).on_success = on_success

        # Once the worker has loaded its tasks: a task a Django app registers is not known before then.
        signals.worker_init.connect(install_on_success, weak=False)
    elif fault == "the broker refused the task's link":
        publish = Signature.apply_async

        def refusing(self: Any, *args: Any, **kwargs: Any) -> Any:
            if self.task != task and fault_fires(fault):
                raise OperationalError(f"the broker refused {self.task}: [Errno 111] Connection refused")
            return publish(self, *args, **kwargs)

        Signature.apply_async = refusing
    elif fault == BROKER_FULL:
        import redis

        broker = app.connection_for_write().as_uri(include_password=True)
        assert urlsplit(broker).scheme in ("redis", "rediss"), (
            f"{BROKER_FULL!r} needs a Redis broker; this worker's broker is {urlsplit(broker).scheme}://"
        )

        def install_run_then_fill(**_kwargs: Any) -> None:
            target = app.tasks[task]
            body = target.run

            def run_then_fill_the_broker(*args: Any, **kwargs: Any) -> Any:
                result = body(*args, **kwargs)
                if fault_fires(fault):
                    # REAL FAILURE: from here Redis itself refuses the broker's writes, the link's publish among them.
                    server = redis.Redis.from_url(broker)
                    server.config_set("maxmemory-policy", "noeviction")
                    server.config_set("maxmemory", 1)
                return result

            # The tracer calls task.run; an instance attribute shadows the task class's own.
            target.run = run_then_fill_the_broker

        signals.worker_init.connect(install_run_then_fill, weak=False)
    else:
        raise AssertionError(f"no such Celery fault {fault!r}")


def main(argv: Sequence[str]) -> None:
    """The child: import the application, install its one fault, run its worker."""
    app = _load_application(argv[0])
    fault = os.environ.get(FAULT_VARIABLE, "")
    if fault:
        _install(app, fault, os.environ[_TASK])
    marker, task = os.environ.get(FAULT_MARKER_VARIABLE, ""), os.environ.get(_TASK, "")
    if marker and task:
        from celery import signals

        def record_ran(sender: Any = None, **_kwargs: Any) -> None:
            # The parent waits for this, or for the fault, before it trusts that the worker is idle.
            if getattr(sender, "name", None) == task:
                _ran(Path(marker)).touch()

        signals.task_postrun.connect(record_ran, weak=False)
    ready = os.environ.get(_READY, "")
    if ready:
        from celery import signals

        def record_ready(**_kwargs: Any) -> None:
            Path(ready).touch()

        signals.worker_ready.connect(record_ready, weak=False)
    setup = os.environ.get(_SETUP, "")
    if setup:
        from celery import signals

        def run_setup(**_kwargs: Any) -> None:
            # ARRANGE: the adopter's test doubles, in the worker's main process, inherited by its pool child.
            module_name, _, function = setup.partition(":")
            getattr(importlib.import_module(module_name), function)()

        signals.worker_init.connect(run_setup, weak=False)
    app.worker_main(
        [
            "worker",
            "--pool=prefork",
            "--concurrency=1",
            "--loglevel=WARNING",
            "--without-mingle",
            "--without-gossip",
            "--without-heartbeat",
            *argv[1:],
        ]
    )


if __name__ == "__main__":
    main(sys.argv[1:])


__all__ = [
    "AT_LEAST_ONCE",
    "BROKER_FULL",
    "BROKER_OWNS_LEASES",
    "BROKER_REDELIVERS",
    "DEATH_POINTS",
    "FAILURE_POINTS",
    "RESULTS_ARE_NOT_OWED",
    "SIGKILL_DEATH_POINTS",
    "broker_restored",
    "recovered_by_another",
    "running_worker",
    "wait_until",
    "worker_contract",
    "worker_history",
    "worker_idle",
]
