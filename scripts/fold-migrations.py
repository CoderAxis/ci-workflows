#!/usr/bin/env python3
"""Fold a repository's migration chain into one base file, and prove the two are the same.

WHAT A FOLD IS

    schema/migrations/000001_init.up.sql            schema/migrations/000005_baseline.up.sql
    schema/migrations/000002_table_comments.up.sql   ->
    ...
    schema/migrations/000005_list_indexes.up.sql

One file that creates the schema the chain leaves. It keeps the version of the last
migration it replaces, so the next migration has the same number in a database that ran
the chain and in one that ran the fold. Its leading comment names every migration it
replaces and the SHA-256 of the bytes the databases applied:

    -- dbmigrate:folded sha256:<64 hex> 000001_init.up.sql

platform-shared-go's dbmigrate reads those lines. A database that ran the whole chain is
left as it is, an empty one runs the fold, and one the chain stopped part-way is refused.

COMMANDS

    write   build the chain in a scratch database, dump it, and replace the chain's files
            with one base file and its .down.sql.
    check   prove the base file in the working tree stands for the chain on the base branch.
            Does nothing when the working tree does not fold anything.

`check` is what makes a fold safe to merge, and it trusts nothing the fold says:

  1. the fold names exactly the migrations the base branch has, by checksum, and the
     latest release has them all: no environment has run a migration that was never
     released, so each would refuse the fold;
  2. a database built from the fold and one built from the chain have the same pg_dump,
     object for object, grants included, whether the database was empty or set up the way
     a deployment is, with default privileges that hand the application every right on
     every new object before a migration takes some back. Indexes and foreign keys are also
     made in the same order, which a dump does not show: PostgreSQL checks them in it, so it
     decides which error a row that breaks two of them gets;
  3. they hold the same rows, ids and timestamps the database makes up aside;
  4. the database built from the chain, migrated by this build, is not touched;
  5. the fold's down leaves nothing behind, and up again gives the same schema.

Both commands migrate through the repository's own schema.GooseUpDSN, so what is proved is
what a deploy runs. They create and drop databases named fold_* on the server --server names
(default $TEST_DATABASE_URL), and the roles the migrations grant to when they exist. Point
it at a throwaway server only.
"""
from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

MIGRATIONS = Path("schema/migrations")
UP = re.compile(r"^(\d{6})_[a-z0-9_]+\.up\.sql$")
FOLDED = re.compile(r"^-- dbmigrate:folded sha256:([0-9a-f]{64}) (\S+)$", re.M)
BOOKKEEPING = ("goose_db_version", "schema_migration_provenance")


class FoldError(Exception):
    """Something the person running this has to fix; printed without a traceback."""


def run(cmd: list[str], *, cwd: Path | None = None, env: dict | None = None, stdin: str | None = None) -> str:
    p = subprocess.run(cmd, cwd=cwd, env={**os.environ, **(env or {})}, input=stdin,
                       capture_output=True, text=True)
    if p.returncode != 0:
        raise FoldError(f"{cmd[0]} failed:\n{(p.stderr or p.stdout).strip()}")
    return p.stdout


# ---------------------------------------------------------------------------
# The scratch server
# ---------------------------------------------------------------------------

# Stands for a role no migration names. What it lacks was taken from everyone.
ANY_ROLE = "fold_any_role"


class Server:
    def __init__(self, url: str):
        self.url = url

    def dsn(self, db: str) -> str:
        u = urlsplit(self.url)
        return urlunsplit(u._replace(path=f"/{db}"))

    def query(self, db: str, sql: str) -> list[list[str]]:
        """Rows as text. \\x1f and \\x1e cannot occur in anything a schema holds."""
        out = run(["psql", self.dsn(db), "-XqAt", "-v", "ON_ERROR_STOP=1",
                   "-F", "\x1f", "-R", "\x1e", "-f", "-"], stdin=sql)
        out = out.removesuffix("\n")
        return [r.split("\x1f") for r in out.split("\x1e")] if out else []

    def create(self, db: str) -> None:
        self.drop(db)
        self.query("postgres", f'CREATE DATABASE "{db}"')

    def drop(self, db: str) -> None:
        self.query("postgres", f'DROP DATABASE IF EXISTS "{db}" WITH (FORCE)')

    def create_deployed(self, db: str, roles: set[str]) -> None:
        """A database as a platform's role bootstrap leaves it before the first migration:
        whatever is created from then on, these roles hold every right on."""
        self.create(db)
        for role in sorted(roles | {ANY_ROLE}):
            for kind in ("TABLES", "SEQUENCES", "FUNCTIONS", "SCHEMAS"):
                self.query(db, f'ALTER DEFAULT PRIVILEGES GRANT ALL ON {kind} TO "{role}"')

    def ensure_roles(self, roles: set[str]) -> None:
        roles = roles | {ANY_ROLE}
        have = {r[0] for r in self.query("postgres", "SELECT rolname FROM pg_roles")}
        for role in sorted(roles - have):
            self.query("postgres", f'CREATE ROLE "{role}" NOLOGIN')


MIGRATE_GO = """package main

import (
	"context"
	"database/sql"
	"log"
	"os"

	"github.com/coderaxis/platform-shared-go/platform/dbmigrate"
	_ "github.com/jackc/pgx/v5/stdlib"

	schemapkg "%s/schema"
)

func main() {
	ctx, dsn := context.Background(), os.Args[2]
	var err error
	switch os.Args[1] {
	case "up":
		err = schemapkg.GooseUpDSN(ctx, dsn)
	case "down":
		var db *sql.DB
		if db, err = sql.Open("pgx", dsn); err == nil {
			err = dbmigrate.DownTo(ctx, db, 0, schemapkg.MigrationOptions())
		}
	}
	if err != nil {
		log.Fatal(err)
	}
}
"""


class Repo:
    """A checkout whose schema package can be migrated with."""

    def __init__(self, root: Path, gowork: str = "off"):
        self.root = root.resolve()
        # A workspace above the checkout would swap in modules the repository does not pin,
        # so there is none unless one is asked for.
        self.env = {"GOWORK": gowork}

    def migrations(self) -> dict[str, bytes]:
        d = self.root / MIGRATIONS
        return {p.name: p.read_bytes() for p in sorted(d.glob("*.up.sql")) if UP.match(p.name)}

    def migrate(self, server: Server, db: str, direction: str = "up") -> None:
        # Not `go run`, which keeps every binary it makes in the build cache.
        gen = self.root / ".fold-migrations-gen"
        with tempfile.TemporaryDirectory(prefix="fold-") as tmp:
            binary = Path(tmp) / "migrate"
            module = run(["go", "list", "-m"], cwd=self.root, env={"GOWORK": "off"}).strip()
            gen.mkdir(exist_ok=True)
            try:
                (gen / "main.go").write_text(MIGRATE_GO % module)
                run(["go", "build", "-o", str(binary), "./" + gen.name], cwd=self.root, env=self.env)
            finally:
                shutil.rmtree(gen)
            run([str(binary), direction, server.dsn(db)])


def granted_roles(migrations: dict[str, bytes]) -> set[str]:
    """Roles a migration grants to only where they exist. They must exist here, or the
    dump has no grants and a fold that lost them would still compare equal."""
    text = "\n".join(b.decode() for b in migrations.values())
    return set(re.findall(r"rolname\s*=\s*'(\w+)'", text)) | \
        set(re.findall(r"\bapp_role\s+TEXT\s*:=\s*'(\w+)'", text, re.I))


# ---------------------------------------------------------------------------
# Reading SQL without misreading what is inside quotes
# ---------------------------------------------------------------------------

LITERAL = re.compile(r"""
      (?:[Ee])'(?:[^'\\]|''|\\.)*'        # E'...'
    | '(?:[^']|'')*'                      # '...'
    | (\$\w*\$).*?\1                      # $tag$...$tag$
    | "(?:[^"]|"")*"                      # "..."
""", re.X | re.S)


class Masked:
    """SQL with every literal and quoted name replaced by a \\x00n\\x00 token, so a
    regular expression can only ever match code."""

    def __init__(self, sql: str):
        self.literals: list[str] = []
        self.code = LITERAL.sub(self._mask, sql)

    def _mask(self, m: re.Match) -> str:
        self.literals.append(m.group(0))
        return f"\x00{len(self.literals) - 1}\x00"

    def sub(self, pattern: str, repl, flags: int = 0) -> None:
        self.code = re.sub(pattern, repl, self.code, flags=flags)

    def text(self, code: str | None = None) -> str:
        return re.sub("\x00(\\d+)\x00", lambda m: self.literals[int(m.group(1))],
                      self.code if code is None else code)


def statements(sql: str) -> list[str]:
    m = Masked(sql)
    return [m.text(s).strip() for s in m.code.split(";") if s.strip()]


# ---------------------------------------------------------------------------
# pg_dump, as objects
# ---------------------------------------------------------------------------

@dataclass
class Obj:
    kind: str       # pg_dump's Type
    name: str       # pg_dump's Name
    schema: str
    sql: str

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.kind, self.schema, self.name)

    @property
    def table(self) -> str:
        """The table an object belongs to: pg_dump names those '<table> <object>'."""
        return f"{self.schema}.{self.name.split(' ')[0]}"


HEADER = re.compile(r"^-- Name: (.*); Type: ([A-Z ]+); Schema: (\S+); Owner: .*$", re.M)


def dump(server: Server, db: str) -> list[Obj]:
    """Every object but the migration bookkeeping and the partitions, which are data's
    business: which of them exist depends on the day the database was made."""
    skip = [r[0] for r in server.query(db, """
        SELECT format('%I.%I', n.nspname, c.relname) FROM pg_class c
          JOIN pg_namespace n ON n.oid = c.relnamespace WHERE c.relispartition AND c.relkind IN ('r','p')""")]
    skip += [f"*.{t}" for t in BOOKKEEPING]
    out = run(["pg_dump", "--schema-only", "--no-owner", *[f"--exclude-table={s}" for s in skip], server.dsn(db)])
    heads = list(HEADER.finditer(out))
    objs = []
    for i, h in enumerate(heads):
        end = heads[i + 1].start() if i + 1 < len(heads) else len(out)
        objs.append(Obj(h.group(2), h.group(1), h.group(3), strip_dump_noise(out[h.end():end])))
    return objs


def strip_dump_noise(block: str) -> str:
    """The statements between two pg_dump headers. Only whole lines before the first
    statement and after the last are noise, so nothing inside a literal is looked at."""
    noise = re.compile(r"^(--.*|SET default_\w+ = .*;|\\(un)?restrict .*|)$")
    lines = block.split("\n")
    while lines and noise.match(lines[0]):
        lines.pop(0)
    while lines and noise.match(lines[-1]):
        lines.pop()
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Writing the schema the way a person would
# ---------------------------------------------------------------------------
#
# pg_dump is complete but not readable: it qualifies every name, spells types out, casts
# every literal and sets a table's keys in statements far below it. Each rewrite here has
# to parse back to the same thing, and `prove` holds it to that: a rewrite that changed
# meaning shows up as a difference between the two dumps.

@dataclass
class Catalog:
    """What the dump does not say outright."""
    order: dict[str, int]                    # schema.table, schema.index, schema.table.foreign_key -> creation order
    columns: dict[str, dict[str, str]]       # schema.table -> column -> type
    shadowed: set[str]                       # names that pg_catalog has too
    early: set[str]                          # functions the tables' own definitions call
    late: set[str]                           # functions whose signature names a table
    partitions: list[tuple[str, str, str, str]] = field(default_factory=list)
    own_indexes: dict[str, list[tuple[str, str]]] = field(default_factory=dict)  # partition -> (name, definition)


def catalog(server: Server, db: str) -> Catalog:
    # With no search path a type is spelled as pg_dump spells it.
    q = lambda sql: server.query(db, "SET search_path = ''; " + sql)  # noqa: E731
    order = {r[0]: int(r[1]) for r in q("""
        SELECT n.nspname || '.' || c.relname, c.oid FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
         WHERE c.relkind IN ('r','p','v','m','S','i','I') AND n.nspname !~ '^(pg_|information_schema)'
        UNION ALL
        SELECT n.nspname || '.' || c.relname || '.' || k.conname, k.oid
          FROM pg_constraint k JOIN pg_class c ON c.oid = k.conrelid JOIN pg_namespace n ON n.oid = c.relnamespace
         WHERE k.contype = 'f' AND n.nspname !~ '^(pg_|information_schema)'""")}
    columns: dict[str, dict[str, str]] = {}
    for table, col, typ in q("""
        SELECT n.nspname || '.' || c.relname, a.attname, format_type(a.atttypid, NULL)
          FROM pg_attribute a JOIN pg_class c ON c.oid = a.attrelid JOIN pg_namespace n ON n.oid = c.relnamespace
         WHERE c.relkind IN ('r','p') AND a.attnum > 0 AND NOT a.attisdropped
           AND n.nspname !~ '^(pg_|information_schema)'"""):
        columns.setdefault(table, {})[col] = typ
    shadowed = {r[0] for r in q("""
        SELECT proname FROM pg_proc WHERE pronamespace = 'public'::pg_catalog.regnamespace
           AND proname IN (SELECT proname FROM pg_proc WHERE pronamespace = 'pg_catalog'::regnamespace)
        UNION SELECT relname FROM pg_class WHERE relnamespace = 'public'::pg_catalog.regnamespace
           AND relname IN (SELECT relname FROM pg_class WHERE relnamespace = 'pg_catalog'::regnamespace)
        UNION SELECT typname FROM pg_type WHERE typnamespace = 'public'::pg_catalog.regnamespace
           AND typname IN (SELECT typname FROM pg_type WHERE typnamespace = 'pg_catalog'::regnamespace)""")}
    signature = "n.nspname || '.' || p.proname || '(' || oidvectortypes(p.proargtypes) || ')'"
    early = {r[0] for r in q(f"""
        SELECT DISTINCT {signature}
          FROM pg_depend d JOIN pg_proc p ON p.oid = d.refobjid AND d.refclassid = 'pg_proc'::regclass
          JOIN pg_namespace n ON n.oid = p.pronamespace
         WHERE d.classid IN ('pg_attrdef'::regclass, 'pg_constraint'::regclass, 'pg_class'::regclass)
           AND NOT EXISTS (SELECT 1 FROM pg_depend e WHERE e.objid = p.oid AND e.deptype = 'e')""")}
    late = {r[0] for r in q(f"""
        SELECT {signature} FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
         WHERE n.nspname !~ '^(pg_|information_schema)' AND EXISTS (
               SELECT 1 FROM unnest(p.proargtypes::oid[] || coalesce(p.proallargtypes, '{{}}') || p.prorettype) t
                 JOIN pg_type y ON y.oid = t LEFT JOIN pg_type el ON el.oid = y.typelem
                WHERE y.typrelid <> 0 OR el.typrelid <> 0)""")}
    partitions = [tuple(r) for r in q("""
        SELECT pn.nspname || '.' || p.relname, c.relname, pg_get_expr(c.relpartbound, c.oid), cn.nspname
          FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid JOIN pg_class p ON p.oid = i.inhparent
          JOIN pg_namespace pn ON pn.oid = p.relnamespace JOIN pg_namespace cn ON cn.oid = c.relnamespace
         WHERE p.relkind = 'p' ORDER BY c.oid""")]
    own: dict[str, list[tuple[str, str]]] = {}
    for part, name, definition in q(OWN_INDEXES):
        own.setdefault(part, []).append((name, definition))
    return Catalog(order, columns, shadowed, early, late, partitions, own)


# The indexes a partition has that its table does not: a rule the table cannot hold, such as
# uniqueness over columns without the partition key.
OWN_INDEXES = """
    SELECT c.relname, x.relname, pg_get_indexdef(x.oid) FROM pg_class c
      JOIN pg_index i ON i.indrelid = c.oid JOIN pg_class x ON x.oid = i.indexrelid
     WHERE c.relispartition AND c.relkind = 'r' AND NOT x.relispartition ORDER BY c.oid, x.oid"""


OPERATOR = r"(?:=|<>|~\*?|!~\*?|~~\*?|!~~\*?|<=?|>=?|->>?|#>>?)"


def tidy(sql: str, cat: Catalog, table: str = "") -> str:
    """One statement from pg_dump, as it would have been written by hand."""
    m = Masked(sql)
    m.sub(r"\bpublic\.(?=(\w+|\x00))", lambda x: x.group(0) if x.group(1) in cat.shadowed else "")
    m.sub(r"\bcharacter varying\b", "varchar")
    m.sub(r"\btimestamp with time zone\b", "timestamptz")
    m.sub(r"\btimestamp without time zone\b", "timestamp")
    m.sub(r"(ALTER TABLE|REFERENCES|ON) ONLY ", r"\1 ")

    # A varchar column compares as text, and pg_dump says so each time: (status)::text.
    varchars = [c for c, t in cat.columns.get(table, {}).items() if t == "character varying"]
    if varchars:
        named = [f"\x00{i}\x00" for i, l in enumerate(m.literals) if l.strip('"') in varchars and l[0] == '"']
        col = "|".join([re.escape(c) for c in varchars] + named)
        m.sub(rf"\(({col})\)::text (=|<>) (ANY|ALL) \(\((ARRAY\[[^\]]*::varchar\])\)::text\[\]\)", r"\1 \2 \3 (\4)")
        m.sub(rf"\(({col})\)::text(?= {OPERATOR} \x00\d+\x00::text)", r"\1")

    # x = ANY (ARRAY['a'::text, 'b'::text]) is what x IN ('a', 'b') is stored as.
    def in_list(x: re.Match) -> str:
        items = [re.sub(r"::[\w. ]+$", "", i) for i in x.group(3).split(", ")]
        if len(items) < 2:
            return x.group(0)
        return f"{'IN' if x.group(1) == '=' else 'NOT IN'} ({', '.join(items)})"
    item = r"(?:\x00\d+\x00::[\w. ]+|-?\d+)"
    m.sub(rf"(=|<>) (ANY|ALL) \(ARRAY\[({item}(?:, {item})*)\]\)",
          lambda x: in_list(x) if (x.group(1), x.group(2)) in (("=", "ANY"), ("<>", "ALL")) else x.group(0))

    # A literal next to an operator, or handed to current_setting, is text unless told otherwise.
    m.sub(rf"({OPERATOR} \x00\d+\x00)::text\b(?!\[)", r"\1")
    m.sub(r"(current_setting\(\x00\d+\x00)::text\b", r"\1")

    m.code = unwrap(row_distinct(between(m.code)))
    return m.text()


def row_distinct(code: str) -> str:
    """(((a IS DISTINCT FROM b) OR (c ...)) OR (e ...)) -> ((a, c, e) IS DISTINCT FROM (b, d, f)).
    ORs written out are stored side by side; only a row comparison nests them."""
    def terms(i: int) -> list[tuple[str, str]] | None:
        end = matching(code, i)
        a = matching(code, i + 1) if code[i + 1] == "(" else end
        if code.startswith(" OR (", a + 1) and a < end:
            if matching(code, a + 5) != end - 1:
                return None
            left, right = terms(i + 1), terms(a + 5)
            return left + right if left and right and len(right) == 1 else None
        pair = code[i + 1:end].split(" IS DISTINCT FROM ")
        return [(pair[0], pair[1])] if len(pair) == 2 and " OR " not in code[i:end] and " AND " not in code[i:end] else None
    pos = 0
    while (i := code.find("(((", pos)) >= 0:
        pos = i + 1
        found = terms(i)
        if found and len(found) > 2:
            old, new = (", ".join(side) for side in zip(*found))
            code = f"{code[:i]}(({old}) IS DISTINCT FROM ({new})){code[matching(code, i) + 1:]}"
    return code


def between(code: str) -> str:
    """((x >= 1) AND (x <= 9)) -> (x BETWEEN 1 AND 9), which is how it was written: as two
    terms of a longer AND it would have no parentheses of its own. Left as two terms it
    parses into that longer AND, and is no longer the same expression."""
    pos = 0
    while (i := code.find("((", pos)) >= 0:
        pos = i + 1
        a = matching(code, i + 1)
        if not code.startswith(" AND (", a + 1):
            continue
        b = matching(code, a + 6)
        low, high = code[i + 2:a].split(" >= "), code[a + 7:b].split(" <= ")
        if code[b + 1:b + 2] == ")" and len(low) == len(high) == 2 and low[0] == high[0]:
            code = f"{code[:i + 1]}{low[0]} BETWEEN {low[1]} AND {high[1]}{code[b + 1:]}"
    return code


def unwrap(code: str) -> str:
    """CHECK ((a > 0)) -> CHECK (a > 0), and WHERE (a > 0) -> WHERE a > 0."""
    pos = 0
    while x := re.compile(r"\b(CHECK|USING|WHERE) \(").search(code, pos):
        pos, outer = x.end(), x.end() - 1
        close = matching(code, outer)
        if x.group(1) == "WHERE":
            code = code[:outer] + code[outer + 1:close] + code[close + 1:]
            pos = outer
        elif code[pos] == "(" and matching(code, pos) == close - 1:
            code = code[:outer] + code[pos:close] + code[close + 1:]
            pos = outer
    return code


def matching(code: str, i: int) -> int:
    depth = 0
    for j in range(i, len(code)):
        depth += (code[j] == "(") - (code[j] == ")")
        if depth == 0:
            return j
    raise FoldError(f"unbalanced parentheses in: {code[i:i + 80]}")


SECTION = "-- " + "=" * 75


def section(title: str) -> str:
    return f"{SECTION}\n-- {title}\n{SECTION}"


def goose(stmt: str) -> str:
    """One statement as goose must see it. goose reads lines: a statement ends where a line
    ends with a semicolon, and -- starts a comment, inside a literal or not. A statement
    either of those would misread has to be fenced."""
    stmt = stmt.rstrip().rstrip(";") + ";"
    if "--" in stmt or any(l.rstrip().endswith(";") for l in stmt.split("\n")[:-1]):
        return f"-- +goose StatementBegin\n{stmt}\n-- +goose StatementEnd"
    return stmt


@dataclass
class Table:
    name: str                 # schema.table
    create: Obj
    inline: list[str] = field(default_factory=list)      # keys and foreign keys, written in the table
    after: list[str] = field(default_factory=list)       # indexes, comments, triggers, row security


def qualified(name: str, schema: str, cat: Catalog) -> str:
    return name if schema == "public" and name not in cat.shadowed else f"{schema}.{name}"


def render(objs: list[Obj], cat: Catalog, taken: Withheld, seeds: list[str], header: str) -> tuple[str, str]:
    """The base file and its teardown."""
    by_kind: dict[str, list[Obj]] = {}
    for o in objs:
        by_kind.setdefault(o.kind, []).append(o)
    take = lambda *kinds: [o for k in kinds for o in by_kind.pop(k, [])]  # noqa: E731
    born = lambda o: cat.order.get(f"{o.schema}.{o.name}", 0)             # noqa: E731

    comments: dict[str, list[Obj]] = {}
    for o in take("COMMENT"):
        kind, _, rest = o.name.partition(" ")
        owner = {"TABLE": lambda: rest, "VIEW": lambda: rest, "COLUMN": lambda: rest.rsplit(".", 1)[0],
                 "INDEX": lambda: "INDEX " + rest, "FUNCTION": lambda: "FUNCTION " + rest.split("(")[0],
                 "EXTENSION": lambda: "EXTENSION"}.get(kind)
        target = owner() if owner else rest.split(" ON ")[-1] if " ON " in rest else o.name
        key = target if target == "EXTENSION" or " " in target and kind in ("INDEX", "FUNCTION") else f"{o.schema}.{target}"
        comments.setdefault(key, []).append(o)
    if any(o.schema != "-" for o in comments.pop("EXTENSION", [])):
        raise FoldError("a comment on an extension names a schema")

    tables = {f"{o.schema}.{o.name}": Table(f"{o.schema}.{o.name}", o)
              for o in sorted(take("TABLE"), key=born)}
    place = {t: i for i, t in enumerate(tables)}
    top, late, foreign = [], [], []

    for o in take("SCHEMA"):
        top.append(o.sql.replace("CREATE SCHEMA", "CREATE SCHEMA IF NOT EXISTS"))
    for o in take("EXTENSION"):
        top.append(re.sub(r" WITH SCHEMA public;$", ";", o.sql))
    types = [tidy(o.sql, cat) for o in take("TYPE", "DOMAIN")]

    # Sequences: the one a serial column owns goes into the column; any other stands alone.
    sequences = {f"{o.schema}.{o.name}": o for o in take("SEQUENCE")}
    owned = {o.name: o for o in take("SEQUENCE OWNED BY")}
    column: dict[tuple[str, str], str] = {}                 # (table, column) -> its new tail
    for key, o in list(sequences.items()):
        x = re.match(r"ALTER TABLE (\S+) ALTER COLUMN (\w+) ADD GENERATED (ALWAYS|BY DEFAULT) AS IDENTITY", o.sql)
        if x:
            if re.sub(r"\s+", " ", o.sql.split("(", 1)[1]) != \
                    f" SEQUENCE NAME {key} START WITH 1 INCREMENT BY 1 NO MINVALUE NO MAXVALUE CACHE 1 );":
                raise FoldError(f"identity column with its own sequence settings: {o.sql}")
            column[(x.group(1), x.group(2))] = f"GENERATED {x.group(3)} AS IDENTITY"
            del sequences[key]
    for o in take("DEFAULT"):
        table, col = o.table, o.name.split(" ")[1]
        seq = f"{table.split('.')[1]}_{col}_seq"
        key = f"{o.schema}.{seq}"
        plain = f"CREATE SEQUENCE {key} START WITH 1 INCREMENT BY 1 NO MINVALUE NO MAXVALUE CACHE 1;"
        if f"nextval('{key}'::regclass)" in o.sql and seq in owned and \
                re.sub(r"\s+", " ", sequences[key].sql) == plain and cat.columns[table][col] == "bigint":
            column[(table, col)] = "bigserial"
            del sequences[key], owned[seq]
        else:
            default = re.search(r"SET DEFAULT (.*);$", o.sql, re.S).group(1)
            column[(table, col)] = "DEFAULT " + default.replace("'public.", "'")
    sequence_sql = [tidy(o.sql, cat) for o in sequences.values()]
    foreign += [tidy(o.sql, cat) for o in owned.values()]

    # Functions: first those the tables need and those that need no table.
    first, then = [], []
    functions = take("FUNCTION", "PROCEDURE", "AGGREGATE")
    for o in callees_first(functions):
        sig = f"{o.schema}.{o.name}"
        # PostgreSQL resolves the whole of an SQL function when it is created, and of a
        # PL/pgSQL one only the types its variables take from a table.
        use = r"\b(?:{0})\b" if re.search(r"^    LANGUAGE sql\b", o.sql, re.M) else \
            r"\b(?:{0})(?:\.\w+)?%(?:ROW)?TYPE\b|^\s*\w+\s+(?:{0})(?:\[\])?\s*(?:;|:=)"
        needs_tables = sig in cat.late or sig not in cat.early and \
            re.search(use.format("|".join(re.escape(t.split(".")[1]) for t in tables)), o.sql, re.M | re.I) is not None
        # OR REPLACE: a database may have the platform's uuidv7() before its first migration.
        create = re.sub(r"^CREATE (FUNCTION|PROCEDURE) ", r"CREATE OR REPLACE \1 ", tidy(o.sql, cat))
        text = [create] + [tidy(c.sql, cat) for c in comments.pop("FUNCTION " + o.name.split("(")[0], [])]
        (then if needs_tables else first).append((o, text))
    late_names = {o.name.split("(")[0] for o, _ in then}

    def attach(o: Obj, table: str) -> None:
        sql = tidy(o.sql, cat, table)
        if any(re.search(rf"\b{n}\(", o.sql) for n in late_names):
            late.append(sql)
        else:
            tables[table].after.append(sql)

    alter = lambda table, text: f"ALTER TABLE {tidy(table + ' ', cat).strip()} ADD {text};"  # noqa: E731
    made: dict[str, list[tuple[int, str | None, list[str]]]] = {}   # table -> its keys and indexes
    for o in take("CONSTRAINT", "CHECK CONSTRAINT"):
        add, *more = statements(o.sql)
        text = re.match(r"ALTER TABLE (?:ONLY )?\S+\s+ADD (CONSTRAINT .*?)(?: NOT VALID)?$", add, re.S).group(1)
        name, kind = re.match(r'CONSTRAINT "?([^\s"]+)"? (\w+)', text).groups()
        text, after = tidy(text, cat, o.table), [tidy(s + ";", cat, o.table) for s in more]
        if kind == "CHECK":
            tables[o.table].inline.append(text)
            tables[o.table].after += after
        else:
            made.setdefault(o.table, []).append((cat.order[f"{o.schema}.{name}"], text, after))
    for o in take("INDEX"):
        table = re.search(r" ON (?:ONLY )?(\S+) USING", o.sql).group(1)
        parts = statements(o.sql)
        made.setdefault(table, []).append((cat.order[f"{o.schema}.{o.name}"], None, [
            tidy(re.sub(r" USING btree ", " ", parts[0]) + ";", cat, table),
            *(tidy(s + ";", cat, table) for s in parts[1:]),
            *(tidy(c.sql, cat) for c in comments.pop("INDEX " + o.name, []))]))
    for table, things in made.items():
        in_creation_order(tables[table], things, lambda text: alter(table, text))
    for o, stage, text in place_foreign_keys(take("FK CONSTRAINT"), tables, place, cat):
        if stage == INLINE:
            tables[o.table].inline.append(text)
        else:
            (tables[o.table].after if stage == AFTER_TABLE else foreign).append(alter(o.table, text))
    for o in take("TRIGGER", "STATISTICS", "ROW SECURITY", "POLICY"):
        attach(o, o.table if o.kind != "STATISTICS" else re.search(r" FROM (\S+);", o.sql).group(1))
    for o in take("VIEW", "MATERIALIZED VIEW", "RULE"):
        late += [tidy(s + ";", cat) for s in statements(o.sql)]

    acl = take("ACL", "DEFAULT ACL")
    if by_kind:
        raise FoldError(f"pg_dump printed something this script does not know how to fold: {sorted(by_kind)}")

    up = [header, section("Extensions and types")] if top or types else [header]
    up += [goose(s) for s in top + types + sequence_sql]
    if first:
        up += [section("Functions")] + [goose(s) for _, text in first for s in text]
    up.append(section("Tables"))
    for t in tables.values():
        up.append(f"-- {t.name.removeprefix('public.')}")
        body, extra = create_table(t, cat, column)
        up.append(body)
        up += [goose(s) for s in extra]
        notes = sorted(comments.pop(t.name, []), key=lambda c: c.name.split(" ")[0] != "TABLE")
        of_table = [c for c in notes if c.name.split(" ")[0] in ("TABLE", "COLUMN")]
        up += [goose(tidy(c.sql, cat)) for c in of_table]
        up += [goose(s) for s in t.after if not s.startswith(("CREATE TRIGGER", "CREATE CONSTRAINT TRIGGER"))]
        up += [goose(s) for s in t.after if s.startswith(("CREATE TRIGGER", "CREATE CONSTRAINT TRIGGER"))]
        up += [goose(tidy(c.sql, cat)) for c in notes if c not in of_table]
        up += partition_sql(t.name, cat)
    if foreign:
        up += [section("Foreign keys that wait for another table")] + [goose(s) for s in foreign]
    rest = [s for _, text in then for s in text] + late + [tidy(c.sql, cat) for cs in comments.values() for c in cs]
    if rest:
        up += [section("What needs the tables to exist")] + [goose(s) for s in rest]
    if acl or taken:
        up += [section("Access")] + access(acl, taken, cat)
    if seeds:
        up += [section("Rows every database starts with")] + [goose(s) for s in seeds]
    return finish(up), teardown(objs, list(tables), first + then, cat)


def in_creation_order(t: Table, things: list[tuple[int, str | None, list[str]]], alter) -> None:
    """A table's keys and indexes, made in the order the chain made them. PostgreSQL checks a
    row against them in that order, so it decides which of two broken ones is reported, and
    the planner takes the first of two that cost the same. CREATE TABLE makes the primary key
    first, then the other keys as they are listed, so a key can stand in it only while that
    is the order."""
    inside = True
    for i, (_, key, sql) in enumerate(sorted(things, key=lambda x: x[0])):
        inside = inside and key is not None and (i == 0 or " PRIMARY KEY " not in key)
        if key is None:
            t.after += sql
        else:
            (t.inline if inside else t.after).append(key if inside else alter(key))
            t.after += sql


INLINE, AFTER_TABLE, LAST = 0, 1, 2


def place_foreign_keys(keys: list[Obj], tables: dict[str, Table], place: dict[str, int], cat: Catalog):
    """(key, where it is written, its text), in the order the chain made them. A key goes into
    its table unless the table it points at comes later. The keys of one table are checked in
    the order they were made, and so are the ones that act when a row of the same table goes,
    so a key is never written before one of those that is older."""
    reached: dict[str, tuple[float, int]] = {}
    for o in sorted(keys, key=lambda o: cat.order[f"{o.table}.{fk_name(o)}"]):
        x = re.match(r"ALTER TABLE (?:ONLY )?\S+\s+ADD (CONSTRAINT .* REFERENCES (\S+)\(.*);$", o.sql, re.S)
        text, parent = tidy(x.group(1).replace(" NOT VALID", ""), cat, o.table), x.group(2)
        stage = LAST if place[parent] > place[o.table] else \
            AFTER_TABLE if parent == o.table and not any(has_key(k, text) for k in tables[o.table].inline) else INLINE
        shares = ["of " + o.table] + (["on " + parent] if re.search(r" ON (DELETE|UPDATE) ", o.sql) else [])
        after = max(reached.get(s, (-1, INLINE)) for s in shares)
        while stage < LAST and (place[o.table], stage) < after:
            stage += 1
        for s in shares:
            reached[s] = (place[o.table], stage) if stage < LAST else (float("inf"), LAST)
        yield o, stage, text


def fk_name(o: Obj) -> str:
    return re.search(r'\bADD CONSTRAINT "?([^\s"]+)"? ', o.sql).group(1)


def callees_first(functions: list[Obj]) -> list[Obj]:
    """In pg_dump's order, but a function after those its body calls."""
    plain = {o.name.split("(")[0] for o in functions}
    out: list[Obj] = []
    visiting: set[str] = set()

    def visit(o: Obj) -> None:
        if o.name in visiting:
            return
        visiting.add(o.name)
        calls = {w for w in re.findall(r"\b(\w+)\(", o.sql)} & plain
        for c in functions:
            if c.name.split("(")[0] in calls:
                visit(c)
        out.append(o)
    for o in functions:
        visit(o)
    return out


def has_key(constraint: str, foreign_key: str) -> bool:
    """Whether a PRIMARY KEY or UNIQUE constraint is what a foreign key refers to."""
    columns = re.search(r" REFERENCES \S+?(\(.*?\))", foreign_key).group(1)
    return re.search(r" (?:PRIMARY KEY|UNIQUE) " + re.escape(columns), constraint) is not None


def finish(parts: list[str]) -> str:
    """A blank line between statements, but not between the one-line indexes of a table."""
    out = ""
    for p in (p.strip("\n") for p in parts):
        index = re.match(r"CREATE (UNIQUE )?INDEX .*$", p) is not None
        out += p if not out else ("\n" if index and was_index else "\n\n") + p
        was_index = index
    return out + "\n"


def create_table(t: Table, cat: Catalog, column: dict[tuple[str, str], str]) -> tuple[str, list[str]]:
    parts = statements(t.create.sql)
    create = tidy(parts[0], cat, t.name)
    head, body, options = table_parts(create)
    out = []
    for l in body:
        name = l.split(" ")[0].strip('"')
        tail = column.get((t.name, name))
        if tail == "bigserial":
            l = re.sub(r"^(\S+) bigint", r"\1 bigserial", l).replace(" NOT NULL", "")
        elif tail:
            l = f"{l.replace(' NOT NULL', '')} {tail} NOT NULL" if " NOT NULL" in l else f"{l} {tail}"
        if not l.startswith("CONSTRAINT "):
            l = default_without_cast(l, cat.columns[t.name][name])
        out.append(l)
    cols = [l for l in out if not l.startswith("CONSTRAINT ")]
    checks = [l for l in out if l.startswith("CONSTRAINT ")]
    rank = lambda c: 0 if " PRIMARY KEY " in c else 1 if re.match(r"CONSTRAINT \S+ (UNIQUE|EXCLUDE) ", c) else 2  # noqa: E731
    keys = sorted(t.inline, key=rank)
    text = ",\n".join("    " + l for l in cols + keys + checks)
    return f"{head}\n{text}\n)" + (f" {options}" if options else "") + ";", [tidy(s, cat, t.name) + ";" for s in parts[1:]]


def table_parts(create: str) -> tuple[str, list[str], str]:
    """CREATE TABLE x ( | its columns and constraints | what follows the list."""
    m = Masked(create)
    opens = m.code.index("(")
    closes = matching(m.code, opens)
    return (m.text(m.code[:opens + 1]), [m.text(i).strip() for i in items(m.code[opens + 1:closes])],
            m.text(m.code[closes + 1:]).strip())


def items(code: str) -> list[str]:
    """The comma-separated parts of a list, commas inside parentheses and brackets left alone."""
    out, depth, start = [], 0, 0
    for i, ch in enumerate(code):
        depth += (ch in "([") - (ch in ")]")
        if ch == "," and depth == 0:
            out.append(code[start:i])
            start = i + 1
    return [p for p in out + [code[start:]] if p.strip()]


def default_without_cast(line: str, col_type: str) -> str:
    """status text DEFAULT 'draft'::text -> status text DEFAULT 'draft'."""
    m = Masked(line)
    short = {"character varying": "varchar", "timestamp with time zone": "timestamptz"}.get(col_type, col_type)
    m.sub(rf"( DEFAULT \x00\d+\x00)::{re.escape(short.removeprefix('public.'))}(?=$| )(?!\[)", r"\1")
    return m.text()


# ---------------------------------------------------------------------------
# Partitions
# ---------------------------------------------------------------------------

PARTITION_STYLES = [                      # suffix, to_char format of it, step, first, last
    (re.compile(r"_p\d{8}$"), '"_p"YYYYMMDD', "day", -1, 120),
    (re.compile(r"_y\d{4}m\d{2}$"), '"_y"YYYY"m"MM', "month", 0, 12),
    (re.compile(r"_\d{4}m\d{2}$"), '"_"YYYY"m"MM', "month", 0, 12),
    (re.compile(r"_\d{4}_\d{2}$"), '"_"YYYY"_"MM', "month", 0, 12),
]


def partition_sql(table: str, cat: Catalog) -> list[str]:
    """The dated partitions, counted from the day the file runs. A chain spells out the
    months it was written in; a database made after the last of them would put every row in
    the catch-all partition."""
    kids = [(name, bound, schema) for parent, name, bound, schema in cat.partitions if parent == table]
    if not kids:
        return []
    schema, rel = table.split(".")
    out, dated, sample = [], None, ""
    for name, bound, child_schema in kids:
        if child_schema != schema:
            raise FoldError(f"{name}: a partition in another schema than its table")
        if bound == "DEFAULT":
            continue
        style = next((s for s in PARTITION_STYLES if s[0].search(name) and s[0].sub("", name) == rel), None)
        if style is None or dated not in (None, style):
            raise FoldError(f"{name}: not a partition name this script can date")
        dated, sample = style, name
    if dated:
        _, fmt, step, first, last = dated
        prefix = "%I" if schema == "public" else f"{schema}.%I"
        start = f"date_trunc('{step}', current_date)"
        if first:
            start += f" - interval '{-first} {step}'"
        indexes = "".join(
            f"\n        EXECUTE format('{sql.replace(chr(39), chr(39) * 2)}', {name}, part);"
            for name, sql in own_index_sql(sample, cat, prefix, "%I", lambda n: "'" + n.replace(sample, "' || part || '") + "'"))
        out.append(goose(f"""DO $$
DECLARE
    d date;
    part text;
BEGIN
    FOR d IN
        SELECT generate_series(
            {start},
            date_trunc('{step}', current_date) + interval '{last} {step}s',
            interval '1 {step}')::date
    LOOP
        part := '{rel}' || to_char(d, '{fmt}');
        EXECUTE format('CREATE TABLE {prefix} PARTITION OF {qualified(rel, schema, cat)} FOR VALUES FROM (%L) TO (%L)',
                       part, d, (d + interval '1 {step}')::date);{indexes}
    END LOOP;
END;
$$"""))
    default = next((n for n, b, _ in kids if b == "DEFAULT"), None)
    if default:
        target = qualified(default, schema, cat)
        out.append(f"CREATE TABLE {target} PARTITION OF {qualified(rel, schema, cat)} DEFAULT;")
        out += [sql + ";" for _, sql in own_index_sql(default, cat, target, None, str)]
    return out


def own_index_sql(part: str, cat: Catalog, target: str, name_as: str | None, name_sql) -> list[tuple[str, str]]:
    """The CREATE INDEX statements of one partition, the partition written as `target`."""
    out = []
    for name, definition in cat.own_indexes.get(part, []):
        x = re.match(r"CREATE (UNIQUE )?INDEX \S+ ON \S+ USING (\w+) (.*)$", definition, re.S)
        using = "" if x.group(2) == "btree" else f" USING {x.group(2)}"
        rest = x.group(3).replace("%", "%%") if name_as else x.group(3)
        sql = f"CREATE {x.group(1) or ''}INDEX {name_as or name} ON {target}{using} {rest}"
        out.append((name_sql(name), tidy(sql, cat)))
    return out


# ---------------------------------------------------------------------------
# Grants, teardown, rows
# ---------------------------------------------------------------------------

Withheld = dict[str, dict[tuple[str, str], list[str]]]


def withheld(server: Server, db: str, roles: set[str]) -> Withheld:
    """Role -> (kind, object) -> the rights the migrations took back from it. Read in a
    database where each role was given every right on every new object: in an empty one
    nobody holds anything yet, so a REVOKE leaves no trace there."""
    values = ", ".join(f"('{r}')" for r in sorted(roles | {ANY_ROLE}))
    out: Withheld = {}
    for role, kind, name, rights, every in server.query(db, f"""
        SET search_path = '';
        WITH o AS (
            SELECT CASE c.relkind WHEN 'S' THEN 'SEQUENCE' ELSE 'TABLE' END AS kind, n.nspname || '.' || c.relname AS name,
                   c.oid, c.relowner AS owner, c.relacl AS acl, CASE c.relkind WHEN 'S' THEN 's' ELSE 'r' END AS t
              FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
             WHERE c.relkind IN ('r','p','v','m','S') AND NOT c.relispartition AND n.nspname !~ '^(pg_|information_schema)'
               AND c.relname NOT IN {BOOKKEEPING} AND c.relname NOT LIKE ALL (ARRAY{[b + "_%" for b in BOOKKEEPING]})
            UNION ALL
            SELECT 'FUNCTION', n.nspname || '.' || p.proname || '(' || oidvectortypes(p.proargtypes) || ')', p.oid, p.proowner, p.proacl, 'f'
              FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
             WHERE n.nspname !~ '^(pg_|information_schema)'
               AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.objid = p.oid AND d.deptype = 'e')
            UNION ALL
            SELECT 'SCHEMA', nspname, oid, nspowner, nspacl, 'n' FROM pg_namespace
             WHERE nspname !~ '^(pg_|information_schema|public$)')
        SELECT role, kind, name, string_agg(d.privilege_type, ', ' ORDER BY d.n),
               count(*) = (SELECT count(*) FROM aclexplode(acldefault(o.t::"char", o.owner)) e WHERE e.grantee = o.owner)
          FROM o CROSS JOIN (VALUES {values}) r(role)
         CROSS JOIN LATERAL aclexplode(acldefault(o.t::"char", o.owner)) WITH ORDINALITY d(grantor, grantee, privilege_type, is_grantable, n)
         WHERE d.grantee = o.owner AND NOT EXISTS (
               SELECT 1 FROM aclexplode(o.acl) a JOIN pg_roles g ON g.oid = a.grantee
                WHERE g.rolname = r.role AND a.privilege_type = d.privilege_type)
         GROUP BY o.oid, role, kind, name, o.t, o.owner ORDER BY o.oid, role"""):
        out.setdefault(role, {})[(kind, name)] = ["ALL"] if every == "t" else rights.split(", ")
    return out


def from_everyone(taken: dict[tuple[str, str], list[str]], cat: Catalog) -> list[str]:
    """Rights no role but the owner keeps, whatever a bootstrap gave it."""
    by_rights: dict[tuple[str, ...], list[str]] = {}
    for (kind, name), rights in taken.items():
        if kind != "TABLE" or rights == ["ALL"]:
            raise FoldError(f"do not know how to take {rights} on {kind} {name} from every role")
        by_rights.setdefault(tuple(rights), []).append(tidy(name, cat))
    out = []
    for rights, tables in by_rights.items():
        names = ", ".join(f"'{t}'" for t in tables)
        out.append(goose(f"""DO $$
DECLARE
    t regclass;
    role text;
BEGIN
    FOREACH t IN ARRAY ARRAY[{names}]::regclass[] LOOP
        FOR role IN
            SELECT DISTINCT CASE a.grantee WHEN 0 THEN 'PUBLIC' ELSE a.grantee::regrole::text END
              FROM pg_class c CROSS JOIN LATERAL aclexplode(c.relacl) a
             WHERE c.oid = t AND a.grantee <> c.relowner AND a.privilege_type IN ({", ".join(f"'{x}'" for x in rights)})
        LOOP
            EXECUTE format('REVOKE {", ".join(rights)} ON %s FROM %s', t, role);
        END LOOP;
    END LOOP;
END;
$$"""))
    return out


def access(acl: list[Obj], taken: Withheld, cat: Catalog) -> list[str]:
    """Grants go to roles the platform makes and a developer's database does not have."""
    plain, by_role = [], {}
    for o in acl:
        for s in statements(o.sql):
            s = tidy(re.sub(r"^((?:GRANT|REVOKE) [A-Z,]+)(?= ON )", lambda m: m.group(1).replace(",", ", "), s), cat)
            role = re.search(r" (?:TO|FROM) (\w+)$", s).group(1)
            (plain if role == "PUBLIC" else by_role.setdefault(role, [])).append(s + ";")
    everyone = taken.get(ANY_ROLE, {})
    for role, objects in taken.items():
        for (kind, name), rights in objects.items():
            rights = [x for x in rights if x not in everyone.get((kind, name), [])]
            if role != ANY_ROLE and rights:
                by_role.setdefault(role, []).append(f"REVOKE {', '.join(rights)} ON {kind} {tidy(name, cat)} FROM {role};")
    out = [goose(s) for s in plain] + from_everyone(everyone, cat)
    for role, grants in by_role.items():
        out.append(goose("DO $$\nBEGIN\n    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '" + role + "') THEN\n"
                         + "\n".join("        " + g for g in grants) + "\n    END IF;\nEND;\n$$"))
    return out


def teardown(objs: list[Obj], tables: list[str], functions, cat: Catalog) -> str:
    name = lambda o: qualified(o.name, o.schema, cat)  # noqa: E731
    drop = [f"DROP VIEW IF EXISTS {name(o)} CASCADE;" for o in objs if o.kind == "VIEW"]
    drop += [f"DROP TABLE IF EXISTS {qualified(*reversed(t.split('.')), cat)} CASCADE;" for t in reversed(tables)]
    for o, _ in reversed(functions):
        args = o.name.split("(", 1)
        drop.append(f"DROP FUNCTION IF EXISTS {qualified(args[0], o.schema, cat)}({args[1]} CASCADE;")
    drop += [f"DROP SEQUENCE IF EXISTS {name(o)} CASCADE;" for o in objs
             if o.kind == "SEQUENCE" and o.sql.startswith("CREATE SEQUENCE")]
    drop += [f"DROP {o.kind} IF EXISTS {name(o)} CASCADE;" for o in objs if o.kind in ("DOMAIN", "TYPE")]
    drop += [f"DROP SCHEMA IF EXISTS {o.name};" for o in objs if o.kind == "SCHEMA"]
    return ("-- +goose Down\n-- Drops everything the base file creates, rows included. For a database that can be\n"
            "-- thrown away; anywhere else a mistake is corrected by the next migration. Extensions stay.\n\n"
            + "\n".join(drop) + "\n")


@dataclass
class Column:
    name: str
    type: str
    default: str
    generated: bool
    ref: tuple[str, str] | None      # (schema.table, column) it is a foreign key to


@dataclass
class Rows:
    """The rows of one table, with what the database made up marked as such."""
    columns: list[Column]
    rows: list[dict[str, str | None]]
    made_up: list[set[str]]
    natural_key: list[str]


def ident(table: str) -> str:
    return ".".join('"' + p + '"' for p in table.split("."))


def read_rows(server: Server, db: str, since: str) -> dict[str, Rows]:
    """Every row the migrations put in. A uuidv7 or a timestamp from after `since` is one
    the database made while migrating, and differs each time."""
    tables = [r[0] for r in server.query(db, f"""
        SELECT n.nspname || '.' || c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
         WHERE c.relkind IN ('r','p') AND NOT c.relispartition AND n.nspname !~ '^(pg_|information_schema)'
           AND c.relname NOT IN {BOOKKEEPING} ORDER BY c.oid""")]
    counts = server.query(db, " UNION ALL ".join(f"SELECT '{t}', count(*) FROM {ident(t)}" for t in tables)) if tables else []
    out = {}
    for table in [t for t, n in counts if n != "0"]:
        cols = [Column(n, t, d, g == "t", (rt, rc) if rt else None) for n, t, d, g, rt, rc in server.query(db, f"""
            SELECT a.attname, format_type(a.atttypid, NULL), coalesce(pg_get_expr(ad.adbin, ad.adrelid), ''),
                   a.attgenerated <> '' OR a.attidentity <> '',
                   coalesce(k.confrelid::regclass::oid::text, ''), coalesce(k.col, '')
              FROM pg_attribute a LEFT JOIN pg_attrdef ad ON ad.adrelid = a.attrelid AND ad.adnum = a.attnum
              LEFT JOIN LATERAL (SELECT c.confrelid, (SELECT attname FROM pg_attribute WHERE attrelid = c.confrelid
                                         AND attnum = c.confkey[1])::text AS col
                                   FROM pg_constraint c WHERE c.contype = 'f' AND c.conrelid = a.attrelid
                                    AND c.conkey = ARRAY[a.attnum] LIMIT 1) k ON true
             WHERE a.attrelid = '{ident(table)}'::regclass AND a.attnum > 0 AND NOT a.attisdropped ORDER BY a.attnum""")]
        names = {r[0]: r[1] for r in server.query(
            db, "SELECT c.oid::text, n.nspname || '.' || c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace")}
        for c in cols:
            if c.ref:
                c.ref = (names[c.ref[0]], c.ref[1])
        pick = ", ".join(f"""'v' || "{c.name}"::text""" for c in cols)
        flags = ", ".join(
            f"""coalesce(isfinite("{c.name}") AND "{c.name}" >= '{since}', false)""" if c.type.startswith("timestamp") else
            f"""coalesce(uuid_extract_version("{c.name}") = 7 AND uuid_extract_timestamp("{c.name}") >= '{since}', false)"""
            if c.type == "uuid" else "false" for c in cols)
        data = server.query(db, f"SELECT {pick}, {flags} FROM {ident(table)} ORDER BY ctid")
        n = len(cols)
        rows = [{c.name: (v[1:] if v else None) for c, v in zip(cols, r)} for r in data]
        made = [{c.name for c, f in zip(cols, r[n:]) if f == "t"} for r in data]
        key = server.query(db, f"""
            SELECT string_agg(a.attname, ',' ORDER BY a.attnum) FROM pg_index i
              JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY (i.indkey::int2[])
             WHERE i.indrelid = '{ident(table)}'::regclass AND i.indisunique AND 0 <> ALL (i.indkey::int2[])
             GROUP BY i.indexrelid ORDER BY count(*), min(i.indexrelid)""")
        ever = set().union(*made)
        natural = next((k for k in (r[0].split(",") for r in key) if not ever & set(k)), [])
        out[table] = Rows(cols, rows, made, natural)
    return out


def comparable(data: dict[str, Rows]) -> dict[str, list[str]]:
    """Rows without what the database made up: a made-up id that another table points to is
    followed to the row it belongs to."""
    def row(table: str, i: int) -> dict:
        r = data[table]
        out = {}
        for c in r.columns:
            value = r.rows[i][c.name]
            if c.name not in r.made_up[i]:
                out[c.name] = value
            elif c.ref and c.ref[0] in data:
                target = data[c.ref[0]]
                j = next(j for j, t in enumerate(target.rows) if t[c.ref[1]] == value)
                out[c.name] = row(c.ref[0], j)
            else:
                out[c.name] = "<made by the database>"
        return out
    return {t: sorted(json.dumps(row(t, i), sort_keys=True) for i in range(len(data[t].rows))) for t in data}


NUMBER = {"smallint", "integer", "bigint", "numeric", "real", "double precision"}


def value_sql(c: Column, v: str | None) -> str:
    if v is None:
        return "NULL"
    if c.type in NUMBER and re.fullmatch(r"-?\d+(\.\d+)?", v):
        return v
    if c.type == "boolean":
        return v
    quoted = "'" + v.replace("'", "''") + "'"
    return f"E{quoted}".replace("\\", "\\\\") if "\\" in v else quoted


def seed_sql(data: dict[str, Rows], cat: Catalog) -> list[str]:
    """INSERTs for the rows the migrations put in. An id or a time the database makes up is
    left to the column's default, and a reference to such an id finds its row by name."""
    out = []
    for table, r in data.items():
        name = qualified(table.split(".")[1], table.split(".")[0], cat)
        cols, joins, values = [], [], [[] for _ in r.rows]
        for c in r.columns:
            made = [c.name in m for m in r.made_up]
            if c.generated or all(row[c.name] is None for row in r.rows) and not c.default:
                continue
            if all(made) and c.ref and c.ref[0] in data:
                target = data[c.ref[0]]
                if len(target.natural_key) != 1:
                    raise FoldError(f"{table}.{c.name}: no single natural key to find a {c.ref[0]} row by")
                key = target.natural_key[0]
                find = {t[c.ref[1]]: t[key] for t in target.rows}
                kc = next(x for x in target.columns if x.name == key)
                joins.append((c, c.ref[0], key))
                for vs, row in zip(values, r.rows):
                    vs.append(value_sql(kc, find[row[c.name]]))
                cols.append(c)
            elif all(made) and c.default:
                continue
            elif any(made) and c.type.startswith("timestamp"):
                cols.append(c)
                for vs, row, m in zip(values, r.rows, made):
                    vs.append("now()" if m else value_sql(c, row[c.name]))
            elif any(made):
                raise FoldError(f"{table}.{c.name}: a made-up value with no default to make it up again")
            else:
                cols.append(c)
                for vs, row in zip(values, r.rows):
                    vs.append(value_sql(c, row[c.name]))
        rows = ",\n".join("    (" + ", ".join(v) + ")" for v in values)
        target_cols = ", ".join(c.name for c in cols)
        if not joins:
            out.append(f"INSERT INTO {name} ({target_cols}) VALUES\n{rows};")
            continue
        joined = {c.name: (t, k) for c, t, k in joins}
        select = ", ".join(f"{c.name}_row.{c.ref[1]}" if c.name in joined else f"v.{c.name}" for c in cols)
        joins_sql = "\n".join(
            f"  JOIN {qualified(t.split('.')[1], t.split('.')[0], cat)} {c.name}_row ON {c.name}_row.{k} = v.{c.name}"
            for c, t, k in joins)
        out.append(f"INSERT INTO {name} ({target_cols})\nSELECT {select}\n  FROM (VALUES\n{rows}\n) AS v ({target_cols})\n{joins_sql};")
    return out


# ---------------------------------------------------------------------------
# Proof
# ---------------------------------------------------------------------------

def picture(server: Server, db: str, since: str) -> dict[str, str]:
    """Everything two databases must agree on, by name."""
    out = {}
    for o in dump(server, db):
        if o.kind == "TABLE":
            create, *more = statements(o.sql)
            head, parts, options = table_parts(create)
            columns = [p for p in parts if not p.startswith("CONSTRAINT ")]
            out[" ".join(o.key)] = "\n".join([head, *columns, options, *more])
            for c in parts[len(columns):]:
                out[f"CHECK CONSTRAINT {o.schema} {o.name} {c.split(' ')[1]}"] = c
        elif o.kind == "CHECK CONSTRAINT":
            # Added NOT VALID and never validated, which pg_dump says outside the table. An
            # empty table satisfies it either way.
            out[" ".join(o.key)] = re.search(r"ADD (CONSTRAINT .*?)(?: NOT VALID)?;$", o.sql, re.S).group(1)
        else:
            out[" ".join(o.key)] = re.sub(r" NOT VALID;$", ";", o.sql)
    out |= partition_picture(server, db) | creation_order(server, db)
    for table, rows in comparable(read_rows(server, db, since)).items():
        out[f"ROWS {table}"] = "\n".join(rows)
    return out


def creation_order(server: Server, db: str) -> dict[str, str]:
    """The order things were made in, where PostgreSQL goes by it and a dump does not show it."""
    return {f"CREATION ORDER {what}": names for what, names in server.query(db, f"""
        SET search_path = '';
        SELECT 'indexes of ' || i.indrelid::regclass, string_agg(x.relname, E'\\n' ORDER BY x.oid)
          FROM pg_index i JOIN pg_class x ON x.oid = i.indexrelid JOIN pg_class t ON t.oid = i.indrelid
          JOIN pg_namespace n ON n.oid = t.relnamespace
         WHERE NOT t.relispartition AND t.relname NOT IN {BOOKKEEPING} AND n.nspname !~ '^(pg_|information_schema)'
         GROUP BY i.indrelid
        UNION ALL
        SELECT 'foreign keys of ' || conrelid::regclass, string_agg(conname, E'\\n' ORDER BY oid)
          FROM pg_constraint WHERE contype = 'f' AND conparentid = 0 GROUP BY conrelid
        UNION ALL
        SELECT 'foreign keys that act on ' || confrelid::regclass, string_agg(conrelid::regclass || '.' || conname, E'\\n' ORDER BY oid)
          FROM pg_constraint WHERE contype = 'f' AND conparentid = 0 AND (confdeltype <> 'a' OR confupdtype <> 'a')
         GROUP BY confrelid""")}


def partition_picture(server: Server, db: str) -> dict[str, str]:
    """Which dated partitions a table has is the calendar's doing, so what is compared is
    what every one of them has beyond its table. One without it would be a hole."""
    shapes: dict[tuple[str, bool], dict[str, set[str]]] = {}
    for parent, part, default, shape in server.query(db, """
        SELECT p.oid::regclass, c.relname, pg_get_expr(c.relpartbound, c.oid) = 'DEFAULT', concat_ws(E'\\n',
               'row security ' || c.relrowsecurity || ' ' || c.relforcerowsecurity,
               'options ' || c.reloptions::text, 'grants ' || c.relacl::text,
               (SELECT string_agg(pg_get_indexdef(x.oid), E'\\n' ORDER BY x.relname) FROM pg_index i
                  JOIN pg_class x ON x.oid = i.indexrelid WHERE i.indrelid = c.oid AND NOT x.relispartition),
               (SELECT string_agg(conname || ' ' || pg_get_constraintdef(oid), E'\\n' ORDER BY conname)
                  FROM pg_constraint WHERE conrelid = c.oid AND coninhcount = 0 AND conparentid = 0 AND contype <> 'n'),
               (SELECT string_agg(pg_get_triggerdef(oid), E'\\n' ORDER BY tgname)
                  FROM pg_trigger WHERE tgrelid = c.oid AND tgparentid = 0 AND NOT tgisinternal))
          FROM pg_inherits i JOIN pg_class c ON c.oid = i.inhrelid JOIN pg_class p ON p.oid = i.inhparent
         WHERE p.relkind = 'p'"""):
        shapes.setdefault((parent, default == "t"), {}).setdefault(shape.replace(part, "<partition>"), set()).add(part)
    return {f"PARTITIONS {parent} {'default' if default else 'dated'}": "\n\n".join(sorted(found))
            for (parent, default), found in shapes.items()}


def differences(old: dict[str, str], new: dict[str, str], names: tuple[str, str]) -> list[str]:
    out = []
    for key in sorted(old.keys() | new.keys()):
        if key not in new:
            out.append(f"{key}: only in {names[0]}")
        elif key not in old:
            out.append(f"{key}: only in {names[1]}")
        elif old[key] != new[key]:
            out.append("\n".join([f"{key}:"] + [l for l in difflib.unified_diff(
                old[key].split("\n"), new[key].split("\n"), *names, n=0, lineterm="")][2:]))
    return out


def history(server: Server, db: str) -> list[list[str]]:
    return server.query(db, "SELECT version_id, is_applied, tstamp FROM goose_db_version ORDER BY id") + \
        server.query(db, "SELECT version, name, checksum, applied_at FROM schema_migration_provenance ORDER BY version")


def now(server: Server) -> str:
    return server.query("postgres", "SELECT clock_timestamp()")[0][0]


def prove(server: Server, old: Repo, new: Repo) -> list[str]:
    """What is wrong with folding old's migrations into new's, as far as a database shows."""
    roles = granted_roles(old.migrations())
    server.ensure_roles(roles)
    return prove_in(server, old, new, server.create) or \
        [f"in a database set up as a deployment is: {p}"
         for p in prove_in(server, old, new, lambda db: server.create_deployed(db, roles), down=False)]


def prove_in(server: Server, old: Repo, new: Repo, create, down: bool = True) -> list[str]:
    chain, fold = "fold_chain", "fold_base"
    since = now(server)
    problems = []
    try:
        for repo, db in ((old, chain), (new, fold)):
            create(db)
            repo.migrate(server, db)
        want, got = picture(server, chain, since), picture(server, fold, since)
        problems += differences(want, got, ("the chain", "the fold"))

        before = history(server, chain)
        new.migrate(server, chain)
        if history(server, chain) != before:
            problems.append("migrating a database that ran the chain wrote to its history")
        problems += [f"migrating a database that ran the chain changed it: {d}"
                     for d in differences(want, picture(server, chain, since), ("before", "after"))]

        if not down:
            return problems
        new.migrate(server, fold, "down")
        left = [k for k in picture(server, fold, since) if not k.startswith(("EXTENSION ", "COMMENT - EXTENSION", "ACL - SCHEMA public"))]
        problems += [f"left behind by the fold's down: {k}" for k in left]
        if not left:
            new.migrate(server, fold)
            problems += [f"after down and up: {d}"
                         for d in differences(got, picture(server, fold, since), ("first", "second"))]
    finally:
        server.drop(chain)
        server.drop(fold)
    return problems


def folded_by(migrations: dict[str, bytes]) -> tuple[str, dict[str, str]] | None:
    """The fold among these migrations and what it says it replaces."""
    for name, body in migrations.items():
        if found := FOLDED.findall(body.decode()):
            return name, {folded: checksum for checksum, folded in found}
    return None


def sha256(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

def write(args: argparse.Namespace) -> int:
    repo, server = Repo(Path(args.repo)), Server(args.server)
    chain = repo.migrations()
    if folded_by(chain):
        raise FoldError("these migrations are already folded")
    if len(chain) < 2:
        raise FoldError("one migration is already a base file")
    last = UP.match(list(chain)[-1]).group(1)
    base = f"{last}_baseline"

    roles = granted_roles(chain)
    server.ensure_roles(roles)
    since, db = now(server), "fold_source"
    try:
        server.create_deployed(db, roles)
        repo.migrate(server, db)
        taken = withheld(server, db, roles)
        server.create(db)
        repo.migrate(server, db)
        objs, cat, data = dump(server, db), catalog(server, db), read_rows(server, db, since)
        header = "\n".join(
            ["-- +goose Up"] + [f"-- dbmigrate:folded sha256:{sha256(b)} {n}" for n, b in chain.items()]
            + ["--", f"-- The whole schema as of migration {last}, in one file. It replaces the migrations named",
               "-- above and leaves a database exactly as they did. dbmigrate reads those lines to tell a",
               "-- database that ran them from one that has run nothing, so this file is never edited:",
               f"-- the next change is migration {int(last) + 1:06d}. Why each change was made is in the git history of",
               "-- the files named above. Written by ci-workflows scripts/fold-migrations.py."])
        up, down = render(objs, cat, taken, seed_sql(data, cat), header)
    finally:
        if not args.keep:
            server.drop(db)
    for p in (repo.root / MIGRATIONS).glob("*.sql"):
        p.unlink()
    (repo.root / MIGRATIONS / f"{base}.up.sql").write_text(up)
    (repo.root / MIGRATIONS / f"{base}.down.sql").write_text(down)
    print(f"{MIGRATIONS}/{base}.up.sql replaces {len(chain)} migrations ({len(up.splitlines())} lines)")
    return 0


def unreleased(root: Path, base: str, names: list[str]) -> list[str]:
    """What is wrong with folding these: those the latest release before base does not have."""
    git = lambda *a: run(["git", *a], cwd=root).split()  # noqa: E731
    tags = git("tag", "--list", "v[0-9]*", "--merged", base, "--sort=-v:refname")
    if not tags:
        print("no release tag on the base branch: whether an environment ran these migrations is not known")
        return []
    have = {Path(p).name for p in git("ls-tree", "--name-only", tags[0], f"{MIGRATIONS}/")}
    return [f"{n}: not in the latest release ({tags[0]}), so no environment has run it and each would refuse this fold: "
            "release it, migrate every environment, then fold" for n in names if n not in have]


def check(args: argparse.Namespace) -> int:
    repo, server = Repo(Path(args.repo), args.gowork), Server(args.server)
    found = folded_by(repo.migrations())
    git = lambda *a: run(["git", *a], cwd=repo.root)  # noqa: E731
    base = git("merge-base", args.base_ref, "HEAD").strip()
    with tempfile.TemporaryDirectory(prefix="fold-") as tmp:
        tree = Path(tmp) / repo.root.name
        git("worktree", "add", "--quiet", "--detach", str(tree), base)
        try:
            old = Repo(tree)
            chain = old.migrations()
            before = folded_by(chain)
            if found is None or (before and before[0] == found[0]):
                print("no migration is folded here")
                return 0
            name, folded = found
            print(f"{name} replaces {len(folded)} migrations")
            have = {n: sha256(b) for n, b in chain.items()}
            problems = [f"{n}: {'not on the base branch' if n not in have else 'not the bytes on the base branch'}"
                        for n in folded if have.get(n) != folded[n]]
            problems += [f"{n}: on the base branch and not named by the fold" for n in have if n not in folded]
            if not problems:
                problems = unreleased(repo.root, base, list(folded)) + prove(server, old, repo)
        finally:
            git("worktree", "remove", "--force", str(tree))
    if problems:
        print(f"\n{len(problems)} problem(s): {name} does not stand for the migrations it replaces\n")
        print("\n".join(problems))
        return 1
    print("same schema, grants and rows as the chain; a database that ran the chain is left alone; down and up again is clean")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--repo", default=".")
    ap.add_argument("--server", default=os.environ.get("TEST_DATABASE_URL"),
                    help="any database on a throwaway Postgres (default $TEST_DATABASE_URL)")
    sub = ap.add_subparsers(dest="command", required=True)
    w = sub.add_parser("write", help="replace the chain with one base file")
    w.add_argument("--keep", action="store_true", help="keep the scratch database fold_source")
    c = sub.add_parser("check", help="prove the base file stands for the chain")
    c.add_argument("--base-ref", required=True)
    c.add_argument("--gowork", default="off",
                   help="go.work to build the working tree with, to prove a fold against an unreleased dbmigrate")
    args = ap.parse_args()
    if not args.server:
        ap.error("--server or $TEST_DATABASE_URL is required")
    try:
        return {"write": write, "check": check}[args.command](args)
    except FoldError as e:
        print(f"::error::{e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
