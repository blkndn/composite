"""Tests of check_migrations: the fixtures in tests/fixtures, the SQL classifier and a git-mode run.

Run: python3 -m unittest discover -s check-migrations/tests -t check-migrations
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

import check_migrations

HERE = os.path.dirname(os.path.abspath(__file__))
FIXTURES = os.path.join(HERE, "fixtures")
SCRIPT = os.path.join(os.path.dirname(HERE), "check_migrations.py")
FOLDER = "db/migration"


def run(arguments, cwd=None, env=None):
    environment = dict(os.environ)
    environment.pop("GITHUB_STEP_SUMMARY", None)
    environment.pop("GITHUB_OUTPUT", None)
    environment.update(env or {})
    return subprocess.run(
        [sys.executable, SCRIPT] + arguments,
        cwd=cwd, env=environment, stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
    )


def fixture(name, versions="sequential", folders=(FOLDER,), extra=()):
    base = os.path.join(FIXTURES, name, "base")
    head = os.path.join(FIXTURES, name, "head")
    arguments = ["--versions", versions, "--base-directory", base, "--head-directory", head]
    for folder in folders:
        arguments += ["--directory", folder]
    return run(arguments + list(extra))


class FixtureCases(unittest.TestCase):
    def assertRefused(self, result, *rules):
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        for rule in rules:
            self.assertIn("title=" + rule + "::", result.stdout)

    def assertAccepted(self, result):
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertNotIn("::error", result.stdout)

    def test_additive_migration_is_accepted_and_classified(self):
        result = fixture("additive-ok")
        self.assertAccepted(result)
        self.assertIn("| `db/migration/V2__add_email.sql` | additive | - | - |", result.stdout)

    def test_migration_that_edits_an_applied_one_is_refused(self):
        self.assertRefused(fixture("edits-applied"), "applied-migration-changed")

    def test_renaming_an_applied_migration_is_refused(self):
        result = fixture("renames-applied")
        self.assertRefused(result, "applied-migration-changed")
        self.assertIn("file=db/migration/V1__init.sql", result.stdout)

    def test_duplicate_version_is_refused(self):
        result = fixture("duplicate-version")
        self.assertRefused(result, "duplicate-version")
        self.assertIn("file=db/migration/V2__a.sql", result.stdout)
        self.assertIn("file=db/migration/V2_0__b.sql", result.stdout)

    def test_migration_that_numbers_itself_below_the_base_is_refused(self):
        result = fixture("below-base")
        self.assertRefused(result, "version-not-above-base")
        self.assertIn("file=db/migration/V2__two.sql", result.stdout)

    def test_timestamp_versions_may_sort_below_the_base(self):
        self.assertAccepted(fixture("timestamp-ok", versions="timestamp"))

    def test_timestamp_versions_must_be_valid_timestamps(self):
        result = fixture("timestamp-bad", versions="timestamp")
        self.assertRefused(result, "version-not-a-timestamp")
        self.assertIn("file=db/migration/V2__short.sql", result.stdout)
        self.assertIn("file=db/migration/V20261301000000__month.sql", result.stdout)

    def test_migration_that_contracts_without_its_marker_is_refused(self):
        result = fixture("contracting-without-marker")
        self.assertRefused(result, "contracting-without-marker")
        self.assertIn("| contracting | drop column customers.name | - |", result.stdout)

    def test_contracting_migration_with_its_marker_is_accepted(self):
        result = fixture("contracting-with-marker")
        self.assertAccepted(result)
        self.assertIn("| contracting | drop column customers.name | v1.2.3 |", result.stdout)

    def test_marker_of_a_missing_file_is_stale(self):
        self.assertRefused(fixture("stale-marker"), "stale-marker")

    def test_malformed_marker_line_is_refused(self):
        self.assertRefused(fixture("invalid-marker"), "invalid-marker")

    def run_with_marker(self, release):
        with tempfile.TemporaryDirectory() as temp:
            case = os.path.join(temp, "case")
            shutil.copytree(os.path.join(FIXTURES, "contracting-with-marker"), case)
            with open(os.path.join(case, "head", ".contracting-migrations"), "w") as handle:
                handle.write(FOLDER + "/V2__drop_name.sql " + release + "\n")
            return run(["--versions", "sequential", "--directory", FOLDER,
                        "--base-directory", os.path.join(case, "base"), "--head-directory", os.path.join(case, "head")])

    def test_release_with_three_or_four_numeric_parts_is_accepted(self):
        for release in ("v1.2.3", "v2026.12.14.2", "v10.0.0.0"):
            with self.subTest(release=release):
                result = self.run_with_marker(release)
                self.assertAccepted(result)
                self.assertIn("| contracting | drop column customers.name | " + release + " |", result.stdout)

    def test_release_of_another_shape_is_refused(self):
        for release in ("v1.2", "v1.2.3.4.5", "1.2.3", "v1.2.x", "v1.2.3.", "v1..3", "v1.2.3-rc1"):
            with self.subTest(release=release):
                self.assertRefused(self.run_with_marker(release), "invalid-marker")

    def test_changed_repeatable_migration_is_accepted(self):
        result = fixture("repeatable-changed")
        self.assertAccepted(result)
        self.assertIn("No new versioned migration.", result.stdout)

    def test_statements_on_a_table_the_migration_creates_are_additive(self):
        result = fixture("created-table-only")
        self.assertAccepted(result)
        self.assertIn("| `db/migration/V2__orders.sql` | additive | - | - |", result.stdout)

    def test_trigger_words_in_comments_and_literals_are_ignored(self):
        migration = "\n".join([
            "-" + "- drop table customers;",
            "/" + "* delete from customers; /" + "* nested truncate customers; *" + "/ *" + "/",
            "insert into customers (id, name) values (1, 'drop table x; delete from y; it''s');",
            "insert into customers (id, name) values (2, E'a\\'; truncate customers; -" + "-');",
            'alter table customers add column "update" text;',
            "",
        ])
        with tempfile.TemporaryDirectory() as temp:
            for side in ("base", "head"):
                os.makedirs(os.path.join(temp, side, FOLDER))
                with open(os.path.join(temp, side, FOLDER, "V1__init.sql"), "w") as handle:
                    handle.write("create table customers (id bigint primary key, name text);\n")
            with open(os.path.join(temp, "head", FOLDER, "V2__text.sql"), "w") as handle:
                handle.write(migration)
            result = run(["--directory", FOLDER, "--versions", "sequential",
                          "--base-directory", os.path.join(temp, "base"),
                          "--head-directory", os.path.join(temp, "head")])
        self.assertAccepted(result)
        self.assertIn("| `db/migration/V2__text.sql` | additive | - | - |", result.stdout)

    def test_do_block_body_is_read_as_sql(self):
        result = fixture("do-block-contracts")
        self.assertRefused(result, "contracting-without-marker")
        self.assertIn("drop column customers.name", result.stdout)

    def test_reference_without_on_delete_cascade_or_set_null_blocks_a_delete(self):
        result = fixture("blocks-a-delete")
        self.assertRefused(result, "blocks-a-delete")
        self.assertIn("customers", result.stdout)

    def test_reference_that_blocks_a_delete_says_that_a_marker_lets_it_through(self):
        result = fixture("blocks-a-delete")
        self.assertIn("a line in .contracting-migrations lets it through", result.stdout)

    def test_reference_that_blocks_a_delete_is_accepted_with_a_marker(self):
        result = fixture("blocks-a-delete-with-marker")
        self.assertAccepted(result)
        self.assertIn("| `db/migration/V2__orders.sql` | additive | - | v1.2.3 |", result.stdout)

    def test_reference_that_blocks_a_delete_is_found_on_a_column_added_to_a_created_table(self):
        self.assertRefused(fixture("blocks-a-delete-alter"), "blocks-a-delete")

    def test_references_that_do_not_block_a_delete_are_accepted(self):
        self.assertAccepted(fixture("references-ok"))

    def test_every_folder_is_judged_against_its_own_base(self):
        result = fixture("two-folders", folders=("a", "b"))
        self.assertRefused(result, "version-not-above-base")
        self.assertIn("file=b/V4__y.sql", result.stdout)
        self.assertNotIn("file=a/", result.stdout)

    def test_reference_added_to_an_existing_table_without_on_delete_is_refused(self):
        self.assertRefused(fixture("alter-blocks-a-delete"), "blocks-a-delete")

    def test_reference_added_to_an_existing_table_with_on_delete_cascade_is_accepted(self):
        self.assertAccepted(fixture("alter-references-ok"))

    def test_subfolders_are_read_and_versions_are_judged_across_them(self):
        result = fixture("subfolders")
        self.assertRefused(result, "applied-migration-changed", "duplicate-version", "version-not-above-base")
        self.assertIn("file=db/migration/old/V1__init.sql", result.stdout)
        self.assertIn("file=db/migration/new/V2__a.sql", result.stdout)
        self.assertIn("file=db/migration/new/V3__b.sql", result.stdout)

    def test_folder_that_exists_in_neither_snapshot_fails(self):
        result = fixture("additive-ok", folders=("db/migrations",))
        self.assertEqual(result.returncode, 2, result.stdout)
        self.assertIn("db/migrations", result.stderr)
        self.assertEqual(fixture("additive-ok", folders=("db/migrations",), extra=["--classify-only"]).returncode, 2)

    def test_folder_that_exists_only_at_the_head_is_accepted(self):
        with tempfile.TemporaryDirectory() as temp:
            os.makedirs(os.path.join(temp, "base"))
            os.makedirs(os.path.join(temp, "head", FOLDER))
            with open(os.path.join(temp, "head", FOLDER, "V1__init.sql"), "w") as handle:
                handle.write("create table t (id int);\n")
            result = run(["--directory", FOLDER, "--versions", "sequential",
                          "--base-directory", os.path.join(temp, "base"),
                          "--head-directory", os.path.join(temp, "head")])
        self.assertAccepted(result)
        self.assertIn("| `db/migration/V1__init.sql` | additive | - | - |", result.stdout)

    def test_folders_that_leave_the_repository_are_refused(self):
        for folder in ("/db/migration", "../db/migration", "db/../../x", "."):
            with self.subTest(folder=folder):
                self.assertEqual(fixture("additive-ok", folders=(folder,)).returncode, 2)

    def test_classify_only_reports_and_exits_zero(self):
        result = fixture("edits-applied", extra=["--classify-only"])
        self.assertEqual(result.returncode, 0)
        self.assertIn("title=applied-migration-changed::", result.stdout)
        self.assertNotIn("::error", result.stdout)

    def test_report_is_written_as_json_and_to_the_github_output(self):
        with tempfile.TemporaryDirectory() as temp:
            report = os.path.join(temp, "report.json")
            output = os.path.join(temp, "output")
            summary = os.path.join(temp, "summary")
            base = os.path.join(FIXTURES, "contracting-with-marker", "base")
            head = os.path.join(FIXTURES, "contracting-with-marker", "head")
            result = run(
                ["--directory", FOLDER, "--versions", "sequential", "--base-directory", base,
                 "--head-directory", head, "--report", report],
                env={"GITHUB_OUTPUT": output, "GITHUB_STEP_SUMMARY": summary},
            )
            self.assertEqual(result.returncode, 0, result.stdout)
            with open(report) as handle:
                data = json.load(handle)
            self.assertEqual(data, [{
                "path": "db/migration/V2__drop_name.sql", "version": "2", "class": "contracting",
                "reasons": ["drop column customers.name"], "marker": "v1.2.3",
            }])
            with open(output) as handle:
                self.assertEqual(handle.read(), "report=" + json.dumps(data) + "\n")
            with open(summary) as handle:
                self.assertIn("| contracting |", handle.read())

    def test_base_and_head_directories_are_required_together_without_base(self):
        self.assertEqual(run(["--directory", FOLDER, "--versions", "sequential"]).returncode, 2)


class Classification(unittest.TestCase):
    CONTRACTING = [
        "drop table t",
        "DROP TABLE IF EXISTS public.t CASCADE",
        "alter table t drop column c",
        "alter table only t drop c",
        "alter table if exists s.t drop column if exists c",
        "drop schema s",
        "drop view v",
        "drop materialized view v",
        "drop type ty",
        "drop sequence sq",
        "alter table t rename to u",
        "alter table t rename column a to b",
        "alter index i rename to j",
        "alter table t alter column c type text",
        "alter table t alter c set data type bigint",
        "alter table t alter column c set not null",
        "alter table t add column c int not null",
        "alter table t add c int not null, add d int",
        "update t set a = 1",
        "update only s.t as x set a = 1",
        "delete from t",
        "truncate t",
        "truncate table only t, u",
        'alter table "My Table" drop column "Some Col"',
        "do $$ begin delete from t; end $$",
        "drop function f(int)",
        "drop function if exists a(int), b()",
        "drop procedure p()",
        "drop policy p on t",
        "drop trigger g on t",
        "drop function f(); create function g() returns int as $$ select 1 $$ language sql",
        "drop policy p on t; create policy q on t using (true)",
        "drop policy p on t; create policy p on u using (true)",
        "drop trigger g on t; create trigger g after insert on u for each row execute function f()",
        "create policy p on t using (true); drop policy p on t",
        "drop function f() cascade",
        "drop index i cascade",
        "drop policy p on t cascade; create policy p on t using (true)",
        "alter table t drop constraint k cascade",
        "create function f() returns void as $f$ begin update t set a = 1; end $f$ language plpgsql",
    ]
    ADDITIVE = [
        "create table t (id int)",
        "alter table t add column c int",
        "alter table t add column c int not null default 0",
        "alter table t add constraint k unique (c)",
        "alter table t drop constraint k",
        "alter table t alter column c drop not null",
        "alter table t alter column c set default 1",
        "alter table t alter column c drop default",
        "drop index i",
        "drop function f(); create function f() returns int as $$ select 1 $$ language sql",
        "drop function f(int); create or replace function s.f(text) returns int as $$ select 1 $$ language sql",
        "drop procedure p(); create procedure p() language sql as $$ select 1 $$",
        "drop policy p on t; create policy p on t for update to r using (true)",
        "drop trigger g on t; create or replace trigger g after insert on t for each row execute function f()",
        "create or replace function f() returns int as $$ select 1 $$ language sql",
        "create table t (a int); create policy p on t using (true); drop policy p on t",
        "create table t (a int); create trigger g after insert on t for each row execute function f(); drop trigger g on t cascade",
        "create table t (a int, b int references u (id) on delete cascade)",
        "alter table t add constraint k foreign key (a) references u (id) on delete cascade",
        "alter table t drop constraint k, add constraint k foreign key (a) references u (id) on delete cascade",
        "alter table t drop constraint k, add constraint k foreign key (a) references u (id) on update cascade",
        "create table if not exists t (id int)",
        "comment on table t is $$Owner's table$$",
        "create index i on t (c)",
        "create table t (a int references u (id) on update cascade on delete cascade)",
        "create trigger g before update or delete on t for each row execute function f()",
        "insert into t values (1) on conflict (id) do update set a = 1",
        "select * from t for update",
        "grant select, update, delete on t to r",
        "-- drop table t",
        "/* truncate t */ select 1",
        "insert into t values ('delete from t; drop table t')",
        "select $$ not sql $$ ",
    ]

    def test_contracting_statements(self):
        for sql in self.CONTRACTING:
            with self.subTest(sql=sql):
                self.assertEqual(check_migrations.classify_sql(sql)["class"], "contracting")

    def test_additive_statements(self):
        for sql in self.ADDITIVE:
            with self.subTest(sql=sql):
                self.assertEqual(check_migrations.classify_sql(sql)["class"], "additive")

    def test_table_created_by_the_migration_is_exempt_even_when_qualified(self):
        sql = "create table s.t (a int); alter table t drop column a; delete from s.t;"
        self.assertEqual(check_migrations.classify_sql(sql)["class"], "additive")

    def test_reason_of_a_cascade_names_the_dropped_object(self):
        result = check_migrations.classify_sql("drop function if exists audit_row(text, uuid) cascade;")
        self.assertEqual(result["reasons"], ["drop function audit_row ... cascade"])

    def test_replaced_policy_is_not_a_reason_but_the_rest_of_the_migration_is(self):
        sql = "drop policy p on t; create policy p on t using (true); delete from t;"
        self.assertEqual(check_migrations.classify_sql(sql)["reasons"], ["delete from t"])

    def test_apostrophe_in_a_dollar_quoted_text_does_not_hide_what_follows(self):
        for sql in (
            "comment on table t is $$Owner's table$$; alter table t drop column name;",
            "select $tag$ ' $tag$; drop table u;",
        ):
            with self.subTest(sql=sql):
                self.assertEqual(check_migrations.classify_sql(sql)["class"], "contracting")

    def test_closing_dollar_tag_after_a_letter_or_digit_is_recognised(self):
        for sql in (
            "create function f() returns int as $$ begin return 1; end$$ language plpgsql;"
            " insert into t values ('price $$ x'); drop table u;",
            "create function f() returns int as $f$ select 1$f$ language sql; drop table u;",
        ):
            with self.subTest(sql=sql):
                self.assertEqual(check_migrations.classify_sql(sql)["class"], "contracting")

    def test_dollar_after_an_identifier_character_opens_nothing(self):
        sql = "select a$$b from t; select 1 as c$d$ from t; insert into t values ('x'); alter table t add column e int;"
        self.assertEqual(check_migrations.classify_sql(sql)["class"], "additive")
        self.assertEqual(check_migrations.classify_sql("select a$$b; drop table u;")["class"], "contracting")

    def test_table_created_if_not_exists_is_not_exempt(self):
        sql = "create table if not exists t (id int); alter table t drop column name;"
        self.assertEqual(check_migrations.classify_sql(sql)["class"], "contracting")

    def test_references_added_to_an_existing_table_block_a_delete(self):
        for sql, expected in (
            ("alter table s add constraint k foreign key (a) references u (id)", ["u"]),
            ("alter table s add column a bigint references u (id)", ["u"]),
            ("alter table s add column a bigint references u (id) on delete set null", []),
            ("alter table s add constraint k foreign key (a) references u (id) on delete cascade", []),
            ("create table u (id int); alter table s add column a bigint references u (id)", []),
            ("create table if not exists t (a int references t (id))", []),
            ("alter table t add column p bigint references t (id)", []),
            ("alter table s.t add column p bigint references t (id)", []),
            ("create table t (id int, p int references t (id))", []),
        ):
            with self.subTest(sql=sql):
                self.assertEqual(check_migrations.classify_sql(sql)["blocks"], expected)

    def test_removals_that_are_one_statement(self):
        for sql in (
            "drop domain d", "drop extension e", "alter table t set schema other",
            "alter type ty drop attribute a",
        ):
            with self.subTest(sql=sql):
                self.assertEqual(check_migrations.classify_sql(sql)["class"], "contracting")

    def test_other_table_is_not_exempt(self):
        sql = "create table t (a int); alter table u drop column a;"
        self.assertEqual(check_migrations.classify_sql(sql)["class"], "contracting")

    def test_blocking_references(self):
        sql = "create table t (a int references u (id), b int references v (id) on delete set null, c int references t (a))"
        self.assertEqual(check_migrations.classify_sql(sql)["blocks"], ["u"])

    def test_version_comparison_ignores_trailing_zeros(self):
        self.assertEqual(check_migrations.version_key("1_0"), check_migrations.version_key("1"))
        self.assertLess(check_migrations.version_key("1.9"), check_migrations.version_key("1.10"))

    def test_timestamp_validation(self):
        self.assertTrue(check_migrations.valid_timestamp("20260228235959"))
        self.assertFalse(check_migrations.valid_timestamp("20260230000000"))
        self.assertFalse(check_migrations.valid_timestamp("20260101246000"))
        self.assertFalse(check_migrations.valid_timestamp("2026010100000"))


class GitMode(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = self.temp.name
        self.env = {
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull, "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.com",
        }
        self.git("init", "-q")
        self.write(FOLDER + "/V1__init.sql", "create table customers (id bigint primary key);\n")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "base")
        self.git("tag", "v1.0.0")
        self.base = self.git("rev-parse", "HEAD").stdout.strip()

    def git(self, *arguments):
        environment = dict(os.environ)
        environment.update(self.env)
        return subprocess.run(
            ["git"] + list(arguments), cwd=self.root, env=environment, check=True,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, universal_newlines=True,
        )

    def write(self, path, text):
        full = os.path.join(self.root, path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w") as handle:
            handle.write(text)

    def check(self, *extra):
        return run(["--directory", FOLDER, "--versions", "sequential", "--base", self.base] + list(extra),
                   cwd=self.root, env=self.env)

    def test_marker_with_an_existing_tag_is_accepted(self):
        self.write(FOLDER + "/V2__drop.sql", "alter table customers drop column id;\n")
        self.write(".contracting-migrations", FOLDER + "/V2__drop.sql v1.0.0\n\n")
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("| contracting | drop column customers.id | v1.0.0 |", result.stdout)

    def test_marker_with_an_existing_four_part_tag_is_accepted(self):
        self.git("tag", "v2026.12.14.2")
        self.write(FOLDER + "/V2__drop.sql", "alter table customers drop column id;\n")
        self.write(".contracting-migrations", FOLDER + "/V2__drop.sql v2026.12.14.2\n")
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("| contracting | drop column customers.id | v2026.12.14.2 |", result.stdout)

    def test_marker_with_a_missing_four_part_tag_is_refused(self):
        self.write(FOLDER + "/V2__drop.sql", "alter table customers drop column id;\n")
        self.write(".contracting-migrations", FOLDER + "/V2__drop.sql v2026.12.14.2\n")
        result = self.check()
        self.assertEqual(result.returncode, 1)
        self.assertIn("title=unknown-release::", result.stdout)
        self.assertNotIn("title=invalid-marker::", result.stdout)

    def test_folder_written_with_a_leading_dot_is_still_matched(self):
        self.write(FOLDER + "/V1__init.sql", "create table customers (id bigint);\n")
        for folder in ("./" + FOLDER, FOLDER + "/", "db//migration"):
            with self.subTest(folder=folder):
                result = run(["--directory", folder, "--versions", "sequential", "--base", self.base],
                             cwd=self.root, env=self.env)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("title=applied-migration-changed::", result.stdout)

    def test_marker_with_an_unknown_tag_is_refused(self):
        self.write(FOLDER + "/V2__drop.sql", "alter table customers drop column id;\n")
        self.write(".contracting-migrations", FOLDER + "/V2__drop.sql v9.9.9\n")
        result = self.check()
        self.assertEqual(result.returncode, 1)
        self.assertIn("title=unknown-release::", result.stdout)

    def test_edit_of_an_applied_migration_is_read_from_the_base_commit(self):
        self.write(FOLDER + "/V1__init.sql", "create table customers (id bigint);\n")
        result = self.check()
        self.assertEqual(result.returncode, 1)
        self.assertIn("title=applied-migration-changed::", result.stdout)

    def test_new_migration_numbered_below_the_base_is_refused(self):
        self.write(FOLDER + "/V0_5__early.sql", "create table early (id bigint);\n")
        result = self.check()
        self.assertEqual(result.returncode, 1)
        self.assertIn("title=version-not-above-base::", result.stdout)

    def test_classify_only_against_the_empty_tree_classifies_every_migration(self):
        result = run(
            ["--directory", FOLDER, "--versions", "sequential", "--classify-only",
             "--base", "4b825dc642cb6eb9a060e54bf8d69288fbee4904"],
            cwd=self.root, env=self.env,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("| `db/migration/V1__init.sql` | additive | - | - |", result.stdout)


if __name__ == "__main__":
    unittest.main()
