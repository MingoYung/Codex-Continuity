"""Synthetic byte counts and metadata. No user files, image decoder, or real network calls."""
import json
import shutil
import sqlite3
import time
import unittest
import uuid
from unittest.mock import patch

import test_hooks
import continuity as c
import image_history as im
import ledger


def pic(n, **more):
    prefix = "data:image/png;base64,"
    return {"type":"input_image","image_url":prefix+"Z"*(n-len(prefix)),**more}


def user(n, **part):
    return {"type":"message","role":"user","content":[pic(n,**part)]}


def tool(n, call="call1"):
    return {"type":"function_call_output","call_id":call,"output":[pic(n)]}


class ImageTest(unittest.TestCase):
    def setUp(self):
        self.h = test_hooks.Hooks()
        self.addCleanup(self.h.doCleanups)
        self.h.setUp()
        self.sid = self.h.sid
        self.path = self.h.root/(self.sid+".jsonl")
        self.log = self.h.root/"logs_2.sqlite"
        self.directory = self.h.root/"sessions/2026/12/16"
        self.directory.mkdir(parents=True)

    def observe(self, item):
        self.h.line(self.sid,"response_item",item)

    def check(self):
        return self.h.command("status")["images"]

    def pre(self,**more):
        return self.h.event("PreToolUse",tool_name="Bash",tool_input={"command":"echo ok"},**more)

    def groups(self,groups=2,*,thread=None,turn="t",proc="session",when=None,
               full=True,handshake=True,delay=80,kind="stream",complete=True,duplicates=False,warm=False):
        thread = thread or self.sid
        with sqlite3.connect(self.log) as db:
            db.execute("CREATE TABLE IF NOT EXISTS logs(id INTEGER PRIMARY KEY,thread_id,ts,ts_nanos,"
                       "process_uuid,target,feedback_log_body)")
            def row(target,tail):
                values=(thread,int(now),int((now-int(now))*1e9),proc,target,
                        'turn{turn.id='+turn+' model=m}: '+tail)
                for _ in range(2 if duplicates else 1):
                    db.execute("INSERT INTO logs(thread_id,ts,ts_nanos,process_uuid,target,feedback_log_body) "
                               "VALUES(?,?,?,?,?,?)",values)
            now=when if when is not None else getattr(self,"sequence",int(time.time())-3400)
            for i in range(groups):
                for k in range(1,7 if complete else 3):
                    if handshake and (k>1 or not warm):
                        row(im.WS_TARGET,'successfully connected to Responses WebSocket status=101')
                    now+=.01
                    if full:
                        row(im.CLIENT_TARGET,'non-incremental request reason="connection_closed"')
                    now+=delay-.01
                    if k==6:
                        row(im.CLIENT_TARGET,'falling back to HTTP reason="'+kind+'"')
                    else:
                        row(im.RETRY_TARGET,f'retrying response stream turn_id={turn} request=Sampling '
                            f'retries={k} max_retries=5 delay=50ms error_kind="{kind}"')
                    now+=3
                now+=12
            if when is None:
                self.sequence=now

    def test_quiet_boundaries_automatic_recovery_and_no_duplicate_prompts(self):
        self.observe(user(im.PREPARE-100))
        self.assertEqual(self.pre(),{})
        self.assertEqual(self.check()["level"],"normal")
        self.observe(tool(100))
        self.assertEqual(self.pre(),{})
        self.assertEqual(self.check()["level"],"prepare")
        self.assertEqual(self.h.event("SessionStart",source="resume"),{})
        self.h.note()
        self.h.command("dispatch","--local",expect=1)
        saved=self.h.command("recover","--last")
        self.assertIn("运行测试",saved["preview"])
        self.assertIn("修复界面回连",saved["preview"])
        self.assertEqual(saved["mode"],"saved_preview")
        for n,label in [(im.MONITOR,"second"),(im.HANDOFF,"third")]:
            self.observe(tool(4*im.MIB,label))
            self.assertEqual(self.pre(),{})
            self.assertEqual(self.check()["bytes"],n)
            self.assertEqual(self.check()["level"],"monitor")
            self.assertEqual(self.h.event("UserPromptSubmit",prompt="继续"),{})
            self.assertEqual(self.h.event("SessionStart",source="resume"),{})
            self.h.note()
            self.h.command("dispatch","--local",expect=1)
        self.observe(tool(80,"over"))
        self.assertIn("--safe",str(self.pre()))
        self.assertEqual(self.check()["bytes"],im.HANDOFF+80)
        self.assertEqual(self.pre(),{})
        self.assertEqual(self.h.event("UserPromptSubmit",prompt="继续"),{})
        self.assertEqual(self.h.event("Stop"),{})
        self.assertEqual(self.h.command("status")["count"],0)

    def test_exact_integer_byte_boundaries_and_legacy_values(self):
        for delta,level in ((0,"normal"),(4*im.MIB,"normal"),(8*im.MIB,"normal"),
                            (im.PREPARE-1,"normal"),(im.PREPARE,"prepare"),(im.PREPARE+1,"prepare"),
                            (im.MONITOR-1,"prepare"),(im.MONITOR,"monitor"),(im.MONITOR+1,"monitor"),
                            (im.HANDOFF-1,"monitor"),(im.HANDOFF,"monitor"),(im.HANDOFF+1,"handoff")):
            with self.subTest(size=delta):
                state=im.assess({"images":{"bytes":delta,"partial":False,"since":0},"synced":True,"id":self.sid})
                self.assertEqual(level,state["images"]["level"])
                self.assertEqual(delta>=im.MONITOR,state["images"]["monitoring"]=="enhanced")

    def test_retries_independent_of_images_and_since_in_all_bands(self):
        self.groups(2,duplicates=True,warm=True)
        for size in (0,4*im.MIB,8*im.MIB,11949112,im.PREPARE-1,im.PREPARE,im.PREPARE+1,im.MONITOR-1,
                     im.MONITOR,im.MONITOR+1,im.HANDOFF-1,im.HANDOFF,im.HANDOFF+1):
            with self.subTest(size=size):
                state=im.assess({"id":self.sid,"synced":True,"images":{"bytes":size,"since":int(time.time()),"partial":False}})
                self.assertEqual(state["images"]["level"],"handoff")
                self.assertEqual(state["reconnect"]["groups"],2)
                self.assertTrue(state["reconnect"]["triggered"])
                self.assertEqual(state["images"]["size_level"]=="handoff",size>im.HANDOFF)

    def test_legacy_four_eight_are_quiet_with_a_single_series(self):
        self.groups(1)
        self.observe(user(4*im.MIB))
        for k in (4,8):
            if k==8:
                self.observe(tool(4*im.MIB))
            self.assertEqual(self.pre(),{})
            self.assertEqual(self.check()["level"],"normal")
            self.h.command("recover","--last",expect=1)
            self.h.note()
            self.h.command("dispatch","--local",expect=1)

    def test_tool_output_user_and_mirror(self):
        self.observe(user(100))
        self.h.line(self.sid,"event_msg",{"type":"user_message","message":"继续","images":[pic(100)]})
        self.observe(tool(80))
        self.observe(tool(80))
        self.observe({"type":"custom_tool_call_output","call_id":"q","output":{"content":[pic(200)]}})
        self.observe({"type":"message","role":"user","content":[{"type":"input_text","text":pic(200)["image_url"]},
                          {"type":"input_image","image_url":"https://example.invalid/demo.png"}]})
        self.observe({"type":"function_call_output","output":json.dumps(pic(300))})
        self.pre()
        self.assertEqual((self.check()["bytes"],self.check()["count"]),(380,3))
        self.assertNotIn("data:image",json.dumps(self.h.command("history")))

    def test_same_bytes_two_actual_inputs_and_undo(self):
        self.observe(user(100))
        self.observe(user(100))
        self.pre()
        self.assertEqual(self.check()["bytes"],200)
        self.h.line(self.sid,"event_msg",{"type":"thread_rolled_back","num_turns":1})
        self.pre()
        self.assertEqual(self.check()["bytes"],100)

    def test_large_replacement_replay_and_empty_replacement(self):
        # Same encoded byte totals as the anonymized diagnostic, no real image content.
        sizes = [5400002]*4+[5454678]
        parts = [user(x) for x in sizes]
        for p in parts:
            self.observe(p)
        for k in range(3):
            self.h.line(self.sid,"turn_context",self.h.turn(self.sid,turn_id="c"+str(k)))
            self.h.line(self.sid,"compacted",{"id":"r"+str(k),"replacement_history":parts})
        d=c.Ledger(self.h.data)
        self.addCleanup(d.close)
        state=d.sync(self.sid,self.path)
        self.assertFalse(state["synced"])
        self.assertEqual(state["images"]["level"],"scanning")
        for rebuild in (False,True):
            state=d.catch_up(self.sid,self.path,budget=40,rebuild=rebuild)
            self.assertTrue(state["synced"])
            self.assertEqual(state["count"],3)
            self.assertEqual((state["images"]["count"],state["images"]["bytes"]),(5,27054686))
            self.assertEqual(state["images"]["episode"],1)
        self.h.line(self.sid,"compacted",{"id":"clear","replacement_history":[]})
        state=d.sync(self.sid,self.path)
        self.assertEqual(state["images"]["bytes"],0)
        self.assertEqual(state["images"]["level"],"normal")
        self.assertLess(d.path.stat().st_size,im.MIB)

    def test_migration_from_old_ledger_and_scan_without_calling_model(self):
        self.observe(user(im.HANDOFF+1))
        full=self.directory/("rollout-2026-12-16T12-00-00-"+self.sid+".jsonl")
        shutil.copyfile(self.path,full)
        d=c.Ledger(self.h.data)
        d.sync(self.sid,full)
        d.db.execute("DELETE FROM image_history")
        d.close()
        report=self.h.command("recover")
        self.assertEqual(report["mode"],"preview")
        self.assertEqual(report["images"]["bytes"],im.HANDOFF+1)
        self.assertNotIn("ZZZZ"*40,json.dumps(report))
        self.assertEqual(full.read_bytes(),self.path.read_bytes())
        self.assertNotIn("manual_recovery",report)
        with full.open("ab") as stream:
            stream.write(b'{"type":"event_msg","payload":{"type":"task_complete","turn_id":"t"}}\n')
        idle=self.h.command("recover")
        self.assertIn("manual_recovery",idle)
        with full.open("ab") as stream:
            stream.write(b'{"type":"event_msg","payload":{"type":"task_started","turn_id":"k"}}\n')
        self.assertNotIn("manual_recovery",self.h.command("recover"))
        self.assertEqual(self.h.command("status")["state"],"active")
        self.assertFalse((self.h.data/"desktop-seeds.sqlite3").exists())

    def test_fork_prefix_stops_at_ancestor_cutoff_and_survives_rescan(self):
        parent,child=str(uuid.uuid4()),str(uuid.uuid4())
        header={"cwd":str(self.h.repo),"source":"vscode","originator":"Codex Desktop"}
        def record(n,typ,data):
            return json.dumps({"ordinal":n,"type":typ,"payload":data}).encode()+b"\n"
        f=self.directory/("rollout-synthetic-"+parent+".jsonl")
        data=record(0,"session_meta",dict(header,id=parent))
        initial=user(100)
        initial["content"].append({"type":"input_text","text":"分支前的需求"})
        data+=record(1,"response_item",initial)
        data+=record(2,"compacted",{"id":"base","replacement_history":[user(120)]})
        f.write_bytes(data+record(3,"response_item",user(300)))
        base={"thread_id":parent,"end_ordinal_exclusive":3,"end_byte_offset":len(data)}
        g=self.directory/("rollout-synthetic-"+child+".jsonl")
        g.write_bytes(record(3,"session_meta",dict(header,id=child,history_base=base,
                     forked_from_id=parent,forked_from_ordinal_exclusive=3))
                     +record(4,"turn_context",self.h.turn(child))+record(5,"response_item",tool(200)))
        d=c.Ledger(self.h.data)
        self.addCleanup(d.close)
        for rebuild in (False,False,True):
            state=d.sync(child,g,rebuild=rebuild)
            self.assertEqual(state["images"]["bytes"],320)
            self.assertFalse(state["images"]["partial"])
            self.assertEqual(state["count"],0)
            self.assertEqual([f["text"] for f in d.packet(child)["facts"]],["分支前的需求"])
            self.assertIsNone(d.status(parent))
        with g.open("ab") as stream:
            stream.write(record(6,"compacted",{"id":"replace","replacement_history":[user(45)]}))
        self.assertEqual(d.sync(child,g)["images"]["bytes"],45)

    def test_missing_segment_reports_uncertainty_then_replacement_clears_it(self):
        history=im.inherited({"id":self.sid,"history_base":{"thread_id":str(uuid.uuid4()),
                              "end_ordinal_exclusive":2,"end_byte_offset":100}},ledger.MAX_RECORD_BYTES,time.monotonic()+5)
        self.assertTrue(history["partial"])
        im.observe(history,{"type":"compacted","payload":{"replacement_history":[tool(130)]}},0)
        self.assertFalse(history["partial"])
        self.assertEqual(im.totals(history)["bytes"],130)

    def test_compaction_prunes_old_entries_and_preserves_only_identified_references(self):
        f=self.h.root/"附件.png"
        f.write_text("sample")
        state=im.empty()
        im.observe(state,{"type":"response_item","payload":dict(user(100,path=str(f)),id="img1")},0)
        im.observe(state,{"type":"response_item","payload":tool(150)},1)
        im.observe(state,{"type":"compacted","payload":{"replacement_history":[dict(user(100),id="img1")]}},2)
        self.assertEqual(im.totals(state)["bytes"],100)
        self.assertIn("附件.png",im.reference_note(im.references(state)))
        im.observe(state,{"type":"compacted","payload":{"replacement_history":[dict(user(100),id="img2")]}},3)
        self.assertNotIn("附件.png",im.reference_note(im.references(state)))

    def test_data_uri_omitted_with_short_or_long_encoded_strings(self):
        for n in (70,600):
            message=pic(n)["image_url"]
            text=im.plain("保留要求 "+message+" 下一步")
            self.assertNotIn("data:image",text)
            self.assertNotIn("Z"*10,text)
            self.assertTrue(text.endswith("下一步"))

    def test_malformed_log_or_foreign_activity_cannot_trigger_early_transfer(self):
        self.log.write_text("no log data")
        self.observe(user(im.PREPARE+20))
        self.assertEqual(self.pre(),{})
        self.assertEqual(self.check()["retry_groups"],0)
        self.assertEqual(self.check()["level"],"prepare")

    def test_receipt_uses_explicit_reference_and_handoff_remains_text_only(self):
        keep=self.h.root/"保留.webp"
        other=self.h.root/"其他.png"
        for f in (keep,other):
            f.write_text("metadata fixture")
        self.observe(user(im.HANDOFF+1,path=str(other)))
        self.pre()
        self.h.note("--image-ref",str(keep))
        route=self.h.prepare()
        child=route["thread_id"]
        receipt=self.h.event("UserPromptSubmit",child,prompt=route["prompt"])
        txt=receipt["hookSpecificOutput"]["additionalContext"]
        self.assertIn("保留.webp",txt)
        self.assertNotIn("其他.png",txt)
        self.assertNotIn("data:image",txt)
        self.assertEqual(self.h.event("PreToolUse",child,tool_name="apply_patch"),{})
        self.assertEqual(self.h.event("PreToolUse",tool_name="apply_patch")["hookSpecificOutput"]["permissionDecision"],"deny")

    def test_reconnect_groups_scoped_and_corroborated(self):
        self.observe(user(im.PREPARE+1))
        self.assertEqual(self.pre(),{})
        self.groups(1,turn="earlier",duplicates=True,warm=True,delay=76)
        self.groups(1,thread=str(uuid.uuid4()))
        self.assertEqual(self.check()["retry_groups"],1)
        self.assertEqual(self.pre(),{})
        self.groups(1,turn="t",proc="session",delay=84)
        self.assertIn("连续两组",str(self.pre()))
        self.assertEqual(self.check()["level"],"handoff")
        self.assertEqual(self.pre(),{})
        self.h.note()
        self.assertEqual(self.h.prepare()["mode"],"existing")

    def test_ordinary_timeout_partial_and_stale_logs_not_evidence(self):
        self.observe(user(im.MONITOR))
        self.pre()
        for case in ({"when":int(time.time())-7200},{"full":False},{"handshake":False},
                     {"delay":20},{"delay":69},{"delay":91},{"kind":"request_timeout"},
                     {"kind":"handshake"},{"complete":False},{"thread":str(uuid.uuid4())}):
            with self.subTest(case=case):
                self.groups(**case)
                self.assertEqual(self.check()["retry_groups"],0)
                self.assertEqual(self.check()["level"],"monitor")
                self.assertEqual(self.pre(),{})
                self.sequence=int(time.time())-3400
                with sqlite3.connect(self.log) as db:
                    db.execute("DELETE FROM logs")

    def test_one_series_and_log_replays_not_counted_twice(self):
        at=int(time.time())-3100
        self.groups(1,when=at,duplicates=True)
        self.groups(1,when=at)
        for _ in range(3):
            self.assertEqual(im.retry_groups(self.sid,im.HANDOFF,0)[0],1)
        self.groups(1,when=at+600,kind="request_timeout")
        self.groups(1,when=at+1200)
        self.assertEqual(im.retry_groups(self.sid,im.HANDOFF,0)[0],1)
        self.groups(1,when=at+1800)
        self.assertEqual(im.retry_groups(self.sid,im.HANDOFF,0)[0],2)
        self.assertEqual(im.retry_groups(self.sid,im.HANDOFF,at+1700)[0],2)

    def test_cannot_stitch_across_processes_or_turns(self):
        for col in ("process_uuid","feedback_log_body"):
            self.groups(2,when=int(time.time())-3200)
            with sqlite3.connect(self.log) as db:
                if col=="process_uuid":
                    db.execute("UPDATE logs SET process_uuid='foreign' WHERE target=?",(im.WS_TARGET,))
                else:
                    db.execute("UPDATE logs SET feedback_log_body=replace(feedback_log_body,'turn.id=t','turn.id=other') WHERE target=?",(im.WS_TARGET,))
            self.assertEqual(im.retry_groups(self.sid,im.HANDOFF,0)[0],0)
            with sqlite3.connect(self.log) as db:
                db.execute("DELETE FROM logs")

    def test_enhanced_band_uses_deeper_log_window(self):
        self.groups()
        with sqlite3.connect(self.log) as db:
            db.executemany("INSERT INTO logs(thread_id,ts,ts_nanos,process_uuid,target,feedback_log_body) "
                           "VALUES(?,?,?,?,?,?)",[(self.sid,int(time.time())-1,k,"session",im.CLIENT_TARGET,
                           "turn{turn.id=t}: unrelated sampling marker") for k in range(530)])
        self.assertEqual(im.retry_groups(self.sid,im.MONITOR,0)[0],2)

    def test_no_images_or_small_session_with_retries(self):
        self.groups()
        text=str(self.pre())
        self.assertIn("重连独立",text)
        self.assertNotIn("内联图片",text)
        self.assertNotIn("超过 12 MiB",text)
        self.observe(user(1000000))
        self.assertEqual(self.pre(),{})
        self.h.note()
        self.assertEqual(self.check()["level"],"handoff")
        self.assertEqual(self.h.prepare()["mode"],"existing")

    def test_compaction_and_pressure_share_one_dispatch_instruction(self):
        for n in range(1,12):
            self.h.line(self.sid,"turn_context",self.h.turn(self.sid,turn_id="turn-"+str(n)))
            self.h.line(self.sid,"compacted",{"id":"prior-"+str(n),"replacement_history":[]})
        self.h.line(self.sid,"turn_context",self.h.turn(self.sid))
        self.h.line(self.sid,"compacted",{"id":"together","replacement_history":[user(im.HANDOFF+1)]})
        self.h.event("PostCompact",trigger="auto")
        text=self.h.event("SessionStart",source="compact")["hookSpecificOutput"]["additionalContext"]
        self.assertEqual(text.count("--safe"),1)
        self.assertEqual(text.count("严格超过 20 MiB"),1)
        self.assertEqual(self.h.command("status")["normal_count"],12)
        self.assertEqual(self.h.event("SessionStart",source="compact"),{})
        self.assertEqual(self.h.event("SessionStart",source="resume"),{})
        self.assertEqual(self.pre(),{})
        self.h.note()
        route = self.h.prepare()
        self.h.command("dispatch","--local",expect=1)
        child=route["thread_id"]
        self.h.event("UserPromptSubmit",child,prompt=route["prompt"])
        self.assertEqual(self.h.event("UserPromptSubmit",child,prompt=route["prompt"])["decision"],"block")
        with sqlite3.connect(self.h.data/"continuity.sqlite3") as db:
            self.assertEqual(db.execute("SELECT state FROM handoffs").fetchall(),[("complete",)])

    def test_stop_never_restarts_finished_work(self):
        self.h.command("checkpoint","--phase","complete","--objective","完成")
        self.observe(user(im.HANDOFF+1))
        self.assertEqual(self.h.event("Stop"),{})
        self.assertEqual(self.check()["level"],"handoff")
        self.h.command("dispatch","--local",expect=1)
        self.assertEqual(self.h.command("status")["state"],"active")

    def test_missing_path_and_local_reference_replacement(self):
        f=self.h.root/"之前.png"
        f.write_text("placeholder")
        state=im.empty()
        im.observe(state,{"type":"response_item","payload":user(100,path=str(f))},0)
        refs=im.references(state)
        self.assertIn("之前.png",im.reference_note(refs))
        f.write_text("changed object in fixture")
        self.assertNotIn("之前.png",im.reference_note(refs))
        self.assertIn("待核实",im.reference_note(refs))

    def test_reference_reverified_at_receipt_and_no_blobs_forwarded(self):
        keep=self.h.root/"引用.png"
        gone=self.h.root/"已移动.png"
        keep.write_text("metadata fixture")
        gone.write_text("metadata fixture")
        self.observe(user(im.PREPARE,local_path=str(keep)))
        self.observe(user(im.PREPARE,local_path=str(gone)))
        self.h.line(self.sid,"event_msg",{"type":"user_message","message":"只做离线验收 "+pic(800)["image_url"]})
        self.pre()
        self.h.note("--constraints","禁止联网")
        route=self.h.prepare()
        gone.unlink()
        child=route["thread_id"]
        message=self.h.event("UserPromptSubmit",child,prompt=route["prompt"])["hookSpecificOutput"]["additionalContext"]
        for needle in ("原图","引用.png","只做离线验收","禁止联网","运行测试","修复界面回连"):
            self.assertIn(needle,message)
        for needle in ("已移动.png","data:image","ZZZZ"*50,"input_image"):
            self.assertNotIn(needle,message)
        self.assertEqual(self.h.command("status",sid=child)["images"]["bytes"],0)
        for f in self.h.data.glob("*.sqlite3"):
            self.assertNotIn(b"Z"*200,f.read_bytes())

    def test_unsafe_stop_and_stale_checkpoint_blocked(self):
        self.observe(user(im.HANDOFF+1))
        self.assertEqual(self.pre(permission_mode="plan"),{})
        self.h.note("--running","后台写入中")
        self.h.command("dispatch","--local",expect=1)
        self.h.command("checkpoint","--phase","active","--objective","准备","--image-ref","//server/p.png",expect=1)
        self.h.command("checkpoint","--phase","active","--objective",pic(120)["image_url"],expect=1)
        self.assertEqual(self.h.command("status")["state"],"active")

    def test_changed_effective_images_after_safe_checkpoint_requires_refresh(self):
        self.observe(user(im.HANDOFF+1))
        self.pre()
        self.h.note()
        self.observe(tool(180))
        self.h.command("dispatch","--local",expect=1)
        self.assertEqual(self.h.command("status")["state"],"active")

    def test_seed_failure_and_dirty_target_both_keep_parent(self):
        self.observe(user(im.HANDOFF+1))
        self.pre()
        self.h.note()
        args=c.parser().parse_args(["--session",self.sid,"--turn","t","dispatch","--local"])
        with patch("desktop_seed.seed",return_value={"mode":"unavailable","reason":"simulated"}):
            self.assertEqual(c.run_command(args,self.h.data)["mode"],"continue")
        self.assertEqual(self.h.command("status")["state"],"active")
        self.h.note("--confirmed","重试前核实")
        route=self.h.prepare()
        child=route["thread_id"]
        self.h.line(child,"response_item",tool(256))
        reply=self.h.event("UserPromptSubmit",child,prompt=route["prompt"])
        self.assertEqual(reply["decision"],"block")
        self.assertEqual(self.h.command("status")["state"],"active")
        self.assertTrue(self.h.command("status",sid=child)["write_fenced"])


if __name__=="__main__":
    unittest.main()
