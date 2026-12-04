"""Worker process that delivers one Slack effect. The chaos controller kills it with SIGKILL semantics."""
from __future__ import annotations

import argparse
import asyncio

from ..db import Database
from ..effects import EffectExecutor, SlackEffects
from ..effects.clients import SlackWebClient


async def main(a) -> None:
    db = await Database.connect(a.db, max_size=4)
    api = SlackWebClient("xoxb-chaos", base_url=a.slack, timeout_s=60)
    ex = EffectExecutor(db, [SlackEffects(api)], inflight_stale_s=0)
    e = await ex.create_effect(a.run_id, "slack", {"channel": "chaos"}, {"channel": "chaos", "text": "NightWatch report"},
                               incident_id=a.run_id, stable_target="chaos")
    await ex.authorize(e.delivery_id, "chaos")
    await ex.dispatch_effect(e.delivery_id)
    await db.close()


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--db", required=True)
    p.add_argument("--slack", required=True)
    p.add_argument("--run-id", type=int, required=True)
    asyncio.run(main(p.parse_args()))
