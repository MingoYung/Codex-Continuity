"""Count typed inline request parts. Never decode an image or open a referenced file."""
from contextlib import contextmanager
from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import time
from uuid import UUID

import reconnect
from reconnect import WS_TARGET, CLIENT_TARGET, RETRY_TARGET


MIB = 1024 * 1024
PREPARE = 12 * MIB
MONITOR = 16 * MIB
HANDOFF = 20 * MIB  # Strictly greater. Exactly 20 MiB still needs a second signal.
INLINE = re.compile(r"(?i)^data:image/[a-z0-9.+-]+(?:;[^,\r\n]{0,160})?,")
DATA_TEXT = re.compile(r"(?i)data:image/[^\s,]{1,200},[a-z0-9+/=_%.~-]*")
LONG_TOKEN = re.compile(r"[A-Za-z0-9+/_=-]{256,}")
IMAGE_PATH = re.compile(r'(?i)<image\b[^>]{0,300}?\bpath="([^"\r\n]{1,1000})"')
TYPES = {"input_image", "image", "image_url", "output_image"}
TOOLS = {"function_call_output", "custom_tool_call_output", "tool_result", "mcp_tool_call_output"}


def plain(value):
    """Keep historical text from reintroducing pasted data URIs and encoded blobs."""
    if not isinstance(value, str):
        return value
    return LONG_TOKEN.sub("[长编码中间略，见原记录]", DATA_TEXT.sub("[内联图片已略]", value))


def local_reference(value):
    """Check local filesystem metadata only. Refuse network shares and reparse points."""
    if (not isinstance(value, str) or len(value) > 1024 or plain(value) != value
            or any(c in value for c in "\0\r\n<>\"|*?") or value.startswith(("//", "\\\\"))):
        return None
    p = Path(value)
    if (not p.is_absolute() or ".." in p.parts or ":" in value[len(p.drive):]
            or p.suffix.lower() not in {".png",".jpg",".jpeg",".gif",".webp",".bmp",".avif",".heic",".tiff"}):
        return None
    try:
        if os.name == "nt":
            import ctypes
            if ctypes.windll.kernel32.GetDriveTypeW(str(p.anchor)) not in (2, 3, 6):
                return None
        for current in (*reversed(p.parents), p):
            info = current.lstat()
            if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & 0x400:
                return None
        if stat.S_ISREG(info.st_mode) and info.st_size:
            return {"path":str(p), "stamp":[info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns]}
    except (OSError, ValueError, OverflowError):
        pass
    return None


def valid_refs(refs):
    return [r for r in refs if isinstance(r, dict) and local_reference(r.get("path")) == r]


def inline_size(part):
    if not isinstance(part, dict) or part.get("type") not in TYPES:
        return 0
    url = part.get("image_url") or part.get("url")
    if isinstance(url, dict):
        url = url.get("url")
    if isinstance(url, str):
        m = INLINE.match(url)
        if m and len(url) > m.end():
            return len(url) if url.isascii() else len(url.encode("utf8"))
    source = part.get("source")
    source = source if isinstance(source, dict) else part
    data = source.get("data") or source.get("b64_json")
    if isinstance(data, str) and (source.get("type") == "base64" or source.get("b64_json")
                                  or str(source.get("mimeType") or source.get("media_type")).startswith("image/")):
        return len(data) if data.isascii() else len(data.encode("utf8"))
    return 0


def empty(partial=False):
    return {"items":{}, "turn":0, "partial":partial, "since":0}


def _time(row):
    try:
        return int(datetime.fromisoformat(row["timestamp"].replace("Z","+00:00")).timestamp())
    except (KeyError, ValueError, AttributeError, OverflowError, OSError):
        return 0


def _refs(values):
    result = []
    for value in values[:16]:
        ref = local_reference(value)
        if ref and ref not in result:
            result.append(ref)
    return result


def _append(history, item, position):
    if not isinstance(item, dict):
        return
    kind = item.get("type")
    user = kind == "message" and item.get("role") == "user"
    if kind != "message" and kind not in TOOLS:
        return
    parts = item.get("content") if kind == "message" else item.get("output", item.get("content"))
    if isinstance(parts, dict):
        parts = parts.get("content", [parts])
    if not isinstance(parts, list):
        return
    key = item.get("id") or (item.get("call_id") if kind in TOOLS else None)
    stable = isinstance(key,str) and bool(key)
    key = (kind + ":" + key) if stable else position
    key = hashlib.sha256(key.encode("utf8")).hexdigest()
    if key in history["items"]:
        return
    if user:
        history["turn"] += 1
    sizes, paths = [], []
    for part in parts:
        size = inline_size(part)
        if size:
            sizes.append(size)
            paths.append(part.get("local_path") or part.get("path") or part.get("image_path"))
        elif user and isinstance(part, dict) and isinstance(part.get("text"),str):
            paths.extend(IMAGE_PATH.findall(part["text"])[:16])
    if sizes:
        history["items"][key] = {"turn":history["turn"], "bytes":sum(sizes), "count":len(sizes), "stable":stable,
                                 "user":user, "refs":_refs(paths)}


def observe(history, row, offset):
    """Fold a rollout in order. Only response items, never their event mirrors, add bytes."""
    data = row.get("payload")
    if not isinstance(data,dict):
        return
    kind = row.get("type")
    if kind == "turn_context" or (kind=="event_msg" and data.get("type")=="task_started"):
        history.pop("ended",None)
    elif kind=="event_msg" and data.get("type") in ("task_complete","task_aborted"):
        history["ended"] = data.get("turn_id")
    elif kind == "compacted":
        replacement = data.get("replacement_history")
        previous = history["items"]
        prior_since = history["since"]
        # Absent replacement data cannot establish what survived a legacy compact.
        history.clear()
        history.update(empty(partial=not isinstance(replacement,list)))
        if isinstance(replacement,list):
            for index,item in enumerate(replacement):
                _append(history,item,"replacement:"+str(index))
            for key,entry in history["items"].items():
                old = previous.get(key)
                if (entry["stable"] and old and not entry["refs"]
                        and all(entry[k]==old[k] for k in ("bytes","count","user"))):
                    entry["refs"] = old["refs"]
        continuous = (sum(i["bytes"] for i in previous.values())>PREPARE and
                      sum(i["bytes"] for i in history["items"].values())>PREPARE)
        history["since"] = prior_since if continuous else _time(row)
    elif kind == "response_item":
        n = len(history["items"])
        ordinal = row.get("ordinal")
        position = "ordinal:"+str(ordinal) if type(ordinal) is int else "offset:"+str(offset)
        _append(history,data,position)
        if n != len(history["items"]):
            entries = history["items"].values()
            if sum(i["bytes"] for i in entries)-next(reversed(entries))["bytes"]<=PREPARE:
                history["since"] = _time(row)
    elif kind == "event_msg" and data.get("type") == "user_message":
        # The optional local_images mirror may supply paths, never the image count.
        paths = data.get("local_images")
        if isinstance(paths, list) and paths and history["items"]:
            last = next(reversed(history["items"].values()))
            if last["user"] and last["turn"] == history["turn"] and last["count"] >= len(paths):
                last["refs"] = last["refs"] or _refs(paths)
    elif kind == "event_msg" and data.get("type") == "thread_rolled_back":
        n = data.get("num_turns")
        if type(n) is int and n > 0:
            history["turn"] = max(0, history["turn"] - n)
            history["items"] = {k:v for k,v in history["items"].items() if v["turn"] <= history["turn"]}
            history["since"] = _time(row)


def totals(history):
    entries = history["items"].values()
    size = sum(item["bytes"] for item in entries)
    revision = hashlib.sha256(json.dumps(history["items"],sort_keys=True).encode()).hexdigest() if size else None
    return {"bytes":size, "count":sum(i["count"] for i in entries), "partial":history["partial"],
            "since":history["since"], "prepare_bytes":PREPARE, "monitor_bytes":MONITOR,
            "handoff_above_bytes":HANDOFF, "revision":revision}


def references(history, inherited=None, selected=None):
    refs = []
    for item in history["items"].values():
        refs.extend(item["refs"])
    prior = (inherited or {}).get("image_references") or {}
    refs.extend(prior.get("local", []))
    if selected is not None:
        refs = _refs(selected)
    unique = {r["path"]:r for r in valid_refs(refs)}
    return {"count":max(len(selected or []),totals(history)["count"] + int(prior.get("count") or 0)),
            "local":list(unique.values())[-12:], "partial":history["partial"] or prior.get("partial",False)}


def reference_note(refs):
    if not refs or not (refs.get("count") or refs.get("partial") or refs.get("local")):
        return ""
    paths = [r["path"] for r in valid_refs(refs.get("local",[]))]
    msg = "交接只含文字。历史图片未附带，无法保证原图可访问或与路径内容一致。"
    if paths:
        msg += "目前存在的本地图片路径（仅供定位，禁止自动加载或重发）" + json.dumps(paths,ensure_ascii=False)
    if refs.get("partial") or len(paths) < refs.get("count",0):
        msg += "部分或全部原图缺少可核实路径。需要看图的验收请标为待核实，不要猜测图片内容。"
    return msg


def log_home():
    return Path(os.environ.get("CODEX_HOME") or Path.home()/".codex")


def classify_retries(rows):
    evidence = reconnect.classify(rows)
    return evidence.groups,evidence.pairs


def retry_groups(thread, size, since=0):
    """Legacy diagnostic entry point. The image episode no longer limits evidence."""
    result = reconnect.scan(thread, enhanced=size>=MONITOR)
    return result.groups,result.pairs


def assess(state, *, evidence=None, guarded=False):
    images = state["images"]
    n = images["bytes"]
    if evidence is None:
        evidence = (reconnect.scan(state["id"],enhanced=n>=MONITOR)
                    if state["synced"] else reconnect.MISSING)
    mode = "enhanced" if n>=MONITOR else "standard"
    triggered = state["synced"] and evidence.groups>=2 and not guarded
    state["reconnect"] = dict(groups=evidence.groups,series=evidence.series,
                              last_group_timed_failures=evidence.pairs,monitoring=mode,
                              available=evidence.available,guarded=guarded,triggered=triggered)
    size_level = ("scanning" if not state["synced"] else "handoff" if n>HANDOFF
                  else "monitor" if n>=MONITOR else "prepare" if n>=PREPARE
                  else "unknown" if images["partial"] else "normal")
    # Retain the 1.0.8 aggregate decision for existing status/recovery clients.
    images.update(retry_groups=evidence.groups, monitoring=mode, size_level=size_level,
                  level="handoff" if triggered else size_level)
    if n>=MONITOR:
        images["last_group_timed_failures"] = evidence.pairs
    return state


@contextmanager
def _segment(path):
    if path.suffix != ".zst":
        with path.open("rb") as stream:
            yield stream
        return
    # Only the enclosing log is compressed. Stream to memory, never extract a file.
    try:
        from compression import zstd
    except ImportError:
        zstd = None
    if zstd is not None:
        with zstd.open(path,"rb") as stream:
            yield stream
        return
    node = Path(os.environ.get("ProgramFiles","C:/Program Files"))/"nodejs/node.exe"
    if os.name != "nt" or not node.is_file():
        raise ValueError("unavailable log reader")
    code = ("require('node:stream').pipeline(require('node:fs').createReadStream(process.argv[1]),"
            "require('node:zlib').createZstdDecompress(),process.stdout,e=>{if(e)process.exitCode=1})")
    env = {k:v for k,v in os.environ.items() if k.upper() in {"SYSTEMROOT","WINDIR","TEMP","TMP"}}
    with subprocess.Popen([str(node),"-e",code,str(path)],stdin=subprocess.DEVNULL,stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL,env=env,creationflags=subprocess.CREATE_NO_WINDOW) as proc:
        try:
            yield proc.stdout
        finally:
            proc.stdout.close()
            if proc.poll() is None:
                proc.kill()


def _base_path(base_id):
    candidates = []
    for root in (log_home()/"sessions",log_home()/"archived_sessions"):
        pat = "*/*/*/rollout-*" if root.name=="sessions" else "rollout-*"
        for path in root.glob(pat+base_id+".jsonl*"):
            if (re.search(r"[-_]"+re.escape(base_id)+r"\.jsonl(?:\.zst)?$",path.name)
                    and path.resolve().is_relative_to(root.resolve()) and not path.is_symlink()):
                candidates.append(path)
    if len(candidates)!=1:
        raise ValueError("missing or ambiguous base")
    return candidates[0]


def inherited(meta, max_record, deadline):
    """A paginated fork points at an immutable prefix. Never use the parent's live totals."""
    from packet import extract_record
    requests = []
    def prefix(child, seen):
        base = child.get("history_base")
        if not base:
            return empty(partial=bool(child.get("forked_from_id")))
        identifier = str(UUID(base["thread_id"]))
        end,limit = base["end_ordinal_exclusive"],base["end_byte_offset"]
        if (identifier in seen or len(seen)>=24 or type(end) is not int or type(limit) is not int
                or end<=0 or limit<=0 or time.monotonic()>deadline):
            raise ValueError("invalid boundary")
        path = _base_path(identifier)
        with _segment(path) as stream:
            header = stream.readline(min(limit,max_record+1))
            top = json.loads(header)
            parent = top["payload"]
            if (top.get("type")!="session_meta" or parent["id"] not in (child["id"],child.get("forked_from_id"))
                    or parent["id"] not in path.name or top["ordinal"]>=end):
                raise ValueError("wrong base")
            history = prefix(parent,seen | {identifier})
            consumed,ordinal = len(header),top["ordinal"]
            while consumed<limit:
                if time.monotonic()>deadline:
                    raise ValueError("deadline")
                raw=stream.readline(min(max_record+1,limit-consumed))
                if len(raw)>max_record or not raw.endswith(b"\n"):
                    raise ValueError("incomplete prefix")
                row=json.loads(raw)
                if not ordinal<row["ordinal"]<end or row.get("type")=="session_meta":
                    raise ValueError("wrong ordinal")
                ordinal=row["ordinal"]
                observe(history,row,consumed)
                if (row.get("type")=="response_item" and isinstance(row.get("payload"),dict)
                        and row["payload"].get("role")=="user"):
                    fact = extract_record(row)
                    if fact and fact.get("kind")=="user":
                        requests.append(dict(fact,thread_id=parent["id"],ref=str(ordinal)))
                        if len(requests)>4:
                            requests.pop(1)
                consumed+=len(raw)
            if ordinal+1!=end:
                raise ValueError("missing boundary")
            return history
    try:
        result = prefix(meta,set())
        result.pop("ended",None)
        if meta.get("forked_from_id") and requests:
            result["branch_requests"] = requests
        return result
    except (ValueError,TypeError,KeyError,AttributeError,OSError,EOFError,subprocess.SubprocessError):
        return empty(partial=True)
