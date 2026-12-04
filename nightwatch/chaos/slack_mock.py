"""Slack-compatible mock whose messages live in Postgres, so they outlive the worker we kill.

It speaks just enough of the Slack Web API for `SlackWebClient` (chat.postMessage with
message metadata, conversations.history). Two knobs create the ambiguous outcomes a real
network produces: a delay before the message is committed and a delay after it (the response
is "lost" because the caller is killed while waiting). Changing config bumps an epoch;
handlers from an older epoch abort without committing, which models a request that never
reached the server.
"""
from __future__ import annotations

import asyncio
import time

from fastapi import FastAPI, Request

DDL = """CREATE TABLE IF NOT EXISTS chaos_slack_messages(
    id bigserial PRIMARY KEY, channel text NOT NULL, text text, metadata jsonb, ts text NOT NULL)"""


def build_app(db) -> FastAPI:
    app = FastAPI()
    state = {"before": 0.0, "after": 0.0, "epoch": 0}

    @app.on_event("startup")
    async def _init():
        await db.execute(DDL)

    @app.post("/chaos/config")
    async def config(body: dict):
        state.update(before=float(body.get("before", 0)), after=float(body.get("after", 0)))
        state["epoch"] += 1
        return {"ok": True}

    @app.post("/chat.postMessage")
    async def post(request: Request):
        body = await request.json()
        epoch = state["epoch"]
        await asyncio.sleep(state["before"])
        if epoch != state["epoch"]:
            return {"ok": False, "error": "dropped"}   # never committed
        ts = f"{time.time():.6f}"
        await db.execute("INSERT INTO chaos_slack_messages(channel,text,metadata,ts) VALUES($1,$2,$3,$4)",
                         body["channel"], body.get("text"), body.get("metadata") or {}, ts)
        await asyncio.sleep(state["after"])
        return {"ok": True, "ts": ts, "channel": body["channel"]}

    @app.get("/conversations.history")
    async def history(channel: str):
        rows = await db.fetch("SELECT text, metadata, ts FROM chaos_slack_messages WHERE channel=$1 ORDER BY id", channel)
        return {"ok": True, "has_more": False,
                "messages": [{"text": r["text"], "metadata": r["metadata"], "ts": r["ts"]} for r in rows]}

    return app
