"""兼容入口：交班/班报引擎，实现位于 :mod:`app.domain.handover`。"""

from app.domain.handover import *  # noqa: F401,F403
from app.domain.handover import (  # noqa: F401
    HandoverLedger,
    ShiftReport,
    SignedHandover,
    canonical_scenario,
    concurrent_report_slo,
    main,
    seed_night_ledger,
)
