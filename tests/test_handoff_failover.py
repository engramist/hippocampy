import json
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

from campy.brain.hippocampus.graph.oxigraph_client import OxigraphClient
from campy.brain.thalamus.handoff_bus import HandoffBus
from campy.brain.thalamus.handoff_failover import structured_quota, try_transfer, return_results


class OrdinaryFailover(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        db = OxigraphClient()
        self.addCleanup(db.close)
        self.bus = b = HandoffBus(db)
        b.allowed_roots = AsyncMock(return_value=["/tmp", "/private/tmp"])
        for agent, runtime in [('one','antigravity'),('two','claude'),('three','codex')]:
            aid = 'agent:'+agent
            await b.set_profile(agent_id=aid, runtime=runtime, cwd='/tmp',
                                permission_mode='read-only' if agent == 'one' else 'communication_only',
                                require_linked_session=True, max_run_minutes=10)
            await b.bind_session(agent_id=aid, plan_id=None, session_id=agent, app=runtime)
        db.write_node("Plan",dict(plan_id="p",goal="ordinary",created_at=b.clock()))
        self.rule = {"agent:one":dict(to="agent:two", session="two", return_to="agent:three",return_session="three")}
        self.msg = dict(from_agent="agent:three",to_agent="agent:one",plan_id="p",summary="Read and review")
        self.hid = (await b.handoff_to(self.msg))["handoff_id"]

    async def fail(self):
        b=self.bus
        c=await b.claim(self.hid,session_id="one")
        await b.end_attempt(c.lease_token,attempt_status="failed_permanent",handoff_status="NEEDS_HUMAN",
                            needs_human_reason="agy_quota_exhausted: test", session_id_out="one")
        row, = await b._run("handoff_bus.list_needs_human_unnotified")
        self.assertEqual(await try_transfer(b,row,self.rule),"wait")
        await b._run("handoff_bus.mark_process_ended",attempt_id=c.attempt_id,now=b.clock())
        return row

    async def test_restart_and_return(self):
        row=await self.fail()
        b=HandoffBus(self.bus.db)
        self.assertEqual(await try_transfer(b,row,self.rule),"moved")
        self.assertEqual(await try_transfer(b,row,self.rule),"hold")
        pending,=await b._run("handoff_bus.list_dispatchable",now=b.clock())
        self.assertEqual(pending['original_agent'],'agent:one')
        self.assertEqual(pending['to_agent'],'agent:two')
        self.assertEqual((await b.handoff_to(self.msg))['handoff_id'],self.hid)
        self.assertIsNone(await b.claim(self.hid, session_id="two",runtime="claude"))
        c=await b.claim(self.hid,session_id="two",runtime="claude",failover_rules=self.rule)
        await b.complete_handoff(dict(lease_token=c.lease_token,handoff_id=self.hid,outcome="done",summary="My findings"))
        await b._run("handoff_bus.record_session_out",attempt_id=c.attempt_id,session_id_out="two")
        await return_results(b,self.rule)
        self.assertEqual(len((await b.status(plan_id="p"))["handoffs"]),1)
        await b._run("handoff_bus.mark_process_ended",attempt_id=c.attempt_id,now=b.clock())
        for _ in range(2):
            await return_results(b,self.rule)
        cards=(await b.status(plan_id="p"))["handoffs"]
        self.assertEqual(len(cards),2)
        self.assertEqual(cards[-1]["reply_to_handoff_id"],self.hid)
        self.assertEqual(cards[-1]["to_agent"],"agent:three")
        from campy.brain.thalamus.review_routes import get_task
        result = await get_task(b,self.hid)
        self.assertEqual(result['status']['state'],'completed')
        info = result['metadata']['campyHandoff']
        self.assertEqual(info['originalAgent'],'agent:one')
        self.assertEqual(len(info['attemptIds']),2)
        receipt=cards[-1]["handoff_id"]
        self.assertIsNone(await b.claim(receipt,session_id="three",runtime="codex"))
        await b.bind_session(agent_id="agent:three",plan_id=None,session_id="other",app="codex")
        self.assertIsNone(await b.claim(receipt,session_id="other",runtime="codex",failover_rules=self.rule))
        self.assertEqual((await b.get_handoff(receipt))["needs_human_reason"],"failover_profile_changed")

    async def test_disabled_wrong_binding_or_cancel(self):
        row=await self.fail()
        self.assertEqual(await try_transfer(self.bus,row,{}),"hold")
        self.assertEqual(await try_transfer(self.bus,row,{"agent:one":dict(to="agent:two",session="other")}),"hold")
        await self.bus.human_cancel(self.hid)
        self.assertEqual(await try_transfer(self.bus,row,self.rule),"hold")

    async def test_ambiguous(self):
        row=await self.fail()
        for reason in ["exited_unreported","max_run_minutes","file_exchange_expired","session_id_mismatch"]:
            self.assertEqual(await try_transfer(self.bus,dict(row,needs_human_reason=reason),self.rule),"hold")

    def test_provider_errors(self):
        for runtime,event in [('claude',dict(type='result',is_error=True,error='rate_limit')),
                              ('codex',dict(type='turn.failed',error={'code':'usage_limit_reached'}))]:
            self.assertTrue(structured_quota(runtime,json.dumps(event)))
            self.assertFalse(structured_quota(runtime, 'quota exceeded'))
            self.assertFalse(structured_quota(runtime,json.dumps(dict(event,type="message"))))

    async def test_changed_source_never_replayed(self):
        row=await self.fail()
        await self.bus.set_profile_session_state(agent_id="agent:one",session_state="active")
        self.assertEqual(await try_transfer(self.bus,row,self.rule),"hold")

    async def test_incompatible_before_launch(self):
        await self.bus.fail_to_needs_human(self.hid,"antigravity_cli_incompatible: upgrade required")
        row,=await self.bus._run("handoff_bus.list_needs_human_unnotified")
        self.assertEqual(await try_transfer(self.bus,row,self.rule),"moved")
