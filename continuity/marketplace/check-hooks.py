"""Query public hooks/list metadata, without trusting hooks or starting a conversation."""
from pathlib import Path
import json
import sys

root = Path(__file__).resolve().parent
sys.path.insert(0, str(root / "plugins/continuity/scripts"))
from desktop_seed import AppServer

if __name__ == "__main__":
    with AppServer(sys.argv[1]) as server:
        result = server.call("hooks/list", {"cwds": [str(Path(sys.argv[2]).resolve())]})
    details = [{"event": hook["eventName"], "enabled": hook["enabled"], "trust": hook["trustStatus"]}
               for entry in result["data"] for hook in entry["hooks"]
               if hook.get("pluginId") == "continuity@local-continuity"]
    print(json.dumps(details, ensure_ascii=False, indent=2))
    expected = {"preToolUse", "preCompact", "postCompact", "sessionStart", "userPromptSubmit",
                "stop", "interrupt"}
    sys.exit(0 if {h["event"] for h in details} >= expected else 1)
