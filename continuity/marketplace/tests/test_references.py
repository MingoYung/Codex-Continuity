import copy
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins/continuity/scripts"))
import packet
import references as refs
import sidebar
from ledger import Ledger


def pr(name="One", number=5):
    return {"attachmentType": "pull_request",
            "identityKey": json.dumps(["github.com", "fixture", name.lower(), number], separators=(",", ":")),
            "payload": {"url": f"https://github.com/Fixture/{name}/pull/{number}", "root": None, "headBranch": None}}


class Desktop:
    """One item per page, no implicit de-duplication in the test double."""
    def __init__(self, cwd):
        self.threads = {t: {"id": t, "cwd": cwd, "projectId": None, "name": t, "section": None}
                        for t in ("old", "new")}
        self.items = {"old": [pr(), pr("Two")], "new": []}
        self.lose = False
        self.ignore = False
        self.writes = []

    def __enter__(self):
        return self

    def __exit__(self, *_):
        pass

    def call(self, method, args):
        tid = args["threadId"]
        if method == "thread/read":
            return {"thread": copy.deepcopy(self.threads[tid])}
        if method == "thread/attachment/list":
            pos = int(args.get("cursor", 0))
            rows = self.items[tid]
            return {"data": copy.deepcopy(rows[pos:pos+1]),
                    "nextCursor": str(pos+1) if pos+1 < len(rows) else None}
        self.writes.append((method, tid))
        if method == "thread/attachment/add" and tid == "new":
            if not self.ignore:
                self.items[tid].append({k: v for k, v in args.items() if k != "threadId"})
            if self.lose:
                self.lose = False
                raise OSError("Lost the response after saving")
        elif method == "thread/metadata/update" and tid == "new":
            self.threads[tid].setdefault("gitInfo", {}).update(args["gitInfo"])
        elif method == "thread/name/set":
            self.threads[tid]["name"] = args["name"]
        else:
            raise AssertionError((method, tid))


class ReferenceTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cwd = tmp.name
        self.desktop = Desktop(self.cwd)
        self.old = self.desktop.threads["old"]
        self.new = self.desktop.threads["new"]

    def snapshot(self):
        return refs.capture(self.desktop, self.old)

    def restore(self, frozen=None):
        return refs.restore(self.desktop, "old", "new", self.cwd,
                            self.snapshot() if frozen is None else frozen)

    def test_pagination_multiple_repos_duplicates_and_existing_unrelated_links(self):
        self.desktop.items["old"] += [pr(), {"attachmentType":"worktree"}, {"attachmentType":"browser_preview"}]
        self.desktop.items["new"] = [pr("Two"), pr("Three")]
        self.assertEqual(self.snapshot()["count"], 2)
        for _ in range(2):
            result = self.restore()
            self.assertEqual((result["state"], result["verified"]), ("complete", 2))
        self.assertEqual(self.desktop.items["new"], [pr("Two"), pr("Three"), pr()])
        self.assertEqual(self.desktop.writes, [("thread/attachment/add", "new")])
        self.assertNotIn("gitInfo", self.new)

    def test_metadata_only_and_sensitive_fields(self):
        self.desktop.items["old"] = []
        self.old["gitInfo"] = {"originUrl":"https://name:pass@example.org/o/r.git?token=secret#x",
                               "branch":"codex/topic", "sha":"f"*40, "other":"hidden"}
        frozen = self.snapshot()
        self.assertEqual(frozen["git"], {"originUrl":"https://example.org/o/r.git",
                                        "branch":"codex/topic", "sha":"f"*40})
        result = self.restore(frozen)
        self.assertEqual((result["git"], result["verified"]), ("verified", 0))
        self.assertEqual(self.new["gitInfo"], frozen["git"])
        self.assertEqual(self.desktop.items["new"], [])
        for value in ("file:///d:/repo", "ext::command", "https://user:pw@x/r", "git@host:r\nbroken"):
            self.assertIsNone(refs.safe_origin(value))
        for value in ("git@github.com:owner/name.git", "ssh://git@git.example:2345/org/project.git"):
            self.assertEqual(refs.safe_origin(value), value)

    def test_current_checkout_and_separate_workdir_are_distinct(self):
        nested = Path(self.cwd) / "run"
        nested.mkdir()
        for folder, name in ((self.cwd, "wrapper"), (nested, "component")):
            for cmd in (["init","-q","-b","current"],["remote","add","origin",f"https://x:secret@host/o/{name}.git"]):
                subprocess.run(["git", "-C", str(folder), *cmd], check=True, capture_output=True)
        self.old["gitInfo"] = {"branch": "stale", "sha": "a"*40}
        frozen = self.snapshot()
        refs.local_git(frozen, packet.workspace_snapshot(self.cwd), str(nested))
        self.assertEqual(frozen["git"], {"originUrl":"https://host/o/wrapper.git","branch":"current"})
        self.assertEqual(frozen["workdir_origin"], "https://host/o/component.git")
        self.assertEqual(self.restore(frozen)["git"], "verified")
        self.assertEqual(self.new["gitInfo"], frozen["git"])
        self.assertNotIn("secret", json.dumps(frozen))

    def test_unknown_payload_and_key_mismatch_do_not_spread(self):
        rows = self.desktop.items["old"]
        rows[0]["payload"]["url"] += "?token=secret"
        rows[1]["identityKey"] = pr()["identityKey"]
        rows.append(pr("Repo"))
        rows[-1]["payload"]["private"] = "secret"
        frozen = self.snapshot()
        self.assertEqual((frozen["count"], frozen["skipped"]), (1, 2))
        self.assertNotIn("secret", json.dumps(frozen))
        self.assertEqual(self.restore(frozen)["state"], "partial")
        self.assertEqual(self.desktop.items["new"], [pr("Repo")])

    def test_only_live_links_and_no_overwrite(self):
        self.old["gitInfo"] = {"branch":"old"}
        self.new["gitInfo"] = {"branch":"custom"}
        frozen = self.snapshot()
        self.desktop.items["old"].pop()
        result = self.restore(frozen)
        self.assertTrue(result["source_changed"])
        self.assertEqual((result["state"],result["git"]), ("partial","conflict"))
        self.assertEqual(self.desktop.items["new"], [pr()])
        self.assertEqual(self.new["gitInfo"], {"branch":"custom"})

    def test_moved_or_mismatched_threads_are_untouched(self):
        for field in ("cwd", "projectId", "id"):
            original = self.new[field]
            self.new[field] = "other"
            self.assertEqual(self.restore()["state"], "pending")
            self.new[field] = original
        self.assertEqual(self.desktop.writes, [])

    def test_no_success_without_readback(self):
        self.desktop.ignore = True
        result = self.restore()
        self.assertEqual((result["state"], result["verified"]), ("pending",0))
        combined = sidebar.combine({"state":"complete"}, result)
        self.assertEqual((combined["state"],combined["placement_state"]), ("pending","complete"))

    def test_no_review_no_git_does_not_guess(self):
        self.desktop.items["old"] = [{"attachmentType":"browser_preview",
                                      "payload":{"url":pr()["payload"]["url"]}}]
        result = self.restore()
        self.assertEqual((result["state"], result["git"], result["verified"]), ("complete", "none", 0))
        self.assertEqual(self.desktop.writes, [])

    def test_git_failure_does_not_prevent_pr_recovery(self):
        self.old["gitInfo"] = {"branch":"topic"}
        real_call = self.desktop.call
        def reject(method, args):
            if method == "thread/metadata/update":
                raise ValueError("Unavailable")
            return real_call(method,args)
        with patch.object(self.desktop,"call",side_effect=reject):
            result = self.restore()
        self.assertEqual((result["state"],result["git"],result["verified"]), ("pending","pending",2))
        self.assertEqual(self.restore()["state"], "complete")
        self.assertEqual(len(self.desktop.items["new"]), 2)

    def test_newest_attachment_first_in_packet_last_in_writes(self):
        for n, item in enumerate(self.desktop.items["old"]):
            item["createdAt"] = 120 + n
        frozen = self.snapshot()
        self.assertEqual(frozen["urls"][0], pr("Two")["payload"]["url"])
        self.assertEqual(self.restore(frozen)["verified"], 2)
        self.assertEqual(self.desktop.items["new"][-1]["payload"], pr("Two")["payload"])

    def test_attachment_read_outage_does_not_block_preparation(self):
        with patch.object(self.desktop, "call", side_effect=TimeoutError):
            frozen = self.snapshot()
        self.assertTrue(frozen["unavailable"])
        self.assertEqual(self.restore(frozen)["verified"], 2)

    def test_repeating_cursor_fails_closed(self):
        with patch.object(self.desktop, "call", return_value={"data":[], "nextCursor":"same"}):
            self.assertTrue(self.snapshot()["unavailable"])

    def test_gitlab_nested_namespace(self):
        self.desktop.items["old"] = [{"attachmentType":"pull_request",
            "identityKey":'["gitlab.com","team/group","project",9]',
            "payload":{"url":"https://gitlab.com/team/group/Project/-/merge_requests/9",
                       "root":self.cwd,"headBranch":"topic"}}]
        self.assertEqual(self.restore()["verified"], 1)
        self.assertEqual(self.desktop.items["old"], self.desktop.items["new"])

    def test_packet_keeps_all_bindings_but_bounds_input(self):
        self.desktop.items["old"] = [pr("Repo", n) for n in range(1, 25)]
        body = packet.make_packet(thread_id="old", cwd=self.cwd, facts=[])
        body["references"] = self.snapshot()
        rendered = packet.render_packet(body)
        self.assertEqual(rendered.count("https://github.com/"), 12)
        self.assertEqual(len(body["references"]["urls"]), 24)
        self.assertEqual(self.restore(body["references"])["verified"], 24)

    def test_retry_layout_after_response_loss_does_not_swap_back(self):
        ledger = Ledger(Path(self.cwd)/"ledger")
        self.addCleanup(ledger.close)
        journal = sqlite3.connect(":memory:")
        self.addCleanup(journal.close)
        db = ledger.db
        db.execute("INSERT INTO handoffs(token,parent_id,child_id,packet_text,packet,state) "
                   "VALUES('ok','old','new','test',?,'complete')", (json.dumps({"references":self.snapshot()}),))
        db.execute("INSERT INTO handoff_layout(token) VALUES('ok')")
        for tid, state, parent, child in (("old","retired",None,"new"),("new","active","old",None)):
            db.execute("INSERT INTO threads(id,state,parent,child,cwd,originator,source,desktop) "
                       "VALUES(?,?,?,?,?,'Codex Desktop','vscode',1)",
                       (tid,state,parent,child,self.cwd))
        self.desktop.lose = True
        with patch.object(sidebar, "_desktop_binary", return_value="fixture"), \
             patch.object(sidebar, "AppServer", return_value=self.desktop):
            first = sidebar.arrange(ledger,journal,"ok")
            self.assertEqual((first["state"],first["placement_state"]), ("pending","complete"))
            second = sidebar.arrange(ledger,journal,"ok")
            self.assertEqual(second["state"], "complete")
            self.assertEqual(second["references"]["verified"], 2)
            self.assertEqual((self.old["name"],self.new["name"]), ("new","old"))
            self.desktop.items["new"].pop()
            sidebar.arrange(ledger,journal,"ok",retry=True)
            self.assertEqual(len(self.desktop.items["new"]),1, "A user's later detachment must stick")
        self.assertEqual(len(self.desktop.writes), 4)
