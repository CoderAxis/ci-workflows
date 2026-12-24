#!/usr/bin/env python3
"""Self-test for fold-migrations.py and for the gates that let a fold through.

The rewrites are held to the one property that matters, that PostgreSQL stores the same
thing, by `fold-migrations.py check` on every fold in every repository. What is pinned here
is what that cannot show: that each rewrite still happens, that it leaves alone the
neighbour it would change the meaning of, and that the gates refuse what is not a fold.
"""
from __future__ import annotations

import hashlib
import importlib.util
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent


def load(name: str):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


fold = load("fold-migrations")


def catalog(**kw):
    base = dict(order={}, columns={"public.t": {"status": "character varying", "kind": "text", "interval": "character varying"}},
                shadowed={"uuidv7"}, early=set(), late=set())
    return fold.Catalog(**{**base, **kw})


def tidy(sql: str) -> str:
    return fold.tidy(sql, catalog(), "public.t")


class Tidy(unittest.TestCase):
    def test_rewrites(self):
        for given, want in [
            ("CHECK (((status)::text = ANY ((ARRAY['a'::character varying, 'b'::character varying])::text[])))",
             "CHECK (status IN ('a', 'b'))"),
            ("CHECK ((kind <> ALL (ARRAY['a'::text, 'b'::text])))", "CHECK (kind NOT IN ('a', 'b'))"),
            ("CHECK ((kind = 'a'::text))", "CHECK (kind = 'a')"),
            ('''CHECK ((("interval")::text = ANY ((ARRAY['m'::character varying, 'y'::character varying])::text[])))''',
             '''CHECK ("interval" IN ('m', 'y'))'''),
            ("CHECK (((n >= 1) AND (n <= 9)))", "CHECK (n BETWEEN 1 AND 9)"),
            ("CHECK (((n IS NULL) OR ((length(p) >= 1) AND (length(p) <= 9))))",
             "CHECK ((n IS NULL) OR (length(p) BETWEEN 1 AND 9))"),
            ("WHEN ((((old.a IS DISTINCT FROM new.a) OR (old.b IS DISTINCT FROM new.b)) OR "
             "((old.c)::text IS DISTINCT FROM (new.c)::text)))",
             "WHEN (((old.a, old.b, (old.c)::text) IS DISTINCT FROM (new.a, new.b, (new.c)::text)))"),
            ("CREATE INDEX i ON public.t (a) WHERE (deleted_at IS NULL)", "CREATE INDEX i ON t (a) WHERE deleted_at IS NULL"),
            ("ALTER TABLE ONLY public.t FORCE ROW LEVEL SECURITY", "ALTER TABLE t FORCE ROW LEVEL SECURITY"),
        ]:
            with self.subTest(given):
                self.assertEqual(tidy(given), want)

    def test_left_alone(self):
        for sql in [
            # PostgreSQL has a uuidv7() of its own; unqualified, that is the one meant.
            "SELECT public.uuidv7()",
            # One value is stored as =, not as a list.
            "CHECK (status = ANY (ARRAY['a'::text]))",
            # ORs written out are stored side by side, and are not a row comparison.
            "WHEN ((old.a IS DISTINCT FROM new.a) OR (old.b IS DISTINCT FROM new.b) OR (old.c IS DISTINCT FROM new.c))",
            # Nothing inside a literal is code.
            "COMMENT ON TABLE t IS 'see public.t, (n >= 1) AND (n <= 9), character varying'",
            "SELECT $$ public.t ((a)) $$",
        ]:
            with self.subTest(sql):
                self.assertEqual(tidy(sql), sql)

    def test_default_keeps_a_cast_it_needs(self):
        self.assertEqual(fold.default_without_cast("s text DEFAULT 'a'::text NOT NULL", "text"), "s text DEFAULT 'a' NOT NULL")
        line = "c outbox_content_type DEFAULT 'a'::text NOT NULL"
        self.assertEqual(fold.default_without_cast(line, "public.outbox_content_type"), line)


class Access(unittest.TestCase):
    """A REVOKE leaves no trace in an empty database, so what the chain took back is read from
    one where every role was given everything."""

    def test_what_the_chain_took_back_is_written(self):
        grants = [fold.Obj("ACL", "TABLE t", "public", "GRANT SELECT,INSERT ON TABLE public.t TO svc_rw;")]
        everyone = {("TABLE", "public.t"): ["UPDATE", "DELETE"]}
        taken = {fold.ANY_ROLE: everyone, "svc_rw": {**everyone, ("TABLE", "public.log"): ["DELETE"]}}
        generic, named = fold.access(grants, taken, catalog())
        self.assertIn("ARRAY['t']::regclass[]", generic)
        self.assertIn("REVOKE UPDATE, DELETE ON %s FROM %s", generic)
        self.assertIn("GRANT SELECT, INSERT ON TABLE t TO svc_rw;", named)
        self.assertIn("REVOKE DELETE ON TABLE log FROM svc_rw;", named)
        self.assertNotIn(" ON TABLE t FROM", named, "taken from everyone already")

    def test_a_right_taken_from_everyone_on_what_is_not_a_table_is_refused(self):
        with self.assertRaises(fold.FoldError):
            fold.access([], {fold.ANY_ROLE: {("FUNCTION", "public.f()"): ["ALL"]}}, catalog())


class Goose(unittest.TestCase):
    """goose splits a file by line and knows nothing of literals."""

    def test_fences(self):
        for sql, fenced in [
            ("CREATE TABLE t (a int)", False),
            ("COMMENT ON TABLE t IS 'one; two'", False),
            ("COMMENT ON TABLE t IS 'one;\ntwo'", True),
            ("COMMENT ON TABLE t IS 'one -- two'", True),
            ("CREATE FUNCTION f() RETURNS int LANGUAGE sql AS $$\nSELECT 1;\n$$", True),
        ]:
            with self.subTest(sql):
                self.assertEqual(fold.goose(sql).startswith("-- +goose StatementBegin"), fenced)


class Order(unittest.TestCase):
    def test_a_function_follows_what_it_calls(self):
        f = lambda name, body: fold.Obj("FUNCTION", name, "public", f"CREATE FUNCTION {name} AS $${body}$$")  # noqa: E731
        got = fold.callees_first([f("a(text)", "SELECT b(1)"), f("b(int)", "SELECT c()"), f("c()", "SELECT a('')")])
        self.assertEqual([o.name for o in got], ["c()", "b(int)", "a(text)"])


def git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), "-c", "user.name=CI", "-c", "user.email=ci@example.com",
                    "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *args],
                   check=True, capture_output=True)


class CreationOrder(unittest.TestCase):
    """PostgreSQL goes by the order keys and indexes were made in, so the fold keeps it."""

    def table(self) -> "fold.Table":
        return fold.Table("public.t", None)

    def made(self, *things):
        t = self.table()
        fold.in_creation_order(t, [(i, key, [] if key else [f"INDEX {i}"]) for i, key in enumerate(things)],
                               lambda text: f"ALTER {text}")
        return t.inline, t.after

    PK, A, B = "CONSTRAINT pk PRIMARY KEY (id)", "CONSTRAINT a UNIQUE (a)", "CONSTRAINT b UNIQUE (b)"

    def test_keys_made_with_the_table_stand_in_it(self):
        self.assertEqual(self.made(self.PK, self.B, self.A, None), ([self.PK, self.B, self.A], ["INDEX 3"]))

    def test_a_key_made_after_an_index_follows_it(self):
        self.assertEqual(self.made(self.PK, None, self.A), ([self.PK], ["INDEX 1", f"ALTER {self.A}"]))

    def test_a_primary_key_made_after_another_key_follows_it(self):
        # In the table it would be made first, wherever it is listed.
        self.assertEqual(self.made(self.A, self.PK, self.B), ([self.A], [f"ALTER {self.PK}", f"ALTER {self.B}"]))

    def test_foreign_keys_keep_their_order(self):
        # child's key on late waits for it, so the younger one on early waits too.
        tables = {n: fold.Table(n, None) for n in ("public.early", "public.child", "public.late")}
        keys = [fold.Obj("FK CONSTRAINT", f"child {name}", "public",
                         f"ALTER TABLE ONLY public.child\n    ADD CONSTRAINT {name} FOREIGN KEY (x) REFERENCES public.{parent}(id);")
                for name, parent in (("first", "early"), ("second", "late"), ("third", "early"))]
        cat = catalog(order={"public.child.first": 1, "public.child.second": 2, "public.child.third": 3})
        placed = fold.place_foreign_keys(keys, tables, {n: i for i, n in enumerate(tables)}, cat)
        self.assertEqual([stage for _, stage, _ in placed], [fold.INLINE, fold.LAST, fold.LAST])


CHAIN = {"000001_init.up.sql": "-- +goose Up\nCREATE TABLE t (id uuid PRIMARY KEY, kind text);\n",
         "000002_more.up.sql": "-- +goose Up\nALTER TABLE t ADD CONSTRAINT c CHECK (id IS NOT NULL) NOT VALID;\n"}


class Gates(unittest.TestCase):
    """The immutability guard and the schema lint, over a branch that replaces the chain."""

    def branch(self, named: dict[str, str], extra: dict[str, str] | None = None) -> Path:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        d = root / "schema/migrations"
        d.mkdir(parents=True)
        git(root, "init", "-q", "-b", "main")
        for name, sql in CHAIN.items():
            (d / name).write_text(sql)
        git(root, "add", "-A")
        git(root, "commit", "-qm", "chain")
        git(root, "checkout", "-qb", "fold")
        for name in CHAIN:
            (d / name).unlink()
        lines = [f"-- dbmigrate:folded sha256:{hashlib.sha256(s.encode()).hexdigest()} {n}" for n, s in named.items()]
        # A column the lint would refuse in a new migration: no CHECK, no comment.
        (d / "000002_baseline.up.sql").write_text(
            "\n".join(["-- +goose Up", *lines, "CREATE TABLE t (id uuid PRIMARY KEY, kind text);", ""]))
        for name, sql in (extra or {}).items():
            (d / name).write_text(sql)
        git(root, "add", "-A")
        git(root, "commit", "-qm", "fold")
        return root

    def run_gate(self, script: str, root: Path, *args: str) -> tuple[int, str]:
        p = subprocess.run([sys.executable, str(SCRIPTS / script), "--base-ref", "main", *args],
                           cwd=root, capture_output=True, text=True)
        return p.returncode, p.stdout + p.stderr

    def test_a_fold_may_delete_what_it_names(self):
        code, out = self.run_gate("check-migration-immutability.py", self.branch(CHAIN))
        self.assertEqual(code, 0, out)

    def test_a_fold_may_not_delete_what_it_does_not_name(self):
        code, out = self.run_gate("check-migration-immutability.py", self.branch({k: CHAIN[k] for k in list(CHAIN)[:1]}))
        self.assertEqual(code, 1, out)
        self.assertIn("000002_more.up.sql", out)
        self.assertNotIn("deleted  schema/migrations/000001_init.up.sql", out)

    def test_a_fold_may_not_name_other_bytes(self):
        code, out = self.run_gate("check-migration-immutability.py", self.branch({k: v + " " for k, v in CHAIN.items()}))
        self.assertEqual(code, 1, out)

    def test_deleting_without_a_fold_is_still_refused(self):
        code, out = self.run_gate("check-migration-immutability.py", self.branch({}))
        self.assertEqual(code, 1, out)

    def test_the_lint_judges_a_new_migration_beside_a_fold(self):
        violating = (SCRIPTS.parent / "fixtures/schema-lint-violating/schema/migrations/000002_forward.up.sql").read_text()
        code, out = self.run_gate("check-schema-lint.py", self.branch(CHAIN), "--mode", "diff", "--repo-root", ".")
        self.assertEqual(code, 0, out)
        self.assertNotIn("000002_baseline", out)
        code, out = self.run_gate("check-schema-lint.py", self.branch(CHAIN, {"000003_forward.up.sql": violating}),
                                  "--mode", "diff", "--repo-root", ".")
        self.assertEqual(code, 1, out)
        self.assertIn("000003_forward", out)

    def test_a_migration_no_release_has_may_not_be_folded(self):
        root = self.branch(CHAIN)
        self.assertEqual(fold.unreleased(root, "main", list(CHAIN)), [], "no release to judge by")
        git(root, "tag", "v1.2.0", "main")
        self.assertEqual(fold.unreleased(root, "main", list(CHAIN)), [])
        git(root, "checkout", "-q", "main")
        (root / "schema/migrations/000003_late.up.sql").write_text("-- +goose Up\n")
        git(root, "add", "-A")
        git(root, "commit", "-qm", "docs: a migration nobody released")
        problems = fold.unreleased(root, "main", [*CHAIN, "000003_late.up.sql"])
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("000003_late.up.sql: not in the latest release (v1.2.0)", problems[0])


if __name__ == "__main__":
    unittest.main()
