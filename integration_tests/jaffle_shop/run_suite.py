"""Run the Jaffle Shop dbt-checks integration suite and assert exact outcomes."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence


PROJECT_DIR = Path(__file__).resolve().parent
REPO_DIR = PROJECT_DIR.parents[1]
DB_PATH = Path(os.environ.get("JAFFLE_SHOP_DB_PATH", PROJECT_DIR / "target" / "jaffle_shop.duckdb")).resolve()
PROFILES_DIR = Path(os.environ.get("JAFFLE_SHOP_PROFILES_DIR", PROJECT_DIR)).resolve()


@dataclass(frozen=True)
class CheckCase:
    check: str
    resource: str
    passes: bool


FOCUSED_CASES = [
    CheckCase("model_has_properties_file", "customers", True),
    CheckCase("model_has_properties_file", "mart_without_docs", False),
    CheckCase("model_has_description", "customers", True),
    CheckCase("model_has_description", "mart_without_docs", False),
    CheckCase("model_has_test", "customers", True),
    CheckCase("model_has_test", "mart_without_docs", False),
    CheckCase("column_is_documented", "customers", True),
    CheckCase("column_is_documented", "stg_orders", True),
    CheckCase("column_is_documented", "stg_sql_column_override", False),
    CheckCase("column_is_documented", "stg_yaml_column_exemption", True),
    CheckCase("column_is_documented", "fct_yaml_column_exemption", True),
    CheckCase("column_is_documented", "fct_documented_columns", True),
    CheckCase("column_is_documented", "fct_optional_column_type", True),
    CheckCase("column_is_documented", "fct_missing_column_docs", False),
    CheckCase("column_is_documented", "fct_missing_column_type", False),
    CheckCase("model_has_contract", "dim_contract_enforced", True),
    CheckCase("model_has_contract", "dim_missing_contract", False),
    CheckCase("model_has_grain_test", "customers", True),
    CheckCase("model_has_grain_test", "fct_composite_grain", True),
    CheckCase("model_has_grain_test", "dim_missing_grain_not_null", False),
    CheckCase("model_has_grain_test", "orders", True),
    CheckCase("model_has_grain_test", "dim_sql_grain_exemption", True),
    CheckCase("model_has_grain_test", "stg_orders", True),
    CheckCase("model_name_matches_pattern", "fct_composite_grain", True),
    CheckCase("model_name_matches_pattern", "customers", True),
    CheckCase("model_name_matches_pattern", "orders", True),
    CheckCase("model_name_matches_pattern", "yaml_pattern_model", True),
    CheckCase("model_name_matches_pattern", "inline_sql_pattern_case", True),
    CheckCase("model_name_matches_pattern", "mart_without_docs", False),
    CheckCase("public_models_have_descriptions", "customers", True),
    CheckCase("public_models_have_descriptions", "mart_without_docs", False),
]

EXPECTED_ALL_FAILURES = {
    "model_has_properties_file": {"mart_without_docs"},
    "model_has_description": {"mart_without_docs"},
    "model_has_test": {"mart_without_docs"},
    "source_table_has_description": {"raw_orders"},
    "source_table_has_test": {"raw_orders"},
    "column_is_documented": {
        "fct_missing_column_docs",
        "mart_without_docs",
        "fct_missing_column_type",
        "stg_sql_column_override",
    },
    "model_has_contract": {"dim_missing_contract"},
    "model_has_grain_test": {"dim_missing_grain_not_null"},
    "model_name_matches_pattern": {"mart_without_docs"},
    "public_models_have_descriptions": {"mart_without_docs"},
}


def command(args: Sequence[str], *, cwd: Path = PROJECT_DIR, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        list(args), cwd=cwd, env=env, text=True, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, check=False,
    )
    return result


def dbt(*args: str, project: Path = PROJECT_DIR, env: dict[str, str | None] | None = None) -> subprocess.CompletedProcess[str]:
    effective_env = os.environ.copy()
    effective_env.setdefault("JAFFLE_SHOP_DB_PATH", str(DB_PATH))
    effective_env["DBT_STATIC_ANALYSIS"] = "strict"
    if env is not None:
        for key, value in env.items():
            if value is None:
                effective_env.pop(key, None)
            else:
                effective_env[key] = value
    return command(
        [
            "dbt", *args, "--no-manage-state",
            "--project-dir", str(project), "--profiles-dir", str(PROFILES_DIR),
        ],
        cwd=project,
        env=effective_env,
    )


RESOURCE_PREFIX = re.compile(
    r"^(?:model|source|snapshot|seed|test|exposure|analysis|metric|semantic_model|saved_query)\."
)


def unwrap_table_rows(output: str) -> list[list[str]]:
    """Reassemble wrapped rows from dbt check's ASCII output tables."""
    rows: list[list[str]] = []
    for line in output.splitlines():
        if not (line.startswith("│") and line.endswith("│")):
            continue
        cells = [cell.strip() for cell in line[1:-1].split("┆")]
        if cells[0] == "unique_id":
            continue
        if RESOURCE_PREFIX.match(cells[0]):
            rows.append(cells)
        elif rows and len(cells) == len(rows[-1]):
            if cells[0]:
                rows[-1][0] += cells[0]
            for idx in range(1, len(cells)):
                if cells[idx]:
                    rows[-1][idx] = f"{rows[-1][idx]} {cells[idx]}".strip()
    return rows


def normalized_output(output: str) -> str:
    """Return raw output plus unwrapped table rows so 80-col wrapping never breaks matching."""
    unwrapped = "\n".join(" | ".join(row) for row in unwrap_table_rows(output))
    return f"{output}\n{unwrapped}"


def assert_case(case: CheckCase) -> None:
    selector = case.resource
    result = dbt("check", case.check, "--select", selector)
    if "NoNodesForSelectionCriteria" in result.stdout or "Skipped [" in result.stdout:
        raise AssertionError(f"Focused selector {selector!r} selected no check resources:\n{result.stdout}")
    if (result.returncode == 0) != case.passes:
        raise AssertionError(
            f"{case.check} --select {selector}: expected "
            f"{'pass' if case.passes else 'failure'}, got exit {result.returncode}\n{result.stdout}"
        )
    if not case.passes and case.resource not in normalized_output(result.stdout):
        raise AssertionError(f"Expected {case.resource} in focused result:\n{result.stdout}")


def assert_source_cases(check_name: str) -> None:
    """Source selection is not supported by dbt check 2.0.6; run each check alone."""
    result = dbt("check", check_name)
    if result.returncode != 1 or "raw_orders" not in result.stdout:
        raise AssertionError(f"{check_name} should report raw_orders:\n{result.stdout}")
    if "raw_customers" in result.stdout:
        raise AssertionError(f"{check_name} unexpectedly reported passing raw_customers:\n{result.stdout}")


def assert_full_suite() -> None:
    result = dbt("check")
    if result.returncode != 1:
        raise AssertionError(f"Plain dbt check should fail intentionally, got {result.returncode}:\n{result.stdout}")
    reported_counts = {
        name: int(count)
        for name, count in re.findall(
            r"check '([^']+)' failed with (\d+) violation\(s\)", result.stdout
        )
    }
    expected_counts = {
        check_name: len(resources)
        for check_name, resources in EXPECTED_ALL_FAILURES.items()
    }
    if reported_counts != expected_counts:
        raise AssertionError(
            f"Expected exactly these check violation counts: {expected_counts}; "
            f"got {reported_counts}:\n{result.stdout}"
        )
    output = normalized_output(result.stdout)
    for check_name, resources in EXPECTED_ALL_FAILURES.items():
        if check_name not in output:
            raise AssertionError(f"Full check output omitted {check_name}:\n{result.stdout}")
        for resource in resources:
            if resource not in output:
                raise AssertionError(f"Full check output omitted {check_name} resource {resource}:\n{result.stdout}")
    for resource in {"raw_orders", "dim_missing_grain_not_null", "mart_without_docs"}:
        if resource not in output:
            raise AssertionError(f"Full check output omitted expected failing resource {resource}:\n{result.stdout}")


def invalid_settings_cases() -> None:
    """Exercise invalid argument handling in tiny throwaway dbt projects."""
    invalid_cases = [
        (
            "wrong_type", "model_has_grain_test",
            '"checks.model_has_grain_test": "true"',
            "check config must be true, false, or an object",
        ),
        (
            "unknown_option", "model_has_grain_test",
            '"checks.model_has_grain_test": {"unknown": true}',
            "unknown check option",
        ),
        (
            "empty_argument", "model_has_grain_test",
            '"checks.model_has_grain_test": {"accepted_test_names": []}',
            "accepted_test_names must be a nonempty array",
        ),
        (
            "wrong_argument_type", "model_has_grain_test",
            '"checks.model_has_grain_test": {"accepted_test_names": "unique"}',
            "accepted_test_names must be a nonempty array",
        ),
        (
            "wrong_boolean_argument", "column_is_documented",
            '"checks.column_is_documented": {"require_data_type": "false"}',
            "require_data_type must be a boolean",
        ),
        (
            "wrong_integer_argument_string", "model_has_static_analysis",
            '"checks.model_has_static_analysis": {"when_downstream_models_exceed": "2"}',
            "when_downstream_models_exceed must be an integer",
        ),
        (
            "wrong_integer_argument_float", "model_has_static_analysis",
            '"checks.model_has_static_analysis": {"when_downstream_models_exceed": 1.5}',
            "when_downstream_models_exceed must be an integer",
        ),
        (
            "negative_integer_argument", "model_has_static_analysis",
            '"checks.model_has_static_analysis": {"when_downstream_models_exceed": -1}',
            "when_downstream_models_exceed must be >= 0",
        ),
    ]
    with tempfile.TemporaryDirectory(prefix="dbt-checks-invalid-") as temporary:
        root = Path(temporary)
        absent = root / "absent_setting"
        (absent / "models").mkdir(parents=True)
        (absent / "models" / "no_setting.sql").write_text("select 1 as id\n", encoding="utf-8")
        (absent / "dbt_project.yml").write_text(
            "name: absent_setting\nversion: '1.0'\nconfig-version: 2\n"
            "profile: jaffle_shop\nmodel-paths: ['models']\ncheck-paths: ['checks']\n"
            "info_schema:\n  version: 1\n", encoding="utf-8"
        )
        (absent / "packages.yml").write_text(
            f"packages:\n  - local: {REPO_DIR.as_posix()}\n", encoding="utf-8"
        )
        absent_env = os.environ.copy()
        absent_env["JAFFLE_SHOP_DB_PATH"] = str(root / "absent_setting.duckdb")
        deps = dbt("deps", project=absent, env=absent_env)
        if deps.returncode != 0:
            raise AssertionError(f"dbt deps failed for absent setting fixture:\n{deps.stdout}")
        absent_check = dbt("check", "model_has_grain_test", "--select", "no_setting", project=absent, env=absent_env)
        if absent_check.returncode != 0:
            raise AssertionError(f"Absent setting should leave the check unconfigured:\n{absent_check.stdout}")
        for case_name, check_name, setting, expected in invalid_cases:
            project = root / case_name
            (project / "models").mkdir(parents=True)
            (project / "models" / "invalid_case.sql").write_text(
                '{{ config(meta={' + setting + '}) }}\nselect 1 as id\n', encoding="utf-8"
            )
            (project / "dbt_project.yml").write_text(
                "name: invalid_settings\nversion: '1.0'\nconfig-version: 2\n"
                "profile: jaffle_shop\nmodel-paths: ['models']\ncheck-paths: ['checks']\n"
                "info_schema:\n  version: 1\n", encoding="utf-8"
            )
            (project / "packages.yml").write_text(
                f"packages:\n  - local: {REPO_DIR.as_posix()}\n", encoding="utf-8"
            )
            local_env = os.environ.copy()
            local_env["JAFFLE_SHOP_DB_PATH"] = str(root / f"{case_name}.duckdb")
            # Each project has no source dependencies. dbt can create its empty DuckDB file.
            deps = dbt("deps", project=project, env=local_env)
            if deps.returncode != 0:
                raise AssertionError(f"dbt deps failed for {case_name}:\n{deps.stdout}")
            check = dbt(
                "check", check_name, "--select", "invalid_case",
                project=project, env=local_env,
            )
            if check.returncode != 1 or expected not in normalized_output(check.stdout):
                raise AssertionError(f"{case_name}: expected {expected!r}, got {check.returncode}:\n{check.stdout}")

        empty_pattern = root / "empty_pattern"
        (empty_pattern / "models").mkdir(parents=True)
        (empty_pattern / "models" / "bad_pattern.sql").write_text(
            '{{ config(meta={"checks.model_name_matches_pattern": {"pattern": ""}}) }}\nselect 1 as id\n',
            encoding="utf-8",
        )
        (empty_pattern / "dbt_project.yml").write_text(
            "name: empty_pattern\nversion: '1.0'\nconfig-version: 2\n"
            "profile: jaffle_shop\nmodel-paths: ['models']\ncheck-paths: ['checks']\n"
            "info_schema:\n  version: 1\n", encoding="utf-8"
        )
        (empty_pattern / "packages.yml").write_text(
            f"packages:\n  - local: {REPO_DIR.as_posix()}\n", encoding="utf-8"
        )
        pattern_env = os.environ.copy()
        pattern_env["JAFFLE_SHOP_DB_PATH"] = str(root / "empty_pattern.duckdb")
        deps = dbt("deps", project=empty_pattern, env=pattern_env)
        if deps.returncode != 0:
            raise AssertionError(f"dbt deps failed for empty pattern fixture:\n{deps.stdout}")
        check = dbt("check", "model_name_matches_pattern", "--select", "bad_pattern", project=empty_pattern, env=pattern_env)
        if check.returncode != 1 or "pattern must be a nonempty string" not in check.stdout:
            raise AssertionError(f"Empty regex pattern was not rejected as a configuration error:\n{check.stdout}")

        malformed = root / "malformed_regex"
        (malformed / "models").mkdir(parents=True)
        (malformed / "models" / "bad_pattern.sql").write_text(
            '{{ config(meta={"checks.model_name_matches_pattern": {"pattern": "("}}) }}\nselect 1 as id\n',
            encoding="utf-8",
        )
        (malformed / "dbt_project.yml").write_text(
            "name: malformed_regex\nversion: '1.0'\nconfig-version: 2\n"
            "profile: jaffle_shop\nmodel-paths: ['models']\ncheck-paths: ['checks']\n"
            "info_schema:\n  version: 1\n", encoding="utf-8"
        )
        (malformed / "packages.yml").write_text(
            f"packages:\n  - local: {REPO_DIR.as_posix()}\n", encoding="utf-8"
        )
        env = os.environ.copy()
        env["JAFFLE_SHOP_DB_PATH"] = str(root / "malformed_regex.duckdb")
        deps = dbt("deps", project=malformed, env=env)
        if deps.returncode != 0:
            raise AssertionError(f"dbt deps failed for malformed regex fixture:\n{deps.stdout}")
        check = dbt("check", "model_name_matches_pattern", "--select", "bad_pattern", project=malformed, env=env)
        if check.returncode == 0 or not re.search(r"regex|regular expression|pattern", check.stdout, re.I):
            raise AssertionError(f"Malformed regex did not fail with a regex diagnostic:\n{check.stdout}")


def assert_override_removals() -> None:
    """Remove each exemption/override in isolation and prove inherited policy applies."""
    cases = [
        (
            "customers_sql_pattern",
            "model_name_matches_pattern",
            "customers",
            "models/marts/customers.sql",
            '    meta={"checks.model_name_matches_pattern": {"pattern": "customers"}}\n',
            '    meta={}\n',
            "model name does not match pattern",
        ),
        (
            "inline_sql_pattern",
            "model_name_matches_pattern",
            "inline_sql_pattern_case",
            "models/staging/inline_sql_pattern_case.sql",
            '{{ config(meta={"checks.model_name_matches_pattern": {"pattern": "inline_.*"}}) }}\n',
            "",
            "model name does not match pattern",
        ),
        (
            "orders_yaml_pattern_exemption",
            "model_name_matches_pattern",
            "orders",
            "models/marts/schema.yml",
            '        "checks.model_name_matches_pattern": false\n',
            "",
            "model name does not match pattern",
        ),
        (
            "yaml_custom_pattern",
            "model_name_matches_pattern",
            "yaml_pattern_model",
            "models/marts/schema.yml",
            '        "checks.model_name_matches_pattern":\n          pattern: "yaml_.*"\n',
            "",
            "model name does not match pattern",
        ),
        (
            "yaml_column_exemption",
            "column_is_documented",
            "fct_yaml_column_exemption",
            "models/marts/schema.yml",
            '  - name: fct_yaml_column_exemption\n    description: "Fixture for an individual YAML column-check exemption."\n    config:\n      meta:\n        "checks.column_is_documented": false\n        "checks.model_has_grain_test": false\n',
            '  - name: fct_yaml_column_exemption\n    description: "Fixture for an individual YAML column-check exemption."\n    config:\n      meta:\n        "checks.model_has_grain_test": false\n',
            "missing column description",
        ),
        (
            "sql_column_exemption",
            "column_is_documented",
            "dim_sql_grain_exemption",
            "models/marts/dim_sql_grain_exemption.sql",
            ', "checks.column_is_documented": false',
            "",
            "missing column description",
        ),
        (
            "sql_grain_exemption",
            "model_has_grain_test",
            "dim_sql_grain_exemption",
            "models/marts/dim_sql_grain_exemption.sql",
            '{{ config(meta={"checks.model_has_grain_test": false, "checks.column_is_documented": false}) }}\n',
            '{{ config(meta={"checks.column_is_documented": false}) }}\n',
            "missing accepted grain test",
        ),
        (
            "yaml_grain_exemption",
            "model_has_grain_test",
            "orders",
            "models/marts/schema.yml",
            '        "checks.model_has_grain_test": false\n',
            "",
            "missing accepted grain test",
        ),
    ]
    with tempfile.TemporaryDirectory(prefix="dbt-checks-overrides-") as temporary:
        root = Path(temporary)
        for name, check_name, resource, relative_path, old, new, expected in cases:
            project = root / name
            shutil.copytree(
                PROJECT_DIR,
                project,
                ignore=shutil.ignore_patterns("target", "dbt_packages", "logs", "*.duckdb"),
            )
            packages_path = project / "packages.yml"
            packages_path.write_text(f"packages:\n  - local: {REPO_DIR.as_posix()}\n", encoding="utf-8")
            target_file = project / relative_path
            original = target_file.read_text(encoding="utf-8")
            if old not in original:
                raise AssertionError(f"Could not find override to remove for {name} in {relative_path}")
            target_file.write_text(original.replace(old, new, 1), encoding="utf-8")
            env = os.environ.copy()
            env["JAFFLE_SHOP_DB_PATH"] = str(root / f"{name}.duckdb")
            deps = dbt("deps", project=project, env=env)
            if deps.returncode != 0:
                raise AssertionError(f"dbt deps failed for override case {name}:\n{deps.stdout}")
            result = dbt("check", check_name, "--select", resource, project=project, env=env)
            output = normalized_output(result.stdout)
            if result.returncode == 0 or resource not in output or expected not in output:
                raise AssertionError(
                    f"Removing {name} should expose inherited failure {expected!r}:\n{result.stdout}"
                )


def assert_static_analysis_cases() -> None:
    """Exercise model_has_static_analysis DAG counting and CLI/env skip behavior."""
    with tempfile.TemporaryDirectory(prefix="dbt-checks-static-analysis-") as temporary:
        root = Path(temporary)
        project = root / "sa_project"
        models = project / "models"
        models.mkdir(parents=True)
        (project / "dbt_project.yml").write_text(
            "name: sa_project\n"
            "version: '1.0'\n"
            "config-version: 2\n"
            "profile: jaffle_shop\n"
            "model-paths: ['models']\n"
            "check-paths: ['checks']\n"
            "info_schema:\n"
            "  version: 1\n"
            "models:\n"
            "  sa_project:\n"
            "    +meta:\n"
            "      'checks.model_has_static_analysis':\n"
            "        when_downstream_models_exceed: 2\n",
            encoding="utf-8",
        )
        (project / "packages.yml").write_text(
            f"packages:\n  - local: {REPO_DIR.as_posix()}\n", encoding="utf-8"
        )
        (models / "_models.yml").write_text(
            "version: 2\n"
            "models:\n"
            "  - name: sa_off_at_limit\n"
            "    columns:\n"
            "      - name: id\n"
            "        data_tests: [not_null]\n"
            "  - name: sa_off_leaf\n"
            "    config:\n"
            "      static_analysis: off\n"
            "      meta:\n"
            "        'checks.model_has_static_analysis': true\n"
            "  - name: sa_off_default_fail\n"
            "    config:\n"
            "      static_analysis: off\n"
            "      meta:\n"
            "        'checks.model_has_static_analysis': true\n"
            "  - name: sa_off_exempt\n"
            "    config:\n"
            "      static_analysis: off\n"
            "      meta:\n"
            "        'checks.model_has_static_analysis': false\n"
            "  - name: sa_bad_config\n"
            "    config:\n"
            "      meta:\n"
            "        'checks.model_has_static_analysis':\n"
            "          when_downstream_models_exceed: -1\n",
            encoding="utf-8",
        )
        model_files = {
            "sa_off_over_limit.sql": "{{ config(static_analysis='off') }}\nselect 1 as id\n",
            "sa_off_at_limit.sql": "{{ config(static_analysis='off') }}\nselect 1 as id\n",
            "sa_off_leaf.sql": "select 1 as id\n",
            "sa_off_default_fail.sql": "select 1 as id\n",
            "sa_off_exempt.sql": "select 1 as id\n",
            "sa_strict_many.sql": "{{ config(static_analysis='strict') }}\nselect 1 as id\n",
            "sa_baseline_many.sql": "{{ config(static_analysis='baseline') }}\nselect 1 as id\n",
            "sa_bad_config.sql": "select 1 as id\n",
            "sa_child_a.sql": (
                "select a.id from {{ ref('sa_off_over_limit') }} as a\n"
                "inner join {{ ref('sa_off_exempt') }} as b on a.id = b.id\n"
                "inner join {{ ref('sa_strict_many') }} as c on a.id = c.id\n"
                "inner join {{ ref('sa_baseline_many') }} as d on a.id = d.id\n"
            ),
            "sa_child_b.sql": (
                "select a.id from {{ ref('sa_off_over_limit') }} as a\n"
                "inner join {{ ref('sa_off_exempt') }} as b on a.id = b.id\n"
                "inner join {{ ref('sa_strict_many') }} as c on a.id = c.id\n"
                "inner join {{ ref('sa_baseline_many') }} as d on a.id = d.id\n"
            ),
            "sa_grandchild.sql": (
                "select a.id from {{ ref('sa_child_a') }} as a\n"
                "inner join {{ ref('sa_child_b') }} as b on a.id = b.id\n"
            ),
            "sa_mid.sql": "select id from {{ ref('sa_off_at_limit') }}\n",
            "sa_leaf.sql": "select id from {{ ref('sa_mid') }}\n",
            "sa_default_child.sql": "select id from {{ ref('sa_off_default_fail') }}\n",
        }
        for filename, content in model_files.items():
            (models / filename).write_text(content, encoding="utf-8")

        base_env: dict[str, str | None] = {
            "JAFFLE_SHOP_DB_PATH": str(root / "sa_project.duckdb"),
        }
        deps = dbt("deps", project=project, env=base_env)
        if deps.returncode != 0:
            raise AssertionError(f"dbt deps failed for static_analysis fixture:\n{deps.stdout}")

        invocations: list[tuple[str, list[str], dict[str, str | None], set[str], list[str]]] = [
            (
                "default",
                [],
                {"DBT_STATIC_ANALYSIS": None},
                {"sa_off_over_limit", "sa_off_default_fail", "sa_bad_config"},
                [
                    "static_analysis is off with 3 downstream models; required when downstream models exceed 2",
                    "static_analysis is off with 1 downstream model; required when downstream models exceed 0",
                    "when_downstream_models_exceed must be >= 0",
                ],
            ),
            (
                "--static-analysis off",
                ["--static-analysis", "off"],
                {"DBT_STATIC_ANALYSIS": "strict"},
                {"sa_bad_config"},
                ["when_downstream_models_exceed must be >= 0"],
            ),
            (
                "--static-analysis=off",
                ["--static-analysis=off"],
                {"DBT_STATIC_ANALYSIS": "strict"},
                {"sa_bad_config"},
                ["when_downstream_models_exceed must be >= 0"],
            ),
            (
                "DBT_STATIC_ANALYSIS=off",
                [],
                {"DBT_STATIC_ANALYSIS": "off"},
                {"sa_bad_config"},
                ["when_downstream_models_exceed must be >= 0"],
            ),
            (
                "DBT_STATIC_ANALYSIS=off overridden by --static-analysis strict",
                ["--static-analysis", "strict"],
                {"DBT_STATIC_ANALYSIS": "off"},
                {"sa_off_over_limit", "sa_off_default_fail", "sa_bad_config"},
                ["static_analysis is off with 3 downstream models; required when downstream models exceed 2"],
            ),
            (
                "--static-analysis off passes cleanly when configs are valid",
                ["--static-analysis", "off", "--exclude", "sa_bad_config"],
                {"DBT_STATIC_ANALYSIS": None},
                set(),
                [],
            ),
        ]

        for label, extra_args, env_overrides, expected_models, required_issues in invocations:
            result = dbt(
                "check", "model_has_static_analysis", *extra_args,
                project=project, env={**base_env, **env_overrides},
            )
            want_exit = 1 if expected_models else 0
            rows = unwrap_table_rows(result.stdout)
            got_models = {row[0].split(".")[-1] for row in rows}
            issues = [row[1] for row in rows if len(row) > 1]
            missing = [text for text in required_issues if not any(text in issue for issue in issues)]
            if result.returncode != want_exit or got_models != expected_models or missing:
                raise AssertionError(
                    f"model_has_static_analysis ({label}): expected exit {want_exit} "
                    f"models {sorted(expected_models)} issues {required_issues}, "
                    f"got exit {result.returncode} models {sorted(got_models)} "
                    f"issues {issues} (missing: {missing})\n{result.stdout}"
                )


def main() -> int:
    for args in (("deps",),):
        result = dbt(*args)
        if result.returncode != 0:
            raise AssertionError(f"dbt {' '.join(args)} failed:\n{result.stdout}")
        print(f"PASS dbt {' '.join(args)}")

    subprocess.run([sys.executable, str(PROJECT_DIR / "setup_database.py")], check=True)
    if not DB_PATH.exists():
        raise AssertionError(f"Setup did not create DuckDB database {DB_PATH}")

    for args in (("seed",), ("build", "--skip-checks")):
        result = dbt(*args)
        if result.returncode != 0:
            raise AssertionError(f"dbt {' '.join(args)} failed:\n{result.stdout}")
        print(f"PASS dbt {' '.join(args)}")

    assert_full_suite()
    print("PASS plain dbt check returned exactly the declared failures")

    for source_check in ("source_table_has_description", "source_table_has_test"):
        assert_source_cases(source_check)
        print(f"PASS {source_check}: raw_customers passes and raw_orders fails")

    for case in FOCUSED_CASES:
        assert_case(case)
        print(f"PASS {case.check} --select {case.resource} ({'pass' if case.passes else 'expected failure'})")

    assert_override_removals()
    print("PASS removing YAML and SQL overrides restores inherited check failures")

    invalid_settings_cases()
    print("PASS invalid types, unknown options, empty arguments, absent settings, and malformed regex")

    assert_static_analysis_cases()
    print("PASS model_has_static_analysis DAG counting, thresholds, and --static-analysis off skipping")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except AssertionError as error:
        print(error, file=sys.stderr)
        raise SystemExit(1)
