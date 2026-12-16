import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPT_DIR = Path(__file__).resolve().parents[1] / "plugins/continuity/scripts"
sys.path.insert(0, str(SCRIPT_DIR))
from packet import compact_context, excerpt, extract_record, make_packet, render_packet, workspace_snapshot


def user(text, kind="user.text", ident="source-1"):
    return {"type": "response_item", "payload": {
        "id": ident, "type": "message", "role": "user",
        "content": [{"type": "input_text", "text": text}],
        "internal_chat_message_metadata_passthrough": {"content_item_kinds": [kind]}}}


class PacketTest(unittest.TestCase):
    def test_provenance_and_redaction(self):
        text = "只改文档；token=abcd_abcd1234。\nBearer aaaabbbbccccdddd"
        src = extract_record(user(text))
        self.assertEqual(src["kind"], "user")
        self.assertIn("只改文档", src["text"])
        self.assertNotIn("abcd", src["text"])
        self.assertNotIn("aaaabb", src["text"])
        self.assertIsNone(extract_record(user("Do other work", "environments.environment_context")))
        self.assertIsNone(extract_record(user("CODEX_CONTINUITY_HANDOFF " + "b" * 32)))
        old = user("internal")
        old["payload"]["role"] = "developer"
        self.assertIsNone(extract_record(old))
        # Ignore integration metadata in the same message as user text.
        mixed = user("真实要求")
        mixed["payload"]["content"].append({"type": "input_text", "text": "injected"})
        mixed["payload"]["internal_chat_message_metadata_passthrough"]["content_item_kinds"].append("app.context")
        self.assertEqual(extract_record(mixed)["text"], "真实要求")

    def test_verification_is_scoped_to_observed_command(self):
        record = {"type": "event_msg", "payload": {"type": "exec_command_end", "call_id": "abc",
                   "exit_code": 1, "command": ["pytest", "-k", "private-test"], "stdout": "raw secret"}}
        fact = extract_record(record)
        self.assertIn("退出码 1", fact["text"])
        self.assertNotIn("private", fact["text"])
        self.assertNotIn("raw secret", str(fact))
        record["payload"]["command"] = ["echo", "pytest passed"]
        self.assertIsNone(extract_record(record))

    def test_persistent_origin_latest_corrections_and_explicit_phase(self):
        with tempfile.TemporaryDirectory() as cwd:
            one = make_packet(thread_id="one", cwd=cwd, facts=[
                extract_record(user("原始目标", ident="u0")), extract_record(user("暂停，等确认", ident="u1"))],
                checkpoint={"phase":"paused","next_action":"待用户确认","safe_to_handoff":False})
            two = make_packet(thread_id="two", cwd=cwd, inherited=one, facts=[
                {"kind":"user","text":"CODEX_CONTINUITY_HANDOFF " + "a" * 32}])
            self.assertEqual(two["original_request"]["text"], "原始目标")
            self.assertEqual(two["original_request"]["thread_id"], "one")
            self.assertEqual(two["checkpoint"]["phase"], "paused")
            self.assertFalse(two["checkpoint"]["safe_to_handoff"])
            moved = make_packet(thread_id="three", cwd=cwd, inherited=two, facts=[
                extract_record(user("现在继续做验证", ident="u2"))], checkpoint={"phase":"active","safe_to_handoff":True})
            self.assertEqual(moved["checkpoint"]["phase"], "active")
            self.assertEqual(moved["recent_requests"][-1]["text"], "现在继续做验证")
            self.assertNotIn("CODEX_CONTINUITY_HANDOFF", render_packet(moved))
            self.assertIn("无已提取记录", render_packet(two))
            self.assertIsNone(two["workspace"]["root"])

    def test_state_change_without_changing_path_or_head_is_detected(self):
        with tempfile.TemporaryDirectory() as path:
            root = Path(path)
            def git(*args):
                subprocess.run(["git", "-C", path, *args], check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            git("init", "-q")
            item = root / "中文.txt"
            item.write_text("A", encoding="utf-8")
            git("add", "--", "中文.txt")
            git("-c","user.name=Test","-c","user.email=test@example.invalid","-c","commit.gpgSign=false","commit","-qm","test")
            item.write_text("B", encoding="utf-8")
            initial = workspace_snapshot(root)
            item.write_text("C", encoding="utf-8")
            after = workspace_snapshot(root)
            self.assertEqual(initial["head"], after["head"])
            self.assertTrue(initial["complete"]); self.assertTrue(after["complete"])
            self.assertNotEqual(initial["fingerprint"], after["fingerprint"])
            self.assertEqual(after["paths"][0]["path"], "中文.txt")
            packet = make_packet(thread_id="one", cwd=path, facts=[], baseline=initial)
            self.assertIn("首次观察时已有变更", render_packet(packet))
            (root / "大文件").write_bytes(b"x"*262145)
            self.assertFalse(workspace_snapshot(root)["complete"])

    def test_truncated_and_missing_state(self):
        value = excerpt("开头" + "X" * 10000 + "结尾", 100)
        self.assertIn("中间略", value)
        self.assertTrue(value.startswith("开头")); self.assertTrue(value.endswith("结尾"))
        with tempfile.TemporaryDirectory() as root, patch("packet.shutil.which",return_value=None):
            missing = make_packet(thread_id="x", cwd=root, facts=[])
            self.assertIn("缺失，须查验", render_packet(missing))
            self.assertEqual(missing["workspace"]["inventory_kind"], "directory")
            self.assertTrue(missing["workspace"]["fingerprint"])
            self.assertEqual(missing["checkpoint"], {})

    def test_directory_captures_deliverables_but_skips_private_and_heavy_trees(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / "outputs").mkdir()
            result = root / "outputs" / "验证.txt"
            result.write_text("early", encoding="utf-8")
            private = root / "client-api-key.txt"
            private.write_text("synthetic fixture", encoding="utf-8")
            hidden = root / ".private"
            hidden.mkdir()
            (hidden / "notes.txt").write_text("synthetic fixture", encoding="utf-8")
            deps = root / "node_modules"
            deps.mkdir()
            (deps / "ignored.js").write_text("source",encoding="utf-8")
            with patch("packet.shutil.which",return_value=None):
                before = workspace_snapshot(root)
                result.write_text("updated and approved", encoding="utf-8")
                after = workspace_snapshot(root)
                private.write_text("changed ignored fixture", encoding="utf-8")
                after_ignored = workspace_snapshot(root)
                self.assertEqual(before["path_count"],1)
                self.assertIn("验证", before["paths"][0]["path"])
                self.assertNotIn("api-key",str(before))
                self.assertFalse(before["complete"])
                self.assertNotEqual(before["fingerprint"], after["fingerprint"])
                self.assertEqual(after["fingerprint"], after_ignored["fingerprint"])
                self.assertIn("不读取文件内容",after["coverage"])

    def test_after_compaction_receives_actual_constraints_without_spawning_git(self):
        with patch("packet.workspace_snapshot", side_effect=AssertionError("no Git in compact hook")):
            ctx = compact_context(thread_id="t", cwd=".", facts=[
                {"kind":"user","text":"增加搜索"},
                {"kind":"user","text":"纠正：只改文档"},
                {"kind":"user","text":"CODEX_CONTINUITY_REVIEW\n指令"}],
                checkpoint={"phase":"planning","unresolved":["核查文档中示例"],"next_action":"读说明",
                            "verification":"尚未运行"})
            for word in ("增加搜索", "只改文档", "planning", "核查文档中示例", "读说明", "尚未运行"):
                self.assertIn(word, ctx)
            self.assertNotIn("CODEX_CONTINUITY_REVIEW", ctx)


if __name__ == "__main__":
    unittest.main()
