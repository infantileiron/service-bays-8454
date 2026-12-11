"""兼容入口：夜班查位回单交班引擎，实现位于 :mod:`app.domain.handover`。"""

from app.domain.handover import (  # noqa: F401
    MORNING_SHIFT,
    NIGHT_SHIFT,
    PENDING_SIGN,
    SLO_P95_LIMIT_MS,
    DuplicateOrder,
    DuplicateSelection,
    Handover,
    HandoverError,
    HandoverLedger,
    HandoverService,
    SelectionDelivery,
    ShiftHandover,
    ShiftReport,
    ShiftReportService,
    SignedHandover,
    UnknownOrder,
    canonical_scenario,
    concurrent_report_slo,
    corrected_counts,
    main,
    naive_buggy_summary,
    percent_text,
    ratio_text,
    seed_night_ledger,
)

__all__ = [
    "MORNING_SHIFT", "NIGHT_SHIFT", "PENDING_SIGN", "SLO_P95_LIMIT_MS",
    "DuplicateOrder", "DuplicateSelection", "Handover", "HandoverError",
    "HandoverLedger", "HandoverService", "SelectionDelivery", "ShiftHandover",
    "ShiftReport", "ShiftReportService", "SignedHandover", "UnknownOrder",
    "canonical_scenario", "concurrent_report_slo", "corrected_counts", "main",
    "naive_buggy_summary", "percent_text", "ratio_text", "seed_night_ledger",
]
