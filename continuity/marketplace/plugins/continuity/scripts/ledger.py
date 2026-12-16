"""Local continuation ledger. Optional retry evidence is read-only and thread-scoped."""

import hashlib
import json
import os
import re
import sqlite3
import time
import uuid
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from paths import path_key
import image_history as images
import reconnect


class LedgerError(ValueError):
    """The event or handoff could not be attributed safely."""


DEFAULT_THRESHOLD = 12
SYNC_BYTES = 24 * 1024 * 1024
MAX_RECORD_BYTES = 96 * 1024 * 1024
BURST_SECONDS = 10 * 60
MARKER_BYTES = 256


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _hash(value):
    return hashlib.sha256(value).hexdigest()


def _cwd(value):
    return path_key(value)


def _effective_policy(meta, turn):
    """Fingerprint actual, structured desktop policy components; store no raw policy values."""
    roots = meta.get("runtime_workspace_roots")
    cwd = turn.get("cwd")
    profile = turn.get("permission_profile")
    sandbox = turn.get("sandbox_policy")
    approval = turn.get("approval_policy")
    reviewer = turn.get("approvals_reviewer")
    plugins = turn.get("disabled_plugin_ids")
    named = turn.get("active_permission_profile")
    if (not isinstance(cwd, str) or not os.path.isabs(cwd)
            or not isinstance(roots, list) or not all(isinstance(p, str) and os.path.isabs(p) for p in roots)
            or not isinstance(profile, dict) or profile.get("type") not in ("disabled", "managed")
            or not isinstance(sandbox, dict)
            or sandbox.get("type") not in ("read-only", "workspace-write", "danger-full-access", "external-sandbox")
            or not isinstance(reviewer, str) or not reviewer
            or not isinstance(plugins, list) or not all(isinstance(p, str) for p in plugins)):
        return None
    if profile["type"] == "managed" and (not isinstance(profile.get("file_system"), dict)
                                          or not profile["file_system"].get("type") or not profile.get("network")):
        return None
    if named is not None and (not isinstance(named, dict) or not isinstance(named.get("id"), str) or not named["id"]):
        return None
    # An unnamed effective preset can acquire its built-in name on the next
    # resume. Only normalize this exact alias; every effective rule is still
    # compared below. Custom named profiles and overrides retain their identity.
    if named == {"id": ":" + sandbox["type"]} and sandbox["type"] in ("read-only", "workspace-write", "danger-full-access"):
        named = None
    simple_approvals = ("never", "on-request", "untrusted", "on-failure", "unless-trusted")
    if approval not in simple_approvals and not (isinstance(approval, dict) and isinstance(approval.get("granular"), dict)):
        return None

    def normalize(value, key=None):
        if isinstance(value, dict):
            result = {k: normalize(v, k) for k, v in sorted(value.items())}
            if value.get("type") in ("path", "absolute", "absolute-path"):
                path = value.get("value")
                if isinstance(path, str) and os.path.isabs(path):
                    result["value"] = path_key(path)
            return result
        if isinstance(value, list):
            if key in ("writable_roots", "runtime_workspace_roots"):
                return sorted(path_key(p) for p in value if isinstance(p, str) and os.path.isabs(p))
            return [normalize(item, key) for item in value]
        if key in ("path", "cwd") and isinstance(value, str) and os.path.isabs(value):
            return path_key(value)
        return value

    writable = sandbox.get("writable_roots", [])
    if not isinstance(writable, list) or not all(isinstance(p, str) and os.path.isabs(p) for p in writable):
        return None
    sandbox = dict(sandbox)
    if sandbox["type"] in ("workspace-write", "read-only"):
        sandbox.setdefault("network_access", False)
    if sandbox["type"] == "workspace-write":
        sandbox.setdefault("writable_roots", [])
        sandbox.setdefault("exclude_tmpdir_env_var", False)
        sandbox.setdefault("exclude_slash_tmp", False)
    components = dict(cwd=path_key(cwd), runtime_workspace_roots=sorted(path_key(p) for p in roots),
                      permission_profile=profile, active_permission_profile=named, sandbox_policy=sandbox,
                      approval_policy=approval, approvals_reviewer=reviewer, disabled_plugin_ids=sorted(plugins))
    return {k: _hash(_json(normalize(v)).encode()) for k, v in components.items()}


def _stamp(value):
    if not isinstance(value, str):
        return None
    try:
        when = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return when.timestamp() if when.tzinfo else None
    except (OverflowError, ValueError, OSError):
        return None


def _thread_id(value):
    try:
        return str(uuid.UUID(str(value)))
    except (ValueError, TypeError, AttributeError) as exc:
        raise LedgerError("会话编号无效，已跳过此事件。") from exc


def _managed(originator):
    return bool(re.fullmatch(r"continuity-local(?:[/ ]v?[\d.\-]+)?", originator.strip().lower()))


def turn_effort(data):
    mode = data.get("collaboration_mode")
    settings = mode.get("settings") if isinstance(mode, dict) else None
    effort = data.get("effort") or (settings.get("reasoning_effort") if isinstance(settings, dict) else None)
    return effort if isinstance(effort, str) and effort else None


def find_transcript(session_id, codex_home=None):
    """A paginated thread can have dated segments distinct from its original rollout."""
    session_id = _thread_id(session_id)
    root = Path(codex_home or os.environ.get("CODEX_HOME") or Path.home() / ".codex") / "sessions"
    files = [p for p in root.glob(f"*/*/*/rollout-*-{session_id}*.jsonl")
             if re.search(rf"-{session_id}(?:_[0-9a-f-]{{36}})?\.jsonl$", p.name, re.I)
             and Path(path_key(p)).is_relative_to(Path(path_key(root)))]
    if len(files) == 1 and files[0].stem.endswith("-" + session_id):
        return files[0]
    if files:
        from desktop_seed import active_rollout
        active = path_key(active_rollout(session_id))
        for candidate in files:
            if path_key(candidate) == active:
                return candidate
    raise LedgerError("无法核实桌面当前使用的会话记录。")


def _header(stream, session_id, cwd):
    line = stream.readline(MAX_RECORD_BYTES + 1)
    try:
        row = json.loads(line)
        if row.get("type") != "session_meta" or len(line) > MAX_RECORD_BYTES:
            raise ValueError()
        meta = row["payload"]
        if _thread_id(meta["id"]) != session_id:
            raise LedgerError("会话记录与钩子的线程编号不一致。")
        source = meta.get("source")
        root_id = meta.get("session_id")
        fork = meta.get("forked_from_id")
        if (isinstance(source, dict) or meta.get("parent_thread_id")
                or meta.get("thread_source") == "subagent" or (root_id and root_id != session_id)):
            raise LedgerError("子代理或继承了其他历史的会话不参与自动交接。")
        if fork:
            base = meta.get("history_base") or {}
            if (_thread_id(fork) == session_id or not isinstance(base,dict) or not base.get("thread_id")
                    or type(base.get("end_ordinal_exclusive")) is not int
                    or base.get("end_ordinal_exclusive") != meta.get("forked_from_ordinal_exclusive")
                    or base.get("end_ordinal_exclusive") != row.get("ordinal")):
                raise LedgerError("无法核实分支的继承边界，保持原会话。")
        root = meta["cwd"]
        if not isinstance(root, str) or not root or not os.path.isabs(root):
            raise LedgerError("记录缺少绝对工作目录。")
        if cwd and _cwd(root) != _cwd(cwd):
            raise LedgerError("当前工作目录与会话起始目录不一致，需核实工作区。")
        return meta, stream.tell(), _hash(line)
    except LedgerError:
        raise
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise LedgerError("会话记录头不可识别。") from exc


def _compaction_key(row):
    payload = row.get("payload")
    if not isinstance(payload, dict):
        raise LedgerError("遇到无法识别的压缩记录。")
    # A persisted CompactedItem is the completion record. Tool starts, SessionStart,
    # mirrors in event_msg and the model's encrypted response are not additional events.
    for field in ("compaction_response_id", "window_id", "id"):
        value = payload.get(field)
        if isinstance(value, str) and value:
            return field + ":" + value
    if not row.get("timestamp") or not ("message" in payload or "replacement_history" in payload):
        raise LedgerError("压缩记录缺少可验证的完成标识。")
    # Some older rollouts have no item ID. A rewrite can renumber ordinals,
    # so fingerprint the immutable payload and timestamp, independent of ordering.
    content = json.dumps([row["timestamp"], payload], ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "sha256:" + _hash(content.encode())


def _mark(stream, position):
    stream.seek(max(position - MARKER_BYTES, 0))
    result = _hash(stream.read(min(position, MARKER_BYTES)))
    stream.seek(position)
    return result


SCHEMA = """
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS thread_runtime(thread TEXT PRIMARY KEY, reasoning_effort TEXT);
CREATE TABLE IF NOT EXISTS opening_runtime(
 thread TEXT PRIMARY KEY, turn_id TEXT NOT NULL, model TEXT, reasoning_effort TEXT
);
CREATE TABLE IF NOT EXISTS handoff_receipts(token TEXT PRIMARY KEY, accepted_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS image_history(
 thread TEXT PRIMARY KEY, body TEXT NOT NULL, episode INTEGER NOT NULL, watching INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS recovery_notes(
 thread TEXT PRIMARY KEY, turn_id TEXT, summary TEXT NOT NULL, observed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS retry_idle(
 thread TEXT PRIMARY KEY, source TEXT NOT NULL, last_id INTEGER NOT NULL, checked INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS thread_authority(thread TEXT PRIMARY KEY, turn_id TEXT, proof TEXT);
CREATE TABLE IF NOT EXISTS handoff_authority(token TEXT PRIMARY KEY, proof TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS threads(
 id TEXT PRIMARY KEY, cwd TEXT NOT NULL, originator TEXT NOT NULL, source TEXT NOT NULL,
 desktop INTEGER NOT NULL, model TEXT, state TEXT NOT NULL DEFAULT 'active',
 threshold INTEGER, parent TEXT, token TEXT, child TEXT,
 cursor INTEGER NOT NULL DEFAULT 0, marker TEXT, header_hash TEXT, synced INTEGER NOT NULL DEFAULT 0,
 turn_id TEXT, progress TEXT NOT NULL DEFAULT '', burst INTEGER NOT NULL DEFAULT 0,
 baseline TEXT, checkpoint TEXT, actual_window INTEGER, transcript_path TEXT
);
CREATE TABLE IF NOT EXISTS compactions(
 thread TEXT NOT NULL, event_key TEXT NOT NULL, ts REAL, turn_id TEXT,
 progress TEXT NOT NULL, repeated INTEGER NOT NULL, model TEXT, actual_window INTEGER,
 PRIMARY KEY(thread,event_key)
);
CREATE TABLE IF NOT EXISTS facts(
 thread TEXT NOT NULL, identity TEXT NOT NULL, kind TEXT NOT NULL,
 body TEXT NOT NULL, PRIMARY KEY(thread,identity)
);
CREATE TABLE IF NOT EXISTS pending_triggers(
 thread TEXT PRIMARY KEY, turn_id TEXT NOT NULL, trigger_type TEXT NOT NULL, starting_count INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS compaction_sources(
 thread TEXT NOT NULL, event_key TEXT NOT NULL, trigger_type TEXT NOT NULL, PRIMARY KEY(thread,event_key)
);
CREATE TABLE IF NOT EXISTS handoffs(
 token TEXT PRIMARY KEY, parent_id TEXT NOT NULL, child_id TEXT,
 packet_text TEXT NOT NULL, packet TEXT NOT NULL, state TEXT NOT NULL,
 sent INTEGER NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS handoff_child ON handoffs(child_id) WHERE child_id IS NOT NULL;
CREATE TABLE IF NOT EXISTS handoff_layout(
 token TEXT PRIMARY KEY, attempts INTEGER NOT NULL DEFAULT 0,
 lease_until REAL NOT NULL DEFAULT 0, result TEXT
);
"""


class Ledger:
    def __init__(self, data_dir):
        directory = Path(data_dir)
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = directory / "continuity.sqlite3"
        self.db = sqlite3.connect(self.path, timeout=15, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA busy_timeout=15000")
        self.db.executescript(SCHEMA)
        if os.name != "nt":
            self.path.chmod(0o600)

    def close(self):
        self.db.close()

    @contextmanager
    def _transaction(self):
        self.db.execute("BEGIN IMMEDIATE")
        try:
            yield
            self.db.commit()
        except BaseException:
            self.db.rollback()
            raise

    def _row(self, thread):
        result = self.db.execute("SELECT * FROM threads WHERE id=?", (thread,)).fetchone()
        if result is None:
            raise LedgerError("没有可核实的主会话记录。")
        return result

    def status(self, session_id, *, check_retries=True):
        row = self.db.execute("SELECT * FROM threads WHERE id=?", (session_id,)).fetchone()
        if row is None:
            return None
        result = {key: row[key] for key in (
            "id", "cwd", "originator", "source", "model", "state", "parent", "token", "child",
            "turn_id", "actual_window", "transcript_path",
        )}
        result.update({key: bool(row[key]) for key in ("burst", "desktop", "synced")})
        result["managed_seed"] = _managed(row["originator"])
        runtime = self.db.execute("SELECT reasoning_effort FROM thread_runtime WHERE thread=?", (session_id,)).fetchone()
        result["reasoning_effort"] = runtime[0] if runtime else None
        incoming = self.db.execute("SELECT token FROM handoffs WHERE child_id=?", (session_id,)).fetchone()
        result["incoming_token"] = incoming[0] if incoming else None
        if row["state"] == "accepting":
            result["token"] = result["incoming_token"]
        result["write_fenced"] = row["state"] == "paused" and bool(self.db.execute(
            "SELECT 1 FROM handoffs WHERE state='cancelled' AND ((parent_id=? AND token=?) OR child_id=?)",
            (session_id, row["token"], session_id),
        ).fetchone())
        result["baseline_stored"] = row["baseline"] is not None
        result["count"], result["normal_count"] = self.db.execute(
            "SELECT COUNT(*),COALESCE(SUM(1-repeated),0) FROM compactions WHERE thread=?",
            (session_id,),
        ).fetchone()
        setting = self.db.execute("SELECT value FROM settings WHERE key='threshold'").fetchone()
        result["threshold"] = row["threshold"] or (int(setting[0]) if setting else DEFAULT_THRESHOLD)
        found = dict(self.db.execute("SELECT trigger_type,COUNT(*) FROM compaction_sources WHERE thread=? "
                                     "GROUP BY trigger_type", (session_id,)))
        result["triggers"] = {t: found.get(t, 0) for t in ("auto", "manual")}
        result["triggers"]["unknown"] = result["count"] - sum(result["triggers"].values())
        history, episode, _ = self.image_history(session_id)
        result["images"] = dict(images.totals(history or images.empty(True)),episode=episode)
        evidence,guarded = reconnect.MISSING,False
        if (check_retries and result["desktop"] and result["synced"] and row["state"]=="active"
                and not (result["managed_seed"] and not row["parent"])):
            after = 0
            if row["parent"]:
                # Pre-receipt retries are not work. Nor are the seed marker,
                # acknowledgement, status queries or inherited instructions.
                receipt = self.db.execute("SELECT accepted_at FROM handoff_receipts WHERE token=?",
                                          (result["incoming_token"],)).fetchone()
                progress = self.db.execute("SELECT 1 FROM facts WHERE thread=? "
                                           "AND kind IN ('user','applied_change','evidence') LIMIT 1",(session_id,)).fetchone()
                guarded = not (receipt and progress)
                if not guarded:
                    try:
                        after = int(datetime.fromisoformat(receipt[0]).timestamp())+1
                    except (ValueError,TypeError,OSError,OverflowError):
                        guarded = True
            if not guarded:
                evidence = reconnect.scan(session_id, enhanced=result["images"]["bytes"]>=images.MONITOR,
                                          accepted_after=after, ledger=self.db)
        images.assess(result,evidence=evidence,guarded=guarded)
        return result

    def image_history(self, sid):
        row = self.db.execute("SELECT body,episode,watching FROM image_history WHERE thread=?",(sid,)).fetchone()
        return (json.loads(row[0]),row[1],row[2]) if row else (None,0,0)

    def image_references(self, sid, inherited=None, selected=None):
        history = self.image_history(sid)[0] or images.empty(True)
        return images.references(history,inherited,selected)

    def _save_recovery(self, sid):
        # Independent from the safety checkpoint. A snapshot must never authorize a dispatch.
        from packet import compact_context
        raw = self.packet(sid)
        note = raw.get("checkpoint") or {}
        refs = self.image_references(sid,raw.get("inherited"),note.get("image_refs"))
        draft = images.plain(compact_context(**raw,recovery=True))
        body = _json({"context":draft,"references":refs})
        self.db.execute("INSERT INTO recovery_notes VALUES(?,?,?,?) ON CONFLICT(thread) DO UPDATE SET "
                        "turn_id=excluded.turn_id,summary=excluded.summary,observed_at=excluded.observed_at "
                        "WHERE recovery_notes.summary<>excluded.summary OR recovery_notes.turn_id IS NOT excluded.turn_id",
                        (sid,self._row(sid)["turn_id"],body,datetime.now().astimezone().isoformat(timespec="seconds")))

    def saved_recovery(self,sid):
        row = self.db.execute("SELECT * FROM recovery_notes WHERE thread=?",(sid,)).fetchone()
        if not row:
            raise LedgerError("本机尚无该聊天的图片阈值备档。")
        value = json.loads(row["summary"])
        return {"mode":"saved_preview","source":sid,"observed_at":row["observed_at"],
                "preview":value["context"]+"\n"+images.reference_note(value["references"]),
                "instruction":"历史备档可能已经过期。先核实最新指令、执行权、实际文件和在途工作。此预览不授权操作。"}

    def latest_compaction(self, session_id):
        return self.db.execute("SELECT event_key,turn_id,repeated FROM compactions WHERE thread=? "
                               "ORDER BY rowid DESC LIMIT 1", (session_id,)).fetchone()

    def observe_trigger(self, session_id, event, turn, trigger):
        """Only annotate an observed same-turn Pre/Post pair bracketing one completed item."""
        if event not in ("PreCompact", "PostCompact") or not turn or trigger not in ("auto", "manual"):
            return
        with self._transaction():
            row = self._row(session_id)
            if not row["synced"]:
                self.db.execute("DELETE FROM pending_triggers WHERE thread=?", (session_id,))
                return
            count = self.db.execute("SELECT COUNT(*) FROM compactions WHERE thread=?", (session_id,)).fetchone()[0]
            if event == "PreCompact":
                self.db.execute("INSERT OR REPLACE INTO pending_triggers VALUES(?,?,?,?)",
                                (session_id, turn, trigger, count))
                return
            pending = self.db.execute("SELECT * FROM pending_triggers WHERE thread=?", (session_id,)).fetchone()
            self.db.execute("DELETE FROM pending_triggers WHERE thread=?", (session_id,))
            if not pending or (pending["turn_id"], pending["trigger_type"], pending["starting_count"] + 1) != (turn, trigger, count):
                return
            last = self.latest_compaction(session_id)
            if last and last["turn_id"] == turn:
                self.db.execute("INSERT OR IGNORE INTO compaction_sources VALUES(?,?,?)",
                                (session_id, last["event_key"], trigger))

    def set_threshold(self, value, session_id=None):
        if type(value) is not int or not 1 <= value <= 10000:
            raise LedgerError("阈值应为 1 至 10000 的整数。")
        with self._transaction():
            if session_id is None:
                self.db.execute("INSERT OR REPLACE INTO settings VALUES('threshold',?)", (str(value),))
            else:
                self._row(session_id)
                self.db.execute("UPDATE threads SET threshold=? WHERE id=?", (value, session_id))

    def _fact(self, thread, identity, item):
        text = item.get("text")
        if not isinstance(text, str) or not text.strip():
            return False
        limited = dict(item)
        if len(text) > 24000:
            limited["text"] = text[:24000] + "\n[本段有省略，请回查来源记录。]"
        if len(_json(limited)) > 35000:
            limited = {key: limited[key] for key in ("kind", "text", "ref") if key in limited}
        changed = self.db.execute(
            "INSERT OR IGNORE INTO facts(thread,identity,kind,body) VALUES(?,?,?,?)",
            (thread, identity, limited["kind"], _json(limited)),
        ).rowcount
        return bool(changed)

    def record(self, session_id, kind, text, ref=""):
        with self._transaction():
            self._row(session_id)
            identity = "extra:" + _hash(_json([kind, ref, text]).encode())
            return self._fact(session_id, identity, {"kind": kind, "text": text, "ref": str(ref)[:500]})

    def checkpoint(self, session_id, body):
        if not isinstance(body, dict) or len(_json(body)) > 180000:
            raise LedgerError("检查点格式或大小不合要求。")
        with self._transaction():
            self._row(session_id)
            self.db.execute("UPDATE threads SET checkpoint=? WHERE id=?", (_json(body), session_id))
            if self.image_history(session_id)[2]:
                self._save_recovery(session_id)

    def set_baseline(self, session_id, baseline):
        if not isinstance(baseline, dict) or len(_json(baseline)) > 180000:
            raise LedgerError("工作区基线过大或格式不合要求。")
        with self._transaction():
            self._row(session_id)
            self.db.execute("UPDATE threads SET baseline=COALESCE(baseline,?) WHERE id=?",
                            (_json(baseline), session_id))

    def _clip(self, thread, row, state):
        key = _compaction_key(row)
        old = self.db.execute("SELECT repeated FROM compactions WHERE thread=? AND event_key=?",
                              (thread, key)).fetchone()
        if old:
            state["burst"] = bool(old["repeated"])
            return False
        now = _stamp(row.get("timestamp"))
        last = self.db.execute(
            "SELECT ts,turn_id,progress FROM compactions WHERE thread=? ORDER BY rowid DESC LIMIT 1",
            (thread,),
        ).fetchone()
        repeated = bool(last and state["turn_id"] and state["turn_id"] == last["turn_id"]
                        and last["progress"] == state["progress"] and now is not None
                        and last["ts"] is not None and 0 <= now - last["ts"] <= BURST_SECONDS)
        self.db.execute("INSERT INTO compactions VALUES(?,?,?,?,?,?,?,?)", (
            thread, key, now, state["turn_id"], state["progress"], int(repeated),
            state["model"], state["actual_window"],
        ))
        state["burst"] = repeated
        return True

    def _scan_record(self, thread, row, raw, state, extract, meta):
        kind = row.get("type")
        data = row.get("payload")
        if not isinstance(data, dict):
            return
        if kind == "compacted":
            self._clip(thread, row, state)
            return
        # A manual compaction can persist immediately after task_started, before
        # the first turn_context for the new turn. Both boundaries are authoritative.
        started = kind == "event_msg" and data.get("type") == "task_started"
        if (kind == "turn_context" or started) and data.get("turn_id") and state["turn_id"] != data["turn_id"]:
            state["turn_id"] = data["turn_id"]
            state["burst"] = False
        if started:
            window = data.get("model_context_window")
            if type(window) is int and window > 0:
                state["actual_window"] = window
        if kind == "turn_context":
            state["model"] = data.get("model") or state["model"]
            proof = _effective_policy(meta, data)
            self.db.execute("INSERT OR REPLACE INTO thread_authority VALUES(?,?,?)",
                            (thread, data.get("turn_id"), _json(proof) if proof else None))
            effort = turn_effort(data)
            self.db.execute("INSERT OR REPLACE INTO thread_runtime VALUES(?,?)",
                            (thread, effort))
            # Only a real opening turn proves what the recipient actually ran.
            # Later turns and changes to the model picker cannot rewrite it.
            # thread/inject_items also persists an "auto-compact-0" context
            # with the picker setting, before the recipient has run any task.
            if (data.get("turn_id") and not str(data["turn_id"]).startswith("auto-compact-")
                    and _managed(meta.get("originator") or "")):
                self.db.execute("INSERT OR IGNORE INTO opening_runtime VALUES(?,?,?,?)",
                                (thread, data["turn_id"], data.get("model"), effort))
        if kind == "event_msg" and data.get("type") == "token_count":
            info = data.get("info")
            window = info.get("model_context_window") if isinstance(info, dict) else None
            if type(window) is int and window > 0:
                state["actual_window"] = window
        # Any observable tool result may represent work. Treat it conservatively
        # as progress even when the particular tool's output is deliberately opaque.
        if ((kind == "response_item" and data.get("type") in ("custom_tool_call_output", "function_call_output"))
                or (kind == "event_msg" and data.get("type") in ("exec_command_end", "patch_apply_end"))):
            state["progress"] = _hash(raw.rstrip(b"\r\n"))
            state["burst"] = False
        if (kind=="event_msg" and data.get("type")=="patch_apply_end" and data.get("success") is True
                and data.get("changes") and self.db.execute(
                    "SELECT 1 FROM threads WHERE id=? AND state='active' AND parent IS NOT NULL",(thread,)).fetchone()):
            self._fact(thread,"post-receipt-change",{"kind":"applied_change","text":"接手后已应用工程修改。"})
        item = extract(row)
        if item and item.get("kind") and item.get("text"):
            # Hash the persisted record to preserve chronology even when a prompt
            # legitimately occurs more than once. Never persist raw tool transcripts.
            identity = "rollout:" + _hash(raw.rstrip(b"\r\n"))
            if not item.get("ref"):
                ordinal = row.get("ordinal")
                item["ref"] = f"{thread}/{ordinal if ordinal is not None else row.get('timestamp', '')}"
            self._fact(thread, identity, item)

    def catch_up(self, session_id, transcript_path=None, cwd=None, model=None, *, budget=4.0, rebuild=False,
                 check_retries=True):
        """Advance in resumable transactions without holding the writer lock across chunks."""
        deadline = time.monotonic()+budget
        path = transcript_path or find_transcript(session_id)
        last = -1
        while True:
            state = self.sync(session_id,path,cwd,model,rebuild=rebuild,deadline=deadline,check_retries=check_retries)
            rebuild = False
            if state["synced"] or not state["desktop"] or time.monotonic() >= deadline:
                return state
            cursor = self._row(session_id)["cursor"]
            if cursor == last:
                return state
            last = cursor

    def sync(self, session_id, transcript_path=None, cwd=None, model=None, *, rebuild=False, deadline=None,
             check_retries=True):
        from packet import extract_record

        session_id = _thread_id(session_id)
        source = Path(transcript_path) if transcript_path else find_transcript(session_id)
        with source.open("rb") as stream:
            meta, first, header_hash = _header(stream, session_id, cwd)
            originator = str(meta.get("originator") or "")
            origin_key = originator.strip().casefold().replace("_", " ")
            desktop = origin_key in {"codex desktop", "codex work desktop", "chatgpt desktop"} or _managed(originator)
            # Serialize synchronization, so replay/cursor/facts advance together.
            with self._transaction():
                self.db.execute(
                    "INSERT OR IGNORE INTO threads(id,cwd,originator,source,desktop,model) VALUES(?,?,?,?,?,?)",
                    (session_id, meta["cwd"], originator, str(meta.get("source") or ""), int(desktop), model),
                )
                prior = self._row(session_id)
                if _cwd(prior["cwd"]) != _cwd(meta["cwd"]) or prior["originator"] != originator:
                    raise LedgerError("相同会话编号对应的工作区或客户端已改变。")
                if not desktop:
                    return self.status(session_id)
                state = {k: prior[k] for k in ("model", "turn_id", "progress", "burst", "actual_window")}
                offset = prior["cursor"]
                limit = os.fstat(stream.fileno()).st_size
                seen_policy = self.db.execute("SELECT 1 FROM thread_authority WHERE thread=?", (session_id,)).fetchone()
                history,episode,watching = self.image_history(session_id)
                changed_notes = rebuild or history is None or not prior["synced"]
                if not (not rebuild and history is not None and seen_policy and first <= offset <= limit and prior["header_hash"] == header_hash
                        and _mark(stream, offset) == prior["marker"]):
                    offset = first
                    changed_notes = True
                    history = images.inherited(meta,MAX_RECORD_BYTES,deadline or time.monotonic()+3)
                    for fact in history.pop("branch_requests", []):
                        identity = "branch:"+_hash(_json([fact["thread_id"],fact["ref"]]).encode())
                        self._fact(session_id,identity,fact)
                    state.update(turn_id=None, progress="", burst=False)
                    self.db.execute("INSERT OR REPLACE INTO thread_authority VALUES(?,NULL,NULL)", (session_id,))
                stream.seek(offset)
                start = offset
                while offset < limit and offset - start < SYNC_BYTES:
                    raw = stream.readline(MAX_RECORD_BYTES + 1)
                    if len(raw) > MAX_RECORD_BYTES:
                        raise LedgerError("会话单条记录超过可验证范围，自动交接暂停。")
                    if not raw.endswith(b"\n"):
                        break  # the writer has not finished this line
                    try:
                        row = json.loads(raw)
                    except (ValueError, TypeError) as exc:
                        raise LedgerError("会话记录不完整，保留最近一次已核实的状态。") from exc
                    if not isinstance(row, dict):
                        raise LedgerError("会话记录格式不受支持。")
                    if row.get("type") == "session_meta":
                        identity = (row.get("payload") or {}).get("id")
                        if identity != session_id:
                            raise LedgerError("发现继承的历史记录，暂停自动交接。")
                    before = len(history["items"])
                    images.observe(history,row,offset)
                    data = row.get("payload") if isinstance(row.get("payload"),dict) else {}
                    if (len(history["items"])!=before or row.get("type")=="compacted"
                            or data.get("role")=="user" or data.get("type") in ("user_message","thread_rolled_back")):
                        changed_notes = True
                    self._scan_record(session_id, row, raw, state, extract_record, meta)
                    offset = stream.tell()
                synced = offset >= os.fstat(stream.fileno()).st_size
                if synced:
                    above = int(images.totals(history)["bytes"]>=images.PREPARE)
                    episode += int(above and not watching)
                    watching = above
                self.db.execute("INSERT OR REPLACE INTO image_history VALUES(?,?,?,?)",
                                (session_id,_json(history),episode,watching))
                self.db.execute(
                    "UPDATE threads SET cursor=?,marker=?,header_hash=?,synced=?,model=?,turn_id=?,"
                    "progress=?,burst=?,actual_window=?,transcript_path=? WHERE id=?",
                    (offset, _mark(stream, offset), header_hash, int(synced), model or state["model"],
                     state["turn_id"], state["progress"], int(state["burst"]), state["actual_window"],
                     str(source.resolve()), session_id),
                )
                if synced and watching and (changed_notes or prior["turn_id"]!=state["turn_id"]):
                    self._save_recovery(session_id)
            return self.status(session_id,check_retries=check_retries)

    def packet(self, session_id):
        row = self._row(session_id)
        facts = [json.loads(item[0]) for item in self.db.execute(
            "SELECT body FROM facts WHERE thread=? ORDER BY rowid", (session_id,)
        )]
        parent = self.db.execute(
            "SELECT packet FROM handoffs WHERE child_id=? AND state IN ('claimed','complete')", (session_id,)
        ).fetchone()
        return dict(thread_id=session_id, cwd=row["cwd"], facts=facts,
                    checkpoint=json.loads(row["checkpoint"]) if row["checkpoint"] else None,
                    inherited=json.loads(parent[0]) if parent else None,
                    baseline=json.loads(row["baseline"]) if row["baseline"] else None,
                    model=row["model"], count=self.db.execute("SELECT COUNT(*) FROM compactions WHERE thread=?",
                                                              (session_id,)).fetchone()[0])

    def claim(self, session_id, packet_text=None, handoff_packet=None, expected_turn=None, *,
              token=None, expected_checkpoint=None, current_revision=None):
        """Freeze material before outside dispatch. A timeout cannot create a second claim."""
        if not isinstance(packet_text, str) or not packet_text.strip():
            raise LedgerError("发起交接前必须冻结有效的交接说明。")
        if len(packet_text) > 160000:
            raise LedgerError("交接说明过长。")
        with self._transaction():
            row = self._row(session_id)
            if row["state"] != "active" or not row["desktop"] or not row["synced"] or row["burst"]:
                return None
            if _managed(row["originator"]) and not row["parent"]:
                return None
            if expected_turn and row["turn_id"] != expected_turn:
                return None
            if expected_checkpoint is not None:
                count = self.db.execute("SELECT COUNT(*) FROM compactions WHERE thread=?", (session_id,)).fetchone()[0]
                current_images = images.totals(self.image_history(session_id)[0] or images.empty())
                if (json.loads(row["checkpoint"] or "null") != expected_checkpoint
                        or expected_checkpoint.get("image_revision") != current_images["revision"]
                        or expected_checkpoint.get("count") != count
                        or (current_revision is not None and current_revision() != expected_checkpoint.get("user_revision"))):
                    return None
            authority = self._authority(session_id)
            if not authority:
                raise LedgerError("无法核实本轮的有效权限、审批和工作区范围，原会话保留执行权。")
            packet = handoff_packet if handoff_packet is not None else {"text": packet_text}
            if not isinstance(packet, dict) or len(_json(packet)) > 600000:
                raise LedgerError("交接包格式或大小不合要求。")
            token = token or uuid.uuid4().hex
            if self.db.execute("SELECT 1 FROM handoffs WHERE token=?", (token,)).fetchone():
                return None
            self.db.execute("INSERT INTO handoffs(token,parent_id,child_id,packet_text,packet,state) "
                            "VALUES(?,?,NULL,?,?, 'dispatching')",
                            (token, session_id, packet_text, _json(packet)))
            self.db.execute("UPDATE threads SET state='dispatching', token=?,child=NULL WHERE id=?",
                            (token, session_id))
            self.db.execute("INSERT INTO handoff_authority VALUES(?,?)", (token, _json(authority)))
            return token

    def _authority(self, thread):
        row = self.db.execute("SELECT a.proof FROM thread_authority a JOIN threads t ON t.id=a.thread "
                              "WHERE a.thread=? AND a.turn_id IS NOT NULL AND a.turn_id=t.turn_id AND t.synced=1",
                              (thread,)).fetchone()
        return json.loads(row[0]) if row and row[0] else None

    def permission_report(self, token, child_id):
        frozen = self.db.execute("SELECT a.proof FROM handoff_authority a JOIN handoffs h ON h.token=a.token "
                                 "WHERE a.token=? AND h.child_id=?", (token, child_id)).fetchone()
        child = self._authority(child_id)
        if not frozen or not child:
            return {"match": None, "reason": "missing_effective_policy", "different_fields": []}
        parent = json.loads(frozen[0])
        differences = sorted(k for k in parent.keys() | child.keys() if parent.get(k) != child.get(k))
        return {"match": not differences, "reason": "different" if differences else "verified",
                "different_fields": differences}

    def permission_match(self, token, child_id):
        return self.permission_report(token, child_id)["match"]

    def permit_send(self, parent_id, token):
        """Commit the send reservation before invoking an external, non-idempotent tool."""
        with self._transaction():
            cursor = self.db.execute(
                "UPDATE handoffs SET sent=1 WHERE parent_id=? AND token=? AND sent=0 AND state='dispatching' "
                "AND EXISTS(SELECT 1 FROM threads WHERE id=? AND token=? AND state='dispatching')",
                (parent_id, token, parent_id, token),
            )
            return cursor.rowcount == 1

    def handoff(self, token):
        row = self.db.execute("SELECT h.*,r.accepted_at FROM handoffs h LEFT JOIN handoff_receipts r "
                              "ON r.token=h.token WHERE h.token=?", (token,)).fetchone()
        if row is None:
            return None
        result = dict(row)
        result["packet"] = json.loads(result["packet"])
        return result

    def opening_mode(self, info):
        packet = info["packet"]
        if "reasoning_effort" not in packet:
            return None  # Earlier versions did not freeze the source effort.
        source = packet.get("reasoning_effort")
        row = self.db.execute("SELECT model,reasoning_effort FROM opening_runtime WHERE thread=?",
                              (info["child_id"],)).fetchone()
        report = {"source_model":packet.get("model"), "source_effort":source,
                  "opening_model":row["model"] if row else None,
                  "opening_effort":row["reasoning_effort"] if row else None}
        if row is None:
            status = "pending"
        elif source == "persistent":
            status = "verified" if (report["opening_effort"] == source and report["opening_model"]
                                    and report["opening_model"] == report["source_model"]) else "mismatch"
        elif report["opening_effort"] == "persistent":
            status = "mismatch"  # Do not silently opt an ordinary task into persistent work.
        else:
            status = "ordinary"
        return {**report, "state":status}

    def accept(self, token, child_id):
        with self._transaction():
            info = self.handoff(token)
            if not info or info["parent_id"] == child_id:
                return False
            if info["state"] in ("claimed", "complete"):
                return info["child_id"] == child_id
            if info["state"] != "dispatching":
                return False
            parent = self._row(info["parent_id"])
            child = self._row(child_id)
            if (not child["desktop"] or child["state"] != "active" or child["parent"]
                    or parent["state"] != "dispatching" or parent["token"] != token
                    or not child["synced"] or _cwd(parent["cwd"]) != _cwd(child["cwd"])):
                return False
            # A real successor has no unrelated human request before the opening
            # handoff marker (the packet filter omits that marker from user facts).
            if self.db.execute("SELECT 1 FROM facts WHERE thread=? AND kind='user' LIMIT 1",
                               (child_id,)).fetchone():
                return False
            self.db.execute("UPDATE handoffs SET child_id=?,state='claimed' WHERE token=?", (child_id, token))
            self.db.execute("UPDATE threads SET state='claimed',child=? WHERE id=?", (child_id, parent["id"]))
            self.db.execute("UPDATE threads SET state='accepting',parent=? WHERE id=?", (parent["id"], child_id))
            return True

    def complete(self, token, child_id, *, arrange=False, revision_matches=None):
        with self._transaction():
            info = self.handoff(token)
            if not info or info["child_id"] != child_id:
                return False
            if info["state"] == "complete":
                return True
            if (info["state"] != "claimed" or self._row(child_id)["state"] != "accepting"
                    or self._row(info["parent_id"])["state"] != "claimed"):
                return False
            if ((self.opening_mode(info) or {}).get("state") in ("pending", "mismatch")
                    or images.totals(self.image_history(child_id)[0] or images.empty())["bytes"]
                    or self.permission_match(token, child_id) is not True
                    or (revision_matches is not None and not revision_matches())):
                return False
            self.db.execute("INSERT INTO handoff_receipts(token,accepted_at) VALUES(?,?)",
                            (token, datetime.now().astimezone().isoformat(timespec="seconds")))
            self.db.execute("UPDATE handoffs SET state='complete' WHERE token=?", (token,))
            self.db.execute("UPDATE threads SET state='retired' WHERE id=?", (info["parent_id"],))
            # Transfer the actual work, but never reuse a parent's approval to
            # dispatch a second time. The child must reach its own safe point.
            note = dict(info["packet"].get("checkpoint") or {})
            note.pop("turn_id", None)
            note["safe_to_handoff"] = False
            self.db.execute("UPDATE threads SET state='active',checkpoint=? WHERE id=?", (_json(note), child_id))
            if arrange:
                # The accepted worker and its durable sidebar job commit together.
                self.db.execute("INSERT INTO handoff_layout(token) VALUES(?)", (token,))
            return True

    def reclaim_pending(self, parent_id, token):
        """A new parent instruction can supersede a receipt only before ownership changes."""
        with self._transaction():
            info = self.handoff(token)
            parent = self._row(parent_id)
            if (not info or info["parent_id"] != parent_id or parent["token"] != token
                    or info["state"] != "claimed" or parent["state"] != "claimed" or not info["child_id"]):
                return False
            child = self._row(info["child_id"])
            if child["state"] != "accepting" or child["parent"] != parent_id:
                return False
            self.db.execute("UPDATE threads SET state='paused' WHERE id=?", (child["id"],))
            self.db.execute("UPDATE handoffs SET state='cancelled' WHERE token=?", (token,))
            self.db.execute("UPDATE threads SET state='active',token=NULL,child=NULL WHERE id=?", (parent_id,))
            return True

    def check_in(self, session_id):
        row = self.db.execute("SELECT token FROM handoffs WHERE child_id=?", (session_id,)).fetchone()
        return self.handoff(row[0]) if row else None

    def state_after_prompt(self, session_id):
        # Serialize with claim's checkpoint check after the prompt revision was
        # persisted. A racing publication is either rejected or seen by this turn.
        with self._transaction():
            state = self.status(session_id,check_retries=False)
        # Do not run optional connection queries while the writer is locked.
        return self.status(session_id) if state["state"]=="active" else state

    def release_unsent(self, session_id, token, *, target_declined=False):
        """Release an unclaimed send only before sending or on a verified target rejection."""
        with self._transaction():
            parent = self._row(session_id)
            if parent["state"] != "dispatching" or parent["token"] != token:
                return False
            changed = self.db.execute("UPDATE handoffs SET state='cancelled' WHERE token=? AND parent_id=? "
                                      "AND state='dispatching' AND (sent=0 OR ?) AND child_id IS NULL",
                                      (token, session_id, target_declined)).rowcount
            if changed:
                self.db.execute("UPDATE threads SET state='active',token=NULL,child=NULL WHERE id=?", (session_id,))
            return bool(changed)

    def interrupt(self, session_id):
        with self._transaction():
            row = self._row(session_id)
            if row["state"] == "retired":
                return
            parent_id = row["parent"] if row["state"] == "accepting" else session_id
            parent = self._row(parent_id)
            if parent["state"] in ("dispatching", "claimed"):
                unsent = self.db.execute("SELECT 1 FROM handoffs WHERE token=? AND sent=0 AND child_id IS NULL",
                                         (parent["token"],)).fetchone()
                self.db.execute("UPDATE handoffs SET state='cancelled' WHERE token=?", (parent["token"],))
                if unsent:
                    self.db.execute("UPDATE threads SET token=NULL WHERE id=?", (parent_id,))
                if parent["child"]:
                    self.db.execute("UPDATE threads SET state='paused' WHERE id=?", (parent["child"],))
            self.db.execute("UPDATE threads SET state='paused' WHERE id=?", (parent_id,))

    def cancel(self, parent_id, token):
        with self._transaction():
            info = self.handoff(token)
            if not info or info["parent_id"] != parent_id or info["state"] not in ("dispatching", "claimed"):
                return False
            if info["child_id"] and self._row(info["child_id"])["state"] != "accepting":
                return False
            self.db.execute("UPDATE handoffs SET state='cancelled' WHERE token=?", (token,))
            self.db.execute("UPDATE threads SET state='paused' WHERE id=?", (parent_id,))
            if not info["sent"] and not info["child_id"]:
                self.db.execute("UPDATE threads SET token=NULL WHERE id=?", (parent_id,))
            if info["child_id"]:
                self.db.execute("UPDATE threads SET state='paused' WHERE id=?", (info["child_id"],))
            return True

    def resume(self, session_id, force=False):
        """Only ordinary pauses may be resumed without reconciling an external dispatch."""
        with self._transaction():
            row = self._row(session_id)
            if row["state"] != "paused":
                return False
            conflict = self.db.execute(
                "SELECT sent,child_id FROM handoffs WHERE state='cancelled' AND parent_id=? AND token=?",
                (session_id, row["token"]),
            ).fetchone()
            incoming = self.db.execute(
                "SELECT 1 FROM handoffs WHERE state='cancelled' AND child_id=?", (session_id,)
            ).fetchone()
            if incoming:
                return False
            if conflict and not force:
                if conflict["sent"] or conflict["child_id"]:
                    return False
                # v1.0.1 kept the token even on a cancelled, never-sent draft.
                # A user may already have continued manually in another chat.
                others = self.db.execute("SELECT cwd FROM threads WHERE id<>? AND desktop=1 "
                                         "AND state IN ('active','dispatching','claimed','accepting')", (session_id,))
                if any(_cwd(other["cwd"]) == _cwd(row["cwd"]) for other in others):
                    return False
            self.db.execute("UPDATE threads SET state='active',token=NULL,child=NULL WHERE id=?", (session_id,))
            return True
