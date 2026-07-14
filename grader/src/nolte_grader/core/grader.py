"""Grader — the library's public entry point. Spec §3.2.

Adapters are injected at construction so NolteOS can swap any of them.
Each has a default implementation for standalone use; see
``nolte_grader.adapters`` (wired in later commits).

Embeddability invariants (spec §3.4):
- No module-level state.
- Never reads os.environ, working directory, or config files.
- No print statements — structlog only.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timezone
from typing import TYPE_CHECKING, Any

from nolte_grader.core.config import GraderConfig, config_hash
from nolte_grader.core.errors import EvaluatorError
from nolte_grader.core.logging import get_logger
from nolte_grader.core.models import (
    DimensionResult,
    IssueGrade,
    RollupReport,
    Verdict,
)
from nolte_grader.evaluators import (
    eval_c1,
    eval_c3,
    eval_w1,
    eval_d1,
    eval_d4,
    eval_d9,
    eval_d10,
    eval_u7,
    eval_u8,
    eval_u10,
    eval_u12,
    eval_y3a,
    eval_y4,
    eval_y5,
    eval_y6,
)
from nolte_grader.parsers.adf import adf_to_text
from nolte_grader.parsers.changelog import ParsedChangelog, parse_changelog
from nolte_grader.parsers.description import extract_sections

if TYPE_CHECKING:
    from nolte_grader.core.protocols import (
        JiraClientProtocol,
        JudgeClientProtocol,
        MetricsSinkProtocol,
        SecretsProviderProtocol,
        StorageProtocol,
    )

log = get_logger(__name__)

# Dimensions that are J-only in this build (no deterministic part).
# They are skipped silently in commit 6; the judge runner adds them in commit 7+.
# NOS-164: D3 removed from grading.
_JUDGE_ONLY_DIMS = frozenset({"Y1", "Y2", "U9", "U11", "C2", "D2"})

# Dimensions whose Y3 overall represents the deterministic gate only (Y3.a).
# Y3.b (judge quality) is added when the judge runner is wired.
_SIX_YES_CODES = ("Y1", "Y2", "Y3", "Y4", "Y5", "Y6")
# NOS-164: U10 relocated to the downstream/completion group.
_UPSTREAM_CODES = ("Y1", "Y2", "Y3", "Y4", "Y5", "Y6", "U7", "U8", "U9", "U11", "U12", "C1", "C2", "C3", "W1")
_COMMITMENT_CODES = ("C1", "C2", "C3")
_WORKFLOW_CODES = ("W1",)
# NOS-164: D5, D6, D7, D8 removed; U10 added as a downstream/completion gate.
_DOWNSTREAM_CODES = ("U10", "D1", "D2", "D4", "D9", "D10")

# NOS-164: fixed evidence-code taxonomy per judge dimension, mapping each code to
# its verdict. The verdict is DERIVED from the (validated) evidence code rather
# than trusting the model's ``verdict`` field, which the model tends to hedge to
# INSUFFICIENT_EVIDENCE even when it names a definite code. A code outside the
# dimension's taxonomy is remapped to EVIDENCE_INSUFFICIENT_TO_JUDGE (never crashes).
_UNIVERSAL_JUDGE_CODES: dict[str, Verdict] = {
    "INSUFFICIENT_EVIDENCE": Verdict.INSUFFICIENT_EVIDENCE,
    "EVIDENCE_INSUFFICIENT_TO_JUDGE": Verdict.INSUFFICIENT_EVIDENCE,
    "NOT_APPLICABLE": Verdict.NOT_APPLICABLE,
}
_JUDGE_EVIDENCE_TAXONOMY: dict[str, dict[str, Verdict]] = {
    "Y1": {
        "BUSINESS_OBJECTIVE_PRESENT": Verdict.PASS,
        "BUSINESS_OBJECTIVE_MISSING": Verdict.FAIL,
        "BUSINESS_OBJECTIVE_WEAK": Verdict.FAIL,
        "BUSINESS_OBJECTIVE_NO_MECHANISM": Verdict.FAIL,
    },
    "Y2": {
        "IMPACT_HAS_METRIC_THRESHOLD_AND_OBSERVATION": Verdict.PASS,
        "IMPACT_MISSING_METRIC": Verdict.FAIL,
        "IMPACT_MISSING_OBSERVATION_POINT": Verdict.FAIL,
        "IMPACT_MISSING_THRESHOLD": Verdict.FAIL,
        "IMPACT_SECTION_EMPTY": Verdict.FAIL,
        "IMPACT_VAGUE_OR_ASPIRATIONAL": Verdict.FAIL,
    },
    "C2": {
        "SCENARIOS_COVER_CORE_RULE": Verdict.PASS,
        "SCENARIOS_COVER_ONLY_EDGE_CASES": Verdict.FAIL,
        "SCENARIOS_PLACEHOLDER_OR_EMPTY": Verdict.FAIL,
        "SCENARIOS_NOT_GIVEN_WHEN_THEN": Verdict.FAIL,
    },
    "D2": {
        "DESIGN_PRESENT_AS_REQUIRED": Verdict.PASS,
        "DESIGN_NOT_REQUIRED_WORK_TRIVIAL": Verdict.PASS,
        "DESIGN_MISSING_FOR_COMPLEX_WORK": Verdict.FAIL,
    },
    "U9": {
        "DEFECT_MAPS_TO_SCENARIO": Verdict.PASS,
        "MAPS_TO_SCENARIO": Verdict.PASS,
        "DEFECT_IS_SCOPE_EVOLUTION": Verdict.FAIL,
        "SCOPE_EVOLUTION": Verdict.FAIL,
        "DEFECT_DESCRIPTION_INSUFFICIENT": Verdict.INSUFFICIENT_EVIDENCE,
    },
    "U11": {
        "TYPE_CORRECT": Verdict.PASS,
        "TYPE_MISMATCH": Verdict.FAIL,
    },
}


def _validate_judge_result(result: DimensionResult, dim: str) -> DimensionResult:
    """Enforce the fixed evidence-code taxonomy for a judge dimension.

    - Universal codes (INSUFFICIENT_EVIDENCE, NOT_APPLICABLE) pass through with
      their canonical verdict.
    - A code in the dimension's taxonomy has its verdict DERIVED from the code
      (the model's own ``verdict`` field is ignored — it hedges unreliably).
    - Any other code is remapped to EVIDENCE_INSUFFICIENT_TO_JUDGE with a warning.
    Never raises.
    """
    taxonomy = _JUDGE_EVIDENCE_TAXONOMY.get(dim)
    if taxonomy is None:
        return result
    code = result.evidence_code
    if code in _UNIVERSAL_JUDGE_CODES:
        return result.model_copy(update={"verdict": _UNIVERSAL_JUDGE_CODES[code]})
    if code in taxonomy:
        return result.model_copy(update={"verdict": taxonomy[code]})
    log.warning(
        "judge returned unrecognized evidence code — mapping to EVIDENCE_INSUFFICIENT_TO_JUDGE",
        dimension=dim, returned_code=code,
    )
    return result.model_copy(update={
        "verdict": Verdict.INSUFFICIENT_EVIDENCE,
        "evidence_code": "EVIDENCE_INSUFFICIENT_TO_JUDGE",
        "rationale": (
            f"Judge returned unrecognized evidence code {code!r} for {dim}; "
            f"mapped to insufficient evidence."
        ),
    })


class Grader:
    """Core grading engine.

    Instantiate with a ``GraderConfig``. Adapters are optional at
    construction; missing adapters raise ``NotImplementedError`` when
    the corresponding method is called.
    """

    def __init__(
        self,
        config: GraderConfig,
        *,
        jira_client: JiraClientProtocol | None = None,
        judge_client: JudgeClientProtocol | None = None,
        storage: StorageProtocol | None = None,
        secrets: SecretsProviderProtocol | None = None,
        metrics: MetricsSinkProtocol | None = None,
    ) -> None:
        self._config = config
        self._jira_client = jira_client
        self._judge_client = judge_client
        self._storage = storage
        self._secrets = secrets
        self._metrics = metrics

    @property
    def config(self) -> GraderConfig:
        return self._config

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def grade_issue(self, issue_key: str) -> IssueGrade:
        """Grade a single issue via the Jira adapter.

        Requires ``jira_client`` to be set. Fetches the issue and all
        subtasks, then delegates to ``grade_issue_from_data``.
        """
        if self._jira_client is None:
            raise NotImplementedError(
                "grade_issue requires a jira_client adapter. "
                "Use grade_issue_from_data() to grade pre-fetched data."
            )
        log.info("grading issue", issue_key=issue_key)
        issue = self._jira_client.get_issue(issue_key)
        subtask_refs = issue.get("fields", {}).get("subtasks") or []
        subtasks = []
        for ref in subtask_refs:
            st_key = ref.get("key", "")
            if st_key:
                subtasks.append(self._jira_client.get_issue(st_key))
        return self.grade_issue_from_data(issue, subtasks)

    def grade_issue_from_data(
        self,
        issue: dict[str, Any],
        subtasks: list[dict[str, Any]],
    ) -> IssueGrade:
        """Grade a pre-fetched issue dict (used directly by tests and fixtures).

        Args:
            issue: Raw Jira issue dict (from ``get_issue()`` or a fixture file).
            subtasks: Full Jira dicts for each sub-task (same shape as ``issue``).
        """
        return self._grade(issue, subtasks)

    def grade_issues(self, keys: list[str]) -> list[IssueGrade]:
        """Grade multiple issues. Delegates to grade_issue."""
        return [self.grade_issue(k) for k in keys]

    def grade_by_window(
        self,
        from_date: date,
        to_date: date,
        project_keys: list[str],
    ) -> list[IssueGrade]:
        """Grade all eligible issues in [from_date, to_date] across project_keys.

        Wired in: commit 2 (Jira adapter, JQL search).
        """
        raise NotImplementedError(
            "grade_by_window requires the Jira adapter from commit 2."
        )

    def rollup(
        self,
        grades: list[IssueGrade],
        *,
        run_id: str | None = None,
        window: "RollupWindow | None" = None,
    ) -> RollupReport:
        """Aggregate per-issue grades into a run-level report."""
        from nolte_grader.core.aggregator import aggregate
        from nolte_grader.core.models import RollupWindow as _RollupWindow  # noqa: F401
        return aggregate(
            grades,
            run_id=run_id,
            window=window,
            cycle_time_threshold_days=self._config.thresholds.cycle_time_days,
        )

    # ------------------------------------------------------------------
    # Internal pipeline
    # ------------------------------------------------------------------

    def _grade(
        self,
        issue: dict[str, Any],
        subtasks: list[dict[str, Any]],
    ) -> IssueGrade:
        fields = issue.get("fields") or {}
        issue_key: str = issue.get("key", "")
        project_key: str = (fields.get("project") or {}).get("key", "")
        issue_type: str = (fields.get("issuetype") or {}).get("name", "")
        title: str = fields.get("summary", "")
        epic_key: str | None = (fields.get("parent") or {}).get("key") or None

        # Workflow kwargs — forwarded to every parse_changelog call so status
        # names come from config, not hardcoded strings.
        wf = self._config.workflow
        wf_kwargs = dict(
            commit_from=wf.commitment_transition.from_status,
            commit_to=wf.commitment_transition.to_status,
            done_implementing_status=wf.done_implementing_status,
            done_status=wf.done_status,
        )

        # Parse changelog
        changelog = parse_changelog(
            (issue.get("changelog") or {}).get("histories") or [],
            **wf_kwargs,
        )

        # Normalize description
        raw_desc = fields.get("description")
        rendered_desc = (issue.get("renderedFields") or {}).get("description")
        description = adf_to_text(raw_desc or rendered_desc)
        sections = extract_sections(description)

        # Gate timestamps
        commit_ts = changelog.commitment_timestamp()
        impl_entry_ts = changelog.implementation_entry_timestamp()
        done_implementing_ts = changelog.done_implementing_timestamp()
        done_ts = changelog.done_timestamp()

        # Cycle time: commitment (entering In Implementation) → Done
        cycle_time_days: float | None = None
        if commit_ts and done_ts:
            cycle_time_days = round(
                (done_ts - commit_ts).total_seconds() / 86400, 2
            )

        # Description at commitment (spec §7.2 U7, §7.3 C2):
        # Only fall back to current description when NO changelog edits exist (the spec was
        # written in-place and never touched). When edits exist, description_at() may return
        # None if the story had no description before the first edit — that None is correct
        # (the story was empty at commit) and must not be overridden with the current text.
        desc_at_commit: str | None = None
        if commit_ts is not None:
            description_edits = changelog.field_edits_for("description")
            if not description_edits:
                desc_at_commit = description
            else:
                desc_at_commit = changelog.description_at(commit_ts)

        # Validator (actor who moved Story to Done)
        validator_id = changelog.actor_who_transitioned_to("Done")

        # Builder account IDs (subtask assignees)
        builder_ids: set[str] = {
            (st.get("fields") or {}).get("assignee", {}).get("accountId", "")
            for st in subtasks
            if (st.get("fields") or {}).get("assignee")
        }
        builder_ids.discard("")
        # NOS-164 (Y4): when the Story has no subtasks, the builder is the
        # Story's own assignee.
        if not builder_ids:
            story_assignee_id = (fields.get("assignee") or {}).get("accountId", "")
            if story_assignee_id:
                builder_ids.add(story_assignee_id)

        # Custom field access (field ID from config)
        prod_ref = _get_field(fields, self._config.custom_fields.production_release_reference)
        impact_link = _get_field(fields, self._config.custom_fields.impact_measurement_link)

        # Was production reference added after Done?
        ref_after_done = _field_added_after(
            changelog,
            self._config.custom_fields.production_release_reference,
            done_ts,
        )

        # Post-commit description edits (U7)
        post_commit_edits = (
            changelog.field_edits_after("description", commit_ts)
            if commit_ts else []
        )

        # In Validation window (U8)
        in_val_start: datetime | None = None
        in_val_end: datetime | None = None
        for status, entered, left in changelog.status_intervals():
            if status == "In Validation":
                in_val_start = entered
                in_val_end = left
                break

        # Linked issue types and creation times (U8)
        linked_types_times: list[tuple[str, datetime]] = _extract_linked_issues(fields)

        # Spec Approver (C3)
        spec_approver_id = changelog.spec_approver_at_ready_transition(
            self._config.custom_fields.spec_approver
        )
        authorized_ids: set[str] = {
            a.accountId
            for a in self._config.authorized_approvers.for_project(project_key)
        }

        # Team size (Y4)
        team_size = self._config.teams.size_for(project_key)

        # Subtask creation times (D1)
        subtask_creation_times = [
            _parse_ts(st.get("fields", {}).get("created", ""))
            for st in subtasks
            if st.get("fields", {}).get("created")
        ]

        # Open subtasks at Done Implementing (D4)
        open_at_done_impl = _open_subtask_keys_at(subtasks, done_implementing_ts, wf_kwargs)

        # NOS-164: D5 (test subtask), D6 (deploy reference), D7 (WIP) removed.

        # Story defect count (D9)
        defect_count = sum(
            1
            for link in (fields.get("issueLinks") or [])
            if _is_story_defect_link(link)
        )

        # Enabled dimension set
        enabled = set(self._config.dimensions.enabled)

        # Run deterministic evaluators
        dims: dict[str, DimensionResult] = {}

        is_bug = issue_type == "Bug"

        if "Y3" in enabled:
            # NOS-164: Bugs do not carry Acceptance Criteria in our workflow.
            if is_bug:
                dims["Y3"] = DimensionResult(
                    code="Y3", verdict=Verdict.NOT_APPLICABLE, evidence_code="NOT_APPLICABLE",
                    rationale="Y3 not applicable to Bug issue type.")
            else:
                dims["Y3"] = eval_y3a(desc_at_commit, commit_ts)
        if "Y4" in enabled:
            dims["Y4"] = eval_y4(validator_id, builder_ids, team_size)
        if "Y5" in enabled:
            dims["Y5"] = eval_y5(prod_ref, done_ts, ref_after_done)
        if "Y6" in enabled:
            # NOS-164: start point is the transition into In Implementation.
            dims["Y6"] = eval_y6(impl_entry_ts, done_ts, self._config.thresholds.cycle_time_days)
        if "U7" in enabled:
            dims["U7"] = eval_u7(post_commit_edits)
        if "U8" in enabled:
            dims["U8"] = eval_u8(in_val_start, in_val_end, linked_types_times)
        if "U10" in enabled:
            # NOS-164: Impact Measurement Link is a downstream/completion gate —
            # only evaluated once the Story is Done.
            if done_ts is None:
                dims["U10"] = DimensionResult(
                    code="U10", verdict=Verdict.NOT_APPLICABLE, evidence_code="NOT_APPLICABLE",
                    rationale="U10 evaluated only at completion (Done).")
            else:
                dims["U10"] = eval_u10(impact_link, link_resolvable=None)
        if "U12" in enabled:
            dims["U12"] = eval_u12(sections.get("risks"))
        if "C1" in enabled:
            dims["C1"] = eval_c1(commit_ts)
        if "W1" in enabled:
            dims["W1"] = eval_w1(commit_ts, impl_entry_ts)
        if "C3" in enabled:
            dims["C3"] = eval_c3(spec_approver_id, authorized_ids, builder_ids)
        if "D1" in enabled:
            # NOS-164: no subtasks → NOT_APPLICABLE (not FAIL).
            if not subtasks:
                dims["D1"] = DimensionResult(
                    code="D1", verdict=Verdict.NOT_APPLICABLE, evidence_code="NOT_APPLICABLE",
                    rationale="Story has no subtasks; D1 not applicable.")
            else:
                dims["D1"] = eval_d1(subtask_creation_times, commit_ts)
        if "D4" in enabled:
            if not subtasks:
                dims["D4"] = DimensionResult(
                    code="D4", verdict=Verdict.NOT_APPLICABLE, evidence_code="NOT_APPLICABLE",
                    rationale="Story has no subtasks; D4 not applicable.")
            else:
                dims["D4"] = eval_d4(open_at_done_impl, done_implementing_ts)
        if "D9" in enabled:
            dims["D9"] = eval_d9(defect_count, done_implementing_ts)
        if "D10" in enabled:
            dims["D10"] = eval_d10(changelog)

        # Judge dimensions — only when judge client is wired
        if self._judge_client is not None:
            dims.update(
                _run_judge_dimensions(
                    judge=self._judge_client,
                    jira=self._jira_client,
                    enabled=enabled,
                    issue_key=issue_key,
                    issue_type=issue_type,
                    title=title,
                    description=description,
                    sections=sections,
                    desc_at_commit=desc_at_commit,
                    commit_ts=commit_ts,
                    epic_key=epic_key,
                    fields=fields,
                    subtasks=subtasks,
                    design_artifact_field_id=self._config.custom_fields.design_artifact_link,
                )
            )

        # Fallback placeholder for any judge dimension still missing
        for _code in sorted(_JUDGE_ONLY_DIMS):
            if _code in enabled and _code not in dims:
                dims[_code] = DimensionResult(
                    code=_code,
                    verdict=Verdict.NOT_APPLICABLE,
                    evidence_code="JUDGE_NOT_YET_IMPLEMENTED",
                    rationale="Judge evaluation not wired in this build.",
                )

        # Compute overalls
        six_yes_overall = _compute_overall(dims, _SIX_YES_CODES)
        upstream_overall = _compute_overall(dims, _UPSTREAM_CODES)
        downstream_overall = _compute_overall(dims, _DOWNSTREAM_CODES)
        story_overall = _combine_overalls(upstream_overall, downstream_overall)

        # Flags
        flags: list[str] = []
        if any(r.evidence_code == "TEAM_SIZE_EXCEPTION" for r in dims.values()):
            flags.append("TEAM_SIZE_EXCEPTION")

        return IssueGrade(
            issue_key=issue_key,
            issue_type=issue_type,
            project_key=project_key,
            epic_key=epic_key,
            title=title,
            run_timestamp=datetime.now(timezone.utc),
            commitment_timestamp=commit_ts,
            done_timestamp=done_ts,
            cycle_time_days=cycle_time_days,
            upstream_owner=None,
            downstream_owner=(fields.get("assignee") or {}).get("displayName"),
            validator=validator_id,
            spec_approver=spec_approver_id,
            dimensions=dims,
            six_yes_overall=six_yes_overall,
            upstream_overall=upstream_overall,
            downstream_overall=downstream_overall,
            story_overall=story_overall,
            flags=flags,
            config_hash=config_hash(self._config),
        )


# ---------------------------------------------------------------------------
# Judge input preparation
# ---------------------------------------------------------------------------


def _run_judge_dimensions(
    *,
    judge: Any,
    jira: Any,
    enabled: set[str],
    issue_key: str,
    issue_type: str,
    title: str,
    description: str | None,
    sections: dict[str, Any],
    desc_at_commit: str | None,
    commit_ts: Any,
    epic_key: str | None,
    fields: dict[str, Any],
    subtasks: list[dict[str, Any]],
    design_artifact_field_id: str | None = None,
) -> dict[str, DimensionResult]:
    """Build judge inputs per dimension and call the judge client.

    Returns a dict of dimension_code → DimensionResult for every judge
    dimension that is enabled and can be evaluated. Dimensions requiring
    data that is unavailable (no Jira client, no epic link, etc.) are
    skipped — the placeholder loop in _grade() fills them with NOT_APPLICABLE.
    """
    results: dict[str, DimensionResult] = {}

    # --- Y1 — Business objective nameable ----------------------------------
    if "Y1" in enabled:
        # NOS-164: read the Business Objective from the Story's OWN description,
        # not the parent Epic. Missing section is a deterministic FAIL.
        story_bo = sections.get("business_objective")
        if not (story_bo or "").strip():
            results["Y1"] = DimensionResult(
                code="Y1", verdict=Verdict.FAIL,
                evidence_code="BUSINESS_OBJECTIVE_MISSING",
                rationale="No Business Objective section in the Story description.")
        else:
            results["Y1"] = judge.judge(issue_key, "Y1", {
                "story_key": issue_key,
                "business_objective_text": story_bo,
            })

    # --- Y2 — Observable business difference describable -------------------
    if "Y2" in enabled:
        results["Y2"] = judge.judge(issue_key, "Y2", {
            "story_key": issue_key,
            "observable_impact_text": sections.get("observable_impact") or "",
        })

    # --- C2 — BDD quality at commitment ------------------------------------
    # NOS-164: Bugs do not carry Scenarios/AC — C2 is not applicable to Bugs.
    if "C2" in enabled and issue_type == "Bug":
        results["C2"] = DimensionResult(
            code="C2", verdict=Verdict.NOT_APPLICABLE, evidence_code="NOT_APPLICABLE",
            rationale="C2 not applicable to Bug issue type.")
    elif "C2" in enabled and commit_ts is not None:
        commit_sections = extract_sections(desc_at_commit)
        # NOS-164: send only the Scenarios section to the judge (not AC).
        results["C2"] = judge.judge(issue_key, "C2", {
            "story_key": issue_key,
            "scenarios_at_commit": commit_sections.get("scenarios") or "",
        })

    # --- U9 — Story defect classification ----------------------------------
    if "U9" in enabled:
        defect_links = [
            lnk for lnk in (fields.get("issueLinks") or [])
            if _is_story_defect_link(lnk)
        ]
        if defect_links and jira is not None:
            # Run U9 per defect; aggregate — any FAIL trumps, all IE → IE
            parent_scenarios = sections.get("scenarios") or ""
            u9_results: list[DimensionResult] = []
            for lnk in defect_links:
                for direction in ("inwardIssue", "outwardIssue"):
                    defect_ref = lnk.get(direction)
                    if defect_ref is None:
                        continue
                    defect_key = defect_ref.get("key", "")
                    if not defect_key:
                        continue
                    try:
                        defect_issue = jira.get_issue(defect_key)
                        defect_desc = adf_to_text(
                            (defect_issue.get("fields") or {}).get("description")
                        ) or ""
                    except Exception:
                        defect_desc = ""
                    u9_results.append(judge.judge(defect_key, "U9", {
                        "story_defect_key": defect_key,
                        "story_defect_description": defect_desc,
                        "parent_story_key": issue_key,
                        "parent_story_scenarios_text": parent_scenarios,
                    }))
            if u9_results:
                # Aggregate: first non-IE verdict wins; otherwise keep the IE
                agg = u9_results[0]
                for r in u9_results[1:]:
                    if agg.verdict == Verdict.INSUFFICIENT_EVIDENCE:
                        agg = r
                results["U9"] = DimensionResult(
                    code="U9",
                    verdict=agg.verdict,
                    evidence_code=agg.evidence_code,
                    rationale=agg.rationale,
                    quotes=agg.quotes,
                    model=agg.model,
                    prompt_version=agg.prompt_version,
                    cached=agg.cached,
                )

    # --- U11 — Issue-type classification ------------------------------------
    if "U11" in enabled:
        results["U11"] = judge.judge(issue_key, "U11", {
            "issue_key": issue_key,
            "declared_type": issue_type,
            "issue_title": title,
            "issue_description": description or "",
            "acceptance_criteria_if_any": sections.get("acceptance_criteria") or "",
        })

    # --- D2 — Design artifact necessity and presence -----------------------
    if "D2" in enabled:
        # The Jira fields dict is keyed by field ID, so read by the resolved
        # custom-field ID (config.custom_fields.design_artifact_link), matching
        # how prod_ref / impact_link are read above. Fall back to display-name
        # keys only if discovery never ran (ID still equals the human name).
        design_val = (
            _get_field(fields, design_artifact_field_id)
            if design_artifact_field_id else None
        )
        if not design_val:
            for candidate in ("Design Artifact Link", "design_artifact_link"):
                design_val = fields.get(candidate)
                if design_val:
                    break
        results["D2"] = judge.judge(issue_key, "D2", {
            "story_key": issue_key,
            "story_title": title,
            "story_description": description or "",
            "acceptance_criteria": sections.get("acceptance_criteria") or "",
            "scenarios": sections.get("scenarios") or "",
            "design_artifact_present": "yes" if design_val else "no",
        })

    # D3 (Violations Surfaced) removed in NOS-164.

    # NOS-164: enforce the fixed evidence-code taxonomy for every judge result.
    for dim in list(results):
        if dim in _JUDGE_EVIDENCE_TAXONOMY:
            results[dim] = _validate_judge_result(results[dim], dim)

    return results


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _get_field(fields: dict[str, Any], field_id: str) -> str | None:
    """Read a field by ID from the Jira fields dict. Returns None if absent/null."""
    val = fields.get(field_id)
    if val is None:
        return None
    if isinstance(val, str):
        return val or None
    # Some custom fields are objects (user pickers, etc.) — extract text value
    if isinstance(val, dict):
        return val.get("value") or val.get("name") or str(val)
    return str(val)


def _field_added_after(
    changelog: ParsedChangelog,
    field_id: str,
    gate_ts: datetime | None,
) -> bool:
    """True if the field's first non-null value was set AFTER gate_ts."""
    if gate_ts is None:
        return False
    edits = changelog.field_edits_for(field_id)
    for edit in edits:
        if edit.to_value:
            return edit.timestamp > gate_ts
    return False


def _extract_linked_issues(
    fields: dict[str, Any],
) -> list[tuple[str, datetime]]:
    """Extract (issue_type, created_at) for linked issues."""
    result: list[tuple[str, datetime]] = []
    for link in fields.get("issueLinks") or []:
        for direction in ("inwardIssue", "outwardIssue"):
            linked = link.get(direction)
            if linked is None:
                continue
            issue_type = (linked.get("fields") or {}).get("issuetype", {}).get("name", "")
            created_raw = (linked.get("fields") or {}).get("created")
            if issue_type and created_raw:
                ts = _parse_ts(created_raw)
                if ts is not None:
                    result.append((issue_type, ts))
    return result


def _is_story_defect_link(link: dict[str, Any]) -> bool:
    link_type = (link.get("type") or {}).get("name", "").lower()
    return "defect" in link_type or "story defect" in link_type


def _parse_ts(value: str) -> datetime | None:
    if not value:
        return None
    try:
        from dateutil import parser as du
        dt = du.parse(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None


def _open_subtask_keys_at(
    subtasks: list[dict[str, Any]],
    done_implementing_ts: datetime | None,
    wf_kwargs: dict[str, str],
) -> list[str]:
    """Return keys of subtasks that were not Done at done_implementing_ts."""
    if done_implementing_ts is None:
        return []
    open_keys: list[str] = []
    for st in subtasks:
        st_cl = parse_changelog(
            (st.get("changelog") or {}).get("histories") or [],
            **wf_kwargs,
        )
        done_at = st_cl.done_timestamp()
        if done_at is None or done_at > done_implementing_ts:
            open_keys.append(st.get("key", "?"))
    return open_keys


def _find_test_subtask(
    subtasks: list[dict[str, Any]],
    pattern: str,
) -> dict[str, Any] | None:
    compiled = re.compile(pattern)
    for st in subtasks:
        summary = (st.get("fields") or {}).get("summary", "")
        if compiled.search(summary):
            return st
    return None


def _compute_overall(
    dims: dict[str, DimensionResult],
    codes: tuple[str, ...],
) -> Verdict:
    """Compute overall verdict for a group of dimension codes.

    NOT_APPLICABLE results are excluded from the denominator.
    INSUFFICIENT_EVIDENCE counts as FAIL.
    If no dimensions in the group were evaluated (all missing or NA) → NOT_APPLICABLE.
    """
    verdicts = [
        dims[c].verdict
        for c in codes
        if c in dims and dims[c].verdict != Verdict.NOT_APPLICABLE
    ]
    if not verdicts:
        return Verdict.NOT_APPLICABLE
    if any(v in (Verdict.FAIL, Verdict.INSUFFICIENT_EVIDENCE) for v in verdicts):
        return Verdict.FAIL
    return Verdict.PASS


def _combine_overalls(upstream: Verdict, downstream: Verdict) -> Verdict:
    """story_overall = PASS only if both upstream and downstream are PASS."""
    if upstream == Verdict.PASS and downstream == Verdict.PASS:
        return Verdict.PASS
    if Verdict.FAIL in (upstream, downstream):
        return Verdict.FAIL
    return Verdict.NOT_APPLICABLE
