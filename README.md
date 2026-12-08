# Local Ollama File Agent

A Python terminal agent that uses a local Ollama chat model to help with files in a workspace you choose at startup. The initial tools can list folders, read UTF-8 text files, create or edit files, and delete files. Tools are being introduced incrementally.

## Requirements

- Python 3.10 or later
- Ollama running locally, including in Docker with its API port published to the host
- A chat model available in Ollama (default: `llama3.2:latest`)
- Dependencies installed with `python -m pip install -r requirements.txt`

## Project structure

- `main.py` loads configuration, selects the workspace, and starts the agent.
- `conversation.py` manages the chat loop and Ollama tool-call cycle.
- `ollama_client.py` defines the prompt/tools and communicates with Ollama.
- `agentgate_client.py` handles AgentGate OAuth and approval requests.
- `workspace.py` validates paths and implements listing and reading.
- `file_tools.py` implements approved file creation, editing, and deletion.
- `config.py` holds defaults and `.env` loading; `errors.py` defines tool errors.

## Run

From this directory:

```powershell
python -m pip install -r requirements.txt
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
python main.py
```

Edit `.env` with your AgentGate registration values before using approval-gated file tools. The agent loads `.env` from its own directory, even if launched from elsewhere; already-set process environment variables take precedence. `.env` is ignored by Git and must not be committed.

The agent asks which existing folder to use for this run. Optionally, set `AGENT_DEFAULT_WORKSPACE` in `.env`; press Enter to accept the suggested path.

The default Ollama URL is `http://localhost:11434`. Type `/reset` to clear conversation history or `/quit` to exit.

## AgentGate authorization server

The agent can call AgentGate's protected `GET /api/tools/demo` endpoint using the OAuth 2.0 client-credentials flow. Register an agent on the auth server with the **`tools.read` scope only**; the demo endpoint does not need `tools.invoke`. Follow the registration steps in the auth server's [README](../agentgate-auth-server/README.md). The server returns the client ID and secret once.

Copy the client ID, client secret, and agent UUID returned during registration into the matching fields in `.env`. Use [.env.example](.env.example) as the template; it contains placeholders, not real credentials. Do not paste credentials into chat or commit `.env` to source control.

The agent requests a token only when the demo tool is called, caches it until shortly before expiry, and retries once with a fresh token if the server rejects it. The client secret is used by the Python process for token requests and is not included in prompts sent to Ollama. Do not paste credentials into chat or commit them to source control.

For example, ask: “Call AgentGate's demo endpoint and tell me which agent authenticated.”

The approval API requires the returned agent UUID in `AGENTGATE_AGENT_ID`.

### AgentGate approval gates

Every file create, edit, or delete now requires **both** a server-side approval and the existing terminal confirmation. The agent sends the action (`file.create`, `file.edit`, or `file.delete`), workspace-relative resource path, and SHA-256 digest details to AgentGate. It verifies the returned approval matches those details and checks the file has not changed while approval was pending. Only after the server reports `APPROVED` does it ask you to type `yes` locally and apply the change. Rejection, cancellation, missing credentials, or an API error prevents the file operation.

The AgentGate dashboard lists pending requests. When the agent displays a pending approval, open the dashboard at **http://localhost:5173**, sign in as `approver` (or `admin`), and use the **Approvals** tab to approve or reject it. The agent polls the server every 2 seconds and continues automatically; press `Ctrl+C` in the agent terminal to stop waiting.

Set `AGENTGATE_DASHBOARD_URL` in `.env` if the dashboard runs somewhere else. The `approve_request.ps1` script still works as a headless alternative:

```powershell
.\approve_request.ps1 -ApprovalId "approval-id-from-agent" -Decision APPROVED
```

Use `-Decision REJECTED` to deny it. The script prompts for an admin/approver username and a hidden password. The server request stays pending if you stop waiting without deciding.

Approval records store the path and hashes, not the file contents. Review the change preview in the agent terminal before approving. The server is a prototype and does not itself enforce the file operation or bind arbitrary action parameters; this agent verifies the approval response and file digest before applying changes.

The auth server stores registrations, approvals, authorizations, and signing keys in memory. A server restart clears these; you must register the agent again, update its ID and credentials, and recreate any pending approvals.

## File access and confirmations

- File tools accept workspace-relative paths only. Absolute paths, parent-directory traversal, and symbolic links are rejected.
- The agent cannot read or change files outside the selected workspace.
- Every create, edit, or delete requires AgentGate approval and then your local `yes` confirmation.
- The agent can only read and write UTF-8 text files up to 256 KiB. It can delete files, but not directories.
- Conversation history is kept in memory only for the current run.

This is an early prototype. Review proposed changes carefully; confirmation is a safety boundary, not a guarantee that model suggestions are correct.

## Tests

The tests use Python's standard `unittest` framework:

```powershell
python -m unittest discover -s tests -v
```
