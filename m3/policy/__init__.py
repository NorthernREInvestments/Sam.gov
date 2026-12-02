"""Canonical M3 business policy — qualification, financing lanes, readiness stages.

All procurement sources, OpenAI tools, owner queues, and bidding workflows must
import thresholds and lane rules from here. Do not hardcode $350k / 20% elsewhere.
"""

from m3.policy.financing_workflow import (
    FINANCING_CHECKPOINT_STATUSES,
    evaluate_binding_award_exposure,
    evaluate_post_award_financing_confirmation,
    evaluate_pre_award_financing_qualification,
    financing_workflow_snapshot,
)
from m3.policy.qualification import (
    AFTER_FINANCING_PROFIT_FLOOR_USD,
    GROSS_MARGIN_MIN_BEFORE_FINANCING,
    INITIAL_FINANCING_LANE_ID,
    INITIAL_MIN_COMMITTED_AWARD_USD,
    OWNER_HARD_REQUIREMENTS,
    READINESS_STAGES,
    VALUE_FIELD_KINDS,
    evaluate_lane_eligibility,
    financing_lane,
    financing_lanes,
    meets_gross_margin_before_financing,
    meets_initial_committed_award_threshold,
    policy_snapshot,
)

__all__ = [
    "AFTER_FINANCING_PROFIT_FLOOR_USD",
    "FINANCING_CHECKPOINT_STATUSES",
    "GROSS_MARGIN_MIN_BEFORE_FINANCING",
    "INITIAL_FINANCING_LANE_ID",
    "INITIAL_MIN_COMMITTED_AWARD_USD",
    "OWNER_HARD_REQUIREMENTS",
    "READINESS_STAGES",
    "VALUE_FIELD_KINDS",
    "evaluate_binding_award_exposure",
    "evaluate_lane_eligibility",
    "evaluate_post_award_financing_confirmation",
    "evaluate_pre_award_financing_qualification",
    "financing_lane",
    "financing_lanes",
    "financing_workflow_snapshot",
    "meets_gross_margin_before_financing",
    "meets_initial_committed_award_threshold",
    "policy_snapshot",
]
