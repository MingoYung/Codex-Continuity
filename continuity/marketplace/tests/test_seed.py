import os
import json
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "plugins/continuity/scripts"
sys.path.insert(0, str(SCRIPTS))
import desktop_seed as seed


class SeedTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.cwd = self.directory / "工程 with space"
        self.cwd.mkdir()
        self.settings = patch.dict(os.environ, {"CODEX_HOME": str(self.directory)})
        self.settings.start()
        self.addCleanup(self.settings.stop)
        self.parent = str(uuid.uuid4())
        self.token = uuid.uuid4().hex
        logs = self.directory / "sessions/2026/11/22"
        logs.mkdir(parents=True)
        self.file = logs / f"rollout-2026-11-22T12-00-00-{self.parent}.jsonl"
        self.meta = {"id": self.parent, "cwd": str(self.cwd), "source":"vscode",
                     "originator":"Codex Desktop", "model_provider":"openai",
                     "runtime_workspace_roots": [str(self.cwd)]}
        self.turn = {"cwd": str(self.cwd), "approval_policy":"on-request",
                     "active_permission_profile":{"id":":read-only"},
                     "approvals_reviewer":"user","model":"gpt-6.2-sol",
                     "sandbox_policy":{"type":"read-only","network_access":False},
                     "effort":"high"}
        self.write()
    def write(self):
        events = [{"type":"session_meta","payload":self.meta}, {"type":"turn_context","payload":self.turn}]
        self.file.write_text("".join(json.dumps(e)+"\n" for e in events),encoding="utf-8")
    def invoke(self, expected_effort=None):
        return seed.seed(cwd=self.cwd, prompt="来自隔离测试的接手说明",
                         token=self.token, model=self.turn["model"],data_dir=self.directory,
                         parent_id=self.parent, transcript_path=self.file, expected_effort=expected_effort)

    def test_persistent_preflight_checks_source_and_saved_child(self):
        with patch.object(seed, "_source",return_value=(self.meta,self.turn)), patch.object(seed, "_provision") as create:
            self.assertEqual(self.invoke("persistent")["mode"],"unavailable")
            create.assert_not_called()
            self.token = uuid.uuid4().hex
            self.turn.update(model="gpt-6.3-astra",effort="persistent")
            create.return_value = str(uuid.uuid4())
            with patch.object(seed,"AppServer"), patch.object(seed,"_placement",return_value={
                    "projectId":None,"model":self.turn["model"],"reasoningEffort":"medium"}):
                result = self.invoke("persistent")
                self.assertEqual(result["mode"],"unavailable")
                self.assertIn("持续模式", result["reason"])

    def test_real_idle_recipient_is_durable_and_reused(self):
        # The real parent must also exist in the desktop project registry.
        with seed.AppServer(seed._desktop_binary()) as writer:
            parent=writer.call("thread/start", {"cwd":str(self.cwd),"permissions":":read-only"})
            self.parent=self.meta["id"]=parent["thread"]["id"]
            writer.call("thread/inject_items", {"threadId":self.parent,"items":[{"type":"message","role":"assistant",
                        "content":[{"type":"output_text","text":"isolated test parent"}]}]})
        with patch.object(seed, "_source",return_value=(self.meta,self.turn)):
            result=self.invoke()
            self.assertEqual(result["mode"], "existing", str(result))
            self.assertEqual(self.invoke(), result)
        with seed.AppServer(seed._desktop_binary()) as reader:
            t=reader.call("thread/read", {"threadId":result["thread_id"],"includeTurns":False})["thread"]
            self.assertEqual(Path(t["cwd"]), self.cwd)
            self.assertNotEqual(t["id"],self.parent)
        recipient=next(self.directory.glob("sessions/*/*/*/rollout-*-"+t["id"]+".jsonl"))
        lines=[json.loads(x) for x in recipient.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(lines[0]["payload"]["originator"],"continuity-local")
        self.assertFalse(any(row.get("payload",{}).get("type")=="task_started" for row in lines))

    def test_missing_workspace_never_materializes_a_replacement(self):
        self.cwd = self.directory / "已移走的工作目录"
        with patch.object(seed, "_provision") as start:
            result = self.invoke()
        self.assertEqual(result["mode"], "unavailable")
        self.assertFalse(self.cwd.exists())
        start.assert_not_called()

    def test_saved_project_hint_cannot_override_actual_assignment(self):
        with patch.object(seed, "AppServer") as app:
            client = app.return_value.__enter__.return_value
            client.call.return_value = {"thread":{"id":self.parent,"projectId":"actual","cwd":str(self.cwd)}}
            with self.assertRaisesRegex(ValueError,"项目"):
                seed._provision("fixture",self.cwd,self.turn["model"],self.meta,self.turn,"ticket","other")
            client.call.assert_called_once_with("thread/read",{"threadId":self.parent,"includeTurns":False})
    def test_unverifiable_profile_preserves_parent_and_offers_no_manual_draft(self):
        del self.turn["active_permission_profile"]
        self.write()
        r=self.invoke()
        self.assertEqual(r["mode"],"unavailable")
        self.assertNotIn("url", r)
        self.assertIn("权限",r["reason"])

    def test_segmented_rollout_uses_desktop_active_segment(self):
        original = self.file
        previous = self.turn["effort"]
        self.file = original.with_name(original.stem + "_" + str(uuid.uuid4()) + ".jsonl")
        self.turn["effort"] = "low"
        self.write()
        with patch.object(seed, "active_rollout", return_value=str(self.file)) as reader:
            meta, turn = seed._source(self.file, self.parent, self.cwd, self.turn["model"])
            self.assertEqual(meta["id"], self.parent)
            self.assertNotEqual(turn["effort"], previous)
            with self.assertRaisesRegex(ValueError, "位置不一致"):
                seed._source(original, self.parent, self.cwd, self.turn["model"])
            self.assertTrue(reader.called)
        with patch.object(seed, "active_rollout", return_value=str(self.cwd/"elsewhere.jsonl")):
            with self.assertRaisesRegex(ValueError, "无法核实"):
                seed._source(self.file, self.parent, self.cwd, self.turn["model"])
