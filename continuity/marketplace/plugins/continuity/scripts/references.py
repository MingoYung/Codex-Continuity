"""Local thread metadata only. Never infer a PR from chat text or a remote."""
import json
from pathlib import Path
import queue
import re
import time
from urllib.parse import urlsplit

from packet import SECRET, _git
from paths import path_key


RPC_ERRORS = (OSError, ValueError, KeyError, TypeError, queue.Empty)
HOST = r"[a-zA-Z0-9.-]+"
SEGMENT = r"[a-zA-Z0-9_.-]+"
REVIEW = re.compile(
    rf"https://({HOST})/({SEGMENT}(?:/{SEGMENT})*)/({SEGMENT})/(pull|-/merge_requests)/([1-9][0-9]{{0,15}})/?"
)


def _clean(value, limit=1024):
    return (isinstance(value, str) and 0 < len(value) <= limit and value.isprintable()
            and not SECRET.search(value))


def safe_origin(raw):
    """Strip credentials, query and fragment. Exclude custom transports and local paths."""
    if not isinstance(raw, str) or not raw.isprintable() or len(raw) > 4096:
        return None
    if re.fullmatch(rf"git@{HOST}:{SEGMENT}(?:/{SEGMENT})+", raw):
        return raw if _clean(raw) else None
    try:
        url = urlsplit(raw)
        if (url.scheme not in ("https", "http", "ssh", "git") or not re.fullmatch(HOST, url.hostname or "")
                or not re.fullmatch(rf"/{SEGMENT}(?:/{SEGMENT})+/?", url.path)):
            return None
        user = "git@" if url.scheme == "ssh" and url.username == "git" else ""
        port = f":{url.port}" if url.port is not None else ""
        value = f"{url.scheme}://{user}{url.hostname}{port}{url.path}"
        return value if _clean(value) else None
    except ValueError:
        return None


def _git_info(data):
    out = {}
    if not isinstance(data, dict):
        return out
    origin = safe_origin(data.get("originUrl"))
    if origin:
        out["originUrl"] = origin
    if _clean(data.get("branch")) and not any(c.isspace() for c in data["branch"]):
        out["branch"] = data["branch"]
    sha = data.get("sha")
    if isinstance(sha, str) and re.fullmatch(r"[0-9a-fA-F]{40}(?:[0-9a-fA-F]{24})?", sha):
        out["sha"] = sha
    return out


def _origin(cwd):
    raw = _git(cwd, ["config", "--local", "--get", "remote.origin.url"], 4096)
    return safe_origin(raw.decode("utf-8", "replace").strip()) if raw else None


def local_git(refs, workspace, workdir):
    """A checkout is authoritative. A separate run directory never changes the chat's repo."""
    if workspace.get("root"):
        refs["git"] = _git_info({"originUrl": _origin(workspace["root"]),
                                 "branch": workspace.get("branch"), "sha": workspace.get("head")})
    if path_key(workdir) != path_key(workspace["cwd"]):
        origin = _origin(workdir)
        if origin and origin != refs["git"].get("originUrl"):
            refs["workdir_origin"] = origin


def _review(row):
    # Match both the desktop's repository-qualified key and the attached URL.
    # A null root and headBranch are normal for explicit links outside a checkout.
    payload = row.get("payload")
    if not isinstance(payload, dict) or not _clean(payload.get("url")):
        return None
    match = REVIEW.fullmatch(payload["url"])
    if not match:
        return None
    host, owner, repo, kind, number = match.groups()
    if (kind == "pull" and "/" in owner) or any(p in (".", "..") for p in [*owner.split("/"), repo]):
        return None
    key = json.dumps([host.lower(), owner.lower(), repo.lower(), int(number)], separators=(",", ":"))
    if row.get("identityKey") != key:
        return None
    root, branch = payload.get("root"), payload.get("headBranch")
    if (root is not None and (not _clean(root, 32767) or not Path(root).is_absolute())
            or branch is not None and not _clean(branch)):
        return None
    return key, {"url": payload["url"], "root": root, "headBranch": branch}


def _list(server, thread_id):
    items, timestamps, cursors, skipped = {}, {}, set(), 0
    params = {"threadId": thread_id, "limit": 100}
    while True:
        page = server.call("thread/attachment/list", params)
        for row in page["data"]:
            if row["attachmentType"] != "pull_request":
                continue
            parsed = _review(row)
            if not parsed:
                skipped += 1
                continue
            key, payload = parsed
            items[key] = payload
            timestamps[key] = int(row.get("createdAt", 0))
        cursor = page.get("nextCursor")
        if not cursor:
            # The sidebar considers recent attachments first. Use the same
            # stable order for the bounded excerpt shown to the new worker.
            return {k: items[k] for k in sorted(items, key=timestamps.get, reverse=True)}, skipped
        if cursor in cursors:
            raise ValueError("PR 分页未前进")
        cursors.add(cursor)
        params["cursor"] = cursor


def capture(server, thread):
    refs = {"git": _git_info(thread.get("gitInfo"))}
    try:
        items, skipped = _list(server, thread["id"])
        urls = [p["url"] for p in items.values()]
        # A large collection can still be copied natively at receipt. Do not
        # let it exhaust the packet budget or the first model input.
        if sum(map(len, urls)) <= 100000:
            refs["urls"] = urls
        refs["count"] = len(urls)
        refs["skipped"] = skipped
    except RPC_ERRORS:
        refs["unavailable"] = True
    return refs


def _read(server, tid, cwd):
    row = server.call("thread/read", {"threadId": tid, "includeTurns": False})["thread"]
    if row["id"] != tid or path_key(row["cwd"]) != path_key(cwd):
        raise ValueError("聊天与原目录不一致")
    return row


def _fill_git(server, target, cwd, expected):
    """Only fill missing values. A different checkout must keep its own identity."""
    if not expected:
        return "none"
    current = target.get("gitInfo") or {}
    known = _git_info(current)
    if any(current.get(k) and known.get(k) != v for k, v in expected.items()):
        return "conflict"
    missing = {k: v for k, v in expected.items() if not current.get(k)}
    if missing:
        server.call("thread/metadata/update", {"threadId": target["id"], "gitInfo": missing})
        known = _git_info(_read(server, target["id"], cwd).get("gitInfo"))
    return "verified" if expected.items() <= known.items() else "pending"


def _add_missing(server, child, live, have):
    missing = [key for key in live if key not in have]
    last_created = None
    for key in reversed(missing):
        # Native createdAt is assigned by the server in whole seconds. Make
        # the latest source link distinct from the batch without rewriting
        # timestamps, touching existing links, or waiting per attachment.
        if key == next(iter(live)) and last_created is not None:
            wait = last_created + 1.02 - time.time()
            if 0 < wait <= 1.02:
                time.sleep(wait)
        result = server.call("thread/attachment/add", {"threadId": child, "attachmentType": "pull_request",
                                                        "identityKey": key, "payload": live[key]})
        if result and result.get("outcome") == "created":
            last_created = result["attachment"]["createdAt"]


def restore(server, parent, child, cwd, refs):
    """Called only under the confirmed successor's layout lease. Never remove a link."""
    report = {"state": "pending", "verified": 0, "expected": refs.get("count"), "git": "pending"}
    try:
        source, target = (_read(server, tid, cwd) for tid in (parent, child))
        if parent == child or source["projectId"] != target["projectId"]:
            raise ValueError("接手项目不一致")
        try:
            report["git"] = _fill_git(server, target, cwd, refs["git"])
        except RPC_ERRORS:
            # A core lacking the Git patch endpoint may still support reviews.
            pass
        live, skipped = _list(server, parent)
        # A link explicitly detached during handoff must not be resurrected.
        changed = ("urls" in refs and set(refs["urls"]) != {p["url"] for p in live.values()})
        report.update(expected=len(live), skipped=skipped, source_changed=changed)
        have, _ = _list(server, child)
        _add_missing(server, child, live, have)
        if live:
            have, _ = _list(server, child)
        matched = [key for key in live if key in have and live[key]["url"].lower() == have[key]["url"].lower()]
        report["verified"] = len(matched)
        mismatch = any(have[key] != live[key] for key in matched)
        if len(matched) != len(live) or report["git"] == "pending":
            report["message"] = "部分 Git 或 PR 关联尚未回读确认。"
        elif skipped or changed or mismatch or report["git"] == "conflict":
            report.update(state="partial", message="来源已变动、包含无法验证的关联或与接手聊天冲突，已保留现有记录。")
        else:
            report["state"] = "complete"
    except RPC_ERRORS:
        report["message"] = "Git 或 PR 关联暂未核实，保留原记录，接手聊天可以续办。"
    return report
