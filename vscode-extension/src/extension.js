const vscode = require('vscode');
const { LanguageClient, TransportKind } = require('vscode-languageclient/node');

let client;
let outputChannel;
let starting;

function serverOptions() {
    const config = vscode.workspace.getConfiguration('nova');
    const command = config.get('server.command', 'nova');
    const args = config.get('server.args', ['lsp']);
    const cwd = config.get('server.cwd', '');
    const options = {};
    if (cwd) {
        options.cwd = cwd;
    } else if (vscode.workspace.workspaceFolders && vscode.workspace.workspaceFolders.length > 0) {
        options.cwd = vscode.workspace.workspaceFolders[0].uri.fsPath;
    }
    return {
        command,
        args: Array.isArray(args) ? args : ['lsp'],
        transport: TransportKind.stdio,
        options
    };
}

function clientOptions() {
    return {
        documentSelector: [{ scheme: 'file', language: 'nova' }],
        synchronize: {
            configurationSection: 'nova',
            fileEvents: vscode.workspace.createFileSystemWatcher('**/*.nv')
        },
        outputChannel,
        traceOutputChannel: outputChannel
    };
}

async function startClient() {
    if (starting) {
        return starting;
    }
    if (client) {
        await client.stop();
        client = undefined;
    }
    client = new LanguageClient(
        'novaLanguageServer',
        'Nova Language Server',
        serverOptions(),
        clientOptions()
    );
    starting = client.start().catch((error) => {
        outputChannel.appendLine(`Failed to start the Nova language server: ${error}`);
        vscode.window.showErrorMessage(
            'Could not start the Nova language server. Install the Nova CLI (pip install -e .) ' +
            'or configure "nova.server.command" and "nova.server.args".'
        );
        throw error;
    }).finally(() => {
        starting = undefined;
    });
    return starting;
}

async function activate(context) {
    outputChannel = vscode.window.createOutputChannel('Nova Language Server');
    context.subscriptions.push(outputChannel);

    context.subscriptions.push(vscode.commands.registerCommand('nova.restartServer', async () => {
        outputChannel.appendLine('Restarting Nova language server...');
        try {
            await startClient();
            vscode.window.showInformationMessage('Nova language server restarted.');
        } catch (error) {
            outputChannel.appendLine(String(error));
        }
    }));

    try {
        await startClient();
    } catch (error) {
        // startClient already reports the error; activation should not fail the
        // whole extension so syntax highlighting and icons keep working.
        outputChannel.appendLine(`Nova language server is unavailable: ${error}`);
    }
}

async function deactivate() {
    if (client) {
        await client.stop();
        client = undefined;
    }
}

module.exports = { activate, deactivate };
