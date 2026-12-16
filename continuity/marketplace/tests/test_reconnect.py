"""Retry-only continuity decisions, using isolated local SQLite rows and fake rollouts."""
from contextlib import closing
import json
import sqlite3
import time
import unittest
import uuid
from unittest.mock import patch

import test_image_history as fixture
import continuity
import image_history as images
import ledger
import reconnect


def simulate_retries(path, thread, start):
    """Insert only generated events into the closed, temporary desktop fixture."""
    with closing(sqlite3.connect(path)) as db, db:
        for group in range(2):
            # HTTP cooling gap between retry groups, still in the same user turn.
            for step in range(1,7):
                ts = start+group*826+(step-1)*83
                event = ('retrying response stream request=Sampling retries=%s max_retries=5 error_kind="stream"' % step
                         if step<=5 else 'falling back to HTTP reason="stream"')
                for at,target,body in (
                    (ts,reconnect.WS_TARGET,"successfully connected to Responses WebSocket status=101"),
                    (ts+1,reconnect.CLIENT_TARGET,'non-incremental request reason="connection_closed"'),
                    (ts+80,reconnect.RETRY_TARGET if step<=5 else reconnect.CLIENT_TARGET,event)):
                    db.execute("""INSERT INTO logs(thread_id,ts,ts_nanos,process_uuid,target,feedback_log_body,level,estimated_bytes)
                                  VALUES (?,?,0,?,?,?,'INFO',256)""",
                               (thread,at,"fixture",target,"turn{turn.id=offline}: "+body))


class RetryTest(unittest.TestCase):
    def setUp(self):
        self.case = fixture.ImageTest()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()
        self.h,self.sid,self.log = self.case.h,self.case.sid,self.case.log
        self.pre,self.groups = self.case.pre,self.case.groups
        self.start = int(time.time())-3450

    def indexed(self):
        with closing(sqlite3.connect(self.log)) as db, db:
            db.executescript("""
            CREATE TABLE logs(id INTEGER PRIMARY KEY AUTOINCREMENT, thread_id TEXT, ts INTEGER,
                ts_nanos INTEGER,process_uuid TEXT,target TEXT,feedback_log_body TEXT,level TEXT,estimated_bytes INTEGER);
            CREATE INDEX idx_logs_thread_id ON logs(thread_id);
            CREATE INDEX idx_logs_thread_id_ts ON logs(thread_id,ts DESC,ts_nanos DESC,id DESC);
            """)

    def state(self,size):
        return images.assess({"id":self.sid,"synced":True,"images":{
            "bytes":size,"partial":False,"since":int(time.time())}})

    def test_matrix_no_group_single_invalid_then_two(self):
        sizes=(0,4*images.MIB,8*images.MIB,11949112,images.PREPARE-1,images.PREPARE,images.PREPARE+1,
               images.MONITOR-1,images.MONITOR,images.MONITOR+1,images.HANDOFF-1,images.HANDOFF,images.HANDOFF+1)
        for expected,case in ((0,None),(1,{}),(0,{"kind":"request_timeout"}),(1,{"warm":True}),(2,{})):
            if case is not None:
                self.groups(1,duplicates=True,**case)
            for size in sizes:
                with self.subTest(expected=expected,size=size):
                    result=self.state(size)
                    self.assertEqual(result["reconnect"]["groups"],expected)
                    self.assertEqual(result["reconnect"]["triggered"],expected==2)
                    self.assertEqual(result["images"]["level"]=="handoff",size>images.HANDOFF or expected==2)
                    self.assertEqual(result["reconnect"]["monitoring"]=="enhanced",size>=images.MONITOR)

    def test_no_images_retry_only_receipt_and_no_replay(self):
        self.indexed()
        simulate_retries(self.log,self.sid,self.start)
        self.assertIn("重连独立",str(self.h.event("SessionStart",source="resume")))
        self.assertEqual(self.h.event("SessionStart",source="resume"),{})
        self.assertEqual(str(self.pre()).count("--safe"),1)
        self.assertEqual(self.pre(),{})
        self.h.note()
        route=self.h.prepare()
        child=route["thread_id"]
        self.h.command("dispatch","--local",expect=1)
        reply=self.h.event("UserPromptSubmit",child,prompt=route["prompt"])
        self.assertIn("修复界面回连",str(reply))
        self.assertNotIn("data:image",str(reply))
        self.assertNotIn("falling back to HTTP",str(reply))
        report=self.h.command("status")
        self.assertEqual((report["state"],report["normal_count"],report["handoff_trigger"]),("retired",0,"reconnect"))
        self.assertEqual(self.h.command("status",sid=child)["state"],"active")
        self.assertEqual(self.h.event("UserPromptSubmit",child,prompt=route["prompt"])["decision"],"block")
        self.assertEqual(self.h.event("Stop"),{})
        with closing(sqlite3.connect(self.h.data/"continuity.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM handoff_receipts").fetchone()[0],1)

    def test_exact_reported_size_recovered_and_unchanged_bytes(self):
        self.indexed()
        simulate_retries(self.log,self.sid,self.start)
        self.case.observe(fixture.user(11949112))
        self.assertIn("11,949,112",str(self.pre()))
        self.assertEqual(self.h.command("status")["images"]["size_level"],"normal")
        source=self.case.directory/("rollout-synthetic-"+self.sid+".jsonl")
        source.write_bytes(self.case.path.read_bytes())
        result=self.h.command("recover","--rebuild")
        self.assertEqual(result["images"]["bytes"],11949112)
        self.assertTrue(result["reconnect"]["triggered"])
        self.assertNotIn("data:image/",json.dumps(result))
        self.assertEqual(self.pre(),{})
        self.h.note()
        self.assertEqual(self.h.prepare()["mode"],"existing")

    def test_exact_12_prepares_and_transfers_on_retries(self):
        self.case.observe(fixture.user(images.PREPARE))
        self.assertEqual(self.pre(),{})
        self.h.note()
        self.assertIn("修复界面回连",self.h.command("recover","--last")["preview"])
        self.groups()
        self.assertIn("重连独立",str(self.pre()))
        self.h.command("dispatch","--local",expect=1)  # stale pre-outage checkpoint
        self.h.note()
        self.assertEqual(self.h.prepare()["mode"],"existing")

    def test_same_outage_survives_later_images_replays_and_sliding_window(self):
        self.groups(2,when=self.start,duplicates=True)
        self.assertIn("重连独立",str(self.pre()))
        self.groups(2,when=self.start)
        self.case.observe(fixture.user(images.PREPARE+1))
        self.assertEqual(self.pre(),{})
        self.h.line(self.sid,"compacted",{"id":"drop-images","replacement_history":[]})
        self.assertEqual(self.pre(),{})
        self.groups(1,when=self.start+1100)
        self.assertEqual(self.pre(),{})
        with closing(sqlite3.connect(self.log)) as db, db:
            db.execute("DELETE FROM logs WHERE ts<?",(self.start+510,))
        self.assertEqual(self.case.check()["retry_groups"],2)
        self.assertEqual(self.pre(),{})
        self.assertEqual(self.h.event("SessionStart",source="resume"),{})
        self.assertEqual(self.h.event("UserPromptSubmit",prompt="继续"),{})

    def test_independent_new_outage_can_trigger(self):
        self.groups(2)
        self.assertIn("重连独立",str(self.pre()))
        self.groups(1,kind="request_timeout")
        self.assertEqual(self.pre(),{})
        self.groups(2)
        self.assertIn("重连独立",str(self.pre()))
        self.assertEqual(self.pre(),{})

    def test_no_images_different_process_turn_or_thread_halves(self):
        self.groups(1,when=self.start)
        self.groups(1,when=self.start+800,thread=str(uuid.uuid4()))
        self.assertEqual(self.case.check()["retry_groups"],1)
        self.groups(1,when=self.start+1600)
        for col in ("process","turn"):
            with closing(sqlite3.connect(self.log)) as db, db:
                if col=="process":
                    db.execute("UPDATE logs SET process_uuid='different' WHERE target=? AND ts>=?",
                               (images.WS_TARGET,self.start+1600))
                else:
                    db.execute("UPDATE logs SET process_uuid='session', feedback_log_body=replace(feedback_log_body,"
                               "'turn.id=t','turn.id=other') WHERE target=? AND ts>=?",(images.WS_TARGET,self.start+1600))
            self.assertFalse(self.state(0)["reconnect"]["triggered"])

    def test_bad_evidence_at_any_size_cannot_count(self):
        for invalid in ({"kind":"request_timeout"},{"delay":69},{"delay":91},{"complete":False},
                        {"full":False},{"handshake":False},{"when":self.start-4000}):
            self.groups(2,**invalid)
            for size in (0,11949112,images.PREPARE,images.MONITOR,images.HANDOFF):
                self.assertFalse(self.state(size)["reconnect"]["triggered"],(invalid,size))
            self.case.sequence=self.start
            with closing(sqlite3.connect(self.log)) as db, db:
                db.execute("DELETE FROM logs")

    def test_handshake_failure_or_gap_breaks_streak(self):
        self.groups(2,when=self.start)
        with closing(sqlite3.connect(self.log)) as db, db:
            db.execute("INSERT INTO logs(thread_id,ts,ts_nanos,process_uuid,target,feedback_log_body) "
                       "VALUES(?,?,0,'session',?,'turn{turn.id=t}: handshake failed')",
                       (self.sid,self.start+503,images.WS_TARGET))
        self.assertEqual(self.case.check()["retry_groups"],1)
        with closing(sqlite3.connect(self.log)) as db, db:
            db.execute("DELETE FROM logs WHERE feedback_log_body LIKE '%handshake failed%'")
            db.execute("UPDATE logs SET ts=ts+6 WHERE target=? AND ts BETWEEN ? AND ?",
                       (images.CLIENT_TARGET,self.start+83,self.start+84))
        self.assertFalse(self.state(0)["reconnect"]["triggered"])

    def test_no_response_to_partial_groups_or_ordinary_disconnect(self):
        self.groups(1,when=self.start)
        self.groups(1,when=self.start+700,complete=False)
        self.assertFalse(self.state(0)["reconnect"]["triggered"])
        self.groups(1,when=self.start+1300)
        self.assertFalse(self.state(0)["reconnect"]["triggered"])
        self.groups(1,when=self.start+1950)
        self.assertTrue(self.state(0)["reconnect"]["triggered"])

    def test_failed_handshake_is_not_a_prewarmed_connection(self):
        self.groups(2,when=self.start,warm=True)
        with closing(sqlite3.connect(self.log)) as db, db:
            db.execute("INSERT INTO logs(thread_id,ts,ts_nanos,process_uuid,target,feedback_log_body) "
                       "VALUES(?,?,0,'session',?,'turn{turn.id=t}: failed to connect')",
                       (self.sid,self.start-1,images.WS_TARGET))
        self.assertEqual(self.case.check()["retry_groups"],1)

    def test_seven_fallbacks_with_five_minute_cooldown_in_one_turn(self):
        # Synthetic monotonic timeline. No user content or connection is used.
        base=self.start
        starts=[base]
        for cool in (311,329,354,316,330,347):
            starts.append(starts[-1]+495+cool)
        for n,start in enumerate(starts):
            self.groups(1,when=start,duplicates=True)
            with patch("reconnect.time.time",return_value=start+500):
                summary=reconnect.scan(self.sid)
                self.assertEqual(summary.groups,min(2,n+1))
                with closing(ledger.Ledger(self.h.data)) as ls:
                    state=ls.status(self.sid)
                if n:
                    marks=continuity.HookEvents(self.h.data)
                    with closing(marks.db):
                        self.assertEqual(marks.signal_once(state,"review"),n==1)
                        self.assertEqual(marks.signal_once(state,"dispatch"),n==1)

    def test_tool_hook_uses_single_query_and_requires_a_synced_head(self):
        self.groups(2)
        body={"session_id":self.sid,"turn_id":"t","hook_event_name":"PreToolUse",
              "transcript_path":str(self.case.path),"tool_name":"read","cwd":str(self.h.repo)}
        with patch.object(reconnect,"scan",wraps=reconnect.scan) as check:
            self.assertIn("重连独立",str(continuity.handle(body,self.h.data)))
            self.assertEqual(check.call_count,1)
        self.assertEqual(images.assess({"id":self.sid,"synced":False,
                                        "images":{"bytes":0,"partial":False}})["images"]["level"],"scanning")

    def test_unsafe_reconnect_stop_and_finished_work_do_not_dispatch(self):
        self.groups(2)
        for phase in ("complete","planning","paused","awaiting_user"):
            self.h.command("checkpoint","--phase",phase,"--objective","阶段已经结束")
            self.assertEqual(self.h.event("Stop"),{})
            self.h.command("dispatch","--local",expect=1)
        self.assertEqual(self.h.command("status")["state"],"active")

    def test_missing_confirmation_after_seed_cannot_take_ownership(self):
        self.groups()
        self.pre()
        self.h.note()
        def provisional(**params):
            with closing(sqlite3.connect(self.log)) as db, db:
                db.execute("DELETE FROM logs")
            return {"mode":"existing","thread_id":str(uuid.uuid4()),"prompt":params["prompt"],"project_id":None}
        args=continuity.parser().parse_args(["--session",self.sid,"--turn","t","dispatch","--local"])
        with patch("desktop_seed.seed",side_effect=provisional):
            with self.assertRaises(continuity.ProtocolError):
                continuity.run_command(args,self.h.data)
        self.assertEqual(self.h.command("status")["state"],"active")
        self.assertNotIn("deny",str(self.pre()))

    def test_idle_probe_rechecks_incrementally_and_never_reuses_a_positive(self):
        self.indexed()
        with closing(ledger.Ledger(self.h.data)) as ls:
            with patch.object(reconnect,"classify",wraps=reconnect.classify) as classifier:
                for _ in range(4):
                    self.assertEqual(ls.status(self.sid)["reconnect"]["groups"],0)
                self.assertEqual(classifier.call_count,0)
                self.assertEqual(ls.db.execute("SELECT COUNT(*) FROM retry_idle").fetchone()[0],1)
                self.groups(1,thread=str(uuid.uuid4()))
                self.assertEqual(ls.status(self.sid)["reconnect"]["groups"],0)
                simulate_retries(self.log,self.sid,self.start)
                self.assertEqual(ls.status(self.sid)["reconnect"]["groups"],2)
                self.assertEqual(classifier.call_count,1)
                with closing(sqlite3.connect(self.log)) as db, db:
                    db.execute("DELETE FROM logs WHERE thread_id=?",(self.sid,))
                self.assertFalse(ls.status(self.sid)["reconnect"]["triggered"])

    def test_missing_busy_or_corrupt_logs_do_not_block_independent_rules(self):
        self.assertFalse(self.state(0)["reconnect"]["available"])
        self.indexed()
        simulate_retries(self.log,self.sid,self.start)
        with closing(sqlite3.connect(self.log)) as db:
            db.execute("BEGIN EXCLUSIVE")
            self.assertFalse(self.state(0)["reconnect"]["triggered"])
            self.assertEqual(self.state(images.HANDOFF+1)["images"]["level"],"handoff")
        self.log.write_text("invalid fixture")
        self.assertEqual(self.pre(),{})
        self.h.threshold()
        self.h.note()
        self.assertEqual(self.h.prepare()["mode"],"existing")

    def test_three_independent_causes_only_one_delivery(self):
        self.groups(2)
        self.case.test_compaction_and_pressure_share_one_dispatch_instruction()
        with closing(sqlite3.connect(self.h.data/"continuity.sqlite3")) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM handoff_receipts").fetchone()[0],1)

    def test_old_review_marker_is_consumed_without_double_prompt(self):
        self.case.observe(fixture.user(images.PREPARE+1))
        self.pre()
        marks=continuity.HookEvents(self.h.data)
        with closing(marks.db):
            marks.once("images:retries",self.sid+":1")
            marks.once("images:resume",self.sid+":1")
        self.groups(2)
        self.assertEqual(self.pre(),{})
        self.assertEqual(self.h.event("SessionStart",source="resume"),{})
        self.groups(1,kind="request_timeout")
        self.groups(2)
        self.assertIn("重连独立",str(self.pre()))

    def test_pending_work_stop_and_failed_seed_guard(self):
        self.groups(2)
        self.assertEqual(self.pre(permission_mode="plan"),{})
        self.h.note("--running","仍在写入")
        self.assertEqual(self.h.event("Stop"),{})
        self.h.command("dispatch","--local",expect=1)
        self.h.command("checkpoint","--phase","active","--objective","完成工作","--verification","检查",
                       "--unresolved","修复","--next-action","继续","--safe","--file",str(self.no_jobs()))
        args=continuity.parser().parse_args(["--session",self.sid,"--turn","t","dispatch","--local"])
        with patch("desktop_seed.seed",return_value={"mode":"unavailable","reason":"offline"}) as seed:
            self.assertEqual(continuity.run_command(args,self.h.data)["mode"],"continue")
            self.h.note("--confirmed","再次核验")
            with self.assertRaisesRegex(continuity.ProtocolError,"同一串重连"):
                continuity.run_command(args,self.h.data)
            self.assertEqual(seed.call_count,1)
        self.assertEqual(self.h.command("status")["state"],"active")
        self.assertNotIn("deny",str(self.h.event("PreToolUse",tool_name="apply_patch")))

    def no_jobs(self):
        path=self.h.root/"checkpoint.json"
        path.write_text('{"background_jobs":[]}',encoding="utf8")
        return path

    def accepted(self):
        self.groups(2)
        self.pre()
        self.h.note()
        route=self.h.prepare()
        child=route["thread_id"]
        self.h.event("UserPromptSubmit",child,prompt=route["prompt"])
        with closing(sqlite3.connect(self.h.data/"continuity.sqlite3")) as db, db:
            # Simulate an hour of activity after the receipt in this isolated profile.
            db.execute("UPDATE handoff_receipts SET accepted_at='2020-01-01T00:00:00+00:00'")
        self.groups(2,thread=child,when=self.start)
        return child

    def test_successor_does_not_chain_without_local_progress(self):
        child=self.accepted()
        self.h.line(child,"response_item",{"type":"function_call_output","call_id":"status","output":"ok"})
        self.h.line(child,"event_msg",{"type":"patch_apply_end","success":False,"changes":{"x":{}}})
        self.assertEqual(self.h.event("PreToolUse",child,tool_name="apply_patch"),{})
        self.assertTrue(self.h.command("status",sid=child)["reconnect"]["guarded"])
        self.h.command("checkpoint","--phase","active","--objective","原目标","--verification","仅查询",
                       "--unresolved","任务","--next-action","继续","--safe",sid=child)
        self.h.command("dispatch","--local",sid=child,expect=1)
        self.h.line(child,"event_msg",{"type":"user_message","message":"新的请求"})
        reply=self.h.event("UserPromptSubmit",child,prompt="新的请求")
        self.assertIn("重连独立",str(reply))

    def test_receipt_cutoff_and_applied_work(self):
        child=self.accepted()
        self.h.line(child,"event_msg",{"type":"patch_apply_end","success":True,"changes":{"x":{}}})
        with closing(sqlite3.connect(self.h.data/"continuity.sqlite3")) as db, db:
            db.execute("UPDATE handoff_receipts SET accepted_at=datetime('now','localtime')")
        self.assertEqual(self.h.event("PreToolUse",child,tool_name="apply_patch"),{})
        with closing(sqlite3.connect(self.h.data/"continuity.sqlite3")) as db, db:
            db.execute("UPDATE handoff_receipts SET accepted_at='2020-01-01T00:00:00+00:00'")
        self.assertIn("重连独立",str(self.h.event("PreToolUse",child,tool_name="apply_patch")))


if __name__=="__main__":
    unittest.main()
