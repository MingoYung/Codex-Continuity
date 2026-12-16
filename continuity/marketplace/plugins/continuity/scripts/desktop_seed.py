"""Prepare an idle, exact-directory local thread. The desktop delivers its first task."""

import hashlib
import json
import os
from pathlib import Path
import queue
import re
import sqlite3
import subprocess
import threading
import time
from uuid import UUID
from paths import path_key as _path_key


def _desktop_binary(timeout=12):
    if os.name != "nt":
        raise ValueError("此系统尚未验证桌面后端路径")
    powershell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    query = "(Get-AppxPackage -Name OpenAI.Codex | Select-Object -First 1).InstallLocation"
    result = subprocess.run([str(powershell), "-NoProfile", "-NonInteractive", "-Command", query],
                            capture_output=True, timeout=timeout, check=True,
                            creationflags=subprocess.CREATE_NO_WINDOW)
    binary = Path(os.fsdecode(result.stdout.strip())) / "app/resources/codex.exe"
    if not binary.is_absolute() or not binary.is_file():
        raise ValueError("未找到已安装桌面版的后端")
    return binary


class AppServer:
    def __init__(self, binary, *, deadline=None):
        self.deadline = deadline
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(("CODEX_THREAD_", "CODEX_SESSION_", "CODEX_INTERNAL_ORIGINATOR"))}
        self.proc = subprocess.Popen([str(binary), "app-server", "--stdio"], env=env,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, text=True, encoding="utf-8",
                                     creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.seq = 0
        self.messages = queue.Queue()
        def receive():
            try:
                for line in self.proc.stdout:
                    self.messages.put(json.loads(line))
            finally:
                self.messages.put(None)
        self.reader = threading.Thread(target=receive, daemon=True)
        self.reader.start()

    def __enter__(self):
        try:
            self.call("initialize", {"clientInfo": {"name": "continuity-local", "version": "1.0.9"},
                                     "capabilities": {"experimentalApi": True}})
            self._send({"method": "initialized"})
        except Exception:
            self.close()
            raise
        return self

    def _send(self, message):
        self.proc.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()

    def call(self, method, params):
        deadline = time.monotonic() + 18
        if self.deadline is not None:
            deadline = min(self.deadline, deadline)
        if time.monotonic() >= deadline:
            raise TimeoutError("桌面操作超时")
        self.seq += 1
        self._send({"id": self.seq, "method": method, "params": params})
        while True:
            item = self.messages.get(timeout=max(0, deadline - time.monotonic()))
            if item is None:
                raise OSError("桌面后端已断开")
            if "method" in item and "id" in item:
                # The seeding client runs no turn and grants no tool/approval requests.
                self._send({"id": item["id"], "error": {"code": -32601, "message": "Not supported"}})
            elif item.get("id") == self.seq:
                if "error" in item:
                    raise ValueError("桌面后端拒绝了 " + method)
                return item["result"]

    def close(self):
        try:
            self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        self.reader.join(timeout=2)
        self.proc.stdout.close()

    def __exit__(self, *_):
        self.close()


def active_rollout(thread_id):
    with AppServer(_desktop_binary()) as server:
        thread = server.call("thread/read", {"threadId":thread_id, "includeTurns":False})["thread"]
    if thread.get("id") != thread_id or not thread.get("path") or not os.path.isabs(thread["path"]):
        raise ValueError("桌面未返回当前会话的记录位置")
    return thread["path"]


def _source(transcript_path, parent_id, cwd, model):
    from ledger import find_transcript, _header
    trusted = find_transcript(parent_id)
    if transcript_path and _path_key(transcript_path) != _path_key(trusted):
        raise ValueError("父会话记录位置不一致")
    last = None
    with open(trusted, "rb") as stream:
        meta, _, _ = _header(stream, parent_id, cwd)
        # A large payload may contain compressed history or tool output. Only parse
        # turn_context lines, never send transcripts or raw tool output into the seed.
        for line in stream:
            if b'"turn_context"' not in line[:300]:
                continue
            record = json.loads(line)
            if record.get("type") == "turn_context":
                last = record["payload"]
    if not last or last.get("model") != model or _path_key(last["cwd"]) != _path_key(cwd):
        raise ValueError("无法核对当前模型或工作目录")
    return meta, last


def _normalized_policy(policy):
    def camel(s):
        return re.sub(r"[-_]([a-z])", lambda m: m[1].upper(), s)
    flat = {camel(k): v for k, v in policy.items()}
    flat["type"] = camel(flat["type"])
    if flat["type"] in ("workspaceWrite", "readOnly"):
        flat.setdefault("networkAccess", False)
    if flat["type"] == "workspaceWrite":
        flat["writableRoots"] = sorted(_path_key(p) for p in flat.get("writableRoots", []))
        flat.setdefault("excludeTmpdirEnvVar", False)
        flat.setdefault("excludeSlashTmp", False)
    return flat


def _placement(client, thread_id, cwd):
    thread = client.call("thread/read", {"threadId": thread_id, "includeTurns": False})["thread"]
    if (thread["id"] != thread_id or "projectId" not in thread
            or _path_key(thread["cwd"]) != _path_key(cwd) or not Path(cwd).is_dir()):
        raise ValueError("桌面无法确认原有工作目录和项目归属")
    return thread


def _provision(binary, cwd, model, meta, turn, short_id, requested_project=None):
    profile = (turn.get("active_permission_profile") or {}).get("id")
    approval = turn.get("approval_policy")
    old_sandbox = turn.get("sandbox_policy") or {}
    legacy_mode = old_sandbox.get("type")
    if (not isinstance(approval, str) or not old_sandbox or
            (not profile and (not isinstance(turn.get("permission_profile"), dict) or
                              legacy_mode not in {"read-only", "workspace-write", "danger-full-access"}))):
        raise ValueError("当前权限配置无法完整重建")
    args = {"cwd": str(cwd), "model": model, "approvalPolicy": approval,
            "ephemeral": False, "threadSource": "user"}
    if profile:
        args["permissions"] = profile
    else:
        args["sandbox"] = legacy_mode
    if meta.get("runtime_workspace_roots"):
        args["runtimeWorkspaceRoots"] = meta["runtime_workspace_roots"]
    if meta.get("model_provider"):
        args["modelProvider"] = meta["model_provider"]
    if turn.get("approvals_reviewer"):
        args["approvalsReviewer"] = turn["approvals_reviewer"]
    with AppServer(binary) as client:
        # The saved project may have several roots or the parent may work in
        # a subdirectory. Preserve its actual assignment and cwd independently.
        project = _placement(client, meta["id"], cwd)["projectId"]
        if requested_project is not None and project != requested_project:
            raise ValueError("所选项目与原聊天实际归属不符")
        if project is not None:
            args["projectId"] = project
        result = client.call("thread/start", args)
        child = str(UUID(result["thread"]["id"]))
        if (_path_key(result["cwd"]) != _path_key(cwd) or _path_key(result["thread"]["cwd"]) != _path_key(cwd)
                or result["thread"]["projectId"] != project or result.get("model") != model
                or result.get("approvalPolicy") != approval
                or _normalized_policy(result["sandbox"]) != _normalized_policy(turn["sandbox_policy"])
                or (profile and (result.get("activePermissionProfile") or {}).get("id") != profile)
                or (args.get("modelProvider") and result.get("modelProvider") != args["modelProvider"])
                or (args.get("approvalsReviewer") and result.get("approvalsReviewer") != args["approvalsReviewer"])
                or (args.get("runtimeWorkspaceRoots") and
                    sorted(map(_path_key, result.get("runtimeWorkspaceRoots", []))) !=
                    sorted(map(_path_key, args["runtimeWorkspaceRoots"])))):
            raise ValueError("新会话的工作目录、模型或权限与原会话不一致")
        settings = {"threadId": child}
        from ledger import turn_effort
        effort = turn_effort(turn)
        if effort:
            settings["effort"] = effort
        if turn.get("disabled_plugin_ids"):
            settings["disabledPluginIds"] = turn["disabled_plugin_ids"]
        if len(settings) > 1:
            client.call("thread/settings/update", settings)
        client.call("thread/name/set", {"threadId": child, "name": "工程交接 · " + short_id})
        # Materialize the new thread without invoking the model. This visible neutral
        # marker gives the desktop a persistent recipient for the first real message.
        note = {"type": "message", "role": "assistant", "content": [
            {"type": "output_text", "text": "已准备接收工程交接。交接编号 " + short_id}]}
        client.call("thread/inject_items", {"threadId": child, "items": [note]})
    return child


def seed(*, cwd, prompt, model, token, data_dir, parent_id=None, transcript_path=None, project_id=None,
         expected_effort=None):
    """Prepare an idle recipient. Only the desktop can deliver its first task after publication."""
    if not re.fullmatch(r"[a-zA-Z0-9_-]{16,128}", token) or not os.path.isabs(cwd):
        raise ValueError("交接编号或目录无效")
    if not Path(cwd).is_dir():
        return {"mode": "unavailable", "reason": "原工作目录不可用，请核对原路径"}
    token_key = hashlib.sha256(token.encode("ascii")).hexdigest()
    parent = parent_id or os.environ.get("CODEX_THREAD_ID")
    db = sqlite3.connect(Path(data_dir) / "desktop-seeds.sqlite3", isolation_level=None, timeout=8)
    try:
        db.execute("CREATE TABLE IF NOT EXISTS seeds (id TEXT PRIMARY KEY, child TEXT, reason TEXT)")
        insert = db.execute("INSERT OR IGNORE INTO seeds VALUES (?,NULL,NULL)", (token_key,))
        if insert.rowcount:
            try:
                meta, turn = _source(transcript_path, str(UUID(parent)), cwd, model)
                from ledger import turn_effort
                if (turn_effort(turn) == "persistent") != (expected_effort == "persistent"):
                    raise ValueError("原聊天的持续模式已变化，请在原聊天重新核对")
                child = _provision(_desktop_binary(), cwd, model, meta, turn, token_key[:8], project_id)
                db.execute("UPDATE seeds SET child=? WHERE id=?", (child, token_key))
            except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError, queue.Empty) as exc:
                reason = str(exc) if isinstance(exc, ValueError) else type(exc).__name__
                db.execute("UPDATE seeds SET reason=? WHERE id=?", (reason[:250], token_key))
        child, reason = db.execute("SELECT child,reason FROM seeds WHERE id=?", (token_key,)).fetchone()
        if child:
            # Verify persisted placement from another process on first use AND
            # on retries. A stale or moved target must not receive the packet.
            try:
                with AppServer(_desktop_binary()) as reader:
                    source = _placement(reader, parent, cwd)
                    project = source["projectId"]
                    recipient = _placement(reader, child, cwd)
                    if ((project_id is not None and project_id != project)
                            or recipient["projectId"] != project):
                        raise ValueError("接手聊天与原聊天的项目归属不一致")
                    if expected_effort == "persistent" or recipient.get("reasoningEffort") == "persistent":
                        if recipient.get("reasoningEffort") != expected_effort or recipient.get("model") != model:
                            raise ValueError("接手聊天的模型或持续模式与原任务不符")
                    from references import capture
                    references = capture(reader, source)
            except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError, queue.Empty) as exc:
                return {"mode": "unavailable", "reason": str(exc) if isinstance(exc, ValueError) else type(exc).__name__}
            return {"mode": "existing", "thread_id": child, "prompt": prompt, "cwd": str(cwd), "project_id": project,
                    "url": "codex://threads/" + child, "references": references}
        if reason is None:
            return {"mode": "pending", "reason": "接手会话正在创建或上次创建未完成，请核对交接记录。"}
        return {"mode": "unavailable", "reason": reason}
    finally:
        db.close()
