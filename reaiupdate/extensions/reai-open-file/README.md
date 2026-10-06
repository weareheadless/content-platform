# REAI Open File (Split Editor)

Tiny VS Code extension that lets the **REAI Admin App's News tab** open a
development's `dev_data/*.json` file **in a split editor group**, right beside
the current editor / the admin app's Edit window.

## What it does

The admin app News tab now has three actions per alert:

| Button | What it does |
|---|---|
| ✏️ **Edit** | Opens that development in the admin app's **Edit window** (Qdrant payload) |
| 📄 **File** | Opens the `dev_data/*.json` file in the VS Code editor |
| 🪟 **Split** | Opens the file in a **split editor group** beside the current editor |

Clicking the development name in a news alert also opens the Edit window.

## How it works

Both File and Split run through the admin app backend, which invokes the
VS Code remote CLI (`code --reuse-window <file>`) — so they work from any
browser, including VS Code's integrated browser (where `vscode://` links are
**not** routed to VS Code).

For **Split**, the backend first writes a marker file
(`/tmp/reai_split_request.json`), then opens the file via the CLI. When the
document opens, this extension detects the marker and moves the file into a
split editor group with `ViewColumn.Beside` — a true split screen.

The extension also registers a URI handler (`vscode.reai.reai-open-file://open?path=...`)
for setups where links come from an external browser on the same machine.

> Tip: to see the file literally split next to the Edit window, drag the admin
> app's browser tab into the editor area so it becomes an editor tab, then
> click **🪟 Split**.

## Install

```bash
bash /REAIupdate/bin/install_reai_open_file_ext.sh
```

Then reload VS Code (`Cmd/Ctrl+Shift+P` → **Developer: Reload Window**).

## Uninstall

```bash
rm -rf ~/.vscode-server/extensions/reai.reai-open-file-0.0.1   # (or ~/.vscode/extensions/...)
```

## Development

To run in the Extension Development Host:

```bash
cd /REAIupdate/extensions/reai-open-file
code --extensionDevelopmentPath="$PWD"
```
