import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import uuid
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "plugins/continuity/scripts"
sys.path.insert(0, str(SCRIPTS))
import continuity as c


class Hooks(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        profile = patch.dict(os.environ, {"CODEX_HOME": str(self.root)})
        profile.start()
        self.addCleanup(profile.stop)
        self.repo = self.root / "测试 目录"
        self.repo.mkdir()
        self.data = self.root / "data"
        self.sid = self.thread()
        self.event("UserPromptSubmit", prompt="继续本轮的工程任务")

    def thread(self, origin="Codex Desktop", cwd=None, opening=None, **extra):
        sid = str(uuid.uuid4())
        self.line(sid, "session_meta", {"id":sid,"cwd":str(cwd or self.repo),"source":"vscode","originator":origin,
                                        "runtime_workspace_roots":[str(cwd or self.repo)],**extra})
        if opening is not False:
            self.line(sid, "turn_context", self.turn(sid, **(opening or {})))
        return sid

    def turn(self, sid, **overrides):
        return {"turn_id":"t","model":"gpt-6.2-astra","cwd":str(self.repo),
                "approval_policy":"never","sandbox_policy":{"type":"read-only"},
                "permission_profile":{"type":"managed","file_system":{"type":"restricted","entries":[
                    {"path":{"type":"special","value":{"kind":"root"}},"access":"read"}]},"network":"restricted"},
                "active_permission_profile":{"id":":read-only"},"approvals_reviewer":"user","disabled_plugin_ids":[],
                **overrides}

    def line(self, sid, typ, payload):
        with (self.root/(sid+".jsonl")).open("a",encoding="utf8",newline="\n") as f:
            print(json.dumps({"type":typ,"payload":payload,"timestamp":"2026-11-22T13:00:00Z"}),file=f)

    def event(self, event, sid=None, **extras):
        sid = sid or self.sid
        data = dict(session_id=sid, transcript_path=str(self.root/(sid+".jsonl")), cwd=str(self.repo),
                    turn_id="t", model="gpt-6.2-astra", permission_mode="default", hook_event_name=event)
        data.update(extras)
        # Each event is an independent process in the desktop application.
        command = [sys.executable,"-B","-I","-X","utf8",str(SCRIPTS/"continuity.py"),"--data",str(self.data),"hook"]
        p = subprocess.run(command,input=json.dumps(data),text=True,encoding="utf8",capture_output=True)
        self.assertEqual(p.returncode,0,p.stderr)
        return json.loads(p.stdout)

    def command(self, *args, sid=None, expect=0, **opts):
        sid = sid or self.sid
        argv = [sys.executable,"-B","-I","-X","utf8",str(SCRIPTS/"continuity.py"),"--data",str(self.data),
                "--session",sid,"--turn","t",*args]
        result = subprocess.run(argv, cwd=self.repo, text=True, encoding="utf8", capture_output=True, **opts)
        self.assertEqual(result.returncode,expect,result.stderr)
        return json.loads(result.stdout) if expect == 0 else result.stderr

    def threshold(self):
        self.command("threshold","1")
        self.event("PreCompact",trigger="auto")
        self.line(self.sid, "compacted", {"compaction_response_id":"cmp-1"})
        self.event("PostCompact",trigger="auto")

    def note(self, *extra):
        self.command("checkpoint","--phase","active","--objective","修复界面回连",
                     "--unresolved","通过断线测试","--next-action","运行测试","--verification","尚未验收","--safe",*extra)

    def send(self):
        self.threshold()
        self.note()
        return self.prepare()

    def prepare(self, opening=None):
        # Only desktop creation is simulated here. The live runtime suite
        # exercises the real server, project assignment and filesystem.
        child = self.thread(origin="continuity-local", opening=opening)
        def prepare_target(**params):
            self.assertEqual(params["cwd"], str(self.repo))
            return {"mode":"existing", "thread_id":child, "prompt":params["prompt"], "project_id":None}
        args = c.parser().parse_args(["--session",self.sid,"--turn","t","dispatch","--local"])
        with patch("desktop_seed.seed",side_effect=prepare_target):
            return c.run_command(args, self.data)

    def persistent(self, opening):
        self.threshold()
        settings = {"settings":{"reasoning_effort":"persistent"}}
        self.line(self.sid, "turn_context", self.turn(self.sid, collaboration_mode=settings))
        self.note("--constraints", "今天 18 点前停止")
        route = self.prepare(opening)
        self.assertEqual(route["source_effort"], "persistent")
        return route

    def test_persistent_opening_receipt_survives_later_model_changes(self):
        route = self.persistent({"effort":"persistent"})
        child = route["thread_id"]
        send = {"threadId":child,"message":route["prompt"]}
        tool = "mcp__codex_app__send_message_to_thread"
        for override in ({"thinking":"high"}, {"model":"gpt-other"}):
            result = self.event("PreToolUse",tool_name=tool,tool_input={**send, **override})
            self.assertEqual(result["hookSpecificOutput"]["permissionDecision"],"deny")
        self.assertEqual(self.event("PreToolUse",tool_name=tool,tool_input=send),{})
        receipt = self.event("UserPromptSubmit",child,prompt=route["prompt"])
        text = receipt["hookSpecificOutput"]["additionalContext"]
        self.assertIn("已核实首轮为持续模式", text)
        self.assertIn("今天 18 点前停止", text)
        report = self.command("status",sid=child)
        self.assertEqual(report["opening_mode"]["state"], "verified")
        self.assertEqual(self.command("status")["accepted_at"], report["accepted_at"])
        self.assertTrue(report["accepted_at"])
        self.line(child, "turn_context",self.turn(child,turn_id="later",effort="medium"))
        self.event("UserPromptSubmit",child,prompt="继续",turn_id="later")
        later = self.command("status",sid=child)
        self.assertEqual(later["reasoning_effort"],"medium")
        self.assertEqual(later["opening_mode"],report["opening_mode"])

    def test_silent_downgrade_returns_authority_to_parent(self):
        route = self.persistent({"effort":"persistent","turn_id":"auto-compact-0"})
        child = route["thread_id"]
        self.line(child,"event_msg",{"type":"task_started","turn_id":"t"})
        self.line(child,"turn_context",self.turn(child,effort="high"))
        msg = self.event("UserPromptSubmit", child, prompt=route["prompt"])
        self.assertEqual(msg["decision"], "block")
        self.assertIn("原聊天继续负责",msg["reason"])
        self.assertEqual(self.command("status")["state"],"active")
        self.assertEqual(self.event("PreToolUse",tool_name="apply_patch"),{})
        self.assertEqual(self.command("status",sid=child)["state"],"paused")
        self.assertEqual(self.event("PreToolUse",child,tool_name="apply_patch")["hookSpecificOutput"]["permissionDecision"],"deny")
        self.command("ack","--token",route["token"],sid=child,expect=1)

    def test_no_silent_opt_in(self):
        self.threshold()
        self.note()
        route = self.prepare({"effort":"persistent"})
        msg = self.event("UserPromptSubmit",route["thread_id"],prompt=route["prompt"])
        self.assertEqual(msg["decision"],"block")
        self.assertEqual(self.command("status")["state"],"active")

    def test_late_opening_model_mismatch_declines_on_inspect(self):
        route = self.persistent(False)
        child = route["thread_id"]
        msg = self.event("UserPromptSubmit",child,prompt=route["prompt"])
        self.assertIn("inspect",msg["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(self.command("status")["opening_mode"]["state"],"pending")
        self.line(child,"turn_context",self.turn(child,effort="persistent",model="different"))
        receipt = self.command("inspect","--token",route["token"],sid=child)
        self.assertEqual(receipt["state"], "declined")
        self.assertEqual(self.command("status")["state"],"active")

    def test_preparation_context_alone_cannot_confirm_a_task_or_strand_the_parent(self):
        route = self.persistent({"turn_id":"auto-compact-0","effort":"persistent"})
        child = route["thread_id"]
        self.event("UserPromptSubmit",child,prompt=route["prompt"])
        inspected = self.command("inspect","--token",route["token"],sid=child)
        self.assertEqual(inspected["opening_mode"]["state"],"pending")
        self.assertIsNone(inspected["next_command"])
        self.assertIn("已撤回交接", self.event("Stop",child)["systemMessage"])
        self.assertEqual(self.command("status")["state"],"active")
        self.assertEqual(self.command("status",sid=child)["state"],"paused")

    def test_roundtrip_once_and_child_receipt(self):
        route = self.send()
        sid2 = route["thread_id"]
        prompt = route["prompt"]
        alternate = {"tool_name":"mcp__codex_app__create_thread",
                     "tool_input":{"prompt":prompt,"target":{"type":"projectless","directoryName":"new"}}}
        self.assertEqual(self.event("PreToolUse",**alternate)["hookSpecificOutput"]["permissionDecision"],"deny")
        tool = {"tool_name":"mcp__codex_app__send_message_to_thread","tool_input":{"threadId":sid2,"prompt":prompt}}
        self.assertEqual(self.event("PreToolUse",**tool),{})
        self.assertEqual(self.event("PreToolUse",**tool)["hookSpecificOutput"]["permissionDecision"],"deny")
        self.assertEqual(self.event("PreToolUse",tool_name="apply_patch",tool_input={})["hookSpecificOutput"]["permissionDecision"],"deny")
        # The first prompt can arrive before the new turn's effective policy.
        event = self.event("UserPromptSubmit",sid2,prompt=prompt,turn_id="next")
        self.assertIn("inspect",event["hookSpecificOutput"]["additionalContext"])
        ticket = route["token"]
        self.line(sid2,"turn_context",self.turn(sid2,turn_id="next"))
        self.command("ack","--token",ticket,sid=sid2,expect=1)
        inspect = c.cli(self.data,sid2,"","inspect","--token",ticket)
        self.assertEqual(self.event("PreToolUse",sid2,tool_name="Bash",tool_input={"command":inspect}),{})
        self.assertIn("修复界面回连",self.command("inspect","--token",ticket,sid=sid2)["packet"])
        self.assertEqual(self.command("ack","--token",ticket,sid=sid2)["state"],"active")
        self.assertEqual(self.command("status")["state"],"retired")
        self.assertEqual(self.command("status",sid=sid2)["count"],0)
        self.assertEqual(len(self.command("stats",sid=sid2)["lineage"]),2)

    def test_receipt_transfers_duties_without_waiting_for_a_second_command(self):
        self.threshold()
        self.note("--responsibilities", "维护导出工具", "--unresolved", "验证导出", "--constraints", "禁止发布")
        route = self.prepare()
        child = route["thread_id"]
        receipt = self.event("UserPromptSubmit", child, prompt=route["prompt"])
        message = receipt["hookSpecificOutput"]["additionalContext"]
        for item in ("工程已接手", "维护导出工具", "通过断线测试", "验证导出", "禁止发布", "运行测试"):
            self.assertIn(item, message)
        # The test profile has no real desktop rows. Prove a failed sidebar
        # operation is visible and cannot strand or duplicate the new worker.
        self.assertEqual(self.command("status")["handoff_state"], "received_layout_pending")
        self.assertEqual(self.command("status", sid=child)["state"], "active")
        self.assertEqual(self.event("PreToolUse", child, tool_name="apply_patch"), {})
        denied = self.event("PreToolUse", tool_name="apply_patch")
        self.assertEqual(denied["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(self.event("UserPromptSubmit", child, prompt=route["prompt"])["decision"], "block")
        self.assertIn("尚未完整核实", self.event("Stop", child)["systemMessage"])
        self.assertEqual(self.event("Stop", child), {})
        self.command("checkpoint", "--phase", "active", "--objective", "继续验收", sid=child)
        ledger = c.Ledger(self.data)
        try:
            packet = ledger.packet(child)
            self.assertIn("维护导出工具", packet["checkpoint"]["responsibilities"])
            self.assertNotIn("safe_to_handoff", packet["checkpoint"])
            self.assertEqual(ledger.db.execute("SELECT attempts FROM handoff_layout").fetchone()[0], 3)
        finally:
            ledger.close()

    def test_receipt_without_prompt_hook_runs_same_checks(self):
        route = self.send()
        child = route["thread_id"]
        self.event("SessionStart", child, source="startup")
        with patch("ledger.find_transcript", return_value=self.root/(child+".jsonl")), \
                patch.dict(os.environ, {"CODEX_THREAD_ID":child}), patch("continuity.os.getcwd", return_value=str(self.repo)):
            args = c.parser().parse_args(["receive", "--token", route["token"]])
            received = c.run_command(args, self.data)
        self.assertEqual(received["state"], "active")
        self.assertIn("修复界面回连", received["packet"])
        self.assertEqual(self.command("status")["state"], "retired")

    def test_new_parent_request_revokes_only_unconfirmed_ownership(self):
        route = self.send()
        child = route["thread_id"]
        self.event("UserPromptSubmit", child, prompt=route["prompt"], turn_id="next")
        self.line(child, "turn_context", self.turn(child, turn_id="next"))
        self.command("inspect", "--token", route["token"], sid=child)
        rescue = self.event("Stop", child)
        self.assertEqual(rescue["decision"], "block")
        self.assertEqual(self.event("Stop", child, stop_hook_active=True), {})
        update = self.event("UserPromptSubmit", prompt="只验收已有结果，暂停实施")
        self.assertIn("原聊天继续负责", update["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(self.command("status")["state"], "active")
        self.assertEqual(self.command("status", sid=child)["state"], "paused")
        self.command("ack", "--token", route["token"], sid=child, expect=1)
        self.assertEqual(self.event("PreToolUse", tool_name="apply_patch"), {})
        self.assertEqual(self.event("PreToolUse", child, tool_name="apply_patch")["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_permission_mismatch_prevents_automatic_acceptance_and_layout(self):
        route = self.send()
        child = route["thread_id"]
        self.line(child,"turn_context",self.turn(child,disabled_plugin_ids=["different"]))
        msg = self.event("UserPromptSubmit",child,prompt=route["prompt"])
        self.assertIn("inspect",msg["hookSpecificOutput"]["additionalContext"])
        self.assertEqual(self.command("status")["handoff_state"], "claimed")
        self.assertNotIn("sidebar", self.command("status",sid=child))
        self.assertEqual(self.event("Stop",child), {})

    def test_program_and_output_paths_survive_receipt_and_next_checkpoint(self):
        run_dir = self.repo / "运行 区"
        output = run_dir / "交付"
        output.mkdir(parents=True)
        entry = run_dir / "执行.py"
        entry.write_text("pass", encoding="utf-8")
        self.threshold()
        self.note("--workdir",run_dir.name,"--entry-file",entry.name,"--output-dir",output.name)
        self.note()
        route = self.prepare()
        expected = {"workdir":str(run_dir), "entry_files":[str(entry)], "output_dirs":[str(output)]}
        self.assertEqual(route["locations"], expected)
        child = route["thread_id"]
        message = self.event("UserPromptSubmit",child,prompt=route["prompt"])["hookSpecificOutput"]["additionalContext"]
        self.assertIn("执行.py", message)
        self.command("checkpoint","--phase","active","--objective","验收结果",sid=child)
        ledger = c.Ledger(self.data)
        try:
            packet = ledger.packet(child)
            self.assertEqual(packet["checkpoint"]["locations"], expected)
            self.assertIn("交付", c.compact_context(**packet))
        finally:
            ledger.close()

    def test_missing_entry_does_not_start_a_fresh_workspace(self):
        self.threshold()
        self.note("--entry-file", "原路径/工具.exe")
        self.assertEqual(self.prepare()["mode"], "continue")
        self.assertFalse((self.repo/"原路径").exists())
        self.assertEqual(self.command("status")["state"],"active")

    def test_only_prepared_target_can_decline_wrong_directory(self):
        route = self.send()
        target = route["thread_id"]
        send = {"threadId":target,"prompt":route["prompt"]}
        self.assertEqual(self.event("PreToolUse",tool_name="mcp__codex_app__send_message_to_thread",tool_input=send),{})
        self.event("UserPromptSubmit",self.thread(),prompt=route["prompt"],cwd=str(self.root))
        self.assertEqual(self.command("status")["state"], "dispatching")
        failure = self.event("UserPromptSubmit",target,prompt=route["prompt"],cwd=str(self.root))
        self.assertEqual(failure["decision"], "block")
        self.assertEqual(self.command("status")["state"], "active")
        self.assertEqual(self.event("PreToolUse",tool_name="apply_patch"),{})
        self.assertIn("原聊天继续负责",self.event("Stop")["systemMessage"])
        self.assertEqual(self.event("UserPromptSubmit",target,prompt=route["prompt"])["decision"],"block")

    def test_same_name_replacement_folder_cannot_take_over(self):
        output = self.repo/"成果"
        output.mkdir()
        self.threshold()
        self.note("--output-dir", output.name)
        route = self.prepare()
        output.rename(self.repo/"原始成果")
        output.mkdir()
        refused = self.event("UserPromptSubmit",route["thread_id"],prompt=route["prompt"])
        self.assertEqual(refused["decision"],"block")
        self.assertEqual(self.command("status")["state"],"active")

    def test_stop_does_not_request_an_extra_turn(self):
        self.threshold()
        self.assertEqual(self.event("Stop"),{})
        self.assertEqual(self.event("Stop",stop_hook_active=True),{})
        self.command("checkpoint","--phase","complete","--objective","已交付")
        self.assertEqual(self.event("Stop"),{})
        self.command("dispatch","--local",expect=1)

    def test_sender_finishes_after_claim_before_ack(self):
        route = self.send()
        child, token = route["thread_id"], route["token"]
        self.assertEqual(self.event("PreToolUse",tool_name="mcp__codex_app__send_message_to_thread",
                                    tool_input={"threadId":child,"message":route["prompt"]}), {})
        # A real workspace update forces the explicit inspect -> ack path.
        (self.repo/"外部变化.txt").write_text("fixture",encoding="utf8")
        receipt = self.event("UserPromptSubmit",child,prompt=route["prompt"])
        self.assertIn("inspect",receipt["hookSpecificOutput"]["additionalContext"])
        inspection = self.command("inspect","--token",token,sid=child)
        self.assertTrue(inspection["since_dispatch"]["changed"])
        self.assertEqual(self.command("status")["state"],"claimed")
        self.assertEqual(self.event("Stop"),{})
        self.assertEqual(self.event("Stop",stop_hook_active=True),{})
        self.assertEqual(self.event("PreToolUse",tool_name="apply_patch")["hookSpecificOutput"]["permissionDecision"],"deny")
        self.assertEqual(self.event("PreToolUse",child,tool_name="apply_patch")["hookSpecificOutput"]["permissionDecision"],"deny")
        self.command("ack","--token",token,"--reviewed-workspace-change",sid=child)
        self.assertEqual(self.command("status")["state"],"retired")
        self.assertEqual(self.event("Stop"),{})
        self.assertEqual(self.event("SessionStart",source="resume"),{})
        self.assertEqual(self.event("PreToolUse",child,tool_name="apply_patch"),{})
        marks = c.HookEvents(self.data)
        try:
            self.assertIsNone(marks.db.execute("SELECT 1 FROM once_only WHERE action='waiting-for-receipt' AND id=?",
                                              (token,)).fetchone())
        finally:
            marks.db.close()

    def test_resumed_successor_does_not_get_a_second_introduction(self):
        route = self.send()
        child = route["thread_id"]
        self.event("UserPromptSubmit",child,prompt=route["prompt"])
        self.assertEqual(self.event("SessionStart", child, source="resume"),{})
        self.assertEqual(self.event("UserPromptSubmit",child,prompt="继续验收",turn_id="second"),{})
        self.assertEqual(self.event("UserPromptSubmit",child,prompt="说明结果",turn_id="third"),{})
        ordinary = self.thread()
        self.assertIn("本地工程交接记录已启用",
                      self.event("UserPromptSubmit",ordinary,prompt="首次使用")["hookSpecificOutput"]["additionalContext"])

    def test_prior_failed_preparation_is_not_announced_after_success(self):
        self.threshold()
        self.note()
        args = c.parser().parse_args(["--session",self.sid,"--turn","t","dispatch","--local"])
        with patch("desktop_seed.seed", side_effect=OSError("旧准备失败")):
            self.assertEqual(c.run_command(args,self.data)["mode"],"continue")
        self.note("--responsibilities","继续新任务")
        route = self.prepare()
        self.event("UserPromptSubmit",route["thread_id"],prompt=route["prompt"])
        self.assertEqual(self.command("status")["state"],"retired")
        self.assertEqual(self.event("Stop"),{})

    def test_claim_arriving_during_sender_stop_supersedes_delivery_warning(self):
        route = self.send()
        child = route["thread_id"]
        self.assertEqual(self.event("PreToolUse", tool_name="mcp__codex_app__send_message_to_thread",
                                    tool_input={"threadId":child, "message":route["prompt"]}), {})
        original = c.HookEvents.once
        def interleave(marks, action, token):
            changed = original(marks, action, token)
            if action == "waiting-for-receipt":
                self.event("UserPromptSubmit", child, prompt=route["prompt"], turn_id="next")
            return changed
        with patch.object(c.HookEvents,"once",interleave):
            result = c.handle({"hook_event_name":"Stop","session_id":self.sid,"turn_id":"t",
                               "transcript_path":str(self.root/(self.sid+".jsonl")),"cwd":str(self.repo)}, self.data)
        self.assertEqual(self.command("status")["state"],"claimed")
        self.assertEqual(result,{})

    def test_ack_arriving_during_receiver_stop_supersedes_check(self):
        route = self.send()
        child = route["thread_id"]
        self.event("UserPromptSubmit", child, prompt=route["prompt"], turn_id="next")
        self.line(child, "turn_context", self.turn(child, turn_id="next"))
        self.command("inspect","--token",route["token"],sid=child)
        original = c.HookEvents.once
        def interleave(marks, action, token):
            changed = original(marks, action, token)
            if action == "receipt-check":
                self.command("ack","--token",token,sid=child)
            return changed
        with patch.object(c.HookEvents,"once",interleave):
            result = c.handle({"hook_event_name":"Stop","session_id":child,"turn_id":"next",
                               "transcript_path":str(self.root/(child+".jsonl")),"cwd":str(self.repo)}, self.data)
        self.assertEqual(self.command("status")["state"],"retired")
        self.assertEqual(result,{})

    def test_in_progress_sidebar_does_not_raise_a_persistent_warning(self):
        route = self.send()
        child = route["thread_id"]
        self.event("UserPromptSubmit",child,prompt=route["prompt"])
        ledger = c.Ledger(self.data)
        self.addCleanup(ledger.close)
        ledger.db.execute("UPDATE handoff_layout SET lease_until=4102444800 WHERE token=?", (route["token"],))
        self.assertEqual(self.event("Stop",child),{})
        ledger.db.execute("UPDATE handoff_layout SET lease_until=0,result=? WHERE token=?",
                          (json.dumps({"state":"complete"}),route["token"]))
        self.assertEqual(self.event("Stop",child),{})
        self.assertEqual(self.command("status",sid=child)["handoff_state"],"complete")

    def test_newer_preparation_supersedes_old_queued_notice(self):
        marks = c.HookEvents(self.data)
        self.addCleanup(marks.db.close)
        first = marks.prepare(self.sid,["old"])
        second = marks.prepare(self.sid,["latest"])
        marks.notify_failure(first,"迟到的旧失败")
        self.assertFalse(marks.take_notice(self.sid))
        marks.notify_failure(second,"本次确实失败")
        self.assertEqual(marks.take_notice(self.sid),"本次确实失败")
        self.assertFalse(marks.take_notice(self.sid))

    def test_long_review_once_per_completed_compaction_from_twelve(self):
        # Backfill ten persisted completions in distinct turns, as for an existing chat.
        for index in range(1, 11):
            self.line(self.sid, "turn_context", self.turn(self.sid, turn_id=f"compact-{index}"))
            self.line(self.sid, "compacted", {"compaction_response_id": f"cmp-{index}"})

        for index in (11, 12, 13):
            turn_id = f"compact-{index}"
            self.line(self.sid, "turn_context", self.turn(self.sid, turn_id=turn_id))
            self.event("PreCompact", turn_id=turn_id, trigger="manual")
            self.line(self.sid, "compacted", {"compaction_response_id": f"cmp-{index}"})
            self.event("PostCompact", turn_id=turn_id, trigger="manual")
            compact = self.event("SessionStart", turn_id=turn_id, source="compact")
            message = compact["hookSpecificOutput"]["additionalContext"]
            self.assertIn("压缩前的历史资料", message)
            self.assertEqual("--safe" in message, index >= 12, f"compaction {index}")
            self.assertEqual(self.command("status")["normal_count"], index)

            # Each callback starts a fresh plugin process. Duplicate completions and
            # resumes must not append another handoff review for the same count.
            self.event("PostCompact", turn_id=turn_id, trigger="manual")
            duplicate = self.event("SessionStart", turn_id=turn_id, source="compact")
            self.assertNotIn("--safe", json.dumps(duplicate))
            self.assertEqual(self.event("SessionStart", turn_id=turn_id, source="resume"), {})

            for reply in range(2):
                chat_turn = f"question-{index}-{reply}"
                self.line(self.sid, "turn_context", self.turn(self.sid, turn_id=chat_turn))
                self.assertEqual(self.event("UserPromptSubmit", turn_id=chat_turn, prompt="继续讨论"), {})
                self.assertEqual(self.event("Stop", turn_id=chat_turn), {})
            self.assertEqual(self.command("status")["normal_count"], index)

    def test_same_turn_can_finish_two_effective_compactions(self):
        self.threshold()
        first = self.event("SessionStart", source="compact")
        self.assertIn("--safe", first["hookSpecificOutput"]["additionalContext"])

        self.line(self.sid, "response_item", {"type":"function_call_output","output":"测试已通过"})
        self.event("PreCompact", trigger="auto")
        self.line(self.sid, "compacted", {"compaction_response_id":"cmp-2"})
        self.event("PostCompact", trigger="auto")
        second = self.event("SessionStart", source="compact")
        self.assertIn("--safe", second["hookSpecificOutput"]["additionalContext"])

        self.event("PreCompact", trigger="auto")
        self.line(self.sid, "compacted", {"compaction_response_id":"cmp-3"})
        self.event("PostCompact", trigger="auto")
        repeated = self.event("SessionStart", source="compact")
        self.assertNotIn("--safe", json.dumps(repeated))
        self.assertEqual(self.command("status")["normal_count"], 2)

    def test_stale_turn_and_unresolved_run(self):
        self.threshold()
        self.note("--running","测试仍在写日志")
        self.command("dispatch","--local",expect=1)
        self.note()
        self.line(self.sid,"turn_context",{"turn_id":"new","model":"gpt-6.2-sol"})
        self.command("dispatch","--local",expect=1)

    def test_new_user_message_revokes_unsent_handoff_without_a_write_fence(self):
        route = self.send()
        self.event("UserPromptSubmit",prompt="先停，接口改为兼容旧版本")
        self.assertEqual(self.command("status")["state"],"active")
        self.assertEqual(self.event("UserPromptSubmit",self.thread(),prompt=route["prompt"])["decision"],"block")
        self.assertEqual(self.event("PreToolUse",tool_name="apply_patch",tool_input={}), {})

    def test_sendless_stop_recovers_but_uncertain_delivery_stays_fenced(self):
        route = self.send()
        tool = {"tool_name":"mcp__codex_app__send_message_to_thread","tool_input":{"prompt":route["prompt"],
                "threadId":route["thread_id"]}}
        self.assertIn("发送前", self.event("Stop")["systemMessage"])
        self.assertEqual(self.command("status")["state"], "active")
        self.assertEqual(self.event("PreToolUse", **tool)["hookSpecificOutput"]["permissionDecision"], "deny")
        self.event("Interrupt")
        self.event("UserPromptSubmit", prompt="继续新一轮验收")
        self.note()
        route = self.prepare()
        tool["tool_input"]["threadId"] = route["thread_id"]
        tool["tool_input"]["prompt"] = route["prompt"]
        self.assertEqual(self.event("PreToolUse", **tool), {})
        self.assertIn("尚未核实", self.event("Stop")["systemMessage"])
        self.assertEqual(self.event("Stop"), {})
        self.assertEqual(self.command("status")["state"], "dispatching")

    def test_failed_preparation_keeps_tools_and_reports_reason_once(self):
        self.threshold()
        self.note()
        args = c.parser().parse_args(["--session",self.sid,"--turn","t","dispatch","--local"])
        with patch("desktop_seed.seed", side_effect=OSError("准备端暂不可用")):
            result = c.run_command(args, self.data)
        self.assertEqual(result["mode"], "continue")
        self.assertNotIn("url", result)
        self.assertIsNone(self.command("status")["token"])
        self.assertEqual(self.command("status")["state"], "active")
        self.assertEqual(self.event("PreToolUse",tool_name="apply_patch",tool_input={}), {})
        self.assertIn("准备端暂不可用",self.event("Stop")["systemMessage"])
        self.assertEqual(self.event("Stop"), {})

    def test_crash_before_route_publication_never_fences_parent(self):
        self.threshold()
        self.note()
        args = c.parser().parse_args(["--session",self.sid,"--turn","t","dispatch","--local"])
        with patch("desktop_seed.seed", side_effect=KeyboardInterrupt()):
            with self.assertRaises(KeyboardInterrupt):
                c.run_command(args, self.data)
        self.assertEqual(self.command("status")["state"], "active")
        self.assertIsNone(self.command("status")["token"])

    def test_source_corrected_during_preparation_cannot_publish_old_route(self):
        self.threshold()
        self.note()
        def correct(**kwargs):
            self.event("UserPromptSubmit", prompt="本轮改为只读，不发送")
            return {"mode":"existing","thread_id":str(uuid.uuid4()),"prompt":kwargs["prompt"]}
        args = c.parser().parse_args(["--session",self.sid,"--turn","t","dispatch","--local"])
        with patch("desktop_seed.seed", side_effect=correct), self.assertRaises(c.ProtocolError):
            c.run_command(args, self.data)
        self.assertEqual(self.command("status")["state"], "active")
        self.assertIsNone(self.command("status")["token"])

    def test_projectless_exact_target_and_fenced_cancellation(self):
        self.threshold()
        self.note()
        child = self.thread(origin="continuity-local")
        target = {"mode":"existing","thread_id":child,"url":"codex://threads/"+child}
        def fake_seed(**kw):
            self.assertEqual(Path(kw["cwd"]), self.repo)
            self.assertEqual(kw["parent_id"], self.sid)
            return dict(target,prompt=kw["prompt"])
        with patch("desktop_seed.seed", side_effect=fake_seed):
            args = c.parser().parse_args(["--session",self.sid,"--turn","t","dispatch","--local"])
            route = c.run_command(args, self.data)
        self.assertEqual(self.event("UserPromptSubmit",self.thread(),prompt=route["prompt"])["decision"],"block")
        good = {"tool_name":"mcp__codex_app__send_message_to_thread","tool_input":{"threadId":child,"prompt":route["prompt"]}}
        self.assertEqual(self.event("PreToolUse",**good),{})
        self.assertEqual(self.event("PreToolUse",**good)["hookSpecificOutput"]["permissionDecision"],"deny")
        self.assertIn("inspect",self.event("UserPromptSubmit",child,prompt=route["prompt"],turn_id="next")["hookSpecificOutput"]["additionalContext"])
        self.event("Interrupt",self.sid)
        self.assertEqual(self.command("status",sid=child)["state"],"paused")
        self.assertEqual(self.event("PreToolUse",child,tool_name="apply_patch",tool_input={})["hookSpecificOutput"]["permissionDecision"],"deny")
        self.command("ack","--token",route["token"],sid=child,expect=1)

    def test_plan_and_reviewed_debt(self):
        self.threshold()
        self.assertEqual(self.event("Stop",permission_mode="plan"),{})
        self.note("--drift","observed", "--constraints","保留旧格式")
        self.note()
        args = c.parser().parse_args(["--session",self.sid,"--turn","t","dispatch","--project-id","p","--project-cwd",str(self.repo)])
        with self.assertRaises(c.ProtocolError):
            c.run_command(args,self.data)
        self.event("UserPromptSubmit",prompt="按已确认计划继续实现",permission_mode="default")
        self.note()
        route = self.prepare()
        child = route["thread_id"]
        self.event("UserPromptSubmit",child,prompt=route["prompt"])
        self.assertIn("保留旧格式",self.command("inspect","--token",route["token"],sid=child)["packet"])
        self.command("ack","--token",route["token"],sid=child)
        self.command("checkpoint","--phase","active","--objective","继续验证",sid=child)
        from ledger import Ledger
        store = Ledger(self.data)
        try:
            self.assertIn("保留旧格式",store.packet(child)["checkpoint"]["constraints"])
        finally:
            store.close()

    def test_same_turn_latest_correction_invalidates_checkpoint(self):
        self.threshold()
        self.note()
        self.event("UserPromptSubmit",prompt="先不改服务，只检查日志")
        self.command("dispatch","--project-id","project","--project-cwd",str(self.repo),expect=1)

    def test_changed_workspace_requires_review(self):
        subprocess.run(["git","init","-q",str(self.repo)],check=True)
        (self.repo/"index.js").write_text("version 1",encoding="utf8")
        route = self.send()
        (self.repo/"index.js").write_text("version 2",encoding="utf8")
        child = route["thread_id"]
        self.event("UserPromptSubmit",child,prompt=route["prompt"])
        ticket = route["token"]
        checked = self.command("inspect","--token",ticket,sid=child)
        self.assertTrue(checked["since_dispatch"]["changed"])
        self.assertIn("--reviewed-workspace-change",checked["next_command"])
        self.command("ack","--token",ticket,sid=child,expect=1)
        (self.repo/"index.js").write_text("version 3",encoding="utf8")
        self.command("ack","--token",ticket,"--reviewed-workspace-change",sid=child,expect=1)
        self.command("inspect","--token",ticket,sid=child)
        self.assertEqual(self.command("ack","--token",ticket,"--reviewed-workspace-change",sid=child)["state"],"active")

    def test_guarded_unverifiable_event_and_distinct_callers(self):
        self.send()
        mutation = dict(tool_name="apply_patch", tool_input={})
        def denied(**extra):
            out = self.event("PreToolUse", **mutation, **extra)
            self.assertEqual(out["hookSpecificOutput"]["permissionDecision"],"deny")
        denied(transcript_path=None)
        denied(cwd=str(self.root))
        denied(transcript_path=str(self.root/"missing.jsonl"))
        bad = self.root/"broken.jsonl"
        bad.write_text("{}",encoding="utf8")
        denied(transcript_path=str(bad))
        action=c.cli(self.data,self.sid,"","status")
        self.assertEqual(self.event("PreToolUse",transcript_path=None,tool_name="Bash",tool_input={"command":action}),{})
        child=self.thread(source={"subagent":{"thread_spawn":{"parent_thread_id":self.sid}}},session_id=self.sid)
        self.assertEqual(self.event("PreToolUse",**mutation,transcript_path=str(self.root/(child+".jsonl"))),{})
        separate=self.thread(source="cli",origin="codex_cli_rs")
        self.assertEqual(self.event("PreToolUse",**mutation,transcript_path=str(self.root/(separate+".jsonl"))),{})
        unrelated=self.thread()
        self.assertEqual(self.event("PreToolUse",unrelated,**mutation,transcript_path=None),{})

    def test_permissions_changed_after_receipt(self):
        route = self.send()
        child = route["thread_id"]
        self.event("UserPromptSubmit",child,prompt=route["prompt"],turn_id="next")
        self.line(child,"turn_context",self.turn(child,turn_id="next"))
        ticket=route["token"]
        self.assertTrue(self.command("inspect","--token",ticket,sid=child)["matching_permissions"])
        self.line(child,"turn_context", self.turn(child,turn_id="next",sandbox_policy={"type":"danger-full-access"}))
        self.command("ack","--token",ticket,sid=child,expect=1)
        inspected=self.command("inspect","--token",ticket,sid=child)
        self.assertFalse(inspected["matching_permissions"])
        self.assertIsNone(inspected["next_command"])
        self.assertEqual(self.command("status",sid=child)["state"],"accepting")

    def test_unrelated_existing_thread_or_forged_seed_refused(self):
        route = self.send()
        child = route["thread_id"]
        self.line(child,"response_item",{"type":"message","role":"user","content":[{"type":"input_text","text":"一个不同用户任务"}]})
        self.assertEqual(self.event("UserPromptSubmit",child,prompt=route["prompt"])["decision"],"block")
        self.assertEqual(self.event("UserPromptSubmit",self.thread(),prompt=c.seed_prompt("b"*32))["decision"],"block")
        self.assertEqual(self.event("UserPromptSubmit",self.thread(origin="other"),prompt=route["prompt"])["decision"],"block")
        self.assertEqual(self.event("SessionStart",source="compact",transcript_path=None),{})

    def test_early_drift_and_stats(self):
        self.note("--drift","persistent","--redo-minutes","4")
        self.assertEqual(self.command("stats")["lineage"][0]["first_recorded_drift_at"],0)
        self.assertEqual(self.event("Stop"), {})
        self.event("PreCompact", trigger="auto")
        self.line(self.sid, "compacted", {"compaction_response_id":"below-threshold"})
        self.event("PostCompact", trigger="auto")
        compact = self.event("SessionStart", source="compact")
        self.assertNotIn("--safe", json.dumps(compact))
        self.note("--drift","persistent")
        self.assertEqual(self.prepare()["mode"],"existing")

    def test_desktop_windows_launch_manifest(self):
        hooks = json.loads((SCRIPTS.parent/"hooks/hooks.json").read_text(encoding="utf8"))["hooks"]
        self.assertIn("PostCompact",hooks)
        expected = {"PostCompact","PreCompact","SessionStart","UserPromptSubmit","Stop","Interrupt","PreToolUse"}
        self.assertEqual(set(hooks),expected)
        if os.name == "nt":
            env = {**os.environ,"PLUGIN_ROOT":str(SCRIPTS.parent),"CODEX_CONTINUITY_DATA":str(self.data)}
            proc = subprocess.run(["powershell","-NoProfile","-Command",hooks["Stop"][0]["hooks"][0]["commandWindows"]],
                                  input='{"hook_event_name":"Stop"}',cwd=self.repo,env=env,capture_output=True,text=True)
            self.assertEqual(proc.returncode,0,proc.stderr)
            self.assertEqual(json.loads(proc.stdout),{})


if __name__=="__main__":
    unittest.main()
