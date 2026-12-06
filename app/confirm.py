"""Confirming a destructive action, and the destructive tools' entry points.

    decision(answer)                       the confirm form's answer: "approved", "declined" or "bounded"
    delete(candidate_id, decision)         the `delete` tool: a cleanup candidate, via app/deletions.py
    delete_any(item_id, reason, ...)       the `delete_any` tool: a stated reason (and, when that gate is
                                           on, the one-time code deletions.codes checks), via app/deletions.py
    remove_blocklist(target_id, decision)  the `remove_blocklist` tool (not a deletion, so it lives here)

"bounded" means no human answered: a client that cannot show a form (the media bot, headless runs),
or nobody at one that can. Bounded actions are capped per rolling 24 hours (BOUNDED_CAPS, counted
from the deletion log), and a bounded delete is still limited to cleanup candidates by
deletions.plan, as every `delete` is.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from mcp.server.mcpserver import AcceptedElicitation, DeclinedElicitation
from pydantic import BaseModel

from . import config, deletions, notify, services, stack, tools
from .tools import ToolError

log = logging.getLogger("mediahub.confirm")

# Bounded mode (no human form): limits per rolling 24 hours. Deletes have none (cleanup candidates only).
BOUNDED_CAPS = {"remove_blocklist": 5}


class NoForm(BaseModel):
    """Resolver result when no human form can be shown: bounded mode."""
    reason: str


def decision(answer: Any) -> str:
    """approved | declined | bounded (no human answered: no form, or nobody at a headless client)."""
    if isinstance(answer, AcceptedElicitation):
        if isinstance(answer.data, NoForm):
            return "bounded"
        return "approved" if bool(getattr(answer.data, "confirm", False)) else "declined"
    if isinstance(answer, DeclinedElicitation):
        return "declined"
    return "bounded"


def declined(summary: str) -> dict[str, Any]:
    """The result when the owner said no in the form."""
    return {"ok": False, "status": "declined", "summary": summary,
            "message": config.personalise("{Owner} declined. Nothing was changed.")}


def _settle(kind: str, decision: str) -> str:
    """"approved", or "bounded" once this kind's bounded cap allows one more (else a refusal)."""
    if decision == "approved":
        return decision
    cap = BOUNDED_CAPS.get(kind)
    if cap is not None:
        used = deletions.deletion_log.count_24h(kind=kind, mode="bounded")
        if used >= cap:
            raise ToolError(f"Limit reached: {used} {kind.replace('_', '+')}(s) without a confirm form in "
                            f"the last 24 hours (max {cap}). Try tomorrow.")
    return "bounded"


async def delete(candidate_id: str, decision: str) -> dict[str, Any]:
    """Delete a cleanup candidate (t:... a whole title, w:... its watched seasons), as confirmed."""
    plan = await deletions.plan(candidate_id)
    if decision == "declined":
        return declined(plan.summary)
    return await deletions.execute(plan, _settle("delete", decision))


async def delete_any(item_id: str, reason: str, seasons: list[int] | None = None,
                     code: str | None = None, episodes: list[int] | None = None) -> dict[str, Any]:
    """Delete any title, or the seasons or episodes named, with a stated reason (and the code)."""
    if tools.delete_any_mode() == "disabled":
        raise ToolError(tools.DELETE_ANY_DISABLED)
    reason = tools.clean(reason, 300)
    if len(reason.split()) < 3:
        raise ToolError(config.personalise("A stated reason is required: what {owner} said about why (a few words)."))
    plan = await deletions.plan(item_id, tools.parse_scope(seasons, episodes))
    return await deletions.execute(plan, deletions.Code(code), reason)


async def remove_blocklist(target_id: str, decision: str) -> dict[str, Any]:
    """Remove a download and blocklist its release so Sonarr/Radarr search again, as confirmed."""
    summary, pl = await tools.plan_remove_blocklist(target_id)
    if decision == "declined":
        return declined(summary)
    decision = _settle("remove_blocklist", decision)
    await stack.queue_remove_bulk(pl["app"], pl["queue_ids"], blocklist=True, search_again=True)
    done = "Removed and blocklisted; a new search is running."
    services.invalidate_status_cache()
    title = summary.split(" (")[0]
    deletions.deletion_log.add({"at": datetime.now(timezone.utc).isoformat(), "kind": "remove_blocklist",
                                "action": "remove_blocklist", "mode": decision, "title": title, "summary": summary})
    log.info("destructive %s done (%s): %s", "remove_blocklist", decision, summary)
    if decision == "bounded":
        await notify.send([notify.Alert("bot_action", title, "Removed and blocklisted by an agent without a confirm form.")])
    return {"ok": True, "status": "done", "mode": decision, "summary": summary, "result": done,
            "disk_free_gb": await stack.disk_free_gb()}
