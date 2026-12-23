import uuid
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock

from campy.brain.hippocampus.graph.oxigraph_client import OxigraphClient
from campy.brain.thalamus.handoff_bus import HandoffBus, HandoffBusError
from campy.brain.thalamus.review_routes import start, view, context, as_task, reconcile_reviews


class ManagedReview(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        db = OxigraphClient()
        self.addCleanup(db.close)
        self.bus = b = HandoffBus(db)
        b.allowed_roots = AsyncMock(return_value=["/tmp","/private/tmp"])
        for agent, runtime in [('one','antigravity'),('two','claude'),('three','codex')]:
            aid = 'agent:'+agent
            await b.set_profile(agent_id=aid, runtime=runtime, cwd='/tmp',
                                permission_mode='read-only' if agent == 'one' else 'communication_only',
                                require_linked_session=True, max_run_minutes=10)
            await b.bind_session(agent_id=aid, plan_id=None, session_id=agent, app=runtime)
        self.msg = dict(kind='message', role='user', messageId=str(uuid.uuid4()),
                        parts=[dict(kind='text',text='Check the review logic')],
                        metadata=dict(campyReview=dict(goal='Review', evidence='Test only.',
                                                       primary='agent:one',fallback='agent:two',callback='agent:three')))
        self.pid = (await start(b, self.msg))['plan_id']

    async def tick(self):
        self.bus = HandoffBus(self.bus.db)
        await reconcile_reviews(self.bus)
        return await context(self.bus,self.pid)

    async def finish(self,row,role,reason=None):
        b=self.bus
        hid=row[role]
        sid={'primary':'one','fallback':'two','callback':'three'}[role]
        c=await b.claim(hid,session_id=sid)
        if reason:
            await b.end_attempt(c.lease_token,attempt_status="failed_permanent",handoff_status="NEEDS_HUMAN",
                                needs_human_reason=reason,session_id_out=sid)
        else:
            await b.complete_handoff(dict(lease_token=c.lease_token,handoff_id=hid,outcome="done",
                                          summary=f"ACK {self.pid} {role}\nReview completed with evidence."))
            await b._run("handoff_bus.record_session_out",attempt_id=c.attempt_id,session_id_out=sid)
        await b._run("handoff_bus.mark_process_ended",attempt_id=c.attempt_id,now=b.clock())

    async def test_recovery(self):
        row=await self.tick()
        self.assertTrue(row['primary'])
        self.assertEqual(row['primary'],(await self.tick())['primary'])
        await self.finish(row,"primary","agy_quota_exhausted: quota")
        row=await self.tick()
        self.assertTrue(row['fallback'])
        with self.assertRaises(HandoffBusError):
            await self.bus.human_retry(row['primary'])
        await self.finish(row,"fallback")
        row=await self.tick()
        self.assertTrue(row['callback'])
        await self.finish(row,"callback")
        row=await self.tick()
        self.assertEqual((await as_task(self.bus,row))['status']['state'],'completed')
        self.assertEqual((await start(self.bus,self.msg))['plan_id'],self.pid)
        self.assertEqual(len((await self.bus.status(plan_id=self.pid))['handoffs']),3)
        self.assertEqual(row, await self.tick())

    async def test_ambiguous(self):
        row=await self.tick()
        await self.finish(row,"primary","unknown")
        self.assertFalse((await self.tick())['fallback'])

    async def test_exact_id_context_and_replay(self):
        from campy.brain.thalamus.tools.context_tools import compile_card_context, compile_context
        row = await self.tick()
        await self.finish(row, "primary", "agy_read_denied: confirmed")
        row = await self.tick()
        for target in (self.pid, row["fallback"], "review-"+self.pid):
            result = await compile_card_context({"target_id":target},self.bus.db,{})
            self.assertIn(row["primary"],result["bundle"]["sources"])
            self.assertIn(row["fallback"],result["bundle"]["sources"])
            self.assertIn("Test only.", result["markdown"])
            result = await compile_context({"query":target,"session_id":"local"}, self.bus.db,{})
            self.assertIn(row["graph_id"],result["bundle"]["sources"])
        self.msg["parts"][0]["text"] = "Changed"
        with self.assertRaises(ValueError):
            await start(self.bus,self.msg)

    async def test_lost_link_response(self):
        from campy.brain.thalamus.review_routes import issue
        row = await context(self.bus,self.pid)
        b = self.bus
        run = b._run
        async def drop(name, **kw):
            if name == 'review.link':
                raise TimeoutError('interrupted after card creation')
            return await run(name,**kw)
        b._run = drop
        with self.assertRaises(TimeoutError):
            await issue(b,row,'primary')
        row = await self.tick()
        self.assertTrue(row['primary'])
        self.assertEqual(len((await self.bus.status(plan_id=self.pid))['handoffs']),1)

    async def test_no_early_advance(self):
        row = await self.tick()
        c = await self.bus.claim(row['primary'],session_id='one')
        await self.bus.end_attempt(c.lease_token,attempt_status="failed_permanent",
                                   handoff_status="NEEDS_HUMAN",needs_human_reason="agy_quota_exhausted: test",
                                   session_id_out="one")
        self.assertFalse((await self.tick())['fallback'])

    async def test_no_failover_on_success(self):
        from campy.brain.thalamus.review_routes import get_task
        row = await self.tick()
        await self.finish(row,'primary')
        row = await self.tick()
        self.assertIsNone(row['fallback'])
        self.assertTrue(row['callback'])
        await self.finish(row,'callback')
        row = await self.tick()
        for tid in ('review-'+self.pid,row['primary'],row['callback']):
            task = await get_task(self.bus,tid)
            self.assertEqual(task['status']['state'],'completed')
            self.assertEqual(task['contextId'],self.pid)
            self.assertTrue(task['artifacts'])

    async def test_binding_changes_block_dispatch(self):
        from campy.brain.thalamus.review_routes import validate_dispatch
        row = await self.tick()
        card = await self.bus.get_handoff(row['primary'])
        self.assertTrue(await validate_dispatch(self.bus,card))
        await self.bus.bind_session(agent_id='agent:one',plan_id=None,session_id='other',app='antigravity')
        self.assertFalse(await validate_dispatch(self.bus,card))
