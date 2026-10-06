// REAI Open File — opens dev_data JSON files from the REAI admin app in the
// VS Code editor, optionally in a SPLIT editor group (ViewColumn.Beside) so
// the file appears side-by-side with the admin app / Edit window.
//
// Two triggers:
//   1. URI handler (external browsers):  vscode.reai.reai-open-file://open?path=...
//   2. Split marker (integrated browser / any browser): the admin app's backend
//      runs the `code` CLI to open the file and writes /tmp/reai_split_request.json
//      first. When the document opens we read that marker and move it to a
//      split editor group. This works even from the VS Code integrated browser,
//      where custom protocol links cannot be routed to VS Code directly.

const vscode = require('vscode');
const fs = require('fs');
const path = require('path');

const SPLIT_MARKER = '/tmp/reai_split_request.json';

/** @type {vscode.OutputChannel} */
let output = null;

function readSplitMarker() {
    try {
        if (fs.existsSync(SPLIT_MARKER)) {
            const data = JSON.parse(fs.readFileSync(SPLIT_MARKER, 'utf8'));
            if (data && typeof data.path === 'string' && data.path) {
                return data.path;
            }
        }
    } catch (e) {
        /* ignore malformed marker */
    }
    return null;
}

function clearSplitMarker() {
    try {
        if (fs.existsSync(SPLIT_MARKER)) {
            fs.unlinkSync(SPLIT_MARKER);
        }
    } catch (e) {
        /* ignore */
    }
}

async function openInSplit(filePath) {
    try {
        const fileUri = vscode.Uri.file(filePath);
        const doc = await vscode.workspace.openTextDocument(fileUri);
        await vscode.window.showTextDocument(doc, {
            viewColumn: vscode.ViewColumn.Beside,
            preview: false,
            preserveFocus: false,
        });
        output.appendLine('Opened in split editor: ' + filePath);
    } catch (err) {
        const msg = err && err.message ? err.message : String(err);
        output.appendLine('Error opening in split: ' + msg);
        vscode.window.showErrorMessage('REAI Open File: ' + msg);
    }
}

/**
 * @param {vscode.ExtensionContext} context
 */
function activate(context) {
    output = vscode.window.createOutputChannel('REAI Open File');
    context.subscriptions.push(output);

    // 1. URI handler — used when the admin app links from an external browser
    //    (vscode.reai.reai-open-file://open?path=<abs-path>).
    const uriHandler = {
        async handleUri(uri) {
            try {
                const params = new URLSearchParams(uri.query || '');
                const filePath = params.get('path');
                if (!filePath) {
                    output.appendLine('No path parameter in URI: ' + uri.toString());
                    return;
                }
                await openInSplit(filePath);
            } catch (err) {
                output.appendLine('URI handler error: ' + String(err));
            }
        }
    };
    context.subscriptions.push(vscode.window.registerUriHandler(uriHandler));

    // 2. Split marker — the admin app's backend writes /tmp/reai_split_request.json
    //    right before running the `code` CLI. When the file opens we move it to
    //    a split editor group. Works from the integrated browser as well.
    context.subscriptions.push(vscode.workspace.onDidOpenTextDocument(async (doc) => {
        if (doc.uri.scheme !== 'file') {
            return;
        }
        const target = readSplitMarker();
        if (!target) {
            return;
        }
        try {
            if (path.normalize(doc.uri.fsPath) === path.normalize(target)) {
                clearSplitMarker();
                await openInSplit(target);
            }
        } catch (err) {
            output.appendLine('Split marker handling error: ' + String(err));
        }
    }));

    // Clear any stale marker from a previous session so it cannot fire later.
    clearSplitMarker();

    output.appendLine('REAI Open File active — URI scheme: vscode.reai.reai-open-file:// ; split marker: ' + SPLIT_MARKER);
}

function deactivate() {}

module.exports = { activate, deactivate };

