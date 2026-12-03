"""
Classify a statement that changed rows by what PostgreSQL reports, not by its text.

A prefix check on the SQL (``INSERT``/``UPDATE``/``DELETE``) misses a data-
modifying CTE (``WITH … INSERT``), a leading comment, ``MERGE`` and ``COPY``.
The server's command status (psycopg's ``statusmessage``) names the command
that actually ran and how many rows it affected, whatever the text looked
like. Harness observers that must not miss a write classify it here.
"""

import re
from collections.abc import Callable
from typing import Any

from django.db import connections

from pytest_obligation.models import HarnessModel

#: Commands whose status reports rows written. ``COPY`` counts: ``COPY FROM``
#: inserts rows, and ``COPY TO`` never reaches an execute wrapper as a write.
_ROW_WRITES = frozenset({"INSERT", "UPDATE", "DELETE", "MERGE", "COPY"})
_CREATES_ROWS = frozenset({"INSERT", "MERGE", "COPY"})
#: Statements that can write without their own status saying so, and can run in a
#: transaction block: a function called from a ``SELECT``, or a trigger or a predicate
#: function called from a DML statement that then affects zero rows. They run in a
#: one-statement transaction and are asked whether they wrote.
_TRANSACTIONAL_STATEMENTS = frozenset({"SELECT", "WITH", "VALUES", "INSERT", "UPDATE", "DELETE", "MERGE"})

#: Statements that may commit themselves, so cannot be wrapped: an anonymous ``DO``
#: block may ``COMMIT``, and its status is ``DO`` whatever it wrote. It runs as
#: written and counts as a commit, conservatively: one crash point too many, never
#: one missed. A known gap: ``CALL`` can commit itself too and is not counted, since
#: counting every procedure call would add a crash point for every read-only one.
_SELF_COMMITTING_STATEMENTS = frozenset({"DO"})


class RowWrite(HarnessModel):
    """A statement that changed at least one row."""

    command: str
    rows: int
    target: str

    @property
    def creates_rows(self) -> bool:
        """Whether the command can bring a row into existence (MERGE may insert)."""
        return self.command in _CREATES_ROWS

    def __str__(self) -> str:
        return f"{self.command} {self.target}"


def _target(sql: str) -> str:
    """Best-effort table name for messages; classification never depends on it."""
    words = sql.replace("(", " ").split()
    upper = [word.upper() for word in words]
    for keyword in ("INTO", "UPDATE", "FROM"):
        if keyword in upper and upper.index(keyword) + 1 < len(words):
            return words[upper.index(keyword) + 1].strip('"')
    return "?"


def leading_keyword(sql: str) -> str:
    """The first SQL keyword after comments, whitespace and opening parentheses."""
    keyword = re.match(r"[a-zA-Z]+", statement_text(sql))
    return keyword.group().upper() if keyword else ""


def statement_text(sql: str) -> str:
    """
    The statement as PostgreSQL reads it: leading comments, whitespace and opening parentheses removed.

    Empty when a leading block comment never closes. The one place the harness strips
    SQL comments, so every reader of a statement's first word agrees on it.
    """
    text = sql.lstrip()
    while True:
        if text.startswith("/*"):
            # PostgreSQL permits nested block comments; the first closing
            # delimiter need not finish the leading comment.
            depth = 1
            for delimiter in re.finditer(r"/\*|\*/", text[2:]):
                depth += 1 if delimiter.group() == "/*" else -1
                if depth == 0:
                    text = text[delimiter.end() + 2 :].lstrip()
                    break
            else:
                return ""
        elif text.startswith("--"):
            text = text.partition("\n")[2].lstrip()
        elif text.startswith("("):
            text = text[1:].lstrip()
        else:
            return text


def require_postgresql(alias: str, reading: str, because: str) -> None:
    """
    Refuse, in words, a proof that reads PostgreSQL-specific state on another database.

    Without this a SQLite run fails on a SQL error from inside the harness
    (``pg_current_xact_id_if_assigned`` does not exist), which reads as a
    harness bug rather than as a database the proof cannot serve.
    """
    vendor = connections[alias].vendor
    assert vendor == "postgresql", (
        f"{reading} needs PostgreSQL ({because}), and database {alias!r} is {vendor!r}. "
        f"Run this proof against PostgreSQL, or configure the host for this database"
    )


#: Unqualified SQL keywords and built-in read-only aggregates/expressions that may
#: legally precede ``(`` in a pure read-only ``SELECT`` without invoking a user function.
#: Schema-qualified calls (``schema.func(``) and quoted names (``"func"(``) are always excluded.
_PURE_SELECT_PARENS = frozenset(
    {
        "ALL",
        "AND",
        "ANY",
        "ARRAY",
        "AS",
        "AVG",
        "BETWEEN",
        "CASE",
        "CAST",
        "COALESCE",
        "COUNT",
        "DISTINCT",
        "ELSE",
        "EXCEPT",
        "EXISTS",
        "FILTER",
        "FROM",
        "GREATEST",
        "GROUP",
        "HAVING",
        "ILIKE",
        "IN",
        "INTERSECT",
        "IS",
        "JOIN",
        "LEAST",
        "LIKE",
        "LIMIT",
        "MAX",
        "MIN",
        "NOT",
        "NULLIF",
        "OFFSET",
        "ON",
        "OR",
        "ORDER",
        "OVER",
        "PARTITION",
        "ROW",
        "SELECT",
        "SIMILAR",
        "SOME",
        "SUM",
        "THEN",
        "UNION",
        "USING",
        "VALUES",
        "WHEN",
        "WHERE",
    }
)

_FOR_LOCK_RE = re.compile(r"\bFOR\s+(?:UPDATE|NO\s+KEY\s+UPDATE|SHARE|KEY\s+SHARE)\b", re.IGNORECASE)
_INTO_RE = re.compile(r"\bINTO\b", re.IGNORECASE)
_BEFORE_PAREN_RE = re.compile(r'(?:(\.\s*)|(")|(\b[A-Za-z_][A-Za-z0-9_]*))\s*\(')
_SQL_TOKEN_RE = re.compile(r'("(?:""|[^"])*")|([A-Za-z_][A-Za-z0-9_]*)|([(),.;])|(\S)')
_AFTER_FROM_KEYWORDS = frozenset(
    {
        "WHERE",
        "GROUP",
        "HAVING",
        "WINDOW",
        "UNION",
        "INTERSECT",
        "EXCEPT",
        "ORDER",
        "LIMIT",
        "OFFSET",
        "FETCH",
        "FOR",
        "ON",
        "USING",
        "JOIN",
        "INNER",
        "LEFT",
        "RIGHT",
        "FULL",
        "CROSS",
        "NATURAL",
    }
)
_UNSAFE_SELECT_KEYWORDS = frozenset({"LATERAL", "TABLE", "XMLTABLE", "JSON_TABLE", "WITH"})
_CACHE_INVALIDATING_STATEMENTS = frozenset({"CREATE", "ALTER", "DROP", "SET", "RESET", "DISCARD"})


def _strip_comments_and_strings(sql: str) -> str | None:
    """Strip SQL comments and blank single-quoted literals; return None on syntax too exotic for the fast path."""
    out: list[str] = []
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if ch == "$":
            # Dollar-quoted string or parameter syntax: take the safe slow path.
            return None
        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            nl = sql.find("\n", i + 2)
            out.append(" ")
            if nl == -1:
                break
            i = nl + 1
            continue
        if ch == "/" and i + 1 < n and sql[i + 1] == "*":
            depth = 1
            j = i + 2
            while j < n and depth > 0:
                if sql[j] == "/" and j + 1 < n and sql[j + 1] == "*":
                    depth += 1
                    j += 2
                elif sql[j] == "*" and j + 1 < n and sql[j + 1] == "/":
                    depth -= 1
                    j += 2
                else:
                    j += 1
            if depth != 0:
                return None
            out.append(" ")
            i = j
            continue
        if ch in ("E", "e") and i + 1 < n and sql[i + 1] == "'":
            # Escaped string literal: take the safe slow path rather than duplicating backslash rules.
            return None
        if ch == "'":
            j = i + 1
            while j < n:
                if sql[j] == "'":
                    if j + 1 < n and sql[j + 1] == "'":
                        j += 2
                        continue
                    break
                j += 1
            else:
                return None
            out.append("''")
            i = j + 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _select_relations(cleaned: str) -> tuple[str, ...] | None:
    """Return all ``FROM``/``JOIN`` relation names in a simple ``SELECT``, or ``None`` if ambiguous."""
    tokens: list[tuple[str, str]] = []
    for match in _SQL_TOKEN_RE.finditer(cleaned):
        qident, ident, punct, other = match.groups()
        if qident is not None:
            tokens.append(("QIDENT", qident))
        elif ident is not None:
            tokens.append(("IDENT", ident))
        elif punct is not None:
            tokens.append(("PUNCT", punct))
        elif other is not None:
            tokens.append(("OTHER", other))

    relations: list[str] = []
    for i, (kind, value) in enumerate(tokens):
        if kind != "IDENT":
            continue
        upper = value.upper()
        if i > 0 and tokens[i - 1] == ("PUNCT", "."):
            continue
        if upper in _UNSAFE_SELECT_KEYWORDS:
            return None
        if upper not in {"FROM", "JOIN"}:
            continue
        if upper == "FROM" and i > 0 and tokens[i - 1][0] == "IDENT" and tokens[i - 1][1].upper() == "DISTINCT":
            continue
        j = i + 1
        if j >= len(tokens) or tokens[j][0] not in {"IDENT", "QIDENT"}:
            return None
        if tokens[j][0] == "IDENT" and tokens[j][1].upper() in {"ONLY", "LATERAL", "SELECT", "VALUES"}:
            return None
        rel = tokens[j][1]
        j += 1
        if j + 1 < len(tokens) and tokens[j] == ("PUNCT", ".") and tokens[j + 1][0] in {"IDENT", "QIDENT"}:
            rel = f"{rel}.{tokens[j + 1][1]}"
            j += 2
            if j < len(tokens) and tokens[j] == ("PUNCT", "."):
                return None
        if j < len(tokens) and tokens[j] == ("PUNCT", "("):
            return None
        relations.append(rel)
        # Skip an optional table alias and reject comma-joins so every referenced relation is inspected.
        if j < len(tokens) and tokens[j][0] == "IDENT" and tokens[j][1].upper() == "AS":
            j += 2
        elif j < len(tokens) and (
            tokens[j][0] == "QIDENT" or (tokens[j][0] == "IDENT" and tokens[j][1].upper() not in _AFTER_FROM_KEYWORDS)
        ):
            j += 1
        if j < len(tokens) and tokens[j] in {("PUNCT", ","), ("PUNCT", "(")}:
            return None
    return tuple(relations)


def pure_select_relations(sql: str) -> tuple[str, ...] | None:
    """
    Extract referenced relation names if ``sql`` is syntactically a pure read-only ``SELECT``, else ``None``.

    Syntactic purity alone does not prove read-only execution: a view, foreign
    table, rule, or row-level security policy can invoke a volatile function
    that commits rows. Callers must still verify that every returned relation is
    an ordinary base table without RLS or rules before skipping the server-side
    transaction-ID probe.
    """
    cleaned = _strip_comments_and_strings(sql)
    if cleaned is None:
        return None
    if ";" in cleaned or _INTO_RE.search(cleaned) or _FOR_LOCK_RE.search(cleaned):
        return None
    for match in _BEFORE_PAREN_RE.finditer(cleaned):
        dot, quote, ident = match.groups()
        if dot or quote:
            return None
        assert ident is not None
        start = match.start(3)
        prev = start - 1
        while prev >= 0 and cleaned[prev].isspace():
            prev -= 1
        if prev >= 0 and cleaned[prev] == ".":
            return None
        if ident.upper() not in _PURE_SELECT_PARENS:
            return None
    return _select_relations(cleaned)


def is_pure_read_select(sql: str) -> bool:
    """
    Conservative syntactic check: True only when ``sql`` is a simple ``SELECT`` without functions, ``INTO``, or locks.

    Does not inspect PostgreSQL catalog metadata; :func:`execute_reporting_autocommit_write`
    additionally verifies via ``pg_class`` that every referenced relation is an
    ordinary base table without RLS or rules before skipping the transaction-ID probe.
    """
    return pure_select_relations(sql) is not None


def _all_plain_base_tables(database: Any, relations: tuple[str, ...], cache: set[str]) -> bool:
    """Verify via ``pg_catalog.pg_class`` that every relation is an ordinary base table with no RLS, rules, or children."""
    if not relations:
        return True
    unseen = list(dict.fromkeys(rel for rel in relations if rel not in cache))
    if not unseen:
        return True
    try:
        with database.cursor() as cursor:
            cursor.execute(
                "SELECT t.name, c.relkind, c.relrowsecurity, c.relhasrules, c.relhassubclass "
                "FROM unnest(%s::text[]) AS t(name) "
                "LEFT JOIN pg_catalog.pg_class c ON c.oid = to_regclass(t.name)",
                (unseen,),
            )
            rows = cursor.fetchall()
    except Exception:  # noqa: BLE001
        return False
    if len(rows) != len(unseen):
        return False
    verified: list[str] = []
    for name, relkind, relrowsecurity, relhasrules, relhassubclass in rows:
        if isinstance(relkind, bytes):
            relkind = relkind.decode("ascii", errors="ignore")
        if relkind != "r" or relrowsecurity or relhasrules or relhassubclass:
            return False
        verified.append(name)
    cache.update(verified)
    return True


def execute_reporting_autocommit_write(
    execute: Callable[..., Any],
    sql: str,
    params: Any,
    many: bool,
    context: dict[str, Any],
    *,
    plain_tables: set[str] | None = None,
) -> tuple[Any, bool]:
    """
    Run one statement without taking over its transaction, and report whether it committed a write.

    A write made inside a function reports the command status of the ``SELECT``
    that called it (``SELECT procrastinate_defer_jobs_v1(...)`` reads as
    ``SELECT 1``), so :func:`row_write` cannot see it. A view backed by a
    volatile function, a row-level security policy, or a trigger/predicate on a
    zero-row DML statement can write the same way. In autocommit, statements
    that can write therefore run in an explicit single-statement transaction,
    and PostgreSQL's transaction-id assignment decides: an xid is assigned
    exactly when the transaction wrote (a row lock or an explicit allocation
    assigns one too, so this can only over-count a boundary, never miss one).
    Literal liveness checks and syntactically pure ``SELECT`` queries whose
    referenced relations are verified via ``pg_class`` to be ordinary base
    tables without RLS, rules, or inheritance skip the wrapper so ordinary
    table reads pay one database round-trip instead of four. Other statements
    report through their command status, which also keeps utility statements
    that refuse a transaction block out of one.

    A transaction someone else owns is never begun or ended here. The server's
    own transaction status is consulted as well as Django's autocommit flag,
    because a raw ``BEGIN`` does not update the flag. Inside such a transaction
    the statement runs as written, and only a SQL ``COMMIT`` (or ``END``) counts,
    at the boundary where it happens.
    """
    connection = context["connection"]
    database = connection.connection
    assert database is not None, "an executing Django statement must have an open PostgreSQL connection"
    # psycopg 2 reports an int and psycopg 3 an IntEnum; IDLE is 0 in both.
    in_transaction = int(database.info.transaction_status) != 0
    keyword = leading_keyword(sql)
    if plain_tables is not None and keyword in _CACHE_INVALIDATING_STATEMENTS:
        plain_tables.clear()
    if in_transaction or not connection.get_autocommit():
        result = execute(sql, params, many, context)
        committed = in_transaction and context["cursor"].statusmessage == "COMMIT"
        if committed and plain_tables is not None:
            plain_tables.clear()
        return result, committed
    if keyword in _SELF_COMMITTING_STATEMENTS:
        if plain_tables is not None:
            plain_tables.clear()
        return execute(sql, params, many, context), True
    if keyword not in _TRANSACTIONAL_STATEMENTS:
        if plain_tables is not None:
            plain_tables.clear()
        result = execute(sql, params, many, context)
        return result, row_write(sql, context["cursor"]) is not None
    if not many and sql.strip().upper() == "SELECT 1":
        return execute(sql, params, many, context), False
    if not many and keyword == "SELECT" and plain_tables is not None:
        relations = pure_select_relations(sql)
        if relations is not None and _all_plain_base_tables(database, relations, plain_tables):
            return execute(sql, params, many, context), False
    _run(database, "BEGIN")
    try:
        result = execute(sql, params, many, context)
        (wrote,) = _run(database, "SELECT pg_current_xact_id_if_assigned() IS NOT NULL", fetch=True)
    except BaseException:
        _run(database, "ROLLBACK")
        raise
    _run(database, "COMMIT")
    return result, bool(wrote)


def _run(database: Any, sql: str, *, fetch: bool = False) -> Any:
    """
    One statement on the raw driver connection, through a DB-API cursor.

    Every PostgreSQL driver has ``cursor()``; only psycopg 3 also has the
    ``connection.execute()`` shortcut, and Django runs on psycopg2 too.
    """
    with database.cursor() as cursor:
        cursor.execute(sql)
        return cursor.fetchone() if fetch else None


def row_write(sql: str, cursor: Any) -> RowWrite | None:
    """
    The rows the statement just executed on ``cursor`` wrote, or ``None``.

    ``cursor`` is the Django cursor an execute wrapper receives; its
    ``statusmessage`` comes from the psycopg cursor underneath (for example
    ``"INSERT 0 1"``, ``"UPDATE 3"``). A statement that affected no rows is not
    a write: a guarded ``UPDATE … WHERE`` that matches nothing changed nothing.
    """
    status = (cursor.statusmessage or "").split()
    if not status or status[0] not in _ROW_WRITES:
        return None
    rows = int(status[-1]) if status[-1].isdigit() else 0
    return RowWrite(command=status[0], rows=rows, target=_target(sql)) if rows else None
