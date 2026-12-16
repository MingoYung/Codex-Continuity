"""Exercise the local skill and existing hooks with throwaway sessions only."""
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
MARKET = ROOT / "continuity" / "marketplace"
GOALS = MARKET / "plugins/continuity-goals/skills/continuity-goals/scripts/goals.mjs"
sys.path.insert(0, str(MARKET / "tests"))
import test_hooks


class Handoff(unittest.TestCase):
    def test_progress_survives_compaction_and_is_inspectable_in_a_mock_child(self):
        case = test_hooks.Hooks("runTest")
        self.addCleanup(case.doCleanups)
        case.setUp()

        def run(*args):
            result = subprocess.run(["node", str(GOALS), *args], cwd=case.repo,
                                    env={**os.environ, "CODEX_HOME": str(case.root), "CODEX_THREAD_ID": case.sid},
                                    encoding="utf8", capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout)

        before = run("init", "--objective", "工程接手①核对工程清单②检查恢复结果")
        done = run("set", "--id", "01", "--state", "done", "--proof", "文件摘要核对一致",
                   "--revision", before["revision"])
        self.assertEqual(done["next"]["id"], "02")
        draft = run("checkpoint", "--phase", "active")
        self.assertFalse(draft["checkpoint"]["safe_to_handoff"])
        self.assertTrue(Path(draft["file"]).is_relative_to(case.root))
        case.command("checkpoint", "--file", draft["file"])
        case.threshold()
        compact = case.event("SessionStart", source="compact")["hookSpecificOutput"]["additionalContext"]
        for part in ("检查恢复结果", "文件摘要核对一致", "PROGRESS.md"):
            self.assertIn(part, compact)

        # Only this synthetic test explicitly grants the handoff flag.
        case.command("checkpoint", "--file", draft["file"], "--safe")
        route = case.prepare()
        self.assertEqual(route["mode"], "existing")
        child = route["thread_id"]
        case.event("UserPromptSubmit", child, prompt=route["prompt"])
        packet = case.command("inspect", "--token", route["token"], sid=child)["packet"]
        for part in ("检查恢复结果", "文件摘要核对一致", "PROGRESS.md", done["revision"][:12]):
            self.assertIn(part, packet)
        self.assertEqual(run("report")["revision"], done["revision"])


if __name__ == "__main__":
    unittest.main()
