"""Tests for core/grader.py — stable public API contract (spec §3.2)."""
from __future__ import annotations

from datetime import date
from typing import Any

import pytest

from nolte_grader.core.config import GraderConfig
from nolte_grader.core.grader import Grader


@pytest.fixture()
def grader(minimal_config_dict: dict[str, Any]) -> Grader:
    return Grader(GraderConfig.model_validate(minimal_config_dict))


class TestGraderConstruction:
    def test_accepts_config_only(self, minimal_config_dict: dict[str, Any]) -> None:
        cfg = GraderConfig.model_validate(minimal_config_dict)
        g = Grader(cfg)
        assert g.config is cfg

    def test_config_property_returns_same_object(self, grader: Grader) -> None:
        assert grader.config is grader.config

    def test_accepts_all_adapter_injections(
        self, minimal_config_dict: dict[str, Any]
    ) -> None:
        cfg = GraderConfig.model_validate(minimal_config_dict)
        sentinel = object()
        g = Grader(
            cfg,
            jira_client=sentinel,  # type: ignore[arg-type]
            judge_client=sentinel,  # type: ignore[arg-type]
            storage=sentinel,  # type: ignore[arg-type]
            secrets=sentinel,  # type: ignore[arg-type]
            metrics=sentinel,  # type: ignore[arg-type]
        )
        assert g.config is cfg


class TestPublicAPIContractExists:
    """Every method in the §3.2 contract is present and callable."""

    def test_grade_issue_raises_not_implemented_until_wired(
        self, grader: Grader
    ) -> None:
        with pytest.raises(NotImplementedError):
            grader.grade_issue("TEST-1")

    def test_grade_issues_delegates_to_grade_issue(self, grader: Grader) -> None:
        with pytest.raises(NotImplementedError):
            grader.grade_issues(["TEST-1", "TEST-2"])

    def test_grade_by_window_raises_not_implemented_until_wired(
        self, grader: Grader
    ) -> None:
        with pytest.raises(NotImplementedError):
            grader.grade_by_window(
                from_date=date(2026, 3, 20),
                to_date=date(2026, 4, 19),
                project_keys=["TEST"],
            )

    def test_rollup_raises_on_empty_grades(self, grader: Grader) -> None:
        with pytest.raises(ValueError, match="Cannot aggregate zero grades"):
            grader.rollup([])

    def test_grade_issues_empty_list_returns_empty(self, grader: Grader) -> None:
        result = grader.grade_issues([])
        assert result == []


# ---------------------------------------------------------------------------
# NOS-164 — judge evidence-code taxonomy validation
# ---------------------------------------------------------------------------


def test_validate_judge_result_passes_known_code() -> None:
    from nolte_grader.core.grader import _validate_judge_result
    from nolte_grader.core.models import DimensionResult, Verdict

    r = DimensionResult(code="Y1", verdict=Verdict.PASS,
                        evidence_code="BUSINESS_OBJECTIVE_PRESENT", rationale="ok")
    out = _validate_judge_result(r, "Y1")
    assert out.evidence_code == "BUSINESS_OBJECTIVE_PRESENT"
    assert out.verdict == Verdict.PASS


def test_validate_judge_result_remaps_unknown_code() -> None:
    from nolte_grader.core.grader import _validate_judge_result
    from nolte_grader.core.models import DimensionResult, Verdict

    r = DimensionResult(code="Y1", verdict=Verdict.PASS,
                        evidence_code="TOTALLY_MADE_UP_CODE", rationale="hallucinated")
    out = _validate_judge_result(r, "Y1")
    assert out.evidence_code == "EVIDENCE_INSUFFICIENT_TO_JUDGE"
    assert out.verdict == Verdict.INSUFFICIENT_EVIDENCE


def test_validate_judge_result_allows_universal_codes() -> None:
    from nolte_grader.core.grader import _validate_judge_result
    from nolte_grader.core.models import DimensionResult, Verdict

    r = DimensionResult(code="C2", verdict=Verdict.INSUFFICIENT_EVIDENCE,
                        evidence_code="INSUFFICIENT_EVIDENCE", rationale="no scenarios")
    out = _validate_judge_result(r, "C2")
    assert out.evidence_code == "INSUFFICIENT_EVIDENCE"
