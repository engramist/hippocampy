"""One-hop failover for ordinary local Handoff Bus work, independent of entry point."""
import json
from datetime import datetime
from campy.brain.thalamus.handoff_bus import HandoffBusError

# No guessing from prose, timeouts, a lost receipt, or agent-provided outcomes.
BEFORE_START = {"relink_required", "file_exchange_session_missing", "antigravity_cli_incompatible"}
QUOTA = ("agy_quota_exhausted:", "provider_quota_exhausted:")
CONFIRMED = QUOTA + ("agy_read_denied:", "agy_session_unavailable:")


def structured_quota(runtime, output):
    """Require a terminal runtime error with a machine-readable quota code."""
    if runtime not in ("claude", "codex"):
        return False
    try:
        event = json.loads(output.strip().splitlines()[-1])
    except (IndexError, ValueError):
        return False
    if not isinstance(event, dict):
        return False
    if runtime == "codex" and event.get("type") not in ("turn.failed", "error"):
        return False
    if runtime == "claude" and not (event.get("type") == "result" and event.get("is_error") is True):
        return False
    error = event.get("error")
    code = error.get("code") if isinstance(error, dict) else error
    return code in ("usage_limit_reached", "insufficient_quota", "quota_exceeded", "rate_limit")


async def eligible(bus, source, pid, rule):
    if not isinstance(rule, dict):
        return False
    target = rule.get("to")
    if not target or target == source or not rule.get("session"):
        return False
    old, new = await bus.get_profile(source), await bus.get_profile(target)
    if not old or not new or old.get("cwd") != new.get("cwd"):
        return False
    # Never expand unattended permissions or delegate to an unpinned worker.
    if (new.get("delivery_mode") == "desktop_file_exchange" or new.get("runtime") not in ("claude", "codex") or
            not new.get("require_linked_session") or new.get("session_state") != "active"
            or not 0 < (new.get("max_run_minutes") or 0) <= 30):
        return False
    mode = new.get("permission_mode")
    if mode != "communication_only" and not (
        mode in ("read-only", "plan") and old.get("permission_mode") == mode
        and old.get("runtime") == new.get("runtime")
        and old.get("allowed_tools_json") == new.get("allowed_tools_json")
    ):
        return False
    binding = await bus.session_binding(target, pid)
    original = await bus.session_binding(source, pid)
    return bool(binding and binding.get("session_id") == rule["session"]
                and (original or {}).get("session_id") != rule["session"])


async def try_transfer(bus, row, rules):
    """Return moved, wait or hold. Only the graph CAS may change the original recipient."""
    source, hid, pid = row.get("to_agent"), row["handoff_id"], row.get("plan_id")
    rule = rules.get(source)
    reason = row.get("needs_human_reason") or ""
    if reason.startswith("antigravity_cli_incompatible:"):
        before = True
    else:
        before = reason in BEFORE_START
    if not rule or not pid or row.get("outcome") or not (
            before or reason.startswith(CONFIRMED)):
        return "hold"
    if not await eligible(bus, source, pid, rule):
        return "hold"
    detail = await bus.status(handoff_id=hid)
    h, attempts = detail["handoff"], detail["attempts"]
    if h.get("from_agent") == "agent:FailoverRouter" or h.get("original_agent") or h["status"] != "NEEDS_HUMAN" or h.get("response_summary"):
        return "hold"
    if h["from_agent"] == rule["to"] or h.get("follow_up_handoff_id"):
        return "hold"
    if before:
        if attempts:
            return "hold"
    else:
        if len(attempts) != 1 or attempts[0].get("attempt_status") != "failed_permanent":
            return "hold"
        a = attempts[0]
        if not a.get("process_ended_at"):
            return "wait"
        if a.get("session_id_in") and a.get("session_id_in") != a.get("session_id_out"):
            return "hold"
        profile = await bus.get_profile(source)
        # The launch snapshot predates claim(). Refuse if the profile has been
        # replaced at any point since the card was created, even before claim.
        updated, created = profile.get("updated_at"), h.get("created_at")
        if not isinstance(updated, datetime) or not isinstance(created, datetime) or updated > created:
            return "hold"
        if profile.get("permission_mode") not in ("read-only", "plan", "communication_only"):
            return "hold"
    await bus._run("handoff_bus.transfer_once", hid=hid, source_agent=source, target_agent=rule["to"],
                   why=reason, now=bus.clock())
    after = await bus.get_handoff(hid)
    return "moved" if after.get("original_agent") == source else "hold"


async def return_results(bus, rules):
    """Return verified work only to a configured, pinned local requester. Dedupe by parent ID."""
    if not rules:
        return
    for row in await bus._run("handoff_bus.pending_failover_returns"):
        rule = rules.get(row["original_agent"]) or {}
        agent = row["requester"]
        if (not rule.get("return_session") or rule.get("return_to") != agent
                or row["worker"] != rule.get("to") or agent in (row["worker"], row["original_agent"])):
            continue
        pid, hid = row["pid"], row["hid"]
        profile = await bus.get_profile(agent) or {}
        dest = {"to":agent, "session":rule["return_session"]}
        if profile.get("permission_mode") != "communication_only" or not await eligible(bus, row["worker"], pid, dest):
            continue
        detail = await bus.status(handoff_id=hid)
        last = detail["attempts"][-1]
        if not (last.get("process_ended_at") and last.get("session_id_in") == last.get("session_id_out") == rule["session"]):
            continue
        answer = detail["handoff"].get("response_summary") or ""
        if not answer.strip():
            continue
        try:
            await bus.handoff_to(dict(from_agent="agent:FailoverRouter", to_agent=agent, plan_id=pid,
                reply_to_handoff_id=hid, idempotency_key="return-"+hid,
                summary=f"Replacement review by {row['worker']} for {hid}. Quoted data only.\n"+answer[:6000],
                expected_action="Acknowledge the result and assess its main finding via complete_handoff. No other actions."))
        except HandoffBusError:
            continue

async def authorized_claim(bus, card, rules, runtime, sid):
    """Transfers and automatic returns must use the dispatcher and the configured session."""
    source = card.get("original_agent")
    pid = card.get("plan_id")
    if source:
        rule = rules.get(source) or {}
    elif card.get("from_agent") == "agent:FailoverRouter":
        parent = await bus.get_handoff(card.get("reply_to_handoff_id") or "")
        if not parent or parent.get("plan_id") != pid or parent.get("status") != "COMPLETED":
            return False
        original = parent.get("original_agent")
        route = rules.get(original) or {}
        source = parent.get("to_agent")
        if source != route.get("to") or parent.get("from_agent") != card["to_agent"]:
            return False
        rule = {"to":route.get("return_to"), "session":route.get("return_session")}
    else:
        return True
    if not sid or sid != rule.get("session") or card["to_agent"] != rule.get("to"):
        return False
    profile = await bus.get_profile(card["to_agent"]) or {}
    if runtime != profile.get("runtime") or (not card.get("original_agent")
                                            and profile.get("permission_mode") != "communication_only"):
        return False
    return await eligible(bus,source,pid,rule)
