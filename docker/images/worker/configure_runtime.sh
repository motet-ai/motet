#!/usr/bin/env bash
set -euo pipefail

# Installs Playwright's Chromium for the worker image. MCP servers do not run here:
# each runs in its own sidecar image (exec_image in config/mcp_instance_manager.yaml)
# started by mcp-manager.

# Install Chromium once via Python Playwright only.
# The MCP server uses PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH (set in mcp_instance_manager.yaml)
# to point at the symlink /usr/local/bin/chromium, so it skips its own version-specific
# browser discovery and reuses the same binary.
# --no-shell: http_get_browser launches the full chrome binary by path (CHROME_BIN or
# the PLAYWRIGHT_BROWSERS_PATH scan), so the separate headless shell (~260 MB) is unused.
python -m playwright install --no-shell chromium

# Symlink so CHROME_BIN/CHROME_PATH point at Playwright's Chromium (shared by http_get_browser and MCP)
# Prefer classic chromium (chrome); fall back to a headless_shell if one is present
PLAYWRIGHT_BROWSERS="${PLAYWRIGHT_BROWSERS_PATH:-/tmp/playwright-browsers}"
# chrome-linux* covers chrome-linux (amd64) and chrome-linux-arm64 (arm64).
PLAYWRIGHT_CHROME=$(find "$PLAYWRIGHT_BROWSERS" -path '*chromium*/chrome-linux*/chrome' -type f 2>/dev/null | head -1)
if [ -z "$PLAYWRIGHT_CHROME" ]; then
    PLAYWRIGHT_CHROME=$(find "$PLAYWRIGHT_BROWSERS" \( -path '*chromium*/chrome-linux*/headless_shell' -o -path '*chromium*/chrome-headless-shell-linux*/chrome-headless-shell' \) -type f 2>/dev/null | head -1)
fi
if [ -n "$PLAYWRIGHT_CHROME" ]; then
    mkdir -p /usr/local/bin
    ln -sf "$PLAYWRIGHT_CHROME" /usr/local/bin/chromium
    echo "✅ Linked Playwright Chromium to /usr/local/bin/chromium ($PLAYWRIGHT_CHROME)"
else
    echo "⚠️ Playwright Chromium not found; CHROME_BIN may need to be set at runtime"
fi
echo "✅ Playwright browser installation complete"

