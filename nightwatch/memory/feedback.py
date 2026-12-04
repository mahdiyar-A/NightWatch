"""Human feedback changes how much a remembered root cause is trusted.

  acknowledge          -> trusted, trust + 0.2 (capped at 1), helped + 1
  wrong_root_cause     -> demoted (never returned again), trust halved, misled + 1
  continue_investigation and anything else -> no change

Trust also decays with age (`trust * 0.99 ** days`, evaluated when memory is read, no background job). A
feedback event first folds the decay it has already accrued into the stored value and restarts the clock, so a
click can never resurrect trust that has faded. A quarantined row ignores feedback: a poisoned note must not be
promoted by one click.
"""
from __future__ import annotations

import logging

from .. import metrics
from ..db import Database
from .store import DECAY_PER_DAY

log = logging.getLogger("nightwatch.memory")

_DECAYED = "trust * power($2::float8, greatest(extract(epoch FROM (clock_timestamp() - updated_at)) / 86400.0, 0))"

_ACK_SQL = f"""UPDATE incident_memory SET status='trusted', trust=least(1.0, {_DECAYED} + 0.2),
                      helped=helped+1, updated_at=clock_timestamp()
                WHERE incident_id=$1 AND status <> 'quarantined' RETURNING id"""
_WRONG_SQL = f"""UPDATE incident_memory SET status='demoted', trust={_DECAYED} * 0.5,
                        misled=misled+1, updated_at=clock_timestamp()
                  WHERE incident_id=$1 AND status <> 'quarantined' RETURNING id"""


async def apply_feedback(db: Database, incident_id: int, kind: str) -> bool:
    """Apply one feedback event to the incident's memory row. True when a row changed. Never raises: feedback
    handling must not break the Slack interaction that carries it."""
    sql = {"acknowledge": _ACK_SQL, "wrong_root_cause": _WRONG_SQL}.get(kind)
    if sql is None:
        return False
    try:
        changed = await db.fetchval(sql, incident_id, DECAY_PER_DAY)
        if changed is not None:
            metrics.inc("incident_memory_feedback_total", kind=kind)
        return changed is not None
    except Exception:  # noqa: BLE001
        log.exception("memory feedback failed for incident %s (%s)", incident_id, kind)
        return False
