"""Local, thread-scoped evidence for consecutive WebSocket retry sequences."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import time
from typing import NamedTuple


WS_TARGET = "codex_api::endpoint::responses_websocket"
CLIENT_TARGET = "codex_core::client"
RETRY_TARGET = "codex_core::responses_retry"
WINDOW = 3600
IDLE_SECONDS = 30


class Evidence(NamedTuple):
    # Fingerprint the completions, not mutable SQLite ids or image episodes.
    series: tuple = ()
    pairs: int = 0
    available: bool = True

    @property
    def groups(self):
        return min(2, len(self.series))


MISSING = Evidence(available=False)


def classify(rows):
    """Correlate a session's log events, oldest first. A retry step is not a group."""
    seen = set()
    series = []
    hits = step = maximum = 0
    active = opened = full = previous = None
    failed_handshake = False
    last_pairs = 0
    for ts,ns,proc,target,body in rows:
        if (not isinstance(proc,str) or not proc or not isinstance(body,str) or type(ts) is not int
                or type(ns) is not int or not 0 <= ns < 1_000_000_000):
            continue
        tid = re.search(r'\bturn[._]id="?([\w-]{1,100})(?=["\s}]|$)',body)
        if not tid:
            continue
        identity = (proc,tid[1])
        stamp = ts + ns/1_000_000_000
        tail = body.rsplit("}: ",1)[-1]
        if target == WS_TARGET:
            if 'successfully connected to Responses WebSocket status=101' in tail:
                event = "open"
            elif re.search(r'(?i)(handshake.*(?:fail|error)|(?:fail|error).*handshake|failed to connect)',tail):
                event = "failed"
            else:
                continue
        elif target == CLIENT_TARGET:
            if "non-incremental request reason=" in tail:
                event = "full"
            elif "falling back to HTTP" in tail:
                event = "fallback" if 'reason="stream"' in tail else "failed"
            else:
                continue
        elif target == RETRY_TARGET:
            if "retrying response stream" not in tail:
                continue
            match = re.search(r"\brequest=Sampling retries=(\d{1,3}) max_retries=(\d{1,3})\b",tail)
            event = ("retry",int(match[1]),int(match[2])) if match and 'error_kind="stream"' in tail else "failed"
        else:
            continue
        # Replayed rows can have new SQLite ids. Use semantic markers with original timestamps.
        key = (identity,ts,ns,event)
        if key in seen:
            continue
        seen.add(key)
        if previous and previous[0]==identity and previous[1]==event and 0<=stamp-previous[2]<1:
            continue
        previous = (identity,event,stamp)
        if active != identity:
            if step:
                series.clear()  # An incomplete series cannot be completed by another turn.
            step = hits = maximum = 0
            opened = full = None
            active = identity
            failed_handshake = False
        if event == "open":
            failed_handshake = False
            opened,full = stamp,None
            continue
        if event == "full":
            full = stamp if opened is not None and 0<=stamp-opened<=5 else None
            continue
        prewarmed = opened is None and not failed_handshake
        timed = opened is not None and full is not None and 70<=stamp-opened<=90
        opened = full = None
        if event == "fallback":
            if step==maximum and step>=2 and timed and hits+1>=2:
                series.append(hashlib.sha256(json.dumps([identity,ts,ns]).encode()).hexdigest())
                last_pairs = hits+1
            else:
                series.clear()
                last_pairs = 0
            step = maximum = hits = 0
        elif event == "failed":
            failed_handshake = target==WS_TARGET
            series.clear()
            step = maximum = hits = last_pairs = 0
        else:
            _,n,limit = event
            if n==1 and limit>=2 and (timed or prewarmed):
                if step:
                    series.clear()
                # Attempt one can reuse a prewarmed socket. Never count it as a
                # timed failure without a fresh matching handshake and full resend.
                step,maximum,hits = 1,limit,int(timed)
            elif n==step+1 and limit==maximum and n<=maximum and timed:
                step,hits = n,hits+1
            else:
                series.clear()
                step = maximum = hits = last_pairs = 0
    return Evidence(tuple(series),last_pairs if series else 0)


def _idle_cursor(db, ledger, thread, file_id, now):
    """An append-only thread index lets busy tools skip a repeated negative scan.

    Only cache absence of a stream fallback. Never cache positive evidence, raw
    logs, a timeout or a partial result. Older log schemas use the full check.
    """
    if ledger is None or ledger.in_transaction:
        return None
    usable = db.execute("""SELECT 1 FROM sqlite_master WHERE name='logs'
        AND upper(sql) LIKE '%AUTOINCREMENT%' AND EXISTS
        (SELECT 1 FROM sqlite_master WHERE name='idx_logs_thread_id' AND tbl_name='logs')""").fetchone()
    if not usable:
        return None
    row = db.execute("""SELECT id FROM logs INDEXED BY idx_logs_thread_id
        WHERE thread_id=? ORDER BY id DESC LIMIT 1""", (thread,)).fetchone()
    latest = row[0] if row else 0
    prior = ledger.execute("SELECT source,last_id,checked FROM retry_idle WHERE thread=?", (thread,)).fetchone()
    if prior and prior[0] == file_id and prior[1] <= latest and 0 <= now-prior[2] < IDLE_SECONDS:
        return latest,prior[1],prior[2]
    return latest,None,now


def _no_fallback(db, ledger, thread, file_id, now, lower):
    cursor = _idle_cursor(db,ledger,thread,file_id,now)
    if cursor and cursor[0] == cursor[1]:
        return True
    # The numeric cursor is an optimisation only. A new fallback always
    # replays the entire time window, including groups preceding the cursor.
    if cursor and cursor[1] is not None:
        source = "logs INDEXED BY idx_logs_thread_id WHERE thread_id=? AND id>?"
        parameters = (thread,cursor[1])
    else:
        source = "logs WHERE thread_id=? AND ts>=?"
        parameters = (thread,lower)
    hit = db.execute("SELECT 1 FROM " + source + """
        AND target=? AND instr(feedback_log_body,'falling back to HTTP')
        AND instr(feedback_log_body,'reason="stream"') LIMIT 1""", (*parameters,CLIENT_TARGET)).fetchone()
    if hit:
        return False
    if cursor and (cursor[1] is None or cursor[0]-cursor[1]>=128):
        # A cache miss must not queue behind a busy ledger writer.
        busy = int(ledger.execute("PRAGMA busy_timeout").fetchone()[0])
        try:
            ledger.execute("PRAGMA busy_timeout=0")
            ledger.execute("""INSERT OR REPLACE INTO retry_idle(thread,source,last_id,checked)
                VALUES(?,?,?,?)""", (thread,file_id,cursor[0],cursor[2]))
        except sqlite3.Error:
            pass
        finally:
            ledger.execute(f"PRAGMA busy_timeout={busy}")
    return True


def scan(thread, *, enhanced=False, accepted_after=0, ledger=None):
    """Read the thread's last hour. Never use an image timestamp as a cutoff."""
    path = Path(os.environ.get("CODEX_HOME") or Path.home()/".codex")/"logs_2.sqlite"
    now = int(time.time())
    lower = max(now-WINDOW,accepted_after)
    try:
        if not path.is_file():
            return MISSING
        stat = path.stat()
        file_id = f"{stat.st_dev}:{stat.st_ino}"
        until = time.monotonic()+(.24 if enhanced else .12)
        with closing(sqlite3.connect(path.resolve().as_uri()+"?mode=ro",uri=True,timeout=.02)) as db:
            db.execute("PRAGMA query_only=ON")
            db.set_progress_handler(lambda: int(time.monotonic()>until), 1000)
            db.execute("BEGIN")
            if not enhanced and _no_fallback(db,ledger,thread,file_id,now,lower):
                return Evidence()
            # Limit relevant events, not verbose unrelated messages in the
            # same client target. Include disqualifying events in the window.
            rows = db.execute("""SELECT ts,ts_nanos,process_uuid,target,feedback_log_body FROM logs
                WHERE thread_id=? AND ts>=? AND ts<=? AND (
                    (target=? AND (instr(feedback_log_body,'Responses WebSocket status=101')
                        OR feedback_log_body LIKE '%handshake%' OR feedback_log_body LIKE '%failed to connect%'))
                    OR (target=? AND (instr(feedback_log_body,'non-incremental request reason=')
                        OR instr(feedback_log_body,'falling back to HTTP')))
                    OR (target=? AND instr(feedback_log_body,'retrying response stream')))
                AND length(feedback_log_body) BETWEEN 1 AND 8192
                ORDER BY ts DESC,ts_nanos DESC,id DESC LIMIT ?""",
                (thread,lower,now,WS_TARGET,CLIENT_TARGET,RETRY_TARGET,1536 if enhanced else 512)).fetchall()
    except (OSError,sqlite3.Error,ValueError,OverflowError):
        return MISSING
    return classify(reversed(rows))
