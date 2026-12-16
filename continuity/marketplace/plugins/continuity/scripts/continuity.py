"""Codex desktop continuity hooks and the small command-line surface used by agents."""

import argparse
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import sqlite3
import sys
from uuid import UUID, uuid4
from urllib.parse import unquote

# The launcher uses isolated Python. Explicitly import sibling modules from this plugin.
SCRIPT = Path(__file__).resolve()
sys.dont_write_bytecode = True
sys.path.insert(0, str(SCRIPT.parent))

from ledger import Ledger, LedgerError
import image_history as images
from packet import compact_context, make_packet, render_packet, workspace_snapshot
from paths import execution_paths, location_signature, path_key
from sidebar import arrange, combine, layout_status


MARKER = "CODEX_CONTINUITY_HANDOFF "
REVIEW = "CODEX_CONTINUITY_REVIEW"
TOKEN = re.compile(r"[a-f0-9]{32}")
PHASES = ("active", "planning", "paused", "awaiting_user", "complete")


class ProtocolError(ValueError):
    pass


def data_root(override=None):
    path = override or os.environ.get("CODEX_CONTINUITY_DATA")
    if path:
        return Path(path).expanduser().resolve()
    return Path(os.environ.get("CODEX_HOME", Path.home() / ".codex")) / "continuity"


def encode(value):
    return json.dumps(value, ensure_ascii=False)


def context(event, text):
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": text}}


def block(event, reason):
    if event == "PreToolUse":
        return {"hookSpecificOutput": {"hookEventName": event, "permissionDecision": "deny", "permissionDecisionReason": reason}}
    return {"decision": "block", "reason": reason}


def seed_prompt(token, directory=None):
    bootstrap = cli(directory, "", "", "receive", "--token", token) if directory else ""
    return (f"{MARKER}{token}\n"
            "请接手原聊天的持续职责、后续任务和未完成验收。收到工程接手结果后，核对原始要求、"
            "未提交改动和最近验证，在本轮直接继续已获授权的下一步。"
            + (f"若没有收到接手结果或核对提示，从本会话工作目录运行下面的领取命令，并按返回状态处理：\n{bootstrap}\n" if bootstrap else "")
            + "如果插件提示凭据无效，请停在当前消息，不执行工程操作。")


def marker_of(prompt):
    first = prompt.splitlines()[0] if isinstance(prompt, str) and prompt else ""
    if first.startswith(MARKER) and TOKEN.fullmatch(first[len(MARKER):]):
        return first[len(MARKER):]
    return None


def cli(directory, sid, turn, *args):
    parts = [sys.executable, "-B", "-I", "-X", "utf8", str(SCRIPT), "--data", str(directory)]
    if sid:
        parts.extend(("--session", sid))
    if turn:
        parts.extend(("--turn", turn))
    parts.extend(args)
    if os.name == "nt":
        return "& " + " ".join("'" + str(p).replace("'", "''") + "'" for p in parts)
    return shlex.join(parts)


class HookEvents:
    """Turn and send markers are separate from the transcript's compaction counts."""

    def __init__(self, directory):
        self.db = sqlite3.connect(Path(directory) / "hook-events.sqlite3", timeout=2)
        self.db.execute("CREATE TABLE IF NOT EXISTS turns (id TEXT PRIMARY KEY, turn TEXT, mode TEXT)")
        self.db.execute("CREATE TABLE IF NOT EXISTS once_only (action TEXT, id TEXT, PRIMARY KEY(action,id))")
        self.db.execute("CREATE TABLE IF NOT EXISTS preparations "
                        "(request TEXT PRIMARY KEY, session TEXT NOT NULL, token TEXT NOT NULL UNIQUE, notice TEXT)")

    def turn(self, sid):
        row = self.db.execute("SELECT turn,mode FROM turns WHERE id=?", (sid,)).fetchone()
        return row or ("", "")

    def observe(self, sid, turn, mode):
        previous, old_mode = self.turn(sid)
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO turns VALUES(?,?,?)", (sid, turn or previous, mode or old_mode))

    def once(self, action, identifier):
        with self.db:
            changed = self.db.execute("INSERT OR IGNORE INTO once_only VALUES(?,?)", (action, identifier)).rowcount
        return changed == 1

    def signal_once(self, state, stage):
        """Atomically mark the entire consecutive streak, including later overlaps."""
        sid = state["id"]
        scan = state["images"]
        retry = state["reconnect"]
        key = sid+":"+str(scan["episode"])
        size = scan["bytes"]>images.HANDOFF
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            def fresh(action, marker):
                return self.db.execute("INSERT OR IGNORE INTO once_only VALUES(?,?)",
                                       (action,marker)).rowcount == 1
            known = False
            if retry["triggered"]:
                for digest in retry["series"]:
                    known |= not fresh("reconnect:"+stage,sid+":"+digest)
                    if stage=="review":
                        fresh("reconnect:resume",sid+":"+digest)
                # Migrate the old per-image review marker only once. New
                # independent streaks must never be keyed to image episodes.
                if stage!="dispatch" and scan["episode"] and self.db.execute(
                        "SELECT 1 FROM once_only WHERE action='images:retries' AND id=?",(key,)).fetchone():
                    known |= fresh("reconnect:migrated:"+stage,key)
                    if stage=="review":
                        fresh("reconnect:migrated:resume",key)
            if size and stage!="dispatch":
                known |= not fresh("images:bytes" if stage=="review" else "images:resume",key)
                if stage=="review":
                    fresh("images:resume",key)
            if stage=="dispatch":
                # A later independent threshold can still authorise a new
                # attempt even if retries have continued since a failed seed.
                if size:
                    known &= not fresh("dispatch:size",key)
                if state["normal_count"]>=state["threshold"]:
                    known &= not fresh("dispatch:count",sid+":"+str(state["normal_count"]))
            return not known

    def user_revision(self, sid):
        return self.db.execute("SELECT COUNT(*) FROM once_only WHERE action=?",
                               ("user-prompt:"+sid,)).fetchone()[0]

    def prepare(self, sid, request):
        key = hashlib.sha256(encode([sid, request]).encode()).hexdigest()
        with self.db:
            self.db.execute("INSERT OR IGNORE INTO preparations(request,session,token) VALUES(?,?,?)",
                            (key, sid, uuid4().hex))
            return self.db.execute("SELECT token FROM preparations WHERE request=?", (key,)).fetchone()[0]

    def notify_failure(self, token, message):
        with self.db:
            self.db.execute("UPDATE preparations SET notice=? WHERE token=? AND notice IS NULL", (message, token))

    def take_notice(self, sid):
        if not self.db.execute("SELECT 1 FROM preparations WHERE session=? AND notice<>'' LIMIT 1", (sid,)).fetchone():
            return None
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            # A later attempt supersedes old failures even when it has no notice.
            row = self.db.execute("SELECT notice FROM preparations WHERE session=? "
                                  "ORDER BY rowid DESC LIMIT 1", (sid,)).fetchone()
            if row:
                self.db.execute("UPDATE preparations SET notice='' WHERE session=? AND notice<>''", (sid,))
                return row[0]


def eligible(state, checkpoint):
    return (state["state"] == "active" and state.get("synced", True) and not state.get("burst")
            and (state.get("normal_count", state["count"]) >= state["threshold"]
                 or checkpoint.get("drift") == "persistent"
                 or state.get("images",{}).get("level") == "handoff"))


def display_packet(info):
    note = images.reference_note(info["packet"].get("image_references"))
    return images.plain(info["packet_text"]) + ("\n" + note if note else "")


def signal_reason(state):
    reasons = []
    if state["reconnect"]["triggered"]:
        reasons.append("同一会话连续两组重连均有握手成功、完整重发、约 80 秒后响应流中断并回退到 HTTP 的证据。重连独立触发交接检查。")
    if state["images"]["bytes"]>images.HANDOFF:
        reasons.append("内联图片体积已严格超过 20 MiB。")
    return "".join(reasons)


def signal_prompt(directory, state, marks, turn, *, compact=False):
    """Preparation and enhanced monitoring are silent. Only a transfer gets a review."""
    scan = state["images"]
    level = scan["level"]
    observed, mode = marks.turn(state["id"])
    if (level!="handoff" or state["state"]!="active" or state["burst"]
            or mode=="plan" or not turn or observed!=turn or turn!=state.get("turn_id")
            or (state["managed_seed"] and not state["parent"])):
        return ""
    if not marks.signal_once(state,"review"):
        return ""
    description = ""
    if scan["count"] or scan["partial"]:
        description = (f"已核实 {scan['count']} 张内联图片合计 {scan['bytes']:,} 字节。"
                       "保留原图和原会话。只交接必要文字和已有本地路径，禁止复制、加载或重发历史图片。"
                       "缺少可靠路径时记录待核实项。")
    return signal_reason(state) + description + ("按本次压缩的交接步骤办理。" if compact else
                                                  "无需等待下次压缩。" + guidance(directory,state,turn))


def guidance(directory, state, turn):
    base = cli(directory, state["id"], turn, "checkpoint")
    dispatch = cli(directory, state["id"], turn, "dispatch")
    return (f"当前会话有 {state.get('normal_count', state['count'])} 次用于交接判断的压缩，阈值 {state['threshold']}。"
            "在当前工程停点核对最新用户指令、当前验收项、下一步实际动作。若任务已完成、暂停、只需讨论或正在等用户，按用户要求正常收尾。"
            "若仍有获准的未完成工程工作，先收齐在写入的工具、子代理和后台任务。用下面的命令记录真实状态（替换方括号中的文字）：\n"
            f"{base} --phase active --objective '[当前目标]' --unresolved '[未完成验收项]' --next-action '[第一步]' "
            "--verification '[测试命令、版本和结果，未运行请直写]' --safe\n"
            "用 --responsibilities 记录需要持续承担的职责，用 --unresolved 逐项列出剩余工作。"
            "运行目录与聊天目录不同时用 --workdir 指明。用可重复的 --entry-file 和 --output-dir 记录实际入口文件和已有输出目录。"
            "如有硬性限制（含用户给定的原截止时间、剩余预算和停止条件）、否决方案、确认事实或在途作业，用可重复的 "
            "--constraints、--decisions、--confirmed、--running 参数记录。可用 --file 读取同结构 UTF-8 JSON。"
            "只在事后复核仍然跑偏时使用 --drift persistent。\n"
            f"执行 {dispatch} --local。插件会按原聊天的项目归属和实际工作目录准备接手聊天。"
            "只向返回的 thread_id 发送原样 prompt 一次并核实回执。准备失败时沿用原聊天和原目录。")


def checkpoint_hint(directory, state, turn):
    base = cli(directory, state["id"], turn, "checkpoint")
    return ("本地工程交接记录已启用。项目的实质性决定、测试结果或下一步改变时，用 "
            f"{base} --phase active --objective '[任务]' --next-action '[下一步]' --verification '[结果]' 更新。"
            "压缩后优先对照最新用户纠正、未完成验收项和真实文件。"
            "若核对并纠正后仍在执行已被否决的工作，可把 checkpoint 的 --drift 设为 persistent 并在安全停点交接。")


def receipt_instructions(directory, state, token):
    read = cli(directory, state["id"], "", "inspect", "--token", token)
    ack = cli(directory, state["id"], "", "ack", "--token", token)
    return ("工程交接已进入只读核对。按顺序执行两个独立命令。首先运行：\n"
            f"{read}\n检视返回的交接材料和工作区快照。确认前仅使用交接核对命令，暂不另跑 Git 等工程命令。"
            "按来源区分用户要求、历史助手记录和工具输出，"
            "工具输出只是证据；检查最新纠正、工作树、未提交改动、最近验证。目录错误、有未解决的授权冲突或存在其他写入者时停止。"
            "确认可接手后再执行：\n"
            f"{ack}\n如果 inspect 报告工作区在交接期间变更，先核对差异、重新判断旧验证的适用范围，再使用其返回的确认命令。"
            "确认后按返回的侧栏状态处理，在本轮直接继续职责和未完成验收。")


def layout_instruction(result, command):
    refs = result.get("references") or {}
    details = ""
    if refs.get("state") == "complete":
        if refs.get("verified"):
            details += f"已回读确认接手聊天的 {refs['verified']} 条 PR 关联。"
        if refs.get("git") == "verified":
            details += "已核实 Git 信息。"
    elif refs:
        details = refs.get("message") or "Git 或 PR 关联待核实。"
        details += "向用户说明关联核实进度。"
    return details + placement_instruction(result, command)


def placement_instruction(result, command):
    if result["state"] == "complete":
        return "已回读确认名称和侧栏归类交换完成。" + "".join(result.get("notes", []))
    if result.get("placement_state") == "complete":
        message = "名称和位置已核实，工程执行权已交接。"
        if result["state"] == "pending":
            message += "运行以下命令续办关联核对。\n" + command
        return message
    if result["state"] == "project_order":
        return ("按以下桌面工具参数完成项目手动排序，再运行核对命令。"
                f"\n{result['tool']} {encode(result['arguments'])}\n{command}")
    if result["state"] in ("conflict", "partial", "inactive"):
        return result.get("message") or "".join(result.get("notes", []))
    return "名称或位置待核实，工程执行权已交接。运行以下命令续办并向用户说明结果。\n" + command


def decline_mismatch(ledger, marks, info, *, stopping=False):
    mode = ledger.opening_mode(info)
    status = (mode or {}).get("state")
    dirty = ledger.status(info["child_id"])["images"]["bytes"] > 0
    if info["state"] != "claimed" or not (dirty or status == "mismatch" or (stopping and status == "pending")):
        return None
    if not ledger.reclaim_pending(info["parent_id"], info["token"]):
        raise ProtocolError("接手状态已改变，先核实当前执行会话。")
    reason = "首轮结束时仍无法核实模型和持续模式" if status == "pending" else "新聊天首轮的模型或持续模式与原聊天不符"
    if dirty:
        reason = "接手聊天已有内联图片，无法确认新会话为空白"
    message = reason + "，已撤回交接。原聊天继续负责，新聊天停止执行。"
    marks.notify_failure(info["token"], message)
    return {"state":"declined", "instruction":message, "opening_mode":mode}


def take_ownership(directory, ledger, marks, info, state, route):
    sid, token = state["id"], info["token"]
    verify_locations(ledger, marks, token, route, sid, state["cwd"])
    def current_request():
        return marks.user_revision(info["parent_id"]) == route["user_revision"]

    if not ledger.complete(token, sid, arrange=True, revision_matches=current_request):
        raise ProtocolError("交接期间有新指令或权限变化，请重新核实当前执行会话。")
    accepted = ledger.handoff(token)
    mode = ledger.opening_mode(accepted)
    command = cli(directory, sid, "", "sidebar", "--token", token)
    result = arrange(ledger, marks.db, token)
    instruction = ("工程已接手。你是当前执行会话，承接持续职责、未完成验收和后续用户指令。"
                   "沿用原工作区、执行文件和输出位置。运行命令时将 workdir 设为记录的运行目录，"
                   "在原位置续写已有文件。禁止仅因接手另建目录、复制工程或新开工作树。"
                   "先按最新要求核对交接材料、未提交改动和验证的适用范围，本轮直接推进下一步，"
                   "不要停在领取回执。若用户已要求暂停或有实际阻塞，遵循最新状态。"
                   + layout_instruction(result, command))
    if (mode or {}).get("state") == "verified":
        instruction += "已核实首轮为持续模式。沿用用户指定的截止时间、预算和停止条件，交接不延长时限。"
    return {"state": "active", "parent": info["parent_id"], "thread": sid, "sidebar": result,
            "opening_mode":mode, "accepted_at":accepted["accepted_at"],
            "locations": info["packet"]["checkpoint"].get("locations"),
            "sidebar_command": command, "instruction": instruction}


def receive_work(directory, ledger, marks, state, token, turn):
    """The real desktop persists current policy before the opening prompt.

    When it has not caught up, or the workspace changed, keep the explicit
    inspect/ack path. A cancelled ticket can never complete in either path.
    """
    sid = state["id"]
    info = ledger.handoff(token)
    if not info or info["child_id"] != sid:
        raise ProtocolError("当前聊天不能领取此交接。")
    if info["state"] == "complete" and state["state"] == "active":
        return {"state": "active", "instruction": "本次工程已接手，沿用当前进度。", "packet": display_packet(info)}
    if info["state"] != "claimed" or state["state"] != "accepting":
        raise ProtocolError("交接已经撤回或由其他聊天接手。")
    declined = decline_mismatch(ledger, marks, info)
    if declined:
        return declined
    route = route_get(marks, token) or {}
    if (route.get("auto_receive") and turn and turn == state.get("turn_id")
            and (ledger.opening_mode(info) or {}).get("state") != "pending"
            and ledger.permission_match(token, sid) is True):
        now = workspace_snapshot(state["cwd"])
        comparison = workspace_comparison(info["packet"]["workspace"], now)
        if now.get("fingerprint") and not comparison["different_fields"]:
            ledger.set_baseline(sid, now)
            receipt = take_ownership(directory, ledger, marks, info, state, route)
            receipt["packet"] = display_packet(info)
            return receipt
    return {"state": "accepting", "instruction": receipt_instructions(directory, state, token)}


def local_status_call(payload, directory, sid):
    args = payload.get("tool_input") or {}
    tool = str(payload.get("tool_name", "")).split("__")[-1]
    if not isinstance(args, dict) or tool not in ("Bash", "exec_command"):
        return False
    return args.get("command", args.get("cmd")) in [cli(directory, sid, "", action) for action in ("status", "stats")]


def desktop_status_call(payload):
    return payload.get("tool_name") in ("mcp__codex_app__list_threads", "mcp__codex_app__read_thread",
                                       "mcp__codex_app__wait_threads")


def separate_caller(path, parent_id):
    """A child or CLI may supply a parent session_id but its own, independently identifiable rollout."""
    if not path:
        return False
    try:
        with Path(path).open("rb") as file:
            header = json.loads(file.readline(1024 * 1024))
        if not isinstance(header, dict) or header.get("type") != "session_meta":
            return False
        meta = header["payload"]
        if not isinstance(meta, dict) or str(UUID(meta["id"])) == parent_id:
            return False
        source = meta.get("source")
        if isinstance(source, str):
            return source in ("cli", "exec")
        if not isinstance(source, dict) or "subagent" not in source:
            return False
        sub = source["subagent"]
        spawn = sub.get("thread_spawn") if isinstance(sub, dict) else None
        return (meta.get("session_id") == parent_id or meta.get("parent_thread_id") == parent_id
                or (isinstance(spawn, dict) and spawn.get("parent_thread_id") == parent_id))
    except (KeyError, ValueError, TypeError, OSError, AttributeError):
        return False


def protected_tool(event, payload, state, directory, marks, ledger):
    tool = str(payload.get("tool_name", ""))
    args = payload.get("tool_input") or {}
    if not isinstance(args, dict):
        args = {}
    sid, status, token = state["id"], state["state"], state.get("token") or state.get("incoming_token") or ""
    name = tool.split("__")[-1]
    cmd = args.get("command", args.get("cmd"))
    if local_status_call(payload, directory, sid):
        return {}
    native = tool.startswith("mcp__codex_app__")
    if desktop_status_call(payload):
        return {}
    if state.get("write_fenced") and status == "paused":
        return block(event, "已经中止这次交接，正在核实执行权。请核对状态后仅在拥有执行权的会话恢复工作。")
    if status == "accepting":
        allowed = [cli(directory, sid, "", action, "--token", token) for action in ("inspect", "ack")]
        allowed.append(cli(directory, "", "", "receive", "--token", token))
        allowed.append(cli(directory, sid, "", "ack", "--token", token, "--reviewed-workspace-change"))
        if name in ("Bash", "exec_command") and cmd in allowed:
            return {}
        return block(event, "接手尚未确认。请先使用工程交接提示里的独立 inspect、ack 命令。")
    if status not in ("dispatching", "claimed", "retired"):
        return {}
    if native and status == "dispatching" and name in ("create_thread", "send_message_to_thread"):
        # Match the exact saved dispatch request, not any call containing its ticket.
        row = marks.db.execute("SELECT action FROM once_only WHERE id=? AND action LIKE 'route:%'", (token,)).fetchone()
        if row:
            route = json.loads(row[0][6:])
            if name == "create_thread":
                matches = (route.get("mode") == "project" and args.get("prompt") == route.get("prompt")
                           and args.get("target") == {"type":"project","projectId":route.get("project_id"),"environment":{"type":"local"}})
            else:
                matches = (route.get("mode") == "existing" and args.get("threadId") == route.get("thread_id")
                           and args.get("message", args.get("prompt")) == route.get("prompt"))
            if route.get("source_effort") == "persistent" and (args.get("thinking") is not None
                    or args.get("model") not in (None, route.get("source_model"))):
                return block(event, "持续模式交接请沿用新聊天保存的模型和推理档位，省略 thinking 和 model 参数。")
            if matches and ledger.permit_send(sid, token):
                return {}
    return block(event, "此会话已移交或正在移交。查看接手回执；发送结果未知时不要重试创建或继续写工作区。")


def handle(payload, directory):
    with ExitStack() as resources:
        return handle_event(payload, directory, resources)


def handle_event(payload, directory, resources):
    event = payload.get("hook_event_name")
    sid = payload.get("session_id")
    prompt = payload.get("prompt", "")
    token = marker_of(prompt) if event == "UserPromptSubmit" else None
    if not sid or payload.get("agent_id") or payload.get("subagent_transcript_path"):
        return block(event, "子代理不能领取主会话交接。") if token else {}
    path = payload.get("transcript_path")
    if not path and event != "PreToolUse":
        if token:
            return block(event, "接手钩子未收到可核实的记录路径。请在新桌面会话使用领取命令。")
        return {}
    ledger = Ledger(directory)
    resources.callback(ledger.close)
    observe_tool = False
    if event == "PreToolUse":
        known = ledger.status(sid,check_retries=False)
        args = payload.get("tool_input") or {}
        if (str(payload.get("tool_name", "")).split("__")[-1] in ("create_thread", "send_message_to_thread")
                and isinstance(args, dict) and marker_of(args.get("prompt") or args.get("message"))
                and (not known or known["state"] != "dispatching")):
            return block(event, "此交接发送请求已过期；请核对当前交接状态。")
        observe_tool = bool(known and known["state"]=="active" and known["desktop"] and path)
        if not observe_tool and (not known or (not known.get("write_fenced") and known["state"] not in ("dispatching", "claimed", "retired", "accepting"))):
            return {}
        if not path:
            return {} if desktop_status_call(payload) or local_status_call(payload, directory, sid) else block(event, "已记录此会话正在移交。可用 status 或 read_thread 核对接手状态。")
    marks = HookEvents(directory)
    resources.callback(marks.db.close)
    if token:
        try:
            verify_locations(ledger, marks, token, route_get(marks, token) or {}, sid, payload.get("cwd"))
        except ProtocolError as error:
            return block(event, str(error))
    try:
        # Prompt submission rechecks the post-revision state below. Pre/post
        # compact have a dedicated compact-resume review. Avoid duplicate probes.
        probe = event in ("PreToolUse","Stop","SessionStart") or (
            event=="UserPromptSubmit" and str(prompt).startswith(REVIEW))
        state = ledger.catch_up(sid, path, cwd=payload.get("cwd"), model=payload.get("model"),
                                budget=0.3 if event in ("Interrupt","PreToolUse") else 4,
                                check_retries=probe)
    except (LedgerError, OSError):
        if event == "PreToolUse":
            if observe_tool and ledger.status(sid,check_retries=False)["state"]=="active":
                return {}
            if separate_caller(path, sid) or desktop_status_call(payload) or local_status_call(payload, directory, sid):
                return {}
            return block(event, "此会话的已记录交接仍有效，本次工具事件的目录或身份无法核实。可读取本地 status。")
        if token:
            return block(event, "新会话的来源或工作目录暂时无法确认。保留原会话交接记录，确认桌面工作区后重试领取。")
        return {}
    managed_receipt = token and state.get("originator") == "continuity-local"
    if not state.get("desktop") and not managed_receipt:
        if event == "PreToolUse":
            return {} if local_status_call(payload, directory, sid) else block(event, "已移交会话的来源发生变化，请先核实本地状态。")
        return block(event, "此接手凭据仅用于原桌面工作区。") if token else {}
    turn = payload.get("turn_id") or state.get("turn_id") or marks.turn(sid)[0]
    if event == "PreToolUse":
        if observe_tool and state["state"]=="active" and payload.get("permission_mode")!="plan":
            message = signal_prompt(directory,state,marks,turn)
            return context(event,message) if message else {}
        return protected_tool(event, payload, state, directory, marks, ledger)
    if event == "Interrupt":
        ledger.interrupt(sid)
        return {}
    if event in ("SessionStart", "UserPromptSubmit", "PreCompact", "PostCompact", "Stop"):
        marks.observe(sid, turn, payload.get("permission_mode"))
    if event == "UserPromptSubmit" and token:
        if not accept_fresh(ledger, marks, state, token):
            return block(event, "此工程交接凭据已失效、已被另一个会话领取，或当前目录不同。请查看原会话。")
        if state.get("incoming_token") == token and state["state"] == "active":
            return block(event, "此交接已完成，无需重复执行原任务。")
        receipt = receive_work(directory, ledger, marks, ledger.status(sid), token, turn)
        if receipt["state"] == "declined":
            return block(event, receipt["instruction"])
        return context(event, receipt["instruction"] + "\n" + receipt.get("packet", ""))
    if state["state"] == "accepting" and event == "SessionStart":
        return context(event, receipt_instructions(directory, state, state.get("incoming_token") or state["token"]))
    if event == "UserPromptSubmit" and not str(prompt).startswith(REVIEW):
        digest = hashlib.sha256(str(prompt).encode("utf-8")).hexdigest()
        marks.once("user-prompt:"+sid, f"{turn}:{digest}")
        state = ledger.state_after_prompt(sid)
        if state["state"] in ("dispatching", "claimed", "accepting"):
            if ledger.release_unsent(sid, state.get("token")):
                return context(event, "上一份交接尚未发送，已撤销。原聊天保有执行权，请按最新用户指令处理。")
            if state["state"] == "claimed" and (route_get(marks, state["token"]) or {}).get("auto_receive"):
                if ledger.reclaim_pending(sid, state["token"]):
                    return context(event, "新指令先于接手确认到达，交接已撤销，原聊天继续负责。")
                current = ledger.status(sid)
                if current["state"] == "retired":
                    return context(event, f"工程已经交给 {current['child']}。请在接手聊天继续，避免重复执行。")
            ledger.interrupt(sid)
            return context(event, "交接期间收到新指令。先前接手凭据已暂停；请优先遵循当前消息，核实接手状态后才继续项目写入。")
        if state["state"] == "retired":
            return context(event, f"此会话已经交给 {state.get('child')}；请在接手会话继续工程操作。")
        if state["state"] == "paused":
            ledger.resume(sid)
            state = ledger.status(sid)
            if state["write_fenced"] and marks.once("explain-paused", f"{sid}:{state.get('token') or state.get('incoming_token')}"):
                message = "旧交接已取消。接手状态或同目录另一条聊天的执行权仍需核对，当前聊天暂缓工程操作。"
                return {**context(event, message + " 请在本轮告知用户，并用 read_thread 核对已有聊天。"),
                        "systemMessage":message}
    if event == "Stop":
        # The receiver owns the remaining checks as soon as it claims the
        # ticket. Stop messages are static and cannot follow a later ack.
        if state["state"] in ("claimed", "retired"):
            return {}
        if state["state"] == "dispatching":
            ticket = state["token"]
            if ledger.release_unsent(sid, ticket):
                return {"systemMessage":"交接在发送前结束，已撤销本次交接。工程可以在原聊天继续。"}
            if marks.once("waiting-for-receipt", ticket):
                # A concurrent claim or cancellation supersedes our snapshot.
                current = ledger.status(sid)
                if current["state"] == "dispatching" and current["token"] == ticket:
                    return {"systemMessage":"原聊天收尾时尚未核实新聊天是否收到交接。请以最新接手回执为准，勿重复发送。"}
            return {}
        if state["state"] == "accepting" and not payload.get("stop_hook_active"):
            pending = state["incoming_token"]
            declined = decline_mismatch(ledger, marks, ledger.handoff(pending), stopping=True)
            if declined:
                return {"systemMessage":declined["instruction"]}
            if ((route_get(marks, pending) or {}).get("auto_receive")
                    and ledger.permission_match(pending, sid) is True and marks.once("receipt-check", pending)
                    and ledger.status(sid)["state"] == "accepting"):
                return block(event, "尚未确认接手。先核对下列材料，若有真实阻塞则说明原因并停止。\n"
                             + receipt_instructions(directory, state, pending))
        if state["state"] != "active":
            return {}
        if state.get("incoming_token"):
            pending = state["incoming_token"]
            layout = layout_status(ledger.db, pending, only_idle=True)
            if layout and (layout["state"] == "pending" or (layout.get("references") or {}).get("state") == "pending"):
                arrange(ledger, marks.db, pending)
                layout = layout_status(ledger.db, pending, only_idle=True)
            if layout and layout["state"] != "complete" and marks.once("layout-notice", pending):
                refs = layout.get("references") or {}
                item = "Git 或 PR 关联" if refs and refs.get("state") != "complete" else "侧栏替换"
                return {"systemMessage": f"新聊天已负责工程。{item}尚未完整核实，进度可在接手聊天查询。"}
        notice = marks.take_notice(sid)
        if not notice and not payload.get("stop_hook_active") and state["images"]["level"]=="handoff":
            note = ledger.packet(sid).get("checkpoint") or {}
            if (note.get("turn_id")==turn and note.get("phase")=="active" and note.get("unresolved")
                    and not note.get("blockers") and not note.get("background_jobs")):
                message = signal_prompt(directory,state,marks,turn)
                if message:
                    return block(event,message)
        return {"systemMessage":notice} if notice else {}
    if state["state"] != "active":
        return {}
    if not state.get("baseline_stored") and event in ("SessionStart", "UserPromptSubmit", "PreCompact"):
        ledger.set_baseline(sid, workspace_snapshot(state["cwd"]))
    if event == "PreCompact":
        ledger.observe_trigger(sid, event, turn, payload.get("trigger"))
        # Factual records were flushed by sync. Save the current physical workspace before compaction.
        ledger.record(sid, "workspace", encode(workspace_snapshot(state["cwd"])), ref=f"pre:{turn}:{state['count']}")
        return {}
    if event == "PostCompact":
        ledger.observe_trigger(sid, event, turn, payload.get("trigger"))
        return {"systemMessage":"本轮出现未见工程进展的连续压缩。已保留计数，暂缓交接。"} if state.get("burst") else {}
    if event == "UserPromptSubmit":
        message = signal_prompt(directory,state,marks,turn)
        if message:
            marks.once("onboard",sid)
            return context(event,message)
    if (event=="SessionStart" and payload.get("source") in ("startup","resume")
            and state["images"]["level"]=="handoff" and marks.turn(sid)[1]!="plan"
            and not state["burst"] and marks.signal_once(state,"resume")):
        return context(event,signal_reason(state)+"收到新任务后在安全停点复核。")
    if event == "UserPromptSubmit" and not state.get("parent") and marks.once("onboard", sid):
        return context(event, checkpoint_hint(directory, state, turn))
    if event != "SessionStart" or payload.get("source") != "compact":
        return {}

    # Manual compaction may resume on the next turn, and one turn can compact
    # more than once. Deduplicate by the persisted completion, not the turn.
    last = ledger.latest_compaction(sid)
    text = compact_context(**ledger.packet(sid))
    if last is not None and state["synced"]:
        if not marks.once("compact-context:" + sid, last["event_key"]):
            return {}
        normal = (not last["repeated"] and not state["burst"]
                  and state["normal_count"] >= state["threshold"] and marks.turn(sid)[1] != "plan")
        message = signal_prompt(directory,state,marks,turn,compact=normal)
        if message:
            text += "\n" + message
        if normal:
            text += "\n" + guidance(directory, state, turn)
    return context(event, text)


def checkpoint_body(args, state, turn):
    if args.file:
        if args.file.stat().st_size > 100000:
            raise ProtocolError("检查点文件超过 100 KB。")
        body = json.loads(args.file.read_text(encoding="utf-8-sig"))
        if not isinstance(body, dict):
            raise ProtocolError("检查点应是 JSON 对象。")
    else:
        body = {}
    fields = ("phase", "objective", "responsibilities", "unresolved", "next_action", "verification", "constraints",
              "decisions", "confirmed", "drift", "redo_minutes", "catchup_minutes", "workdir", "entry_files", "output_dirs")
    for key in fields:
        if getattr(args, key) is not None:
            body[key] = getattr(args, key)
    if args.running is not None:
        body["background_jobs"] = args.running
    if args.image_ref is not None:
        body["image_refs"] = args.image_ref
    if "image_refs" in body:
        refs = body["image_refs"]
        if not isinstance(refs,list) or len(refs)>12 or any(not images.local_reference(p) for p in refs):
            raise ProtocolError("图片引用仅接受最多 12 个已有的本地图片绝对路径，无法核实时请改记文字。")
    serialized = encode(body)
    if images.plain(serialized) != serialized:
        raise ProtocolError("交接记录包含图片数据或长编码，请改用简短文字和已有文件路径。")
    if args.safe:
        body["safe_to_handoff"] = True
    if body.get("phase") not in PHASES:
        raise ProtocolError("请明确记录阶段 active、planning、paused、awaiting_user 或 complete。")
    if body.get("drift", "none") not in ("none", "observed", "corrected", "persistent"):
        raise ProtocolError("无效的漂移状态。")
    for field in ("objective", "next_action"):
        if field in body and (not isinstance(body[field], str) or len(body[field]) > 16000):
            raise ProtocolError(f"{field} 应为简短文本。")
    for field in ("redo_minutes", "catchup_minutes"):
        if field in body and (type(body[field]) is not int or body[field] < 0):
            raise ProtocolError(f"{field} 应为非负整数。")
    body["turn_id"] = turn
    body["count"] = state["count"]
    return body


def route_get(marks, token):
    row = marks.db.execute("SELECT action FROM once_only WHERE id=? AND action LIKE 'route:%'", (token,)).fetchone()
    return json.loads(row[0][6:]) if row else None


def verify_locations(ledger, marks, token, route, sid, cwd):
    # Only the exact prepared target can decline a reserved delivery. A copied
    # marker or a retry after successful transfer cannot revoke ownership.
    if route.get("thread_id") != sid or "location_signature" not in route:
        return
    try:
        if cwd and path_key(cwd) != path_key(route["cwd"]):
            raise ProtocolError("接手工作目录与原聊天不一致")
        if location_signature(route["cwd"], route["locations"]) != route["location_signature"]:
            raise ProtocolError("原目录已更换或执行文件指向其他位置")
    except (ValueError, OSError) as error:
        info = ledger.handoff(token)
        if info and info["state"] in ("dispatching", "claimed"):
            parent = info["parent_id"]
            if (ledger.release_unsent(parent, token, target_declined=True)
                    or (info["child_id"] == sid and ledger.reclaim_pending(parent, token))):
                marks.notify_failure(token, f"工作位置核对失败（{error}），原聊天继续负责。")
        raise ProtocolError("交接工作位置核对失败，已停止接手。") from error


def accept_fresh(ledger, marks, state, token):
    route = route_get(marks, token)
    if not route or (route.get("mode") == "existing" and route.get("thread_id") != state["id"]):
        return False
    if not state.get("parent") and any(f.get("kind") == "user" and not marker_of(f.get("text", ""))
                                       for f in ledger.packet(state["id"])["facts"]):
        return False
    return ledger.accept(token, state["id"])


def ready(state, note, turn, mode, revision):
    if mode == "plan" or not eligible(state, note):
        raise ProtocolError("目前未达到交接条件，或正在处理压缩异常、暂停或已移交。")
    if (not turn or note.get("turn_id") != turn or note.get("count") != state["count"]
            or note.get("image_revision") != state.get("images",{}).get("revision")
            or note.get("user_revision") != revision):
        raise ProtocolError("请在当前压缩和当前轮次之后更新检查点。")
    if retry_only(state,note) and not set(state["reconnect"]["series"]).intersection(note.get("retry_series",())):
        raise ProtocolError("当前重连事件尚未核对，请在安全停点更新检查点。")
    if (note.get("phase") != "active" or note.get("safe_to_handoff") is not True
            or not note.get("objective") or not note.get("unresolved") or not note.get("next_action")
            or not note.get("verification") or note.get("background_jobs") or note.get("blockers")):
        raise ProtocolError("需要当前有效的工程目标、未完成验收项、下一步、验证证据和安全停点。请先处理在途任务与阻塞。")


def retry_only(state,note):
    return (state.get("reconnect",{}).get("triggered") and state["images"]["bytes"]<=images.HANDOFF
            and state["normal_count"]<state["threshold"] and note.get("drift")!="persistent")


def dispatch(args, directory, ledger, marks, state, turn, mode):
    raw = ledger.packet(state["id"])
    ready(state, raw.get("checkpoint") or {}, turn, mode, marks.user_revision(state["id"]))
    if args.project_id and (not args.project_cwd or not os.path.isabs(args.project_cwd)
                            or not Path(path_key(state["cwd"])).is_relative_to(path_key(args.project_cwd))):
        raise ProtocolError("已保存项目的根目录与当前目录不符。请用 --local 自动核对原聊天归属。")
    frozen = make_packet(**raw)
    frozen["reasoning_effort"] = state.get("reasoning_effort")
    frozen["image_references"] = ledger.image_references(state["id"],raw.get("inherited"),
                                                        raw["checkpoint"].get("image_refs"))
    frozen["trigger"] = ("reconnect" if state["reconnect"]["triggered"] else
                         "image_bytes" if state["images"]["bytes"]>images.HANDOFF else "compaction_or_drift")
    # A prepared recipient is idle. Publish its route before freezing the parent,
    # so a failed or interrupted local preparation cannot strand a working chat.
    ticket = marks.prepare(state["id"], [turn, raw["checkpoint"], state.get("transcript_path")])
    prompt = seed_prompt(ticket, directory)
    from desktop_seed import seed
    locations = frozen["checkpoint"].get("locations") or execution_paths(state["cwd"], {}, {})
    frozen["checkpoint"]["locations"] = locations
    if state["reconnect"]["triggered"] and not marks.signal_once(state,"dispatch"):
        raise ProtocolError("同一串重连已安排过接手。请核对原聊天状态，勿重复创建或发送。")
    try:
        signature = location_signature(state["cwd"], locations)
        route = seed(cwd=state["cwd"], prompt=prompt, model=state.get("model"), token=ticket,
                     data_dir=str(directory), parent_id=state["id"], transcript_path=state.get("transcript_path"),
                     project_id=args.project_id, expected_effort=frozen["reasoning_effort"])
        if route.get("mode") == "existing":
            if location_signature(state["cwd"], locations) != signature:
                raise ProtocolError("准备期间原工作目录或文件位置已改变")
            route.update(cwd=state["cwd"], locations=locations, location_signature=signature,
                         source_effort=frozen["reasoning_effort"], source_model=frozen.get("model"))
            if "references" in route:
                from references import local_git
                frozen["references"] = route.pop("references")
                local_git(frozen["references"], frozen["workspace"], locations["workdir"])
    except (OSError, ValueError, sqlite3.Error) as error:
        route = {"mode":"unavailable", "reason": str(error)[:250]}
    if route.get("mode") != "existing":
        reason = route.get("reason") or "未能准备本次交接的目标会话"
        message = f"工程交接未发送（{reason}）。原聊天保有执行权，可以在这里继续。"
        marks.notify_failure(ticket, message)
        return {"mode":"continue", "reason":reason, "instruction":message + " 本轮向用户说明这一状态，再继续已授权的工作。"}
    # Preparation may have taken time. Recheck the active turn, user's latest
    # revision and the complete checkpoint before reserving the external send.
    current = ledger.catch_up(state["id"], state.get("transcript_path"), cwd=state["cwd"])
    latest_turn, latest_mode = marks.turn(state["id"])
    if latest_turn != turn:
        raise ProtocolError("准备接手期间轮次已变化。请按最新用户指令重新核对。")
    if current.get("reasoning_effort") != frozen["reasoning_effort"] or current.get("model") != frozen.get("model"):
        raise ProtocolError("准备期间模型或推理档位有变化，原聊天保有执行权。")
    ready(current, raw["checkpoint"], turn, latest_mode, marks.user_revision(state["id"]))
    route["auto_receive"] = True
    route["user_revision"] = raw["checkpoint"]["user_revision"]
    marks.once("route:" + encode(route), ticket)
    if not ledger.claim(state["id"], render_packet(frozen), frozen, expected_turn=turn,
                        token=ticket, expected_checkpoint=raw["checkpoint"],
                        current_revision=lambda: marks.user_revision(state["id"])):
        raise ProtocolError("交接记录或检查点已改变。请查看当前状态，避免重复发送。")
    return {**route, "token":ticket,
            "instruction":"已核实接手聊天的原工作目录和项目归属。用桌面 send_message_to_thread 向返回的 thread_id 发送原样 prompt 一次，省略 thinking 和 model，随后查询接手状态。若首轮档位核对失败且原聊天已恢复执行权，在原聊天继续。超时先核对，切勿另开聊天或文件夹。",
            "status_command":cli(directory,state["id"],"","status")}


def run_command(args, directory):
    with ExitStack() as resources:
        return run_local(args, directory, resources)


def workspace_comparison(then, now):
    def compare(snapshot, key):
        value = snapshot.get(key)
        return path_key(value) if key in ("cwd", "root") and value else value
    keys = ("cwd", "root", "branch", "head", "fingerprint")
    differences = [k for k in keys if compare(then, k) != compare(now, k)]
    covered = bool(then.get("complete") and now.get("complete") and then.get("fingerprint") and now.get("fingerprint"))
    return {"changed":bool(differences) if differences or covered else None, "different_fields":differences,
            "full_reported_coverage":covered, "coverage_at_dispatch":then.get("coverage"),
            "coverage_now":now.get("coverage"), "tests":"此检查不运行测试，历史测试仅对当时的工作区有效。"}


def run_local(args, directory, resources):
    ledger = Ledger(directory)
    resources.callback(ledger.close)
    sid = args.session or os.environ.get("CODEX_THREAD_ID")
    if args.command == "threshold":
        ledger.set_threshold(args.value, args.session)
        return {"threshold":args.value, "session":args.session}
    if not sid:
        raise ProtocolError("请提供 --session 会话 ID。")
    if args.command == "recover":
        if args.last:
            return ledger.saved_recovery(sid)
        state = ledger.catch_up(sid,budget=50,rebuild=args.rebuild)
        if not state.get("desktop"):
            raise ProtocolError("仅支持原本地桌面会话。")
        result = {"state":state["state"],"source":sid,"images":state["images"],"reconnect":state["reconnect"],"synced":state["synced"],
                  "turn":state.get("turn_id"),"cwd":state["cwd"],"mode":"preview"}
        if not state["synced"]:
            result["instruction"] = "本机记录尚未完整读取。等待当前记录写完，再运行 recover 接续检查。"
            return result
        raw = ledger.packet(sid)
        draft = make_packet(**raw)
        draft["checkpoint"]["safe_to_handoff"] = False
        refs = ledger.image_references(sid,raw.get("inherited"),(raw.get("checkpoint") or {}).get("image_refs"))
        result["preview"] = images.plain(render_packet(draft)) + "\n" + images.reference_note(refs)
        result["instruction"] = ("仅供只读恢复核对。未发起交接。原聊天仍在运行时不得操作。"
                                 "核实最新指令、未完成工作、后台任务与执行权，按原聊天的安全停点和回执流程办理。")
        if state["images"]["level"]=="handoff" and eligible(state,raw.get("checkpoint") or {}):
            marks=HookEvents(directory)
            resources.callback(marks.db.close)
            observed,mode=marks.turn(sid)
            ended = (ledger.image_history(sid)[0] or {}).get("ended")
            if observed and ended==observed==state.get("turn_id") and mode!="plan":
                result["manual_recovery"] = {
                    "condition":"仅在原会话明确停工、已获授权、无写入者、检查点内容经人工核实后使用。"
                                "在原工作目录运行，替换文件路径。核对原聊天 status 后只向返回的新聊天发送一次原样 prompt。",
                    "checkpoint":cli(directory,sid,observed,"checkpoint","--file","[核实后的检查点 JSON]","--safe"),
                    "dispatch":cli(directory,sid,observed,"dispatch","--local"),
                    "status":cli(directory,sid,"","status")}
        return result
    if args.command == "receive":
        if os.environ.get("CODEX_THREAD_ID") != sid:
            raise ProtocolError("领取操作只能在接手会话自己的终端执行。")
        marks = HookEvents(directory)
        resources.callback(marks.db.close)
        verify_locations(ledger, marks, args.token, route_get(marks, args.token) or {}, sid, os.getcwd())
        state = ledger.sync(sid, cwd=os.getcwd())
        if not accept_fresh(ledger, marks, state, args.token):
            raise ProtocolError("接手凭据已失效、当前会话已有任务，或工作目录不符。")
        return receive_work(directory, ledger, marks, ledger.status(sid), args.token, state.get("turn_id"))
    state = ledger.status(sid,check_retries=args.command=="status")
    if not state:
        raise ProtocolError("此会话没有已核实的本地记录。")
    marks = HookEvents(directory)
    resources.callback(marks.db.close)
    turn, mode = marks.turn(sid)
    if args.command == "history":
        facts = ledger.packet(sid)["facts"]
        selected = [f for f in facts if f.get("kind") == args.kind and (not args.ref or f.get("ref") == args.ref)]
        return {"total":len(selected),"facts":selected[args.offset:args.offset + min(50, max(1, args.limit))]}
    if args.command == "status":
        handoff = ledger.handoff(state["token"]) if state.get("token") else ledger.check_in(sid)
        report = {**state, "handoff_state":handoff["state"] if handoff else None}
        if handoff:
            report["handoff_trigger"] = handoff["packet"].get("trigger")
            route = route_get(marks, handoff["token"])
            report["opening_mode"] = ledger.opening_mode(handoff)
            report["accepted_at"] = handoff.get("accepted_at")
            if "references" in handoff["packet"]:
                report["source_references"] = handoff["packet"]["references"]
            report["send_reserved"] = bool(handoff["sent"])
            report["receipt_thread_id"] = handoff["child_id"]
            if (route and route.get("mode") in ("existing", "project")
                    and handoff["state"] == "dispatching" and not handoff["sent"]):
                report["route"] = route
            elif route and route.get("mode") == "existing":
                report["prepared_thread_id"] = route.get("thread_id")
            if handoff["state"] == "complete":
                layout = layout_status(ledger.db, handoff["token"])
                if layout:
                    report["sidebar"] = layout
                    report["handoff_state"] = "complete" if layout["state"] == "complete" else "received_layout_" + layout["state"]
                if handoff["child_id"] == sid:
                    report["sidebar_command"] = cli(directory, sid, "", "sidebar", "--token", handoff["token"])
            if handoff["state"] == "cancelled" and route and route.get("reason"):
                report["cancelled_reason"] = route["reason"]
        return report
    if args.command == "stats":
        chain = []
        cursor = state
        seen = set()
        while cursor and cursor["id"] not in seen:
            seen.add(cursor["id"])
            quality = []
            for fact in ledger.packet(cursor["id"])["facts"]:
                if fact.get("kind") == "quality":
                    try:
                        quality.append(json.loads(fact["text"]))
                    except (ValueError, TypeError):
                        continue
            first = next((e for e in quality if e.get("drift") in ("observed","persistent","corrected")), None)
            chain.append({**{k:cursor.get(k) for k in ("id","parent","child","model","actual_window","state","count","normal_count","burst","threshold")},
                          "first_recorded_drift_at":first.get("count") if first else None,
                          "quality_events":quality})
            cursor = ledger.status(cursor["parent"]) if cursor.get("parent") else None
        return {"lineage":list(reversed(chain)),"note":"空值表示尚无观测；时间由检查点记录者填写。"}
    if args.command == "cancel":
        if not args.confirm_no_active_successor or not ledger.cancel(sid, args.token):
            raise ProtocolError("需先查明接手会话未开始工程工作且凭据未完成，再确认取消。")
        return {"state":"paused"}
    if args.command == "resume":
        if not args.confirm_sole_writer or not ledger.resume(sid, force=True):
            raise ProtocolError("需核实只有旧会话仍拥有工程执行权。")
        return {"state":"active"}
    if args.command == "sidebar":
        info = ledger.handoff(args.token)
        if (not info or info["state"] != "complete" or info["child_id"] != sid or state["state"] != "active"
                or os.environ.get("CODEX_THREAD_ID") != sid):
            raise ProtocolError("侧栏交换只能由本次已确认的接手聊天执行。")
        layout = layout_status(ledger.db, args.token)
        if layout and layout["state"] != "desktop":
            result = arrange(ledger, marks.db, args.token, retry=True)
            if result["state"] != "desktop":
                command = cli(directory, sid, "", "sidebar", "--token", args.token)
                return {**result, "instruction": layout_instruction(result, command)}
        if args.view:
            from sidebar import next_action
            result = next_action(marks.db, args.token, info["parent_id"], sid, state["cwd"],
                                 json.loads(unquote(args.view)), accepted_at=info.get("accepted_at"))
            if layout and result["state"] != "pending":
                result = combine(result, layout.get("references"))
                ledger.db.execute("UPDATE handoff_layout SET result=? WHERE token=?", (encode(result), args.token))
            return result
        parameters = {"parent":info["parent_id"], "child":sid,
                      "command":cli(directory, sid, "", "sidebar", "--token", args.token)}
        code = (SCRIPT.parent / "sidebar_runner.js").read_text(encoding="utf-8")
        return {"desktop_tool":"functions.exec", "code":code.replace("/*HANDOFF_PARAMETERS*/", encode(parameters)),
                "instruction":"在当前桌面会话原样调用所列工具执行 code；它只交换并回读这对聊天。"
                               "根据结果说明名称、归类与排序。侧栏异常时继续工程工作。"}
    if args.command in ("ack", "inspect"):
        info = ledger.handoff(args.token)
        if not info or info.get("child_id") != sid or info["state"] not in ("claimed", "complete"):
            raise ProtocolError("接手凭据已失效，或与当前新会话不符。")
        if path_key(os.getcwd()) != path_key(state["cwd"]):
            raise ProtocolError("命令必须从已记录的接手工作目录运行。")
        state = ledger.sync(sid, state.get("transcript_path"), cwd=os.getcwd())
        declined = decline_mismatch(ledger, marks, info)
        if declined:
            return declined
        permissions = ledger.permission_match(args.token, sid)
        opening = ledger.opening_mode(info)
        if (opening or {}).get("state") == "pending":
            return {"state":"accepting", "opening_mode":opening, "matching_permissions":permissions,
                    "next_command":None, "instruction":"首轮实际模型和档位尚未写入。保持只读，稍后重新 inspect。"}
        if info["state"] == "claimed" and turn and turn != state["turn_id"]:
            permissions = None
        now = workspace_snapshot(state["cwd"])
        comparison = workspace_comparison(info["packet"].get("workspace") or {}, now)
        fingerprint = encode([path_key(now[k]) if now.get(k) and k in ("cwd","root") else now.get(k)
                              for k in ("cwd","root","head","branch","fingerprint")])
        if args.command == "inspect":
            with marks.db:
                marks.db.execute("DELETE FROM once_only WHERE id=? AND action LIKE 'inspected:%'", (args.token,))
                marks.db.execute("INSERT INTO once_only VALUES(?,?)", ("inspected:"+fingerprint,args.token))
            extra = ("--reviewed-workspace-change",) if comparison["changed"] is True else ()
            return {"source":"历史交接资料与工作区证据", "packet":display_packet(info), "workspace":now,
                    "since_dispatch":comparison, "matching_permissions":permissions, "opening_mode":opening,
                    "next_command":cli(directory,sid,"","ack","--token",args.token,*extra) if permissions is True else None,
                    "permission_status":("权限设置与来源一致" if permissions is True else
                                         "权限设置与来源不同，保持只读" if permissions is False else "暂无法核实权限设置，保持只读")}
        if permissions is not True:
            raise ProtocolError("原会话与接手会话的审批、沙箱或权限配置不同或暂时无法核实。请保持只读。")
        if not marks.db.execute("SELECT 1 FROM once_only WHERE action=? AND id=?", ("inspected:"+fingerprint,args.token)).fetchone():
            raise ProtocolError("接手材料尚未核对，或核对后工作区已经变化，请重新 inspect。")
        if comparison["changed"] is True and not args.reviewed_workspace_change:
            raise ProtocolError("工程现场在原会话冻结后发生变化。请核对差异和已有测试的适用范围，再使用 inspect 返回的确认命令。")
        route = route_get(marks, args.token) or {}
        if route.get("auto_receive"):
            if state["state"] not in ("accepting", "active"):
                raise ProtocolError("此聊天已暂停或已继续移交。")
            return take_ownership(directory, ledger, marks, info, state, route)
        if not ledger.complete(args.token, sid):
            raise ProtocolError("原会话或交接状态已改变。请暂停接手。")
        return {"state":"active", "parent":info["parent_id"], "thread":sid,
                "sidebar_command":cli(directory, sid, "", "sidebar", "--token", args.token),
                "instruction":"现在运行 sidebar_command，使用返回的桌面工具步骤交换名称与侧栏位置，然后继续工程验收。"
                              "侧栏暂不可用时当轮说明，工程接手仍然有效。"}
    if not args.turn or args.turn != turn:
        raise ProtocolError("轮次已经变化，请使用最近一次钩子给出的命令。")
    # Rescan before mutation; late prompts/corrections or another compaction invalidate old checkpoints.
    state = ledger.catch_up(sid, state.get("transcript_path"), cwd=state["cwd"], model=state.get("model"))
    if not state.get("desktop") or state["state"] != "active":
        raise ProtocolError("此会话当前不能更新工程记录或发起交接。")
    if state.get("turn_id") and state["turn_id"] != turn:
        raise ProtocolError("原会话在记录或调度前进入了另一轮，请重新核实最新指令。")
    if args.command == "checkpoint":
        body = checkpoint_body(args, state, turn)
        body["image_revision"] = state["images"]["revision"]
        body.pop("retry_series",None)
        if state["reconnect"]["triggered"]:
            body["retry_series"] = list(state["reconnect"]["series"])
        body["user_revision"] = marks.user_revision(sid)
        # Keep durable work facts previously entered by the agent until explicitly replaced.
        # A new checkpoint must independently assert the current phase, next step and safe point.
        packet = ledger.packet(sid)
        previous = {**((packet.get("inherited") or {}).get("checkpoint") or {}), **(packet.get("checkpoint") or {})}
        body["locations"] = execution_paths(state["cwd"], body, previous.get("locations") or {})
        for key in ("workdir", "entry_files", "output_dirs"):
            body.pop(key, None)
        for field in ("responsibilities", "constraints", "decisions", "confirmed", "artifacts", "blockers", "background_jobs"):
            if field not in body and field in previous:
                body[field] = previous[field]
        ledger.checkpoint(sid, body)
        if body.get("drift", "none") != "none" or any(k in body for k in ("redo_minutes", "catchup_minutes")):
            metrics = {k:body.get(k) for k in ("drift","redo_minutes","catchup_minutes")}
            ledger.record(sid, "quality", encode(dict(metrics, model=state["model"], count=state["count"])), ref=turn)
        result = {"state":"recorded", "turn":turn, "count":state["count"]}
        if state["images"]["level"]=="handoff" and eligible(state,body) and mode!="plan" and body["phase"]=="active":
            result["instruction"] = (signal_reason(state)+"核实未完成任务、授权、最新指令和安全停点后再按原流程交接。"
                                     "如仍有在途工作请等待其结束。")
            if (body.get("safe_to_handoff") and body.get("unresolved") and body.get("next_action")
                    and body.get("verification") and body.get("objective")
                    and not body.get("background_jobs") and not body.get("blockers")):
                result["dispatch_command"] = cli(directory,sid,turn,"dispatch","--local")
        return result
    return dispatch(args, directory, ledger, marks, state, turn, mode)


def parser():
    p = argparse.ArgumentParser(description="Codex 工程会话交接")
    p.add_argument("--data")
    p.add_argument("--session")
    p.add_argument("--turn")
    sub = p.add_subparsers(dest="command", required=True)
    for name in ("hook","status","stats"):
        sub.add_parser(name)
    recovery = sub.add_parser("recover").add_mutually_exclusive_group()
    recovery.add_argument("--rebuild",action="store_true")
    recovery.add_argument("--last",action="store_true")
    sidebar = sub.add_parser("sidebar")
    sidebar.add_argument("--token", required=True)
    sidebar.add_argument("--view")
    sub.add_parser("threshold").add_argument("value", type=int)
    check = sub.add_parser("checkpoint")
    check.add_argument("--file", type=Path)
    check.add_argument("--image-ref",action="append")
    check.add_argument("--workdir")
    check.add_argument("--entry-file", dest="entry_files", action="append")
    check.add_argument("--output-dir", dest="output_dirs", action="append")
    check.add_argument("--phase", choices=PHASES)
    for name in ("objective","next-action"):
        check.add_argument("--"+name)
    for name in ("responsibilities", "unresolved", "verification", "constraints", "decisions", "confirmed", "running"):
        check.add_argument("--"+name, action="append")
    check.add_argument("--safe", action="store_true")
    check.add_argument("--drift", choices=("none","observed","corrected","persistent"))
    check.add_argument("--redo-minutes", type=int)
    check.add_argument("--catchup-minutes", type=int)
    send = sub.add_parser("dispatch")
    choice = send.add_mutually_exclusive_group(required=True)
    choice.add_argument("--project-id")
    choice.add_argument("--local", action="store_true")
    send.add_argument("--project-cwd")
    history = sub.add_parser("history")
    history.add_argument("--kind", choices=("user","quality","workspace","trigger","evidence"), default="user")
    history.add_argument("--ref")
    history.add_argument("--offset", type=int, default=0)
    history.add_argument("--limit", type=int, default=10)
    for name in ("inspect", "ack", "cancel", "receive"):
        command = sub.add_parser(name)
        command.add_argument("--token", required=True)
        if name == "cancel":
            command.add_argument("--confirm-no-active-successor", action="store_true")
        if name == "ack":
            command.add_argument("--reviewed-workspace-change", action="store_true")
    sub.add_parser("resume").add_argument("--confirm-sole-writer", action="store_true")
    return p


def main():
    args = parser().parse_args()
    directory = data_root(args.data)
    try:
        if args.command == "hook":
            raw = sys.stdin.buffer.read(4 * 1024 * 1024 + 1)
            if len(raw) > 4 * 1024 * 1024:
                raise ProtocolError("钩子输入超过 4 MiB。")
            payload = json.loads(raw.decode("utf-8-sig"))
            if not isinstance(payload, dict):
                raise ProtocolError("钩子输入应为 JSON 对象。")
            result = handle(payload, directory)
        else:
            result = run_command(args, directory)
        print(encode(result))
        return 0
    except (LedgerError, ProtocolError, OSError, sqlite3.Error, ValueError) as error:
        if args.command == "hook":
            event = locals().get("payload", {})
            event = event if isinstance(event, dict) else {}
            if event.get("hook_event_name") == "PreToolUse" or marker_of(event.get("prompt", "")):
                result = block(event.get("hook_event_name"), "工程交接记录暂不可核实。请检查本地插件状态。")
            else:
                result = {"systemMessage":f"工程交接记录暂不可用（{type(error).__name__}）；本次不发起交接。"}
            print(encode(result))
            return 0
        print(str(error), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
