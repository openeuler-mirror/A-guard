import pytest
from api.eulermaker import (
    _REQUIRED_OPERATIONS,
    EulermakerApi,
    EulerMakerApiError,
)


def _api():
    api = EulermakerApi(gateway="http://gw", verify=False)
    api.client_id = "client"
    api.client_secret = "secret"
    return api


class TestEnsureToken:
    def test_machine_token_is_used_and_cached(self):
        api = _api()
        calls = []

        def fake_request(method, path, **kwargs):
            calls.append(path)
            if path == "/auth/machine-token":
                return {"accessToken": "machine-token", "expiresIn": 300}
            raise AssertionError(path)

        api._request = fake_request
        assert api._ensure_token() == "machine-token"
        assert api._ensure_token() == "machine-token"
        assert calls == ["/auth/machine-token"]

    def test_machine_token_uses_basic_auth(self):
        api = _api()
        seen = {}

        def fake_request(method, path, **kwargs):
            seen.update(kwargs)
            return {"accessToken": "machine-token", "expiresIn": 300}

        api._request = fake_request
        assert api._ensure_token() == "machine-token"
        assert seen["json_body"] == {}
        assert seen["basic"]

    def test_static_token_needs_no_request(self):
        api = _api()
        api.client_id = ""
        api.client_secret = ""
        api._static_token = "static-token"

        def fake_request(method, path, **kwargs):
            raise AssertionError(f"unexpected request: {path}")

        api._request = fake_request
        assert api._ensure_token() == "static-token"

    def test_no_credential_raises(self):
        api = _api()
        api.client_id = ""
        api.client_secret = ""
        api._request = lambda method, path, **kwargs: {}
        with pytest.raises(EulerMakerApiError, match="No usable EulerMaker credential"):
            api._ensure_token()

    def test_password_login_is_not_used(self):
        api = _api()
        api.username = "ci-user"
        api.password = "ci-pass"
        paths = []

        def fake_request(method, path, **kwargs):
            paths.append(path)
            return {"accessToken": "machine-token", "expiresIn": 300}

        api._request = fake_request
        assert api._ensure_token() == "machine-token"
        assert paths == ["/auth/machine-token"]


class TestCreateBuildIdempotency:
    def test_5xx_with_existing_build_is_reused(self):
        api = _api()
        calls = []

        def fake_request(method, path, **kwargs):
            calls.append(method)
            if method == "post":
                raise EulerMakerApiError("boom", status_code=503, path=path)
            return {"metadata": {"name": "b1"}}

        api._request = fake_request
        result = api.create_build("p", {"metadata": {"name": "b1"}, "spec": {}})
        assert result["metadata"]["name"] == "b1"
        assert calls == ["post", "get"]

    def test_5xx_with_absent_build_is_retried(self):
        api = _api()
        posts = []

        def fake_request(method, path, **kwargs):
            if method == "post":
                posts.append(kwargs.get("json_body"))
                if len(posts) == 1:
                    raise EulerMakerApiError("boom", status_code=502, path=path)
                return {"metadata": {"name": "b1"}}
            return None

        api._request = fake_request
        result = api.create_build("p", {"metadata": {"name": "b1"}, "spec": {}})
        assert result["metadata"]["name"] == "b1"
        assert len(posts) == 2
        assert posts[0] == posts[1]


class TestPublicReadsAreAnonymous:
    def test_reads_do_not_send_authorization(self):
        api = _api()
        calls = []

        def fake_request(method, path, **kwargs):
            calls.append(kwargs)
            return {}

        api._request = fake_request
        api.get_build("p", "b")
        api.get_build_or_none("p", "b")
        api.get_build_info_or_none("p", "b")
        api.list_jobs("p")
        assert calls
        assert all(call.get("auth") is False for call in calls)

    def test_writes_keep_bearer_auth(self):
        api = _api()
        calls = []

        def fake_request(method, path, **kwargs):
            calls.append(kwargs)
            return {}

        api._request = fake_request
        api.create_build("p", {"metadata": {"name": "b"}})
        api.abort_build("p", "b")
        assert [call.get("auth", True) for call in calls] == [True, True]


def _openapi_paths():
    return {
        f"/op-{index}": {"get": {"operationId": op_id}}
        for index, op_id in enumerate(_REQUIRED_OPERATIONS)
    }


class TestPreflight:
    def test_passes_when_all_operations_present(self):
        api = _api()
        calls = []

        def fake_request(method, path, **kwargs):
            calls.append(path)
            if path == "/healthz":
                return "ok"
            if path == "/openapi.json":
                return {"paths": _openapi_paths()}
            if path == "/auth/machine-token":
                return {"accessToken": "machine-token", "expiresIn": 300}
            raise AssertionError(path)

        api._request = fake_request
        assert api.preflight() is True
        # preflight 必须真实换取一次机器 Token，而不是只看 operationId
        assert "/auth/machine-token" in calls

    def test_login_operation_is_not_required(self):
        assert "login" not in _REQUIRED_OPERATIONS
        assert "oauthProviders" not in _REQUIRED_OPERATIONS
        assert "obtainMachineToken" in _REQUIRED_OPERATIONS

    def test_fails_on_missing_operation(self):
        api = _api()
        api._request = lambda method, path, **kwargs: (
            "ok" if path == "/healthz" else {"paths": {}}
        )
        with pytest.raises(EulerMakerApiError, match="missing required operations"):
            api.preflight()

    def test_fails_without_machine_credential(self):
        api = _api()
        api.client_id = ""
        api.client_secret = ""
        api._request = lambda method, path, **kwargs: (
            "ok" if path == "/healthz" else {"paths": _openapi_paths()}
        )
        with pytest.raises(EulerMakerApiError, match="No usable EulerMaker credential"):
            api.preflight()