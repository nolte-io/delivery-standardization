"""Backfill driver that grades an explicit key list instead of a date window.

Mirrors `python -m nolte_grader backfill` exactly (same adapters, core, judge,
aggregation, formatters) but selects issues by `key in (...)` so it grades a
specific delivered-items list regardless of resolutiondate. Run from the grader/
directory so .env and config/ resolve.

Usage: python run_keys.py KEY1,KEY2,... [--from YYYY-MM-DD] [--to YYYY-MM-DD]
"""
from __future__ import annotations

import os
import sys
import uuid
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

# --- .env loading (same boundary rule as __main__) -------------------------
from nolte_grader.__main__ import _load_dotenv, _write_csv  # reuse exact helpers

_DOTENV = Path.cwd() / ".env"
if _DOTENV.exists():
    _load_dotenv(_DOTENV)
    print(f"[grader] loaded {_DOTENV}", file=sys.stderr)

import yaml  # noqa: E402

from nolte_grader.adapters.jira import FieldDiscovery, JiraHttpClient  # noqa: E402
from nolte_grader.adapters.judge import AnthropicJudgeClient  # noqa: E402
from nolte_grader.adapters.secrets.env import EnvSecretsProvider  # noqa: E402
from nolte_grader.core.aggregator import aggregate  # noqa: E402
from nolte_grader.core.config import GraderConfig  # noqa: E402
from nolte_grader.core.errors import JiraFieldNotFoundError  # noqa: E402
from nolte_grader.core.grader import Grader  # noqa: E402
from nolte_grader.core.models import IssueGrade, RollupWindow  # noqa: E402
from nolte_grader.formatters.excel import write_workbook  # noqa: E402
from nolte_grader.formatters.markdown import format_rollup  # noqa: E402


def main() -> None:
    keys_arg = sys.argv[1]
    keys = [k.strip() for k in keys_arg.split(",") if k.strip()]
    from_date = date.fromisoformat("2026-05-01")
    to_date = date.fromisoformat("2026-05-31")
    for i, a in enumerate(sys.argv):
        if a == "--from":
            from_date = date.fromisoformat(sys.argv[i + 1])
        if a == "--to":
            to_date = date.fromisoformat(sys.argv[i + 1])

    config_path = Path.cwd() / "config" / "grader.config.yaml"
    print(f"[grader] config: {config_path}", file=sys.stderr)
    with config_path.open("r", encoding="utf-8") as f:
        raw: dict[str, Any] = yaml.safe_load(f)

    secrets = EnvSecretsProvider()
    token = secrets.jira_token()
    instance_url: str = raw["jira"]["instance_url"]
    email: str = raw["jira"]["service_account_email"]

    with JiraHttpClient(instance_url, email, token) as client:
        me = client.whoami()
        print(f"[grader] auth OK — {me.get('displayName', '?')} "
              f"<{me.get('emailAddress', '?')}>", file=sys.stderr)

        discovery = FieldDiscovery(client, instance_url=instance_url)
        cf_names: dict[str, str] = raw.get("custom_fields", {})
        cf_resolved = dict(cf_names)
        for key in ("design_artifact_link", "production_release_reference", "impact_measurement_link"):
            if cf_names.get(key):
                try:
                    field_id = discovery.resolve(cf_names[key])
                    cf_resolved[key] = field_id
                    print(f"[grader]   '{cf_names[key]}' → {field_id}", file=sys.stderr)
                except JiraFieldNotFoundError:
                    print(f"[grader]   WARNING: '{cf_names[key]}' not found — skipping",
                          file=sys.stderr)
        raw["custom_fields"] = cf_resolved
        config = GraderConfig.model_validate(raw)
        print("[grader] config valid.", file=sys.stderr)

        # --- key-based selection (the only change vs date-window backfill) ---
        key_clause = ", ".join(keys)
        jql = f"key in ({key_clause}) ORDER BY key ASC"
        print(f"[grader] grading {len(keys)} keys", file=sys.stderr)

        judge_client = None
        try:
            anthropic_key = secrets.anthropic_key()
            pkg_dir = Path(__file__).resolve().parent
            prompts_dir = pkg_dir
            for _ in range(6):
                candidate = prompts_dir / "prompts"
                if candidate.is_dir():
                    prompts_dir = candidate
                    break
                prompts_dir = prompts_dir.parent
            else:
                prompts_dir = Path.cwd() / "prompts"
            judge_client = AnthropicJudgeClient(config.judge, anthropic_key, prompts_dir)
            print(f"[grader] judge client ready (prompts: {prompts_dir})", file=sys.stderr)
        except Exception as exc:
            print(f"[grader] judge client unavailable — deterministic only: {exc}",
                  file=sys.stderr)

        run_id = uuid.uuid4().hex[:8]
        run_start = datetime.now(timezone.utc)
        grader = Grader(config, jira_client=client, judge_client=judge_client)
        grades: list[IssueGrade] = []
        errors: list[dict[str, str]] = []
        issue_count = 0

        for search_result in client.search_issues(jql, ["*all"]):
            issue_key: str = search_result.get("key", "?")
            issue_count += 1
            print(f"[grader]   [{issue_count}] grading {issue_key} ...",
                  end="\r", file=sys.stderr)
            try:
                cl = search_result.get("changelog", {})
                if cl.get("total", 0) > len(cl.get("histories", [])):
                    issue = client.get_issue(issue_key)
                else:
                    issue = search_result
                subtask_refs = (issue.get("fields") or {}).get("subtasks") or []
                subtasks: list[dict[str, Any]] = []
                for ref in subtask_refs:
                    st_key = ref.get("key", "")
                    if st_key:
                        subtasks.append(client.get_issue(st_key))
                grade = grader.grade_issue_from_data(issue, subtasks)
                grades.append(grade)
            except Exception as exc:
                errors.append({"issue_key": issue_key, "error": str(exc)})
                print(f"\n[grader]   ERROR {issue_key}: {exc}", file=sys.stderr)

        elapsed = (datetime.now(timezone.utc) - run_start).total_seconds()
        print(f"\n[grader] graded {len(grades)} issues, {len(errors)} errors "
              f"in {elapsed:.1f}s", file=sys.stderr)
        if not grades:
            print("[grader] No issues graded. Exiting.", file=sys.stderr)
            sys.exit(0)

        window = RollupWindow(from_date=from_date, to_date=to_date)
        report = aggregate(grades, run_id=run_id, window=window,
                           cycle_time_threshold_days=config.thresholds.cycle_time_days)

        run_dir = Path(config.output.directory.format(run_id=run_id))
        run_dir.mkdir(parents=True, exist_ok=True)
        with (run_dir / "grades.json").open("w", encoding="utf-8") as jf:
            for g in grades:
                jf.write(g.model_dump_json() + "\n")
        _write_csv(run_dir / "grades.csv", grades)
        md = format_rollup(report)
        (run_dir / "rollup.md").write_text(md, encoding="utf-8")
        write_workbook(report, grades, instance_url, run_dir / "grades.xlsx")
        if errors:
            import json
            (run_dir / "errors.json").write_text(json.dumps(errors, indent=2), encoding="utf-8")

        print("", file=sys.stderr)
        print(f"run_id:            {run_id}", file=sys.stderr)
        print(f"issues_graded:     {len(grades)}", file=sys.stderr)
        print(f"errors:            {len(errors)}", file=sys.stderr)
        print(f"six_yes_pass_rate: {report.system.six_yes_pass_rate:.0%}", file=sys.stderr)
        print(f"run_dir:           {run_dir.resolve()}", file=sys.stderr)
        sys.stdout.write("\n" + "=" * 70 + "\n")
        sys.stdout.write(f"rollup.md — run {run_id}\n")
        sys.stdout.write("=" * 70 + "\n")
        sys.stdout.write(md)
        sys.stdout.flush()


if __name__ == "__main__":
    main()
