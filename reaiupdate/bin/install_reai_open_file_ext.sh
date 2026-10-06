#!/usr/bin/env bash
# Installs the REAI Open File extension (split-editor opener for the admin
# app's News tab) into the VS Code extensions directory.
set -euo pipefail

EXT_SRC="/REAIupdate/extensions/reai-open-file"
NAME="reai.reai-open-file-0.0.1"

if [ ! -f "$EXT_SRC/package.json" ]; then
    echo "❌ Extension source not found at $EXT_SRC" >&2
    exit 1
fi

# Prefer the remote-server extensions dir (vscode-server), else local.
if [ -d "$HOME/.vscode-server/extensions" ]; then
    EXT_DIR="$HOME/.vscode-server/extensions"
elif [ -d "$HOME/.vscode/extensions" ]; then
    EXT_DIR="$HOME/.vscode/extensions"
else
    EXT_DIR="$HOME/.vscode/extensions"
fi

DEST="$EXT_DIR/$NAME"
rm -rf "$DEST"
mkdir -p "$EXT_DIR"
cp -r "$EXT_SRC" "$DEST"

echo "✅ REAI Open File extension installed:"
echo "   $DEST"
echo ""
echo "Next step: reload VS Code (Ctrl+Shift+P → 'Developer: Reload Window')."
echo "Then in the admin app News tab, '🪟 Split' will open files split-screen."
