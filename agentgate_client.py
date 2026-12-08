import base64
import json
import os
import time
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

from config import (
    AGENTGATE_APPROVAL_POLL_SECONDS,
    AGENTGATE_APPROVAL_TIMEOUT_SECONDS,
    AGENTGATE_REQUEST_TIMEOUT_SECONDS,
    DEFAULT_AGENTGATE_BASE_URL,
    DEFAULT_AGENTGATE_DASHBOARD_URL,
    DEFAULT_AGENTGATE_SCOPE,
    TOKEN_REFRESH_BUFFER_SECONDS,
)


class AgentGateError(Exception):
    pass


class AgentGateHTTPError(AgentGateError):
    def __init__(self, status_code, message):
        super().__init__(message)
        self.status_code = status_code


class AgentGateClient:
    def __init__(
        self,
        base_url,
        client_id,
        client_secret,
        scope=DEFAULT_AGENTGATE_SCOPE,
        agent_id=None,
        dashboard_url=DEFAULT_AGENTGATE_DASHBOARD_URL,
    ):
        self.base_url = base_url.rstrip("/")
        self.client_id = client_id
        self.client_secret = client_secret
        self.scope = scope
        self.agent_id = agent_id
        self.dashboard_url = dashboard_url.rstrip("/")
        self._access_token = None
        self._token_expires_at = 0

    @classmethod
    def from_env(cls):
        return cls(
            base_url=os.environ.get(
                "AGENTGATE_BASE_URL",
                DEFAULT_AGENTGATE_BASE_URL,
            ),
            client_id=os.environ.get("AGENTGATE_CLIENT_ID"),
            client_secret=os.environ.get("AGENTGATE_CLIENT_SECRET"),
            agent_id=os.environ.get("AGENTGATE_AGENT_ID"),
            dashboard_url=os.environ.get(
                "AGENTGATE_DASHBOARD_URL",
                DEFAULT_AGENTGATE_DASHBOARD_URL,
            ),
        )

    @property
    def is_configured(self):
        return bool(self.client_id and self.client_secret)

    @property
    def is_approval_configured(self):
        return self.is_configured and bool(self.agent_id)

    def _request_json(self, request):
        try:
            with urlopen(
                request,
                timeout=AGENTGATE_REQUEST_TIMEOUT_SECONDS,
            ) as response:
                result = json.load(response)
        except HTTPError as error:
            body = error.read().decode("utf-8", errors="replace")
            raise AgentGateHTTPError(
                error.code,
                f"AgentGate returned HTTP {error.code}: {body}",
            ) from error
        except URLError as error:
            raise AgentGateError(
                f"Could not connect to AgentGate at {self.base_url}: {error.reason}"
            ) from error
        except TimeoutError as error:
            raise AgentGateError("The AgentGate request timed out.") from error
        except (json.JSONDecodeError, UnicodeDecodeError) as error:
            raise AgentGateError("AgentGate returned invalid JSON.") from error

        if not isinstance(result, dict):
            raise AgentGateError("AgentGate returned an invalid JSON response.")
        return result

    def get_access_token(self):
        if not self.is_configured:
            raise AgentGateError(
                "AgentGate credentials are not configured. Set "
                "AGENTGATE_CLIENT_ID and AGENTGATE_CLIENT_SECRET."
            )
        if self._access_token and time.monotonic() < self._token_expires_at:
            return self._access_token

        credentials = f"{self.client_id}:{self.client_secret}".encode("utf-8")
        basic_token = base64.b64encode(credentials).decode("ascii")
        request = Request(
            url=f"{self.base_url}/oauth2/token",
            data=urlencode(
                {
                    "grant_type": "client_credentials",
                    "scope": self.scope,
                }
            ).encode("ascii"),
            headers={
                "Authorization": f"Basic {basic_token}",
                "Content-Type": "application/x-www-form-urlencoded",
                "Accept": "application/json",
            },
            method="POST",
        )
        result = self._request_json(request)

        access_token = result.get("access_token")
        token_type = result.get("token_type")
        expires_in = result.get("expires_in")
        if not isinstance(access_token, str) or not access_token:
            raise AgentGateError("AgentGate token response did not contain an access token.")
        if not isinstance(token_type, str) or token_type.lower() != "bearer":
            raise AgentGateError("AgentGate returned an unsupported token type.")
        if (
            isinstance(expires_in, bool)
            or not isinstance(expires_in, (int, float))
            or expires_in <= 0
        ):
            raise AgentGateError("AgentGate returned an invalid token lifetime.")

        self._access_token = access_token
        self._token_expires_at = time.monotonic() + max(
            0,
            expires_in - TOKEN_REFRESH_BUFFER_SECONDS,
        )
        return access_token

    def _authorized_json(self, path, method="GET", body=None):
        for attempt in range(2):
            token = self.get_access_token()
            data = None if body is None else json.dumps(body).encode("utf-8")
            headers = {
                "Authorization": f"Bearer {token}",
                "Accept": "application/json",
            }
            if data is not None:
                headers["Content-Type"] = "application/json"
            request = Request(
                url=f"{self.base_url}{path}",
                data=data,
                headers=headers,
                method=method,
            )
            try:
                return self._request_json(request)
            except AgentGateHTTPError as error:
                if error.status_code != 401 or attempt == 1:
                    raise
                self._access_token = None
                self._token_expires_at = 0
        raise AgentGateError("Could not authenticate with AgentGate.")

    def call_demo_tool(self):
        result = self._authorized_json("/api/tools/demo")
        return json.dumps(result, ensure_ascii=False)

    def create_approval(self, action, resource_id, description):
        if not self.agent_id:
            raise AgentGateError(
                "AgentGate agent ID is not configured. Set AGENTGATE_AGENT_ID."
            )
        result = self._authorized_json(
            "/api/approvals",
            method="POST",
            body={
                "agentId": self.agent_id,
                "action": action,
                "resourceId": resource_id,
                "description": description,
            },
        )
        self._validate_approval(
            result,
            result.get("id"),
            action,
            resource_id,
            description,
        )
        return result

    def get_approval(self, approval_id, action, resource_id, description):
        result = self._authorized_json(
            f"/api/approvals/{quote(approval_id, safe='')}"
        )
        self._validate_approval(
            result,
            approval_id,
            action,
            resource_id,
            description,
        )
        return result

    def _validate_approval(self, approval, approval_id, action, resource_id, description):
        if not isinstance(approval_id, str) or not approval_id:
            raise AgentGateError("AgentGate returned an invalid approval ID.")
        expected = {
            "id": approval_id,
            "agentId": self.agent_id,
            "action": action,
            "resourceId": resource_id,
            "description": description,
        }
        for field, value in expected.items():
            if approval.get(field) != value:
                raise AgentGateError(
                    f"AgentGate approval response did not match the requested {field}."
                )
        if approval.get("status") not in {"PENDING", "APPROVED", "REJECTED"}:
            raise AgentGateError("AgentGate returned an unknown approval status.")

    def wait_for_approval(self, approval):
        approval_id = approval["id"]
        action = approval["action"]
        resource_id = approval["resourceId"]
        description = approval["description"]
        status = approval["status"]
        if status == "PENDING":
            print(f"\nAgentGate approval pending: {approval_id}")
            print(f"Open the AgentGate dashboard and decide it: {self.dashboard_url}")
            print("The dashboard's Approvals tab lists pending requests.")
            print(
                f"Waiting up to {AGENTGATE_APPROVAL_TIMEOUT_SECONDS}s "
                f"(polling every {AGENTGATE_APPROVAL_POLL_SECONDS}s). "
                "Press Ctrl+C to stop waiting."
            )

        deadline = time.monotonic() + AGENTGATE_APPROVAL_TIMEOUT_SECONDS
        while status == "PENDING":
            if time.monotonic() >= deadline:
                print("\nTimed out waiting for the approval; it remains pending.")
                return "CANCELLED"
            try:
                approval = self.get_approval(
                    approval_id,
                    action,
                    resource_id,
                    description,
                )
                status = approval["status"]
                if status == "PENDING":
                    time.sleep(AGENTGATE_APPROVAL_POLL_SECONDS)
            except KeyboardInterrupt:
                print("\nStopped waiting; the approval request remains pending.")
                return "CANCELLED"

        if status == "APPROVED":
            print(f"AgentGate approval granted by {approval.get('decidedBy')}.")
        elif status == "REJECTED":
            print("AgentGate approval was rejected.")
        return status
