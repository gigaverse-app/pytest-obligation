"""
What counts as a handoff site: a reference to something that passes work to where it can be lost.

A *site* is a place in production code after which the work it names exists
only somewhere the process does not own: a callback that runs after the commit,
a message on a broker, a job row a worker will pick up, a workflow a runtime
will start. Each site needs a disposition — a contract that insures it, or a
proven exemption — and the coverage check finds every one.

Kinds are contributed per framework. A kind is scanned whenever the project's
production code imports its framework, directly or through another module of
the project; ``[tool.due-work-harness] sites = [...]`` adds kinds the scan
cannot detect (a framework reached only through a third-party wrapper) and
can never remove a detected one. Detection is static, so the check finds the
same sites whether or not the framework is installed where it runs.

A site is a *reference*, called or not, so a handoff passed along is still
found: ``sync_to_async(on_commit)(...)``, ``partial(on_commit, callback)`` and
``callbacks.append(transaction.on_commit)`` are each one site. Binding a
reference to a name (``hook = transaction.on_commit``, ``self.hook = ...``, a
parameter default) is not itself a site; each use of that name is. Four shapes
match:

* **direct callables** by name: Django's ``on_commit``, Celery's ``send_task``,
  DBOS's ``start_workflow``. The names are specific enough to match on their
  own, including under an import alias.
* **task methods**: ``.delay``/``.apply_async``/``.delay_on_commit`` (Celery),
  ``.defer`` (Procrastinate), ``.send`` (Dramatiq), ``.enqueue`` (Django tasks)
  or ``.start`` (``threading.Thread`` subclasses under opt-in ``in-process-async``)
  on a function or class the project registers as a task — by decorator
  (``@shared_task``, ``@app.task``, ``@actor``), by assignment
  (``send = shared_task(_send)``, ``task = app.register_task(MyTask())``), or by
  subclassing a framework task base class (``celery.Task``, ``threading.Thread``).
  Where a decorator name is shared, the kind can require the decorator's origin:
  Django's ``@task`` counts only when it comes from ``django.tasks``.
  The receiver is resolved through imports, re-exports, class instantiations
  and local names, so ``cache.delay(...)`` on an unrelated object is not a site,
  and ``.configure(...)``/``.s(...)``/``.si(...)``/``.signature(...)``/``.set(...)``
  between a task and its method are looked through.
* **task arguments**: a call such as DBOS's ``queue.enqueue(workflow, ...)``,
  whose first argument is a registered workflow.
* **client methods**: for a framework that takes any callable or composes
  messages into a runnable batch, a method on the framework itself or on an
  object it returned, directly or through a name: ``django_rq.enqueue(f)``,
  ``queue = django_rq.get_queue(); queue.enqueue(f)``,
  ``dramatiq.group([...]).run()``, ``(a.message() | b.message()).run()``, and
  (under opt-in ``in-process-async``) ``asyncio.create_task``,
  ``asyncio.ensure_future``, ``ThreadPoolExecutor.submit``, and
  ``threading.Thread(...).start``. A project's own ``Job.enqueue`` or
  ``Service.run`` is not one.

``in-process-async`` is opt-in: importing stdlib ``asyncio``, ``threading`` or
``concurrent.futures`` never auto-enables it; list ``sites = ["in-process-async"]``
in configuration to scan fire-and-forget in-process handoffs.

Known limits: a handoff made in SQL (a stored procedure that enqueues) or
reached through ``getattr`` with a computed name is invisible to a static scan.
"""

from collections.abc import Collection, Iterable

from pytest_obligation._internal.python_source import within_packages
from pytest_obligation.models import HarnessModel


class SiteKind(HarnessModel):
    name: str
    #: Modules (dotted prefixes) whose import enables this kind, and whose objects are the framework's.
    packages: frozenset[str]
    #: Callable names that are sites wherever they are referenced.
    calls: frozenset[str] = frozenset()
    #: Decorator names (their last component) that register a deferred callable.
    task_decorators: frozenset[str] = frozenset()
    #: When set, a task decorator counts only if it resolves into one of these modules.
    task_decorator_modules: frozenset[str] = frozenset()
    #: Qualified base class names whose subclasses register as tasks of this kind.
    task_base_classes: frozenset[str] = frozenset()
    #: Methods that hand work off when referenced on a registered task.
    task_methods: frozenset[str] = frozenset()
    #: Calls that hand work off when their first argument is a registered task.
    task_argument_calls: frozenset[str] = frozenset()
    #: Methods on a registered task that build a runnable/pipable message object (e.g. Dramatiq's ``actor.message()``).
    message_methods: frozenset[str] = frozenset()
    #: Methods that hand work off when referenced on the framework itself or on an object
    #: it returned (``django_rq.get_queue(...).enqueue``), for frameworks that take any callable.
    client_methods: frozenset[str] = frozenset()
    #: Whether the queue can be a table in the caller's own database, so that a job deferred inside
    #: ``transaction.atomic()`` commits or rolls back with the caller's data: the safe pattern, not a hazard.
    can_join_transaction: bool = False
    #: When True, importing ``packages`` never auto-enables this kind; an adopter must request it in ``sites``.
    opt_in: bool = False

    def enabled_by(self, imported: str) -> bool:
        """Whether ``imported`` belongs to this kind's framework packages."""
        return within_packages(imported, self.packages)


DJANGO = SiteKind(name="django", packages=frozenset({"django"}), calls=frozenset({"on_commit"}))
CELERY = SiteKind(
    name="celery",
    packages=frozenset({"celery"}),
    calls=frozenset({"send_task"}),
    task_decorators=frozenset({"shared_task", "task", "register_task"}),
    task_base_classes=frozenset({"celery.Task", "celery.app.task.Task"}),
    # Celery 5.4's *_on_commit variants publish after the commit: still a handoff that a death can lose.
    task_methods=frozenset({"delay", "apply_async", "delay_on_commit", "apply_async_on_commit"}),
)
PROCRASTINATE = SiteKind(
    name="procrastinate",
    packages=frozenset({"procrastinate"}),
    task_decorators=frozenset({"task"}),
    task_methods=frozenset({"defer", "defer_async"}),
    can_join_transaction=True,  # its Django connector defers on Django's own connection
)
DBOS = SiteKind(
    name="dbos",
    packages=frozenset({"dbos"}),
    calls=frozenset({"start_workflow", "start_workflow_async"}),
    task_decorators=frozenset({"workflow"}),
    task_argument_calls=frozenset({"enqueue", "enqueue_async"}),
)
DRAMATIQ = SiteKind(
    name="dramatiq",
    packages=frozenset({"dramatiq", "django_dramatiq"}),
    task_decorators=frozenset({"actor"}),
    task_methods=frozenset({"send", "send_with_options"}),
    message_methods=frozenset({"message", "message_with_options"}),
    client_methods=frozenset({"run", "enqueue"}),
)
RQ = SiteKind(
    name="rq",
    packages=frozenset({"rq", "django_rq"}),
    task_decorators=frozenset({"job"}),
    task_methods=frozenset({"delay"}),
    client_methods=frozenset({"enqueue", "enqueue_call", "enqueue_at", "enqueue_in", "enqueue_many"}),
)
DJANGO_TASKS = SiteKind(
    name="django-tasks",
    packages=frozenset({"django.tasks", "django_tasks"}),
    task_decorators=frozenset({"task"}),
    task_decorator_modules=frozenset({"django.tasks", "django_tasks"}),
    task_methods=frozenset({"enqueue", "aenqueue"}),
    can_join_transaction=True,  # the database backend writes the job row on Django's own connection
)
IN_PROCESS_ASYNC = SiteKind(
    name="in-process-async",
    packages=frozenset({"asyncio", "concurrent.futures", "threading"}),
    task_base_classes=frozenset({"threading.Thread", "threading.Timer"}),
    task_methods=frozenset({"start"}),
    client_methods=frozenset({"create_task", "ensure_future", "submit", "start"}),
    opt_in=True,
)

BUILT_IN: dict[str, SiteKind] = {
    kind.name: kind for kind in (DJANGO, CELERY, PROCRASTINATE, DBOS, DRAMATIQ, RQ, DJANGO_TASKS, IN_PROCESS_ASYNC)
}

#: Methods that return a configured copy of a task: ``task.configure(...).defer(...)``.
TASK_CONFIGURATORS = frozenset({"configure", "s", "si", "signature", "set"})


def resolve_kinds(names: Iterable[str]) -> tuple[SiteKind, ...]:
    """The built-in kinds with these names; an unknown name is a configuration error."""
    names = tuple(names)
    unknown = sorted(set(names) - set(BUILT_IN))
    if unknown:
        raise ValueError(f"unknown site kinds {unknown}; known kinds are {sorted(BUILT_IN)}")
    return tuple(BUILT_IN[name] for name in names)


def kinds_for(imported: Collection[str], configured: Collection[SiteKind] = ()) -> tuple[SiteKind, ...]:
    """The kinds a module among the ``imported`` dotted names enables, plus ``configured``, in built-in order."""
    enabled = {
        kind.name for kind in BUILT_IN.values() if not kind.opt_in and any(kind.enabled_by(name) for name in imported)
    }
    wanted = {kind.name for kind in configured} | enabled
    return tuple(kind for kind in BUILT_IN.values() if kind.name in wanted)


def names(kinds: Collection[SiteKind]) -> list[str]:
    return [kind.name for kind in kinds]
