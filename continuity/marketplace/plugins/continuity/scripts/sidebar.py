"""Exchange two confirmed local chats through the desktop's sidebar tools."""
from datetime import datetime
import json
import os
from pathlib import Path
import queue
import sqlite3
import subprocess
import time
from uuid import UUID

from desktop_seed import AppServer, _desktop_binary
from paths import path_key
from references import restore


LOCAL_ITEM = "codex:thread:local:"


def _project_order(project, cwd):
    # A manually sorted project may expose a saved thread order. Only use an
    # unambiguous list for this project. All changes go through desktop tools.
    home = Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")
    try:
        orders = json.loads((home / ".codex-global-state.json").read_text(encoding="utf-8"))["sidebar-project-thread-orders"]
    except (OSError, KeyError, ValueError):
        return None
    if not isinstance(orders, dict):
        return None
    for key in (project, cwd):
        ids = orders.get(key)
        if isinstance(ids, list) and all(isinstance(i, str) for i in ids) and len(ids) == len(set(ids)):
            return ids


def _view(snapshot, parent, child, cwd):
    """Keep only these two titles, memberships and adjacent item keys."""
    if not isinstance(snapshot, dict) or set(snapshot) != {parent, child}:
        raise ValueError("桌面返回的聊天编号与交接记录不一致")
    result = {}
    for thread_id in (parent, child):
        row = snapshot[thread_id]
        if (row.get("hostId") != "local" or not row.get("cwd") or path_key(row["cwd"]) != path_key(cwd)
                or not isinstance(row.get("title"), str) or not row["title"].strip()):
            raise ValueError("无法核实两条本地聊天的名称和工作目录")
        section = row["section"]
        project = row["project"]
        if row.get("projectKnown") is False:
            # Old chats can be outside the desktop's bounded Recents page.
            with AppServer(_desktop_binary()) as server:
                metadata = server.call("thread/read", {"threadId":thread_id, "includeTurns":False})["thread"]
            if metadata["id"] != thread_id or path_key(metadata["cwd"]) != path_key(cwd) or "projectId" not in metadata:
                raise ValueError("无法核实聊天的项目归属")
            project = metadata["projectId"]
        if section is not None and not isinstance(section, str):
            raise ValueError("无效的侧栏分组")
        if project is not None and not isinstance(project, str):
            raise ValueError("无效的项目编号")
        # Only move project membership between existing local projects rooted at
        # this exact directory. Keep the worker's filesystem permissions intact.
        project_path = row.get("projectPath")
        project_safe = project is None or (project_path and path_key(project_path) == path_key(cwd))
        project_manual = bool(project and row["chatsManual"])
        order = _project_order(project, cwd) if project_manual else None
        project_next = "?"
        if order and thread_id in order:
            i = order.index(thread_id)
            project_next = LOCAL_ITEM + order[i + 1] if i + 1 < len(order) else None
        result[thread_id] = {
            "title": row["title"], "section": section,
            "sectionManual": bool(section and (section != "pinned" or row["pinnedManual"])),
            "sectionNext": row["sectionNext"], "project": project, "projectManual": project_manual,
            "projectNext": project_next, "projectSafe": bool(project_safe),
            "chatsManual": row["chatsManual"], "pinnedManual": row["pinnedManual"],
        }
    return result


def _thread_anchor(key):
    if not isinstance(key, str) or not key.startswith(LOCAL_ITEM):
        return None
    try:
        return str(UUID(key[len(LOCAL_ITEM):]))
    except ValueError:
        return None


def _moves(original, parent, child, field, notes):
    first, second = child, parent
    manual, neighbor = field + "Manual", field + "Next"
    if original[first][field] == original[second][field] and not original[first][manual]:
        return []
    if field == "project" and original[first][field] != original[second][field]:
        if not all(r["projectSafe"] for r in original.values()):
            notes.append("项目成员关系涉及不同目录，已保留桌面现有项目归属。")
            return []
    if field == "project" and any(r[manual] and r[neighbor] == "?" for r in original.values()):
        notes.append("桌面未提供此项目的手动排序，精确行位未核实。")
        return [{"id":moving, "field":field, "value":original[donor][field]}
                for moving, donor in ((first, second), (second, first))
                if original[moving][field] != original[donor][field]]
    def can_restore(slot):
        return not slot[manual] or slot[neighbor] is None or bool(_thread_anchor(slot[neighbor]))
    if not can_restore(original[first]) and can_restore(original[second]):
        first, second = second, first
    steps = []
    for moving, donor in ((first, second), (second, first)):
        target = original[donor]
        step = {"id":moving, "field":field, "value":target[field]}
        if target[manual]:
            # Move the first chat immediately before the other one. Moving the
            # other chat away then leaves the first exactly in its old seat.
            key = LOCAL_ITEM + donor if moving == first else target[neighbor]
            if moving == second and key == LOCAL_ITEM + second:
                key = LOCAL_ITEM + first
            if key is None or _thread_anchor(key):
                step["before"] = key
            else:
                notes.append("桌面未提供这处手动排序的可定位相邻聊天，只核验归类。")
        steps.append(step)
    return steps


def _titles(original, parent, child):
    # Receipts and already-started plans from older versions have no acceptance time.
    return {child:original[parent]["title"],
            parent:original[parent].get("retiredTitle", original[child]["title"])}


def _plan(original, parent, child):
    notes = []
    steps = [{"id":thread, "field":"title", "value":title}
             for thread, title in _titles(original, parent, child).items()]
    steps += _moves(original, parent, child, "section", notes)
    steps += _moves(original, parent, child, "project", notes)
    if any(not r["section"] and not r["projectManual"] for r in original.values()):
        notes.append("普通聊天列表由桌面排序，不能固定显示行号。")
    if any(r["section"] == "pinned" and not r["pinnedManual"] for r in original.values()):
        notes.append("置顶列表按更新时间排序，显示行号由桌面决定。")
    return steps, notes


def _matches(row, step):
    key = step["field"]
    return row[key] == step["value"] and ("before" not in step or row[key + "Next"] == step["before"])


def _action(step):
    args = {"threadId":step["id"]}
    key = step["field"]
    if key == "title":
        return {"tool":"set_thread_title", "arguments":{**args, "title":step["value"]}}
    args["hostId"] = "local"
    args["sectionId" if key == "section" else "projectId"] = step["value"]
    if step.get("before"):
        args["beforeThreadId"] = _thread_anchor(step["before"])
    return {"tool":"move_thread_to_sidebar_section" if key == "section" else "move_thread_to_project",
            "arguments":args}


def next_action(db, token, parent, child, cwd, snapshot, *, accepted_at=None):
    now = _view(snapshot, parent, child, cwd)
    if accepted_at:
        stamp = datetime.fromisoformat(accepted_at).strftime("%Y-%m-%d %H:%M:%S")
        now[parent]["retiredTitle"] = f'{now[parent]["title"]}（{stamp}）'
    db.execute("CREATE TABLE IF NOT EXISTS handoff_sidebar "
               "(token TEXT PRIMARY KEY, original TEXT NOT NULL, progress INTEGER NOT NULL DEFAULT 0, result TEXT)")
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("INSERT OR IGNORE INTO handoff_sidebar(token,original) VALUES(?,?)",
                   (token, json.dumps(now, ensure_ascii=False)))
        original, progress, result = db.execute("SELECT original,progress,result FROM handoff_sidebar WHERE token=?",
                                                 (token,)).fetchone()
        if result:
            return json.loads(result)
        original = json.loads(original)
        steps, notes = _plan(original, parent, child)
        titles = _titles(original, parent, child)
        for thread_id in (parent, child):
            for key in ("title", "section", "project"):
                allowed = ((original[thread_id]["title"], titles[thread_id]) if key == "title"
                           else (original[parent][key], original[child][key]))
                if now[thread_id][key] not in allowed:
                    return {"state":"conflict", "message":"检测到新的名称或归类，已保留用户的改动。工程接手有效。"}
            if any(now[thread_id][k] != original[thread_id][k] for k in ("pinnedManual", "chatsManual")):
                return {"state":"conflict", "message":"桌面的排序方式已改变，已保留当前设置。工程接手有效。"}
        while progress < len(steps) and _matches(now[steps[progress]["id"]], steps[progress]):
            progress += 1
        db.execute("UPDATE handoff_sidebar SET progress=? WHERE token=?", (progress, token))
        if progress < len(steps):
            return {"state":"pending", **_action(steps[progress])}
        verified = True
        for moving, donor in ((child, parent), (parent, child)):
            if now[moving]["title"] != titles[moving] or now[moving]["section"] != original[donor]["section"]:
                return {"state":"conflict", "message":"最终名称或分组与交换计划不一致，工程接手有效。"}
            if now[moving]["project"] != original[donor]["project"]:
                notes.append("项目成员关系未交换。")
                verified = False
            for field in ("section", "project"):
                if original[donor][field + "Manual"]:
                    expected = original[donor][field + "Next"]
                    if expected == LOCAL_ITEM + moving:
                        expected = LOCAL_ITEM + donor
                    if expected == "?" or now[moving][field + "Next"] != expected:
                        notes.append("该手动列表的精确行位未核实。")
                        verified = False
        result = {"state":"complete" if verified else "partial", "notes":list(dict.fromkeys(notes))}
        if "retiredTitle" in original[parent]:
            result["retired_title"] = titles[parent]
        db.execute("UPDATE handoff_sidebar SET result=? WHERE token=?", (json.dumps(result, ensure_ascii=False), token))
        return result


def _section_neighbors(server, section_id, wanted):
    """Read server order, including the case where a neighbor is on the next page."""
    params = {"sectionId": section_id, "sortKey": "section_position", "sortDirection": "asc",
              "limit": 100, "useStateDbOnly": True}
    following = {}
    previous = None
    cursors = set()
    while True:
        page = server.call("thread/list", params)
        for row in page["data"]:
            if previous in wanted:
                following[previous] = LOCAL_ITEM + row["id"]
            previous = row["id"]
        cursor = page.get("nextCursor")
        if not cursor:
            if previous in wanted:
                following[previous] = None
            break
        if wanted <= following.keys():
            break
        if cursor in cursors:
            raise ValueError("分组分页未前进")
        cursors.add(cursor)
        params["cursor"] = cursor
    if not wanted <= following.keys():
        raise ValueError("桌面分组与顺序尚未同步")
    return following


def _picture(server, parent, child, cwd):
    rows = {}
    sections = {}
    for thread_id in (parent, child):
        chat = server.call("thread/read", {"threadId": thread_id, "includeTurns": False})["thread"]
        if chat["id"] != thread_id or path_key(chat["cwd"]) != path_key(cwd):
            raise ValueError("桌面聊天与已核实的接手目录不一致")
        if "section" not in chat or "projectId" not in chat or not chat.get("name"):
            # Older cores or an automatically generated display title need
            # the foreground desktop's actual data, never a guessed name.
            return None
        section = chat["section"]["id"] if chat["section"] else None
        if section:
            sections.setdefault(section, set()).add(thread_id)
        project = chat["projectId"]
        rows[thread_id] = {
            "title": chat["name"], "hostId": "local", "cwd": chat["cwd"],
            "section": section, "sectionNext": None, "pinnedManual": True,
            "project": project, "projectPath": None, "chatsManual": False,
        }
    for section, members in sections.items():
        for thread_id, neighbor in _section_neighbors(server, section, members).items():
            rows[thread_id]["sectionNext"] = neighbor
    for row in rows.values():
        project = row["project"]
        if not project:
            continue
        row["chatsManual"] = bool(_project_order(project, cwd))
        if rows[parent]["project"] != rows[child]["project"]:
            saved = server.call("project/read", {"projectId": project})["project"]
            if saved["id"] == project and len(saved["roots"]) == 1:
                row["projectPath"] = saved["roots"][0]["path"]
    return rows


def _exchange(server, journal, token, parent, child, cwd, *, accepted_at=None):
    previous = None
    for _ in range(10):
        picture = _picture(server, parent, child, cwd)
        if picture is None:
            return {"state": "desktop", "message": "需要前台桌面核实显示名称和分组。"}
        job = next_action(journal, token, parent, child, cwd, picture, accepted_at=accepted_at)
        if job["state"] != "pending":
            return job
        if job == previous:
            raise ValueError("桌面尚未反映上次操作，已保留进度")
        previous = job
        args = job["arguments"]
        target = args["threadId"]
        if target not in (parent, child):
            raise ValueError("操作超出当前交接")
        if job["tool"] == "set_thread_title":
            server.call("thread/name/set", {"threadId": target, "name": args["title"]})
        elif job["tool"] == "move_thread_to_sidebar_section":
            request = {"threadId": target, "sectionId": args["sectionId"]}
            if args.get("beforeThreadId"):
                request["beforeThreadId"] = args["beforeThreadId"]
            server.call("thread/section/move", request)
        elif job["tool"] == "move_thread_to_project":
            if any(row["chatsManual"] for row in picture.values()):
                # Project row order is a foreground preference. The server
                # can change project membership but cannot place that row.
                return {**job, "state": "project_order"}
            server.call("thread/metadata/update", {"threadId": target, "projectId": args["projectId"] or ""})
        else:
            raise ValueError("未知的侧栏操作")
    raise ValueError("桌面交换尚待核对")


def layout_status(db, token, *, only_idle=False):
    row = db.execute("SELECT result,lease_until FROM handoff_layout WHERE token=?", (token,)).fetchone()
    if row and (not only_idle or row[1] <= time.time()):
        return json.loads(row[0]) if row[0] else {"state": "pending"}


def combine(placement, references):
    """Remember verified placement independently while a PR operation is retried."""
    if references is None:
        return placement
    state = placement["state"]
    if state == "complete" or (state in ("partial", "conflict") and references["state"] == "pending"):
        state = references["state"]
    return {**placement, "placement_state": placement["state"], "state": state, "references": references}


def arrange(ledger, journal, token, *, retry=False):
    """Only the current, acknowledged successor may inherit this slot.

    A short lease serializes hooks and command retries without holding the
    engineering ledger's write lock during desktop RPCs.
    """
    db = ledger.db
    now = time.time()
    with ledger._transaction():
        row = db.execute(
            "SELECT h.parent_id,h.child_id,c.cwd,j.attempts,j.lease_until,j.result FROM handoff_layout j "
            "JOIN handoffs h ON j.token=h.token JOIN threads c ON h.child_id=c.id "
            "JOIN threads p ON h.parent_id=p.id WHERE j.token=? AND h.state='complete' "
            "AND p.state='retired' AND p.child=c.id AND c.state='active' AND c.parent=p.id", (token,)
        ).fetchone()
        if not row:
            return {"state": "inactive", "message": "接手关系已变化，保留当前侧栏。"}
        parent, child, cwd, attempts, lease, raw = row
        result = json.loads(raw) if raw else {"state": "pending"}
        if result["state"] in ("complete", "partial", "conflict") or lease > now:
            return result
        links = result.get("references")
        if not retry and (attempts >= 3 or (result["state"] != "pending" and (links or {}).get("state") != "pending")):
            return result
        info = ledger.handoff(token)
        packet = info["packet"]
        if "references" in packet and not links:
            links = {"state": "pending", "expected": packet["references"].get("count"), "verified": 0}
        result.pop("references", None)
        result["state"] = result.pop("placement_state", result["state"])
        until = now + 30
        db.execute("UPDATE handoff_layout SET attempts=attempts+1,lease_until=? WHERE token=?", (until, token))
    try:
        # Keep time for the hook to hand the work packet to the model even
        # when the desktop is slow. Stop can resume an unfinished operation.
        deadline = time.monotonic() + 7
        with AppServer(_desktop_binary(timeout=4), deadline=deadline) as server:
            try:
                if result["state"] not in ("complete", "partial", "conflict"):
                    result = _exchange(server, journal, token, parent, child, cwd, accepted_at=info.get("accepted_at"))
            finally:
                # A failed rename must not prevent an independently verified
                # pair from receiving its review links.
                if links and links["state"] == "pending":
                    links = restore(server, parent, child, cwd, packet["references"])
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError, queue.Empty, sqlite3.Error) as error:
        reason = str(error)[:160] if isinstance(error, ValueError) else type(error).__name__
        if result["state"] not in ("complete", "partial", "conflict"):
            result = {"state": "pending", "message": f"名称和位置待复核（{reason}）。"}
    result = combine(result, links)
    db.execute("UPDATE handoff_layout SET result=?,lease_until=0 WHERE token=? AND lease_until=?",
               (json.dumps(result, ensure_ascii=False), token, until))
    return result
