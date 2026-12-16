"""Trigger auto compaction through real token accounting, without calling thread/compact/start."""
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path
from test_live_runtime import MARKET, EVENTS, NO_WINDOW, Provider, Rpc, review_entries, set_fixture_threshold


class Pressure(Provider):
    high = 0

    def send_bytes(self, body, content_type):
        if "event-stream" in content_type and not Pressure.high:
            needle = b'"input_tokens": 100, "output_tokens": 10, "total_tokens": 110'
            assert needle in body
            body = body.replace(needle, b'"input_tokens": 410000, "output_tokens": 10, "total_tokens": 410010')
            Pressure.high += 1
        return super().send_bytes(body, content_type)


def run(exe):
    scratch = tempfile.TemporaryDirectory(prefix="codex-continuity-auto-qa-",ignore_cleanup_errors=True)
    tmp = Path(scratch.name)
    home, cwd, data = tmp/"home", tmp/"workspace", tmp/"data"
    home.mkdir(); cwd.mkdir()
    server = ThreadingHTTPServer(("127.0.0.1",0),Pressure)
    threading.Thread(target=server.serve_forever,daemon=True).start()
    env = {k:v for k,v in os.environ.items() if not k.startswith(("OPENAI_","CODEX_","CHATGPT_","PLUGIN_","CLAUDE_"))}
    env.update(CODEX_HOME=str(home),CODEX_CONTINUITY_DATA=str(data),NO_PROXY="localhost,127.0.0.1",
               HTTP_PROXY="http://127.0.0.1:9",HTTPS_PROXY="http://127.0.0.1:9",ALL_PROXY="http://127.0.0.1:9")
    conf=home/"config.toml"
    conf.write_text(f'''model_provider = "stub"
model = "gpt-6.2-sol"
model_auto_compact_token_limit = 24000
approval_policy = "never"
[features]
hooks = true
async_compaction = false
[model_providers.stub]
name = "loopback fixture"
base_url = "http://127.0.0.1:{server.server_port}/v1"
wire_api = "responses"
requires_openai_auth = false
supports_websockets = false
request_max_retries = 0
stream_max_retries = 0
''',encoding="utf-8")
    print("Isolated profile",tmp,flush=True)
    for args in (["plugin","marketplace","add",str(MARKET)],["plugin","add","continuity@local-continuity"]):
        subprocess.run([exe,*args],cwd=cwd,env=env,creationflags=NO_WINDOW,check=True,capture_output=True,timeout=30)
    set_fixture_threshold(home, cwd, env, 1)
    client=Rpc(exe,env,cwd,home)
    hooks=client.ask("hooks/list",{"cwds":[str(cwd)]})["data"][0]["hooks"]
    assert len(hooks)==7 and all(h["source"]=="plugin" and "continuity" in str(h["pluginId"]) for h in hooks)
    client.close()
    with conf.open("a",encoding="utf-8") as f:
        for h in hooks:
            decl,bundle=h["currentHash"].split("/")
            f.write(f'\n[hooks.state.{json.dumps(h["key"])}]\ntrusted_hash={json.dumps(decl)}\ntrusted_content_hash={json.dumps(bundle)}\n')
    client=Rpc(exe,env,cwd,home)
    try:
        sid=client.ask("thread/start",{"cwd":str(cwd),"model":"gpt-6.2-sol","modelProvider":"stub",
                    "permissions":":read-only","approvalPolicy":"never","ephemeral":False})["thread"]["id"]
        for i in range(3):
            start = len(client.events)
            client.ask("turn/start",{"threadId":sid,"input":[{"type":"text","text":"Read-only QA input "+str(i),
                                                             "text_elements":[]}]})
            client.wait_turn(start)
        runs=[e["params"]["run"] for e in client.events if e["method"]=="hook/completed"]
        assert review_entries(client.events) == [("sessionStart", "context")], review_entries(client.events)
        print("Pre/Post",[(r["eventName"],r["status"]) for r in runs if "ompact" in r["eventName"]],flush=True)
        with sqlite3.connect(next(tmp.rglob("continuity.sqlite3"))) as db:
            observed=db.execute("select count(*) from compactions").fetchone()[0]
            mode=db.execute("select trigger_type,count(*) from compaction_sources group by trigger_type").fetchall()
        print("count",observed,"sources",mode,"loopback requests",dict(EVENTS),flush=True)
        assert observed==1 and mode==[("auto",1)], (observed,mode)
        print("PASS real Desktop engine initiated one auto compaction and delivered one review")
    finally:
        client.close(); server.shutdown(); server.server_close()
        scratch.cleanup()

if __name__=="__main__":
    run(sys.argv[1])
