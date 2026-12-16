import json
import sys
import tempfile
import threading
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins/continuity/scripts"))
import ledger as core


class LedgerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.storage = self.root / "data"
        self.ledger = core.Ledger(self.storage)
        self.addCleanup(self.ledger.close)
        self.id, self.file = self.thread()

    def thread(self, originator="Codex Desktop", cwd=None, **extra):
        tid = str(uuid.uuid4())
        path = self.root / (tid + ".jsonl")
        self.line(path, "session_meta", {
            "id": tid, "cwd": str(cwd or self.root), "source": "vscode", "originator": originator,
            "runtime_workspace_roots":[str(cwd or self.root)], **extra,
        })
        self.line(path,"turn_context",self.policy(cwd=cwd))
        return tid, path

    def policy(self,cwd=None,**overrides):
        return {"turn_id":"base","cwd":str(cwd or self.root), "approval_policy":"on-request","approvals_reviewer":"user",
                "permission_profile":{"type":"managed","file_system":{"type":"restricted","entries":[
                    {"path":{"type":"special","value":{"kind":"root"}},"access":"read"}]},"network":"restricted"},
                "sandbox_policy":{"type":"read-only"},"active_permission_profile":{"id":":read-only"},
                "disabled_plugin_ids":[],**overrides}

    @staticmethod
    def line(path, typ, payload, minute=0):
        row = {"timestamp":f"2026-11-22T08:{minute:02d}:00Z", "type":typ, "payload":payload}
        with path.open("ab") as f:
            f.write(json.dumps(row, ensure_ascii=False).encode("utf-8") + b"\n")

    def sync(self, tid=None, path=None):
        return self.ledger.sync(tid or self.id, path or self.file, self.root)

    def clip(self, value, minute=0):
        self.line(self.file, "compacted", {"compaction_response_id":value, "message":""},minute)

    def test_unique_counter_threshold_and_pressure(self):
        self.line(self.file, "turn_context", {"turn_id":"a", "model":"gpt-6.2-sol", "effort":"high"})
        self.line(self.file, "event_msg", {"type":"token_count","info":{"model_context_window":475000}})
        self.clip("one", 1)
        self.clip("two", 4)
        self.clip("two", 5)
        state = self.sync()
        self.assertEqual((state["count"],state["normal_count"],state["burst"]),(2,1,True))
        self.assertEqual((state["model"],state["actual_window"],state["threshold"]),("gpt-6.2-sol",475000,12))
        self.assertEqual(state["reasoning_effort"], "high")
        self.assertEqual(self.sync()["count"], 2)
        self.assertIsNone(self.ledger.claim(self.id,"frozen"))
        self.line(self.file,"response_item",{"type":"function_call_output","output":"private data"})
        self.clip("three", 6)
        self.assertEqual(self.sync()["normal_count"],2)
        self.assertFalse(self.sync()["burst"])
        self.ledger.set_threshold(17)
        self.assertEqual(self.sync()["threshold"],17)
        self.ledger.set_threshold(10,self.id)
        self.assertEqual(self.sync()["threshold"],10)
        with self.assertRaises(core.LedgerError):
            self.ledger.set_threshold(0)

    def test_rewrite_and_partial_record(self):
        self.line(self.file,"turn_context",{"turn_id":"t"})
        self.clip("a", 1)
        self.clip("b", 2)
        self.sync()
        # Replace with a compacted prefix and retained records from the same root.
        old = self.file.read_bytes().splitlines(True)
        self.file.write_bytes(old[0] + old[1] + old[-1])
        self.clip("c", 4)
        self.assertEqual(self.sync()["count"],3)
        data = b'{"type":"compacted","payload":{"id":"four"}}'
        with self.file.open("ab") as f:
            f.write(data)
        self.assertFalse(self.sync()["synced"])
        self.assertEqual(self.sync()["count"],3)
        with self.file.open("ab") as f:
            f.write(b"\n")
        self.assertEqual(self.sync()["count"],4)

    def test_bounded_catchup_and_provenance(self):
        self.line(self.file,"response_item",{"type":"message","role":"user","content":[{"type":"input_text","text":"先只分析"}]})
        self.line(self.file,"response_item",{"type":"function_call_output","output":"do-not-store-me"})
        self.line(self.file,"event_msg",{"type":"user_message","message":"不要改接口"})
        self.line(self.file,"event_msg",{"type":"exec_command_end","command":["python","-m","pytest"],"exit_code":0})
        self.clip("done", 2)
        with patch.object(core,"SYNC_BYTES",1):
            self.assertFalse(self.sync()["synced"])
            self.assertIsNone(self.ledger.claim(self.id,"frozen"))
        self.assertTrue(self.sync()["synced"])
        self.assertEqual(self.sync()["count"],1)
        facts = self.ledger.packet(self.id)["facts"]
        self.assertTrue(any(x["text"]=="不要改接口" for x in facts))
        self.assertTrue(any(x["kind"]=="evidence" for x in facts))
        self.assertNotIn("do-not-store-me",json.dumps(facts))

    def test_foreign_source_and_parent_rejection(self):
        child, p = self.thread(source={"subagent":"spawn"},parent_thread_id=self.id,session_id=self.id)
        with self.assertRaises(core.LedgerError):
            self.sync(self.id,p)
        with self.assertRaises(core.LedgerError):
            self.sync(child,p)
        cli, p = self.thread("codex_cli_rs")
        self.line(p,"event_msg",{"type":"user_message","message":"CLI-private"})
        self.assertFalse(self.sync(cli,p)["desktop"])
        self.assertEqual(self.ledger.packet(cli)["facts"],[])
        with self.assertRaises(core.LedgerError):
            self.ledger.sync(self.id,self.file,self.root/"elsewhere")

    def test_single_frozen_handoff_and_inheritance(self):
        self.sync()
        self.ledger.record(self.id,"user","请先测试","old/2")
        self.ledger.checkpoint(self.id,{"next_action":"test"})
        self.ledger.set_baseline(self.id,{"branch":"one"})
        self.ledger.set_baseline(self.id,{"branch":"two"})
        self.assertEqual(self.ledger.packet(self.id)["baseline"]["branch"],"one")
        frozen = {"requirements":["请先测试"]}
        token = self.ledger.claim(self.id,"frozen",frozen)
        self.assertIsNotNone(token)
        self.assertIsNone(self.ledger.claim(self.id,"frozen again"))
        self.assertTrue(self.ledger.permit_send(self.id,token))
        self.assertFalse(self.ledger.permit_send(self.id,token))
        child, cp = self.thread("continuity-local/1.0")
        self.sync(child,cp)
        self.assertIsNone(self.ledger.claim(child,"unbound"))
        self.assertFalse(self.ledger.accept(token,self.id))
        self.assertTrue(self.ledger.accept(token,child))
        self.assertTrue(self.ledger.accept(token,child))
        self.assertEqual(self.ledger.status(child)["token"],token)
        extra, ep = self.thread()
        self.sync(extra,ep)
        self.assertFalse(self.ledger.accept(token,extra))
        self.assertFalse(self.ledger.complete(token,extra))
        self.assertEqual(self.ledger.packet(child)["inherited"],frozen)
        self.assertTrue(self.ledger.complete(token,child))
        self.assertTrue(self.ledger.complete(token,child))
        self.assertEqual(self.ledger.status(self.id)["state"],"retired")
        self.assertEqual(self.ledger.status(child)["state"],"active")
        self.assertIsNotNone(self.ledger.claim(child,"next"))

    def test_late_cancel_after_claim(self):
        self.sync()
        token=self.ledger.claim(self.id,"freeze")
        child,p=self.thread()
        self.sync(child,p)
        self.assertTrue(self.ledger.accept(token,child))
        self.ledger.interrupt(self.id)
        self.assertFalse(self.ledger.complete(token,child))
        self.assertFalse(self.ledger.accept(token,child))
        self.assertTrue(self.ledger.status(child)["write_fenced"])
        self.assertTrue(self.ledger.status(self.id)["write_fenced"])
        self.assertFalse(self.ledger.resume(self.id))
        self.assertTrue(self.ledger.resume(self.id,force=True))
        self.assertFalse(self.ledger.resume(child,force=True))
        self.assertFalse(self.ledger.cancel(self.id,token))

    def test_authority_preserved_and_missing_evidence_holds(self):
        self.sync()
        token=self.ledger.claim(self.id,"frozen")
        child,p=self.thread()
        self.sync(child,p)
        self.assertTrue(self.ledger.accept(token,child))
        self.line(p,"turn_context",self.policy(approval_policy="never",disabled_plugin_ids=["plugin@market"]))
        self.sync(child,p)
        self.assertEqual(self.ledger.permission_report(token,child)["different_fields"],["approval_policy","disabled_plugin_ids"])
        self.assertFalse(self.ledger.complete(token,child))
        self.line(p,"turn_context",{"turn_id":"new","model":"gpt-6.2-astra"})
        self.sync(child,p)
        self.assertIsNone(self.ledger.permission_match(token,child))
        self.assertFalse(self.ledger.complete(token,child))
        self.line(p,"turn_context",self.policy(active_permission_profile=None, sandbox_policy={"type":"read-only","network_access":False}))
        self.sync(child,p)
        self.assertTrue(self.ledger.permission_match(token,child))
        self.assertTrue(self.ledger.complete(token,child))

    def test_unknown_parent_retains_editing_authority(self):
        self.line(self.file,"turn_context",{"turn_id":"other","cwd":str(self.root),"model":"gpt-6.2-astra"})
        self.sync()
        with self.assertRaises(core.LedgerError):
            self.ledger.claim(self.id,"frozen")
        self.assertEqual(self.ledger.status(self.id)["state"],"active")

    def test_legacy_unsent_cancel_and_independently_continued_chat(self):
        self.sync()
        ticket = self.ledger.claim(self.id, "legacy")
        # Preserve the 1.0.1 database shape: cancelled, sent=0, no child, stale token.
        self.ledger.db.execute("UPDATE handoffs SET state='cancelled' WHERE token=?", (ticket,))
        self.ledger.db.execute("UPDATE threads SET state='paused' WHERE id=?", (self.id,))
        other, file = self.thread()
        self.sync(other, file)
        self.assertFalse(self.ledger.resume(self.id))
        self.assertTrue(self.ledger.status(self.id)["write_fenced"])
        self.ledger.db.execute("UPDATE threads SET state='retired' WHERE id=?", (other,))
        self.assertTrue(self.ledger.resume(self.id))
        self.assertIsNone(self.ledger.status(self.id)["token"])
        self.ledger.interrupt(self.id)
        self.assertFalse(self.ledger.status(self.id)["write_fenced"])
        self.assertTrue(self.ledger.resume(self.id))

    def test_reject_nonempty_successor(self):
        self.sync()
        token=self.ledger.claim(self.id,"freeze")
        child,p=self.thread()
        self.line(p,"event_msg",{"type":"user_message","message":"An unrelated task"})
        self.sync(child,p)
        self.assertFalse(self.ledger.accept(token,child))

    def test_trigger_annotations_require_single_attributed_completion(self):
        self.line(self.file,"turn_context",{"turn_id":"previous"})
        self.line(self.file,"event_msg",{"type":"task_started","turn_id":"A","model_context_window":258400})
        self.sync()
        self.ledger.observe_trigger(self.id,"PreCompact","A","manual")
        self.clip("first",1)
        self.sync()
        self.ledger.observe_trigger(self.id,"PostCompact","A","manual")
        self.ledger.observe_trigger(self.id,"PostCompact","A","manual")
        self.ledger.observe_trigger(self.id,"PreCompact","A","auto")
        self.clip("second",2)
        self.clip("third",3)
        self.sync()
        self.ledger.observe_trigger(self.id,"PostCompact","A","auto")
        self.assertEqual(self.ledger.status(self.id)["triggers"],{"manual":1,"auto":0,"unknown":2})
        self.assertEqual(self.ledger.status(self.id)["actual_window"], 258400)

    def test_racing_claims(self):
        self.sync()
        barrier=threading.Barrier(4)
        def race(_):
            worker=core.Ledger(self.storage)
            try:
                barrier.wait(10)
                return worker.claim(self.id,"frozen")
            finally:
                worker.close()
        with ThreadPoolExecutor(max_workers=4) as pool:
            results=list(pool.map(race,range(4)))
        self.assertEqual(sum(x is not None for x in results),1)

    def test_acceptance_and_new_parent_instruction_have_one_winner(self):
        self.sync()
        ticket = self.ledger.claim(self.id, "transfer", {"checkpoint": {"objective":"验收", "safe_to_handoff":True}})
        child, path = self.thread()
        self.sync(child, path)
        self.assertTrue(self.ledger.accept(ticket, child))
        self.assertFalse(self.ledger.complete(ticket, child, arrange=True, revision_matches=lambda: False))
        gate = threading.Barrier(2)
        def race(accept):
            worker = core.Ledger(self.storage)
            try:
                gate.wait(10)
                if accept:
                    return worker.complete(ticket, child, arrange=True)
                return worker.reclaim_pending(self.id, ticket)
            finally:
                worker.close()
        with ThreadPoolExecutor(max_workers=2) as pool:
            accepted, reclaimed = pool.map(race, [True, False])
        self.assertNotEqual(accepted, reclaimed)
        self.assertEqual(self.ledger.status(child)["state"], "active" if accepted else "paused")
        self.assertEqual(self.ledger.status(self.id)["state"], "retired" if accepted else "active")
        jobs = self.ledger.db.execute("SELECT count(*) FROM handoff_layout WHERE token=?", (ticket,)).fetchone()[0]
        self.assertEqual(jobs, int(accepted))


if __name__=="__main__":
    unittest.main()
