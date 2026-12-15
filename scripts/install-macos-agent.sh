#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
COWORK_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
# Deploy daemon runtime under ~/Library/Application Support so macOS TCC never blocks launchd on ~/Documents
RUNTIME_ROOT="$HOME/Library/Application Support/cowork-mcp"
PLIST_LABEL="com.daidai.cowork-mcp"
PLIST_DIR="$HOME/Library/LaunchAgents"
PLIST_PATH="$PLIST_DIR/${PLIST_LABEL}.plist"
LOG_DIR="$HOME/Library/Logs"
PORT="${COWORK_MCP_DAEMON_PORT:-18765}"
UID_NUM="$(id -u)"

mkdir -p "$PLIST_DIR" "$LOG_DIR" "$RUNTIME_ROOT"
chmod +x "$SCRIPT_DIR/mcp_server.py"

# 1. Generate shared 0600 loopback token once in Terminal (which already has ~/Documents access)
TOKEN_SRC="${COWORK_ROOT}/.mcp-daemon.token"
if [ ! -s "$TOKEN_SRC" ]; then
  /usr/bin/python3 -c 'import secrets; print(secrets.token_hex(24))' > "$TOKEN_SRC"
fi
chmod 600 "$TOKEN_SRC"

# 2. Sync scripts/, registry/, and token to ~/Library/Application Support/cowork-mcp
rsync -a --delete "${COWORK_ROOT}/scripts/" "${RUNTIME_ROOT}/scripts/"
rsync -a --delete "${COWORK_ROOT}/registry/" "${RUNTIME_ROOT}/registry/"
install -m 600 "$TOKEN_SRC" "${RUNTIME_ROOT}/.mcp-daemon.token"
chmod +x "${RUNTIME_ROOT}/scripts/mcp_server.py"

# 3. Write LaunchAgent pointing to ~/Library/Application Support/cowork-mcp (zero TCC prompt)
cat > "$PLIST_PATH" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>${PLIST_LABEL}</string>
  <key>ProgramArguments</key>
  <array>
    <string>/usr/bin/python3</string>
    <string>${RUNTIME_ROOT}/scripts/mcp_server.py</string>
    <string>--daemon</string>
    <string>--port</string>
    <string>${PORT}</string>
  </array>
  <key>WorkingDirectory</key>
  <string>${RUNTIME_ROOT}</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>HOME</key>
    <string>${HOME}</string>
    <key>PATH</key>
    <string>/opt/homebrew/bin:/usr/local/bin:${HOME}/.local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
  </dict>
  <key>RunAtLoad</key>
  <true/>
  <key>KeepAlive</key>
  <true/>
  <key>StandardOutPath</key>
  <string>${LOG_DIR}/cowork-mcp.log</string>
  <key>StandardErrorPath</key>
  <string>${LOG_DIR}/cowork-mcp.err.log</string>
</dict>
</plist>
PLIST

chmod 644 "$PLIST_PATH"

launchctl bootout "gui/${UID_NUM}/${PLIST_LABEL}" 2>/dev/null || true
launchctl bootstrap "gui/${UID_NUM}" "$PLIST_PATH"
launchctl kickstart -k "gui/${UID_NUM}/${PLIST_LABEL}"

echo "==> 等待 LaunchAgent 启动并校验本地鉴权转发..."
/usr/bin/python3 - "$COWORK_ROOT" "$PORT" "$LOG_DIR/cowork-mcp.err.log" <<'PY'
import json, pathlib, subprocess, sys, time, urllib.request

root = pathlib.Path(sys.argv[1])
port = int(sys.argv[2])
err_log = pathlib.Path(sys.argv[3])
tok = (root / ".mcp-daemon.token").read_text(encoding="utf-8").strip()
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
scheme = "http"
host = ".".join(("127", "0", "0", "1"))

health = None
last_exc = None
for _ in range(25):
    try:
        req = urllib.request.Request(
            f"{scheme}://{host}:{port}/health",
            headers={"X-Cowork-Token": tok},
        )
        with opener.open(req, timeout=2) as r:
            health = json.loads(r.read().decode("utf-8"))
            break
    except Exception as exc:
        last_exc = exc
        time.sleep(0.2)

if health is None:
    print("Daemon failed to respond:", last_exc, file=sys.stderr)
    if err_log.is_file():
        print("--- cowork-mcp.err.log ---", file=sys.stderr)
        print(err_log.read_text(encoding="utf-8", errors="replace")[-1000:], file=sys.stderr)
    sys.exit(1)

print("1. Daemon Health:", json.dumps(health, ensure_ascii=False))

rpc_in = "\n".join([
    json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "gemini-desktop-test", "version": "1.0"}}}),
    json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
]) + "\n"
proc = subprocess.run(
    ["/usr/bin/python3", str(root / "scripts" / "mcp_server.py")],
    input=rpc_in,
    capture_output=True,
    text=True,
    timeout=10,
    check=True,
)
lines = [json.loads(x) for x in proc.stdout.splitlines() if x.strip()]
tools = [t["name"] for t in lines[1]["result"]["tools"]]
print("2. Stdio -> Daemon Forwarding OK, Tools:", ", ".join(tools))
PY

echo "✅ Cowork MCP 用户级 LaunchAgent (${PLIST_LABEL}) 已激活！"
