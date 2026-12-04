"""Helpers for the incident-memory tests."""
from __future__ import annotations

from typing import Any


def hypothesis(statement: str, cites=("deploy-001", "log-001"), rank: int = 1) -> dict[str, Any]:
    return {"rank": rank, "statement": statement, "strength": "strong", "supporting_agents": ["a1"],
            "citations": list(cites), "reasoning": ""}


def report(statement: str = "Memory limit too low after the 14:02 deploy of checkout-api", *, confidence="strong",
           cites=("deploy-001", "log-001"), partial=False, actions=("Raise the memory limit to 1Gi",), **extra) -> dict[str, Any]:
    return {"confidence": confidence, "partial": partial, "unfinished_reason": None,
            "hypotheses": [hypothesis(statement, cites)], "next_actions": list(actions),
            "markdown": "# report", **extra}


async def make_incident(db, *, title="checkout-api pods OOMKilled", service="checkout-api", org="default",
                        rep: dict[str, Any] | None = None, run_id: int | None = None, status="investigated") -> int:
    iid = await db.fetchval(
        "INSERT INTO incidents(org, title, service, status, report, report_run_id) VALUES($1,$2,$3,$4,$5,$6) RETURNING id",
        org, title, service, status, rep, run_id)
    return iid


async def remembered(db, incident_id: int):
    from nightwatch.memory import remember
    await remember(db, incident_id)
    return await db.fetchrow("SELECT * FROM incident_memory WHERE incident_id=$1", incident_id)
