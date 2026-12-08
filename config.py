from pathlib import Path

from dotenv import load_dotenv


DEFAULT_BASE_URL = "http://localhost:11434"
DEFAULT_MODEL = "llama3.2:latest"
DEFAULT_REQUEST_TIMEOUT_SECONDS = 120
DEFAULT_AGENTGATE_BASE_URL = "http://localhost:9000"
DEFAULT_AGENTGATE_DASHBOARD_URL = "http://localhost:5173"
DEFAULT_AGENTGATE_SCOPE = "tools.read"
AGENTGATE_REQUEST_TIMEOUT_SECONDS = 10
AGENTGATE_APPROVAL_POLL_SECONDS = 2
AGENTGATE_APPROVAL_TIMEOUT_SECONDS = 300
TOKEN_REFRESH_BUFFER_SECONDS = 30
MAX_TOOL_ROUNDS_PER_TURN = 8
MAX_FILE_BYTES = 256 * 1024
MAX_LISTING_ENTRIES = 500


def load_environment():
    load_dotenv(
        dotenv_path=Path(__file__).resolve().with_name(".env"),
        override=False,
    )
