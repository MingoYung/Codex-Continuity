import sqlite3
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins/continuity/scripts"))
import sidebar


class SidebarTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cwd = self.tmp.name
        self.parent, self.child, self.x, self.y = [str(uuid.uuid4()) for _ in range(4)]
        self.title = {self.parent:"连接助手", self.child:"工程交接 · 测试"}
        self.sections = {}
        self.projects = {}
        self.sort_pinned = True
        self.sort_chats = False
        self.calls = []

    def view(self):
        view = {}
        for who, title in self.title.items():
            section = next((s for s,v in self.sections.items() if who in v), None)
            project = next((s for s,v in self.projects.items() if who in v), None)
            order = self.sections.get(section, [])
            following = order[order.index(who)+1:] if order else []
            view[who] = {"title":title, "cwd":self.cwd, "hostId":"local", "project":project,
                         "projectPath":self.cwd if project else None, "section":section,
                         "sectionNext":sidebar.LOCAL_ITEM + following[0] if following else None,
                         "chatsManual":self.sort_chats, "pinnedManual":self.sort_pinned}
        return view

    def step(self):
        # Reopen durable progress on every step, as the real desktop tool loop does.
        db = sqlite3.connect(Path(self.cwd)/"sidebar.db")
        try:
            with patch.object(sidebar, "_project_order", side_effect=lambda p,_: self.projects.get(p)):
                return sidebar.next_action(db, "ticket", self.parent, self.child, self.cwd, self.view(),
                                           accepted_at=getattr(self, "accepted_at", None))
        finally:
            db.close()

    def apply(self, action):
        args = action["arguments"]
        who = args["threadId"]
        self.assertIn(who,(self.parent,self.child))
        self.calls.append(action)
        if action["tool"] == "set_thread_title":
            self.title[who] = args["title"]
            return
        if action["tool"] == "move_thread_to_project":
            groups, dest = self.projects, args["projectId"]
        else:
            self.assertEqual(action["tool"], "move_thread_to_sidebar_section")
            groups, dest = self.sections, args["sectionId"]
        for members in groups.values():
            if who in members:
                members.remove(who)
        if dest:
            members = groups.setdefault(dest, [])
            members.insert(members.index(args["beforeThreadId"]) if args.get("beforeThreadId") else len(members), who)

    def finish(self):
        for _ in range(10):
            step = self.step()
            if step["state"] != "pending":
                self.assertEqual(step["state"], "complete", step)
                return step
            self.apply(step)
        self.fail("sidebar plan did not converge")

    def test_pinned_to_recent_exchanges_both_names_and_original_row_once(self):
        self.sections = {"pinned":[self.x,self.parent,self.y]}
        baseline = dict(self.title)
        self.finish()
        self.assertEqual(self.sections["pinned"],[self.x,self.child,self.y])
        self.assertEqual(self.title,{self.child:baseline[self.parent],self.parent:baseline[self.child]})
        self.assertEqual(self.step()["state"],"complete")

    def test_retired_title_keeps_local_acceptance_time_through_retry(self):
        self.sections = {"pinned":[self.x,self.parent,self.y]}
        self.title[self.parent] = "专线助手-制作会话"
        self.accepted_at = "2026-12-15T23:59:59+08:00"
        self.apply(self.step())
        self.accepted_at = "2026-12-16T00:00:02+08:00"
        self.apply(self.step())
        result = self.finish()
        self.assertEqual(self.title[self.parent], "专线助手-制作会话（2026-12-15 23:59:59）")
        self.assertEqual(self.title[self.child], "专线助手-制作会话")
        self.assertEqual(result["retired_title"], self.title[self.parent])
        self.assertEqual(self.sections["pinned"],[self.x,self.child,self.y])
        self.assertEqual(self.step(),result)

    def test_dated_plan_does_not_replace_user_rename(self):
        self.accepted_at = "2026-12-15T23:59:59+08:00"
        self.apply(self.step())
        self.title[self.parent] = "重新归类"
        self.assertEqual(self.step()["state"], "conflict")
        self.assertEqual(self.title[self.parent], "重新归类")

    def test_custom_sections_and_manual_project_order(self):
        self.sort_chats = True
        self.projects = {"project":[self.x,self.parent,self.y,self.child]}
        self.sections = {"work":[self.x,self.parent], "history":[self.child,self.y]}
        self.finish()
        self.assertEqual(self.projects["project"], [self.x,self.child,self.y,self.parent])
        self.assertEqual(self.sections,{"work":[self.x,self.child], "history":[self.parent,self.y]})

    def test_adjacent_same_section(self):
        self.sections = {"work":[self.child,self.parent,self.y]}
        self.finish()
        self.assertEqual(self.sections["work"],[self.parent,self.child,self.y])

    def test_retries_respect_new_user_title(self):
        self.apply(self.step())
        self.title[self.parent] = "用户刚指定的新名称"
        self.assertEqual(self.step()["state"],"conflict")
        self.assertEqual(self.title[self.parent],"用户刚指定的新名称")

    def test_auto_sorted_pins_do_not_change_shared_preferences(self):
        self.sort_pinned = False
        self.sections = {"pinned":[self.parent,self.x,self.y,self.child]}
        result = self.finish()
        self.assertTrue(any("更新时间" in n for n in result["notes"]))
        self.assertTrue(all(a["tool"] == "set_thread_title" for a in self.calls))

    def test_native_neighbors_across_pages(self):
        class Sections:
            def call(_, method, args):
                self.assertEqual(method, "thread/list")
                self.assertEqual(args["sortKey"], "section_position")
                self.assertEqual(args["sortDirection"], "asc")
                if not args.get("cursor"):
                    return {"nextCursor": "next", "data": [{"id": self.x}, {"id": self.parent}]}
                return {"data": [{"id": self.y}, {"id": self.child}]}
        result = sidebar._section_neighbors(Sections(), "pin", {self.parent, self.child})
        self.assertEqual(result, {self.parent: sidebar.LOCAL_ITEM + self.y, self.child: None})

    def test_native_lost_reply_after_every_mutation_resumes_without_swapping_back(self):
        section = str(uuid.uuid4())
        self.sections = {section: [self.x, self.parent, self.y]}
        original = dict(self.title)

        class UnreliableDesktop:
            def call(_, method, args):
                if method == "thread/read":
                    who = args["threadId"]
                    return {"thread": {"id": who, "name": self.title[who], "cwd": self.cwd, "projectId": None,
                                       "section": {"id": section} if who in self.sections[section] else None}}
                if method == "thread/list":
                    return {"data": [{"id": t} for t in self.sections[section]]}
                if method == "thread/name/set":
                    self.apply({"tool":"set_thread_title", "arguments":{"threadId":args["threadId"],"title":args["name"]}})
                else:
                    self.assertEqual(method, "thread/section/move")
                    self.apply({"tool":"move_thread_to_sidebar_section", "arguments":args})
                raise OSError("reply lost")

        for attempt in range(6):
            db = sqlite3.connect(Path(self.cwd)/"journal.db")
            try:
                receipt = sidebar._exchange(UnreliableDesktop(), db, "receipt", self.parent, self.child, self.cwd)
                self.assertEqual(receipt["state"], "complete")
            except OSError:
                self.assertLess(attempt, 4)
            finally:
                db.close()
        self.assertEqual(len(self.calls), 4)
        self.assertEqual(self.sections[section], [self.x, self.child, self.y])
        self.assertEqual(self.title, {self.child:original[self.parent], self.parent:original[self.child]})
