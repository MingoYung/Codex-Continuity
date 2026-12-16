"""Offline smoke: real Desktop core + temp plugin install + loopback Responses provider."""
import collections
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import queue
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import uuid

BASE = Path(__file__).resolve().parent
MARKET = BASE.parent
EVENTS = collections.Counter()
REMINDERS = []
RECEIPT_INPUTS = []
RECEIPT_MEDIA = []
REVIEW_TEXT = "在当前工程停点核对"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def review_entries(events):
    """Count newly emitted hook output, never copies of it in later model inputs."""
    found = []
    for event in events:
        if event.get("method") != "hook/completed":
            continue
        run = event["params"]["run"]
        for entry in run.get("entries", []):
            found.extend([(run["eventName"], entry["kind"])] * entry["text"].count(REVIEW_TEXT))
    return found


def set_fixture_threshold(home, workspace, env, value):
    script, = (home / "plugins/cache/local-continuity").glob("continuity/*/scripts/continuity.py")
    subprocess.run([sys.executable, "-B", "-I", "-X", "utf8", str(script), "threshold", str(value)],
                   env=env, cwd=workspace, check=True, capture_output=True)


class Provider(BaseHTTPRequestHandler):
    def log_message(self, *unused):
        pass

    def send_bytes(self, body, content_type):
        self.send_response(200)
        self.send_header("content-type", content_type)
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        import gzip
        blob = self.rfile.read(int(self.headers.get("content-length", 0)))
        if self.headers.get("content-encoding") == "gzip":
            blob = gzip.decompress(blob)
        if not self.headers.get("content-encoding") or self.headers.get("content-encoding") == "gzip":
            try:
                parsed=json.loads(blob)
                packed=json.dumps(parsed.get("input",[]),ensure_ascii=False)
                if "工程已接手" in packed:
                    RECEIPT_MEDIA.append(any(key in packed for key in ("input_image","data:image/","ZZZZ"*80)))
                    RECEIPT_INPUTS.append(all(t in packed for t in ("Own subsequent fixture checks",
                                                                   "Verify next fixture", "Read test fixture",
                                                                   "Fixture/Old/pull/5", "Fixture/Current/pull/5")))
                if "压缩前的历史资料" in packed:
                    REMINDERS.append("Fixture only: check the open item." in packed)
            except (ValueError,AttributeError):
                pass
        EVENTS[self.path] += 1
        rid = "resp_" + uuid.uuid4().hex
        if "compact" in self.path:
            data = {"id":rid, "object":"response.compaction", "created_at":int(time.time()),
                    "output":[{"type":"compaction", "encrypted_content":"qa-opaque-compaction"}]}
            self.send_bytes(json.dumps(data).encode(), "application/json")
            return
        item = {"type":"message","id":"msg_" + uuid.uuid4().hex,"role":"assistant","status":"completed",
                "content":[{"type":"output_text","text":"Synthetic verification completed.","annotations":[]}]}
        resp = {"id":rid,"object":"response","created_at":int(time.time()),
                "model":getattr(self.server,"fixture_model","gpt-6.2-sol"),"status":"completed",
                "output":[item],"usage":{"input_tokens":100,"output_tokens":10,"total_tokens":110}}
        rows = [
            {"type":"response.created","response":dict(resp, status="in_progress",output=[])},
            {"type":"response.output_item.added","output_index":0,"item":dict(item,status="in_progress",content=[])},
            {"type":"response.content_part.added","output_index":0,"item_id":item["id"],"content_index":0,
             "part":{"type":"output_text","text":"","annotations":[]}},
            {"type":"response.output_text.delta","output_index":0,"item_id":item["id"],"content_index":0,
             "delta":"Synthetic verification completed."},
            {"type":"response.output_item.done","output_index":0,"item":item},
            {"type":"response.completed","response":resp},
        ]
        self.send_bytes(("".join("data: "+json.dumps(r)+"\n\n" for r in rows)).encode(), "text/event-stream")


class Rpc:
    def __init__(self, exe, env, workspace, home):
        self.err = (home / "app-server-qa.stderr").open("wb")
        argv = [str(exe),"app-server","--stdio"]
        self.process = subprocess.Popen(argv, stdin=-1, stdout=-1,
            stderr=self.err, text=True, encoding="utf-8",env=env,cwd=workspace,creationflags=NO_WINDOW)
        self.inbox = queue.Queue()
        self.events = []
        self.seq = 0
        def read():
            for line in self.process.stdout:
                self.inbox.put(json.loads(line))
            self.inbox.put(None)
        threading.Thread(target=read,daemon=True).start()
        self.ask("initialize",{"clientInfo":{"name":"Codex Desktop","version":"1"},
                               "capabilities":{"experimentalApi":True}})
        self.send({"method":"initialized"})

    def send(self, msg):
        self.process.stdin.write(json.dumps(msg)+"\n"); self.process.stdin.flush()

    def next(self, limit):
        try:
            msg = self.inbox.get(timeout=max(0.01,limit-time.monotonic()))
        except queue.Empty:
            raise RuntimeError("Timed out; notifications=" + str(self.kinds()))
        if msg is None:
            raise RuntimeError(f"App-server closed: {self.process.poll()}")
        if msg.get("method") and "id" not in msg:
            self.events.append(msg)
        if msg.get("method") and "id" in msg:
            raise RuntimeError("Unexpected client authorization request: "+msg["method"])
        return msg

    def ask(self, method, params):
        self.seq += 1
        requested = self.seq
        self.send({"id":requested,"method":method,"params":params})
        limit = time.monotonic()+30
        while True:
            msg = self.next(limit)
            if msg.get("id") == requested:
                if "error" in msg:
                    raise RuntimeError(f"{method}: {msg['error']}")
                return msg["result"]

    def wait_turn(self, since):
        limit=time.monotonic()+35
        while True:
            for e in self.events[since:]:
                if e.get("method")=="turn/completed":
                    turn=e["params"]["turn"]
                    assert turn['status']=='completed', turn.get('error')
                    return
            self.next(limit)

    def kinds(self):
        return dict(collections.Counter(e["method"] for e in self.events))

    def close(self):
        self.process.stdin.close()
        try: self.process.wait(timeout=5)
        except subprocess.TimeoutExpired: self.process.kill(); self.process.wait()
        self.err.close()


def exercise(exe, cycles=2, *, delayed=False, persistent=False, fallback=False, large=False, retry_bytes=None):
    pressure = large or retry_bytes is not None
    size = 20*1024*1024+1 if large else (retry_bytes or 0)
    if pressure:
        cycles = 0
    model = "gpt-6.3-astra" if persistent else "gpt-6.2-sol"
    server = ThreadingHTTPServer(("127.0.0.1",0),Provider)
    server.fixture_model = model
    threading.Thread(target=server.serve_forever,daemon=True).start()
    scratch = tempfile.TemporaryDirectory(prefix="codex-continuity-qa-",ignore_cleanup_errors=True)
    temp = Path(scratch.name)
    project_root = temp/"已有 项目"
    home, workspace, data = temp/"home",project_root/"实际 工作区",temp/"data"
    home.mkdir()
    workspace.mkdir(parents=True)
    run_dir = workspace/"执行 目录"
    output_dir = run_dir/"已有输出"
    output_dir.mkdir(parents=True)
    entry = run_dir/"入口.py"
    entry.write_text("from pathlib import Path\n"
                     "target = Path('已有输出/原件.txt')\n"
                     "with target.open('r+', encoding='utf8') as stream:\n"
                     "    assert stream.read() == 'parent'\n"
                     "    stream.write('+successor')\n", encoding="utf8")
    artifact = output_dir/"原件.txt"
    artifact.write_text("parent", encoding="utf8")
    def inventory():
        return {p.relative_to(project_root):p.stat().st_ino for p in project_root.rglob("*")}
    original_files = inventory()
    env = {k:v for k,v in os.environ.items() if not k.startswith(("OPENAI_","CODEX_","CHATGPT_","PLUGIN_","CLAUDE_"))}
    env.update(CODEX_HOME=str(home),CODEX_CONTINUITY_DATA=str(data),HTTP_PROXY="http://127.0.0.1:9",
               HTTPS_PROXY="http://127.0.0.1:9",ALL_PROXY="http://127.0.0.1:9",NO_PROXY="localhost,127.0.0.1")
    (home/"config.toml").write_text(f'''model_provider = "stub"
model = "{model}"
approval_policy = "never"
[features]
hooks = true
[model_providers.stub]
name = "loopback fixture"
base_url = "http://127.0.0.1:{server.server_port}/v1"
wire_api = "responses"
requires_openai_auth = false
supports_websockets = false
request_max_retries = 0
stream_max_retries = 0
''',encoding="utf-8")
    if persistent:
        # Local model metadata only. All synthetic turns go to the loopback stub.
        models = json.loads((Path.home()/".codex/models_cache.json").read_bytes())["models"]
        match = next(m for m in models if m["slug"] == model)
        catalogue = home/"catalog.json"
        catalogue.write_text(json.dumps({"models":[match]}), encoding="utf8")
        config = home/"config.toml"
        config.write_text("model_catalog_json = "+json.dumps(str(catalogue))+"\n"+config.read_text(encoding="utf8"),
                          encoding="utf8")
    def cli(*args):
        call = subprocess.run([str(exe),*args],env=env,cwd=workspace,capture_output=True,
                              text=True,encoding="utf-8",timeout=30,creationflags=NO_WINDOW)
        if call.returncode: raise RuntimeError((args,call.stderr[:900]))
    cli("plugin","marketplace","add",str(MARKET))
    cli("plugin","add","continuity@local-continuity")
    threshold = 1 if cycles == 1 else 12
    if threshold == 1:
        set_fixture_threshold(home, workspace, env, threshold)
    print("Isolated test directory", temp, flush=True)
    client = Rpc(exe,env,workspace,home)
    try:
        items=client.ask("hooks/list",{"cwds":[str(workspace)]})["data"]
        hooks=[h for g in items for h in g["hooks"]]
        print("hooks",[(h['eventName'],h['source'],h['trustStatus']) for h in hooks], flush=True)
        assert len(hooks)==7 and all(h["source"]=="plugin" and "continuity" in str(h["pluginId"]) for h in hooks)
        client.close()
        # The official per-hook declaration and plugin-bundle hashes are pinned separately.
        with (home/"config.toml").open("a",encoding="utf-8") as f:
            for h in hooks:
                declaration, bundle=h["currentHash"].split("/")
                f.write("\n[hooks.state."+json.dumps(h["key"])+"]\ntrusted_hash = "+json.dumps(declaration)+
                        "\ntrusted_content_hash = "+json.dumps(bundle)+"\n")
        client = Rpc(exe,env,workspace,home)
        rescanned = client.ask("hooks/list",{"cwds":[str(workspace)]})["data"][0]["hooks"]
        assert [(h['key'],h['currentHash']) for h in hooks] == [(h['key'],h['currentHash']) for h in rescanned]
        assert all(h['trustStatus']=='trusted' for h in rescanned), 'Isolated review not applied'
        reply=client.ask("thread/start",{"cwd":str(workspace),"model":model,"modelProvider":"stub",
                                         "permissions":":read-only","approvalPolicy":"never","ephemeral":False})
        sid=reply["thread"]["id"]
        def turn(text, *, effort=None):
            start=len(client.events)
            params = {"threadId":sid,"input":[{"type":"text","text":text,"text_elements":[]}]}
            if persistent:
                params["effort"] = effort or "persistent"
            client.ask("turn/start",params)
            client.wait_turn(start)
        turn("Fixture only: check the open item. Do not edit files.")
        assert not review_entries(client.events), "Review before the first compression"
        reviewed_at = []
        for count in range(1, cycles + 1):
            since=len(client.events)
            client.ask("thread/compact/start",{"threadId":sid})
            client.wait_turn(since)
            # The compact-source SessionStart may arrive on the first continuation.
            turn("Synthetic read-only continuation "+str(count))
            actual = review_entries(client.events[since:])
            expected = [("sessionStart", "context")] if count >= threshold else []
            assert actual == expected, (count, threshold, actual)
            if actual:
                reviewed_at.append(count)
        print("Verified new guidance only at manual compactions", reviewed_at, flush=True)
        since = len(client.events)
        requests_before = sum(EVENTS.values())
        turn("Ordinary follow-up with no new compaction.")
        assert not review_entries(client.events[since:]), "Ordinary turn emitted another review"
        assert sum(EVENTS.values()) == requests_before + 1, "Ordinary follow-up required extra model requests"
        runs=[e['params']['run'] for e in client.events if e['method']=='hook/completed']
        statuses=collections.Counter((r['eventName'],r['status']) for r in runs)
        print("Hook completions",dict(statuses),"Mock endpoint calls",dict(EVENTS),flush=True)
        note_count=sum(1 for r in runs for e in r.get("entries",[]) if "压缩前的历史资料" in e.get("text",""))
        print("Actual compaction recall in request", REMINDERS, "matching hook entries", note_count,flush=True)
        print("Events",client.kinds(),flush=True)
        db_paths=list(temp.rglob("continuity.sqlite3"))
        assert len(db_paths)==1,db_paths
        with sqlite3.connect(db_paths[0]) as db:
            print("Thread ledger", db.execute("select desktop,source,originator,model,synced from threads").fetchall())
            print("Facts",db.execute("select kind,count(*) from facts group by kind").fetchall())
            count=db.execute("select count(*) from compactions where thread=?", (sid,)).fetchone()[0]
            assert count==cycles,count
        for needed in (('userPromptSubmit','sessionStart','stop') if pressure else
                       ('userPromptSubmit','preCompact','postCompact','sessionStart','stop')):
            assert any(r['eventName']==needed and r['status']=='completed' for r in runs),(needed,statuses)
        assert pressure or REMINDERS or note_count, "Missing real postcompaction recall"
        if pressure:
            profile = client.ask("thread/read",{"threadId":sid,"includeTurns":False})["thread"]
            path = Path(profile["path"]).resolve()
            assert path.is_relative_to(home.resolve()/"sessions")
        client.close()
        if size:
            # The fixture is closed and isolated. No image file or real chat is involved.
            last = json.loads(path.read_bytes().splitlines()[-1])
            dummy = {"timestamp":last["timestamp"],"ordinal":last["ordinal"]+1,"type":"response_item",
                     "payload":{"type":"message","role":"user","content":[
                       {"type":"input_image","image_url":"data:image/png;base64,"+"Z"*(size-22)}]}}
            with path.open("ab") as f:
                f.write(json.dumps(dummy).encode()+b"\n")
        if retry_bytes is not None:
            from test_reconnect import simulate_retries
            assert (home/"logs_2.sqlite").is_file() and home.parent == temp
            simulate_retries(home/"logs_2.sqlite",sid,int(time.time())-2000)
        client = Rpc(exe,env,workspace,home)
        reopened=client.ask("thread/resume",{"threadId":sid,"cwd":str(workspace),"model":model,
                                               "modelProvider":"stub","sandbox":"read-only","approvalPolicy":"never"})
        assert reopened["thread"]["id"]==sid
        turn("Synthetic verification after real runtime restart.")
        if pressure:
            assert len(review_entries(client.events))==1,review_entries(client.events)
        else:
            assert not review_entries(client.events), "Restart or ordinary turn emitted another review"
        with sqlite3.connect(db_paths[0]) as db:
            count=db.execute("select count(*) from compactions where thread=?", (sid,)).fetchone()[0]
            assert count==cycles,count
            assert db.execute("select count(*) from facts where thread=? and kind='user'",(sid,)).fetchone()[0]==cycles+3
        print(f"PASS real restart, {cycles} completions, {cycles+3} user inputs, no repeated count or live account",flush=True)
        if pressure or cycles in (1, 12):
            def invoke(thread_id, *args, profile=None, payload=None):
                script=next((home/"plugins/cache/local-continuity").glob("continuity/*/scripts/continuity.py"))
                proc=subprocess.run([sys.executable,"-B","-I","-X","utf8",str(script),"--session",thread_id,*args],
                                    env={**env,"CODEX_THREAD_ID":thread_id,"CODEX_HOME":str(profile or home)},cwd=workspace,capture_output=True,
                                    input=json.dumps(payload) if payload is not None else None,
                                    encoding="utf-8",timeout=60,creationflags=NO_WINDOW)
                assert proc.returncode==0, (proc.stdout,proc.stderr)
                return json.loads(proc.stdout)
            parent=sid
            original_name = "验收主线 · 后续工程"
            client.ask("thread/name/set", {"threadId":parent,"name":original_name})
            section = client.ask("threadSection/create", {"name":"验收分组"})["section"]["id"]
            client.ask("thread/section/move", {"threadId":parent,"sectionId":section})
            project = None
            if pressure or cycles == 12:
                project = client.ask("project/create", {"name":"隔离工程","idempotencyKey":str(uuid.uuid4()),
                                                        "roots":[{"path":str(project_root)}]})["project"]["id"]
                client.ask("thread/metadata/update", {"threadId":parent,"projectId":project})
            # Only local attachment RPCs. The review URLs are synthetic and
            # the two distinct repositories intentionally share PR number 5.
            def attachments(tid):
                rows = client.ask("thread/attachment/list", {"threadId":tid,"limit":100})["data"]
                return [(r["attachmentType"],r["identityKey"],r["payload"]) for r in rows]
            reviews = []
            for repo, number in ([("Old", n) for n in range(1,6)] +
                                 [("Current", n) for n in range(5,8)]):
                if number == 7:
                    time.sleep(1.05)  # Give only the last review a distinct native timestamp.
                key = json.dumps(["github.com","fixture",repo.lower(),number],separators=(",",":"))
                payload = {"url":f"https://github.com/Fixture/{repo}/pull/{number}",
                           "root":str(workspace) if cycles == 1 else None,
                           "headBranch":"codex/pr" if cycles == 1 else None}
                client.ask("thread/attachment/add", {"threadId":parent,"attachmentType":"pull_request",
                                                    "identityKey":key,"payload":payload})
                reviews.append(("pull_request",key,payload))
            client.ask("thread/attachment/add", {"threadId":parent,"attachmentType":"browser_preview",
                                                "identityKey":"fixture-only","payload":{"test":True}})
            git = {"originUrl":"https://github.com/Fixture/Current.git","branch":"codex/pr","sha":"a"*40}
            if cycles == 1:
                client.ask("thread/metadata/update", {"threadId":parent,"gitInfo":git})
            original_attachments = attachments(parent)
            assert len(original_attachments) == 9
            parent_status=invoke(parent,"status")
            assert parent_status["normal_count"]==cycles and parent_status["threshold"]==threshold
            if pressure:
                assert parent_status["images"]["level"]=="handoff" and parent_status["images"]["bytes"]==size
                if retry_bytes is not None:
                    assert parent_status["reconnect"]["triggered"] and parent_status["reconnect"]["groups"]==2
                preview = invoke(parent,"recover","--rebuild")
                assert preview["images"]["count"]==int(size>0) and "data:image/" not in json.dumps(preview)
                assert not any(x in json.dumps(preview) for x in ("ZZZZ"*80,"input_image"))
            invoke(parent,"--turn",parent_status["turn_id"],"checkpoint","--phase","active","--objective","Complete isolated read-only QA",
                   "--responsibilities","Own subsequent fixture checks",
                   "--workdir",run_dir.name,"--entry-file",entry.name,"--output-dir",output_dir.name,
                   "--unresolved","Verify next fixture","--next-action","Read test fixture",
                   "--verification","prior turn verified with loopback","--safe")
            if cycles == 1:
                # Lose the source lookup only in this test invocation, without
                # breaking the live engine or editing any transcript or ledger.
                missing = temp / "missing-source"
                missing.mkdir()
                failure = invoke(parent, "--turn", parent_status["turn_id"], "dispatch", "--local", profile=missing)
                assert failure["mode"] == "continue" and "url" not in failure
                unfenced = invoke(parent, "status")
                assert unfenced["state"] == "active" and not unfenced["write_fenced"]
                start = len(client.events)
                turn("Continue the existing engineering task after the failed preparation.")
                notices = [entry.get("text","") for event in client.events[start:] if event["method"] == "hook/completed"
                           for entry in event["params"]["run"].get("entries",[]) if "工程交接未发送" in entry.get("text","")]
                assert len(notices) == 1, notices
                parent_status = invoke(parent, "status")
                invoke(parent,"--turn",parent_status["turn_id"],"checkpoint","--phase","active","--objective","Complete isolated read-only QA",
                       "--responsibilities","Own subsequent fixture checks",
                       "--unresolved","Verify next fixture","--next-action","Read test fixture",
                       "--verification","Native failure notice delivered and parent remained usable","--safe")
                print("PASS undelivered preparation retained the parent and emitted one native notice", flush=True)
            route = invoke(parent,"--turn",parent_status["turn_id"],"dispatch","--local")
            assert route["mode"]=="existing", (route["mode"],route.get("reason"))
            assert route["project_id"] == project and Path(route["cwd"]).samefile(workspace)
            assert Path(route["locations"]["workdir"]).samefile(run_dir)
            assert Path(route["locations"]["entry_files"][0]).samefile(entry)
            assert Path(route["locations"]["output_dirs"][0]).samefile(output_dir)
            child = route["thread_id"]
            assert not attachments(child), "An idle recipient must not own any PRs before acceptance"
            def parent_hook(event, **kwargs):
                return invoke(parent,"hook",payload={"session_id":parent,
                    "turn_id":parent_status["turn_id"],"transcript_path":parent_status["transcript_path"],
                    "cwd":str(workspace),"model":model,"permission_mode":"default",
                    "hook_event_name":event,**kwargs})
            if delayed:
                # Replay the sender callbacks via the isolated installed hook.
                # No external delivery, real user accounts or production threads.
                assert parent_hook("PreToolUse",tool_name="mcp__codex_app__send_message_to_thread",
                                   tool_input={"threadId":child,"message":route["prompt"]}) == {}
                with entry.open("a", encoding="utf8") as target:
                    target.write("# Local fixture change during the handoff\n")
            # Resume from a different directory, without supplying or repairing
            # the new thread's cwd. Only its own persisted placement may win.
            client.close()
            client = Rpc(exe,env,temp,home)
            if persistent:
                stored = client.ask("thread/read",{"threadId":child,"includeTurns":False})["thread"]
                assert stored["model"] == model and stored["reasoningEffort"] == route["source_effort"] == "persistent"
            new=client.ask("thread/resume",{"threadId":child,"modelProvider":"stub"})
            assert Path(new["cwd"]).samefile(workspace)
            sid=child
            since = len(client.events)
            turn(route["prompt"],effort=("medium" if fallback else stored["reasoningEffort"] if persistent else None))
            child_state=invoke(child,"status")
            if fallback:
                assert child_state["state"] == "paused" and child_state["write_fenced"]
                assert child_state["opening_mode"]["state"] == "mismatch" and not child_state["accepted_at"]
                assert invoke(parent,"status")["state"] == "active"
                assert parent_hook("PreToolUse",tool_name="apply_patch",tool_input={}) == {}
                assert not attachments(child) and not RECEIPT_INPUTS
                assert client.ask("thread/read",{"threadId":parent,"includeTurns":False})["thread"]["name"] == original_name
                print("PASS persisted persistent, actual first turn medium, no transfer, source active",flush=True)
                return
            if persistent:
                assert child_state["opening_mode"] == {"source_model":model, "source_effort":"persistent",
                        "opening_model":model, "opening_effort":"persistent", "state":"verified"}, child_state.get("opening_mode")
                print("PASS stored and actual opening effort persistent and model",model,flush=True)
            received = [entry["text"] for e in client.events[since:] if e["method"] == "hook/completed"
                        for entry in e["params"]["run"].get("entries",[]) if "工程已接手" in entry.get("text","")]
            if delayed:
                assert not received and child_state["state"] == "accepting", child_state["state"]
                inspected = invoke(child,"inspect","--token",route["token"])
                assert inspected["matching_permissions"] and inspected["since_dispatch"]["changed"]
                assert invoke(parent,"status")["state"] == "claimed"
                pending_stop = parent_hook("Stop")
                assert not pending_stop, pending_stop
                assert not attachments(child)
                accepted = invoke(child,"ack","--token",route["token"],"--reviewed-workspace-change")
                assert accepted["state"] == "active" and accepted["sidebar"]["state"] == "complete"
                assert parent_hook("Stop") == {} and parent_hook("SessionStart",source="resume") == {}
                child_state = invoke(child,"status")
                received = [inspected["packet"]]
                print("PASS delayed receipt, sender quiet during inspection, after ack and on resume",flush=True)
            assert len(received) == 1, (len(received), child_state["state"], child_state.get("sidebar"))
            assert all(t in received[0] for t in ("Fixture only: check the open item.", "Own subsequent fixture checks",
                                                   "Read test fixture", "Verify next fixture", "入口.py", "已有输出"))
            if not delayed:
                assert RECEIPT_INPUTS == [True], "The opening model input did not receive the duties and next action"
                assert RECEIPT_MEDIA == [False]
            if pressure:
                if size:
                    assert "无法保证原图可访问" in received[0]
                assert child_state["images"]["bytes"]==0 and child_state["images"]["count"]==0
                assert invoke(parent,"status")["images"]["bytes"]==size
                assert child_state["handoff_trigger"]==("reconnect" if retry_bytes is not None else "image_bytes")
                assert child_state["reconnect"]["guarded"]
                print("PASS restored",size,"bytes,",child_state["handoff_trigger"],
                      "0 compactions, text-only receipt, empty successor loop guard",flush=True)
            assert child_state["handoff_state"] == "complete", child_state.get("sidebar")
            assert invoke(parent,"status")["state"]=="retired"
            assert child_state["state"]=="active" and child_state["count"]==0
            def read_pair():
                return [client.ask("thread/read", {"threadId":tid,"includeTurns":False})["thread"] for tid in (parent,child)]
            old, active = read_pair()
            stamp = datetime.fromisoformat(child_state["accepted_at"]).strftime("%Y-%m-%d %H:%M:%S")
            assert old["name"] == original_name+"（"+stamp+"）" and old["section"] is None, old["name"]
            assert old["name"] == child_state["sidebar"]["retired_title"]
            assert active["name"] == original_name and active["section"]["id"] == section, active["name"]
            assert active["projectId"] == project
            assert old["projectId"] == project and Path(old["cwd"]).samefile(active["cwd"])
            assert invoke(child, "sidebar", "--token", route["token"])["state"] == "complete"
            assert sorted(attachments(child)) == sorted(reviews), "The successor lost or changed PR attachments"
            assert attachments(parent) == original_attachments
            assert active.get("gitInfo") == (git if cycles == 1 else None), active.get("gitInfo")
            assert child_state["sidebar"]["references"]["verified"] == len(reviews)
            assert all(row[2]["url"] in received[0] for row in reviews)
            followup = len(client.events)
            turn("Synthetic first continuation in successor.")
            assert not any("本地工程交接记录已启用" in ent.get("text","") or "尚未核实接手" in ent.get("text","")
                           for event in client.events[followup:] if event["method"] == "hook/completed"
                           for ent in event["params"]["run"].get("entries",[])), "Repeated handoff hint"
            assert read_pair()[1]["name"] == original_name
            # The QA driver runs only its own isolated fixture through the
            # resumed thread's shell. Neither path is supplied as an absolute.
            client.ask("thread/shellCommand", {"threadId":child,
                       "command":"Set-Location -LiteralPath './执行 目录'\npy -3 -B -I -X utf8 './入口.py'"})
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline and artifact.read_text(encoding="utf8") != "parent+successor":
                time.sleep(0.1)
            assert artifact.read_text(encoding="utf8") == "parent+successor"
            assert inventory() == original_files, "Folder or file was created or replaced"
            client.close()
            client = Rpc(exe,env,temp,home)
            assert sorted(attachments(child)) == sorted(reviews) and attachments(parent) == original_attachments
            rows = client.ask("thread/attachment/list", {"threadId":child})["data"]
            assert max(rows, key=lambda r:r["createdAt"])["payload"]["url"] == reviews[-1][2]["url"]
            assert read_pair()[1].get("gitInfo") == (git if cycles == 1 else None)
            print("PASS independent readback of 8 PRs across 2 repos, Git metadata, no extra attachments",flush=True)
            print(f"PASS {cycles}, saved project={bool(project)}: inherited cwd and project, same entry and output file, "
                  "no new directory, verified title, section, duties and next native turn",flush=True)
    finally:
        if client.process.poll() is None: client.close()
        server.shutdown(); server.server_close()
        scratch.cleanup()

if __name__=="__main__":
    exercise(Path(sys.argv[1]), int(sys.argv[2]) if len(sys.argv)>2 else 2, delayed="--delayed" in sys.argv[3:],
             persistent="--persistent" in sys.argv[3:] or "--fallback" in sys.argv[3:], fallback="--fallback" in sys.argv[3:],
             large="--image-pressure" in sys.argv[3:],
             retry_bytes=next((int(arg.split("=")[1]) for arg in sys.argv[3:] if arg.startswith("--retry-bytes=")),None))
