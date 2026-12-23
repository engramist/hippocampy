import json
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock
from campy.brain.thalamus.handoff_bus import HandoffBus, HandoffBusError
from campy.brain.brainstem.handoff_dispatcher import HandoffDispatcher, AntigravityAdapter, _agy_review_blocker

class ReviewDelivery(IsolatedAsyncioTestCase):
    async def test_preflight(self):
        bus = object.__new__(HandoffBus)
        bus.get_plan = AsyncMock(return_value=None)
        params = dict(from_agent="agent:test", to_agent="agent:review", plan_id="p",
                      summary="Review this file", requires_file_read=True)
        for profile, expected in [
            (None, "profile_not_found"),
            (dict(runtime="antigravity", permission_mode="read-only"), "file_read_unverified"),
            (dict(runtime="claude", permission_mode="communication_only"), "file_read_unverified"),
            (dict(runtime="codex", permission_mode="read-only"), "plan_not_found"),
        ]:
            bus.get_profile = AsyncMock(return_value=profile)
            with self.assertRaises(HandoffBusError) as ctx:
                await bus.handoff_to(params)
            self.assertEqual(ctx.exception.code, expected)
        bus.get_profile = AsyncMock(return_value=dict(runtime="antigravity"))
        with self.assertRaises(HandoffBusError) as ctx:
            await bus.handoff_to(dict(params, requires_file_read=False))
        self.assertEqual(ctx.exception.code, "plan_not_found")

    async def test_failed_routes(self):
        for event, expected, rc in [
            (dict(status="ERROR", num_turns=0, error="failed to send message: not_found: trajectory not found: abc: not found"), "agy_session_unavailable", 1),
            (dict(status="SUCCESS", denied_actions=[dict(action="read_file")]), "agy_read_denied", 0),
        ]:
            out = "diagnostic\n" + json.dumps(dict(event, conversation_id="abc", response=""))
            self.assertIsNone(_agy_review_blocker(out, "different"))
            self.assertIsNone(_agy_review_blocker(out + "\n" + json.dumps({"response":out}), "abc"))
            await check_exit(out, "abc", rc, expected)

async def check_exit(out, sid, rc, expected):
    d = object.__new__(HandoffDispatcher)
    d.procs = AsyncMock()
    d.procs.kill_group.return_value = True
    d.settings = Mock()
    d.bus = AsyncMock()
    d.bus._attempt_by_token.return_value = {"attempt_status":"running"}
    d.bus.get_profile.return_value = {"require_linked_session":True}
    d.adapters = {"antigravity":AntigravityAdapter("agy")}
    d._read_output = Mock(return_value=(out, out))
    d._end = AsyncMock()
    d._process_ended = AsyncMock()
    d._rotate_binding = AsyncMock()
    d._persist_session = AsyncMock()
    row = dict(runtime="antigravity", session_id_in=sid, attempt_id="a", lease_token="t", handoff_id="h")
    await d._on_exit(row, returncode=rc)
    d._end.assert_awaited_once()
    result = d._end.await_args.kwargs
    assert result["handoff_status"] == "NEEDS_HUMAN" and result["reason"].startswith(expected)
    d._process_ended.assert_awaited_once()
    d._rotate_binding.assert_not_awaited()
    d._persist_session.assert_not_awaited()


class QuotaEnvelope(IsolatedAsyncioTestCase):
    async def test_two_record_limit(self):
        detail = 'AGY_ERROR: ' + json.dumps({"status":"RESOURCE_EXHAUSTED","error_code":429})
        event = json.dumps(dict(conversation_id="abc", status="ERROR", num_turns=2,
                                response="", error="Individual quota reached. Resets later."))
        both = detail + "\n" + event
        self.assertIsNone(_agy_review_blocker(event, "abc"))
        self.assertIsNone(_agy_review_blocker(both, "other"))
        self.assertIsNone(_agy_review_blocker(both.replace('429', '500'), "abc"))
        self.assertIsNone(_agy_review_blocker(both.replace('Individual quota reached','Busy'), "abc"))
        await check_exit(both, "abc", 3, "agy_quota_exhausted")
