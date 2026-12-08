import base64
import io
import json
import tempfile
import unittest
from pathlib import Path
from urllib.parse import parse_qs
from unittest.mock import patch
from urllib.error import HTTPError

import config
import main
from agentgate_client import AgentGateClient, AgentGateError
from conversation import process_tool_calls, run_chat
from errors import ToolError
from file_tools import execute_tool
from ollama_client import ask_ollama
from workspace import resolve_workspace_path, select_workspace


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        return False

    def read(self):
        return json.dumps(self.payload).encode("utf-8")


class AskOllamaTests(unittest.TestCase):
    @patch("ollama_client.urlopen")
    def test_sends_conversation_and_tools_and_returns_message(self, urlopen):
        assistant_message = {
            "role": "assistant",
            "content": "",
            "tool_calls": [
                {
                    "function": {
                        "name": "list_files",
                        "arguments": {"path": ""},
                    }
                }
            ],
        }
        urlopen.return_value = FakeResponse({"message": assistant_message})
        messages = [{"role": "user", "content": "List the files"}]

        response = ask_ollama(messages, "http://localhost:11434/", "llama3.2:latest")

        self.assertEqual(response, assistant_message)
        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, "http://localhost:11434/api/chat")
        payload = json.loads(request.data)
        self.assertEqual(payload["messages"], messages)
        self.assertEqual(payload["model"], "llama3.2:latest")
        self.assertFalse(payload["stream"])
        tool_names = [tool["function"]["name"] for tool in payload["tools"]]
        self.assertIn("list_files", tool_names)
        self.assertIn("call_auth_server_demo", tool_names)

    @patch("ollama_client.urlopen")
    def test_reports_ollama_http_errors(self, urlopen):
        urlopen.side_effect = HTTPError(
            "http://localhost:11434/api/chat",
            404,
            "Not Found",
            None,
            io.BytesIO(b'{"error":"model not found"}'),
        )

        with self.assertRaisesRegex(RuntimeError, "model not found"):
            ask_ollama(
                [{"role": "user", "content": "Hi"}],
                "http://localhost:11434",
                "missing",
            )


class AgentGateTests(unittest.TestCase):
    @patch("agentgate_client.urlopen")
    def test_tool_fetches_scoped_token_and_calls_protected_endpoint(self, urlopen):
        urlopen.side_effect = [
            FakeResponse(
                {
                    "access_token": "agent-access-token",
                    "token_type": "Bearer",
                    "expires_in": 899,
                }
            ),
            FakeResponse(
                {
                    "status": "ok",
                    "principal_type": "agent",
                    "agent_id": "agent-123",
                    "scope": ["tools.read"],
                }
            ),
        ]
        client = AgentGateClient(
            "http://localhost:9000/",
            "agent-client-id",
            "agent-client-secret",
        )

        with tempfile.TemporaryDirectory() as folder:
            result = execute_tool(
                "call_auth_server_demo",
                {},
                Path(folder).resolve(),
                client,
            )

        self.assertEqual(json.loads(result)["status"], "ok")
        self.assertEqual(urlopen.call_count, 2)
        token_request = urlopen.call_args_list[0].args[0]
        self.assertEqual(token_request.full_url, "http://localhost:9000/oauth2/token")
        self.assertEqual(token_request.get_method(), "POST")
        self.assertEqual(
            parse_qs(token_request.data.decode("ascii")),
            {"grant_type": ["client_credentials"], "scope": ["tools.read"]},
        )
        basic_token = token_request.get_header("Authorization").split(" ", 1)[1]
        self.assertEqual(
            base64.b64decode(basic_token).decode("utf-8"),
            "agent-client-id:agent-client-secret",
        )
        resource_request = urlopen.call_args_list[1].args[0]
        self.assertEqual(
            resource_request.full_url,
            "http://localhost:9000/api/tools/demo",
        )
        self.assertEqual(
            resource_request.get_header("Authorization"),
            "Bearer agent-access-token",
        )

    @patch("agentgate_client.urlopen")
    def test_reuses_token_until_near_expiry(self, urlopen):
        urlopen.side_effect = [
            FakeResponse(
                {
                    "access_token": "agent-access-token",
                    "token_type": "Bearer",
                    "expires_in": 899,
                }
            ),
            FakeResponse({"status": "ok"}),
            FakeResponse({"status": "ok"}),
        ]
        client = AgentGateClient(
            "http://localhost:9000",
            "agent-client-id",
            "agent-client-secret",
        )

        client.call_demo_tool()
        client.call_demo_tool()

        self.assertEqual(urlopen.call_count, 3)

    @patch("agentgate_client.urlopen")
    def test_refreshes_token_if_server_rejects_cached_token(self, urlopen):
        urlopen.side_effect = [
            FakeResponse(
                {
                    "access_token": "expired-token",
                    "token_type": "Bearer",
                    "expires_in": 899,
                }
            ),
            HTTPError(
                "http://localhost:9000/api/tools/demo",
                401,
                "Unauthorized",
                None,
                io.BytesIO(b'{"error":"invalid_token"}'),
            ),
            FakeResponse(
                {
                    "access_token": "fresh-token",
                    "token_type": "Bearer",
                    "expires_in": 899,
                }
            ),
            FakeResponse({"status": "ok"}),
        ]
        client = AgentGateClient(
            "http://localhost:9000",
            "agent-client-id",
            "agent-client-secret",
        )

        self.assertEqual(json.loads(client.call_demo_tool())["status"], "ok")
        self.assertEqual(urlopen.call_count, 4)
        self.assertEqual(
            urlopen.call_args_list[-1].args[0].get_header("Authorization"),
            "Bearer fresh-token",
        )

    @patch("agentgate_client.urlopen")
    def test_missing_credentials_fail_without_network_request(self, urlopen):
        client = AgentGateClient("http://localhost:9000", None, None)

        with self.assertRaisesRegex(AgentGateError, "credentials are not configured"):
            client.call_demo_tool()
        urlopen.assert_not_called()


class ApprovalApiTests(unittest.TestCase):
    @patch("builtins.input", return_value="")
    @patch("agentgate_client.urlopen")
    def test_creates_and_checks_a_bound_approval(self, urlopen, input_mock):
        approval = {
            "id": "00000000-0000-0000-0000-000000000001",
            "agentId": "agent-123",
            "action": "file.create",
            "resourceId": "notes.txt",
            "description": "Proposed content SHA-256: abc123",
            "status": "PENDING",
        }
        approved = dict(approval, status="APPROVED", decidedBy="approver")
        urlopen.side_effect = [
            FakeResponse(
                {
                    "access_token": "agent-access-token",
                    "token_type": "Bearer",
                    "expires_in": 899,
                }
            ),
            FakeResponse(approval),
            FakeResponse(approved),
        ]
        client = AgentGateClient(
            "http://localhost:9000",
            "agent-client-id",
            "agent-client-secret",
            agent_id="agent-123",
        )

        with patch("sys.stdout", new_callable=io.StringIO):
            created = client.create_approval(
                "file.create",
                "notes.txt",
                "Proposed content SHA-256: abc123",
            )
            status = client.wait_for_approval(created)

        self.assertEqual(status, "APPROVED")
        self.assertEqual(urlopen.call_count, 3)
        create_request = urlopen.call_args_list[1].args[0]
        self.assertEqual(create_request.full_url, "http://localhost:9000/api/approvals")
        self.assertEqual(create_request.get_method(), "POST")
        self.assertEqual(
            json.loads(create_request.data),
            {
                "agentId": "agent-123",
                "action": "file.create",
                "resourceId": "notes.txt",
                "description": "Proposed content SHA-256: abc123",
            },
        )
        status_request = urlopen.call_args_list[2].args[0]
        self.assertEqual(
            status_request.full_url,
            "http://localhost:9000/api/approvals/00000000-0000-0000-0000-000000000001",
        )
        self.assertEqual(status_request.get_method(), "GET")

    def test_rejects_an_approval_for_different_file_parameters(self):
        client = AgentGateClient(
            "http://localhost:9000",
            "agent-client-id",
            "agent-client-secret",
            agent_id="agent-123",
        )
        approval = {
            "id": "approval-123",
            "agentId": "agent-123",
            "action": "file.delete",
            "resourceId": "other.txt",
            "description": "unrelated",
            "status": "APPROVED",
        }

        with self.assertRaisesRegex(AgentGateError, "did not match the requested action"):
            client._validate_approval(
                approval,
                "approval-123",
                "file.create",
                "notes.txt",
                "Proposed content SHA-256: abc123",
            )

    def test_requires_agent_id_to_create_approval(self):
        client = AgentGateClient(
            "http://localhost:9000",
            "agent-client-id",
            "agent-client-secret",
        )

        with self.assertRaisesRegex(AgentGateError, "agent ID is not configured"):
            client.create_approval("file.create", "notes.txt", "description")


class ApprovedAgentGateClient:
    is_configured = True
    agent_id = "agent-123"

    def __init__(self, status="APPROVED"):
        self.status = status
        self.requests = []

    def create_approval(self, action, resource_id, description):
        approval = {
            "id": "approval-123",
            "agentId": self.agent_id,
            "action": action,
            "resourceId": resource_id,
            "description": description,
            "status": "PENDING",
        }
        self.requests.append(approval)
        return approval

    def wait_for_approval(self, approval):
        return self.status


class WorkspaceTests(unittest.TestCase):
    def test_workspace_selection_uses_default_when_confirmed(self):
        with tempfile.TemporaryDirectory() as folder:
            with patch("builtins.input", return_value=""):
                self.assertEqual(select_workspace(folder), Path(folder).resolve())

    def test_workspace_selection_requires_an_existing_directory(self):
        with tempfile.TemporaryDirectory() as folder:
            missing = str(Path(folder) / "missing")
            with patch("builtins.input", side_effect=[missing, folder]):
                with patch("sys.stderr", new_callable=io.StringIO) as errors:
                    selected = select_workspace()
            self.assertEqual(selected, Path(folder).resolve())
            self.assertIn("Cannot access that folder", errors.getvalue())

    def test_rejects_paths_outside_workspace(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            with self.assertRaisesRegex(ToolError, "Parent-directory components"):
                resolve_workspace_path(root, str(Path("..") / "outside.txt"))
            with self.assertRaisesRegex(ToolError, "Absolute paths"):
                resolve_workspace_path(root, str(root / "file.txt"))

    def test_write_requires_confirmation_and_creates_file(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            auth_client = ApprovedAgentGateClient()
            with patch("builtins.input", return_value="yes"):
                result = execute_tool(
                    "write_file",
                    {"path": "notes.txt", "content": "hello\n"},
                    root,
                    auth_client,
                )
            self.assertEqual(json.loads(result)["status"], "created")
            self.assertEqual((root / "notes.txt").read_text(encoding="utf-8"), "hello\n")
            self.assertEqual(auth_client.requests[0]["action"], "file.create")
            self.assertIn("proposed SHA-256", auth_client.requests[0]["description"])

    def test_declined_write_does_not_change_file(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            target = root / "notes.txt"
            target.write_text("before\n", encoding="utf-8")
            auth_client = ApprovedAgentGateClient()
            with patch("builtins.input", return_value="no"):
                result = execute_tool(
                    "write_file",
                    {"path": "notes.txt", "content": "after\n"},
                    root,
                    auth_client,
                )
            self.assertEqual(json.loads(result)["status"], "cancelled")
            self.assertEqual(target.read_text(encoding="utf-8"), "before\n")

    def test_delete_requires_confirmation(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            target = root / "notes.txt"
            target.write_text("content", encoding="utf-8")
            auth_client = ApprovedAgentGateClient()
            with patch("builtins.input", return_value="yes"):
                result = execute_tool(
                    "delete_file",
                    {"path": "notes.txt"},
                    root,
                    auth_client,
                )
            self.assertEqual(json.loads(result)["status"], "deleted")
            self.assertFalse(target.exists())
            self.assertEqual(auth_client.requests[0]["action"], "file.delete")

    def test_rejected_server_approval_prevents_write(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            auth_client = ApprovedAgentGateClient(status="REJECTED")
            with patch("builtins.input") as user_input:
                result = execute_tool(
                    "write_file",
                    {"path": "notes.txt", "content": "hello"},
                    root,
                    auth_client,
                )
            self.assertEqual(json.loads(result)["status"], "rejected")
            self.assertFalse((root / "notes.txt").exists())
            user_input.assert_not_called()

    def test_write_does_not_replace_file_changed_during_approval(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            target = root / "notes.txt"
            target.write_text("before\n", encoding="utf-8")

            class ConcurrentEditClient(ApprovedAgentGateClient):
                def wait_for_approval(self, approval):
                    target.write_text("changed elsewhere\n", encoding="utf-8")
                    return "APPROVED"

            with patch("builtins.input") as user_input:
                with self.assertRaisesRegex(ToolError, "changed while waiting"):
                    execute_tool(
                        "write_file",
                        {"path": "notes.txt", "content": "agent version\n"},
                        root,
                        ConcurrentEditClient(),
                    )

            self.assertEqual(
                target.read_text(encoding="utf-8"),
                "changed elsewhere\n",
            )
            user_input.assert_not_called()

    def test_file_changes_fail_closed_without_agentgate(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            with self.assertRaisesRegex(ToolError, "require a configured AgentGate"):
                execute_tool(
                    "write_file",
                    {"path": "notes.txt", "content": "hello"},
                    root,
                )
            self.assertFalse((root / "notes.txt").exists())

    def test_read_and_listing_are_workspace_relative(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            (root / "notes.txt").write_text("hello", encoding="utf-8")
            content = execute_tool("read_file", {"path": "notes.txt"}, root)
            listing = json.loads(execute_tool("list_files", {"path": ""}, root))
            self.assertEqual(content, "hello")
            self.assertEqual(listing["entries"], [{"name": "notes.txt", "type": "file"}])


class ToolCycleTests(unittest.TestCase):
    @patch("conversation.ask_ollama")
    def test_executes_requested_tool_then_returns_final_answer(self, ask_ollama):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            (root / "notes.txt").write_text("hello", encoding="utf-8")
            ask_ollama.return_value = {
                "role": "assistant",
                "content": "I found notes.txt.",
                "tool_calls": [],
            }
            messages = [{"role": "user", "content": "List the files"}]
            response = {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "function": {
                            "name": "list_files",
                            "arguments": {"path": ""},
                        }
                    }
                ],
            }

            answer = process_tool_calls(
                messages,
                response,
                "http://localhost:11434",
                "llama3.2:latest",
                root,
            )

            self.assertEqual(answer, "I found notes.txt.")
            self.assertEqual(messages[-2]["role"], "tool")
            self.assertEqual(messages[-2]["tool_name"], "list_files")
            self.assertIn("notes.txt", messages[-2]["content"])
            ask_ollama.assert_called_once()

    @patch(
        "conversation.ask_ollama",
        side_effect=[
            {"role": "assistant", "content": "Hello there", "tool_calls": []},
            {"role": "assistant", "content": "First reply", "tool_calls": []},
            {"role": "assistant", "content": "Second reply", "tool_calls": []},
        ],
    )
    @patch("builtins.input", side_effect=["First", "Second", "/quit"])
    def test_chat_keeps_prior_turns_as_context(self, input_mock, ask_ollama):
        with tempfile.TemporaryDirectory() as folder:
            with patch("sys.stdout", io.StringIO()):
                run_chat("http://localhost:11434", "llama3.2:latest", Path(folder))

        second_request_messages = ask_ollama.call_args_list[1].args[0][1:4]
        self.assertEqual(
            second_request_messages[-3:],
            [
                {"role": "user", "content": "First"},
                {"role": "assistant", "content": "Hello there", "tool_calls": []},
                {"role": "user", "content": "Second"},
            ],
        )

    @patch(
        "conversation.ask_ollama",
        side_effect=[
            RuntimeError("temporary failure"),
            {"role": "assistant", "content": "Recovered", "tool_calls": []},
        ],
    )
    @patch("builtins.input", side_effect=["Fails", "Works", "/quit"])
    def test_failed_turn_is_removed_before_next_request(self, input_mock, ask_ollama):
        with tempfile.TemporaryDirectory() as folder:
            with patch("sys.stdout", io.StringIO()):
                with patch("sys.stderr", io.StringIO()):
                    run_chat("http://localhost:11434", "llama3.2:latest", Path(folder))

        next_request_messages = ask_ollama.call_args_list[1].args[0]
        self.assertEqual(
            next_request_messages[1:],
            [
                {"role": "user", "content": "Works"},
                {"role": "assistant", "content": "Recovered", "tool_calls": []},
            ],
        )


class MainTests(unittest.TestCase):
    @patch("main.run_chat")
    @patch("main.select_workspace", return_value=Path("workspace"))
    @patch("main.load_environment")
    def test_loads_configuration_before_startup(
        self,
        load_environment,
        select_workspace,
        run_chat,
    ):
        with patch.dict("main.os.environ", {}, clear=True):
            main.main()
        load_environment.assert_called_once_with()
        run_chat.assert_called_once_with(
            "http://localhost:11434",
            "llama3.2:latest",
            Path("workspace"),
        )


class ConfigTests(unittest.TestCase):
    @patch("config.load_dotenv")
    def test_loads_env_file_from_agent_directory(self, load_dotenv):
        config.load_environment()

        load_dotenv.assert_called_once_with(
            dotenv_path=Path(config.__file__).resolve().with_name(".env"),
            override=False,
        )


if __name__ == "__main__":
    unittest.main()
