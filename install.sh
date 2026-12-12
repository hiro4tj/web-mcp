#!/usr/bin/env bash
# web-mcp installer for the JS55 (Xubuntu).
# Copies the server into ~/web-mcp and registers a systemd service
# that listens only on the Tailscale IP. The address lives in
# ~/web-mcp/.env (git-ignored), never in the source.
set -euo pipefail

SRC_DIR="$(cd "$(dirname "$0")" && pwd)"
DEST="$HOME/web-mcp"

if ! python3 -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)'; then
  echo "Python 3.10以上が必要です。python3 --version を確認してください。" >&2
  exit 1
fi

mkdir -p "$DEST"
cp "$SRC_DIR/web_mcp_server.py" "$DEST/web_mcp_server.py"
echo "サーバー本体を $DEST に置きました。"

# .env: keep an existing one; otherwise create it, auto-detecting the
# Tailscale IPv4 address when available.
if [ -f "$DEST/.env" ]; then
  echo "既存の $DEST/.env をそのまま使います。"
else
  TS_IP="$(tailscale ip -4 2>/dev/null | head -n1 || true)"
  if [ -z "$TS_IP" ]; then
    TS_IP="100.x.y.z"
    echo "警告: Tailscale IPを自動検出できませんでした。" >&2
    echo "      $DEST/.env の WEB_MCP_HOST を手で書き換えてください（tailscale ip -4 で確認）。" >&2
  fi
  cat > "$DEST/.env" <<EOF
# web-mcp configuration (not committed to git)
WEB_MCP_HOST=$TS_IP
WEB_MCP_PORT=8765
WEB_MCP_ACCESS_LOG=$DEST/access.log
EOF
  chmod 600 "$DEST/.env"
  echo "$DEST/.env を作成しました（WEB_MCP_HOST=$TS_IP）。"
fi

# Read host/port back for the health check.
TS_HOST="$(grep -E '^WEB_MCP_HOST=' "$DEST/.env" | tail -n1 | cut -d= -f2-)"
TS_PORT="$(grep -E '^WEB_MCP_PORT=' "$DEST/.env" | tail -n1 | cut -d= -f2-)"
TS_PORT="${TS_PORT:-8765}"

UNIT=/etc/systemd/system/web-mcp.service
sudo tee "$UNIT" > /dev/null <<EOF
[Unit]
Description=Web fetch MCP server (tailnet only)
After=network-online.target tailscaled.service
Wants=network-online.target

[Service]
Type=simple
User=$USER
WorkingDirectory=$DEST
ExecStart=/usr/bin/python3 $DEST/web_mcp_server.py
EnvironmentFile=$DEST/.env
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable web-mcp.service
sudo systemctl restart web-mcp.service
echo "サービスを登録して起動しました。"

sleep 2
echo "--- 状態 ---"
systemctl --no-pager --lines=5 status web-mcp.service || true
echo "--- ヘルスチェック (Tailscale起動中のみ応答します) ---"
curl -s --max-time 5 "http://$TS_HOST:$TS_PORT/health" || echo "(まだ応答なし。Tailscaleが上がっているか確認してください。サービスは自動で再試行します)"
echo
echo "完了。Claudeに「入れたよ」と伝えてください。"
