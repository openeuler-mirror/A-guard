import pytest
from api import eulermaker as eulermaker_module
from api.eulermaker import (
    _REQUIRED_OPERATIONS,
    EulermakerApi,
    EulerMakerApiError,
    call_with_retry,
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
    @pytest.fixture(autouse=True)
    def _no_sleep(self, monkeypatch):
        monkeypatch.setattr(eulermaker_module.time, "sleep", lambda seconds: None)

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

    def test_429_is_retried_without_confirmation(self):
        api = _api()
        calls = []
        posts = 0

        def fake_request(method, path, **kwargs):
            nonlocal posts
            calls.append(method)
            if method == "post":
                posts += 1
                if posts == 1:
                    raise EulerMakerApiError(
                        "rate limited", status_code=429, path=path
                    )
                return {"metadata": {"name": "b1"}}
            raise AssertionError("unexpected confirm GET")

        api._request = fake_request
        result = api.create_build("p", {"metadata": {"name": "b1"}, "spec": {}})
        assert result["metadata"]["name"] == "b1"
        assert calls == ["post", "post"]

    def test_409_is_confirmed_then_retried(self):
        api = _api()
        calls = []
        posts = 0

        def fake_request(method, path, **kwargs):
            nonlocal posts
            calls.append(method)
            if method == "post":
                posts += 1
                if posts == 1:
                    raise EulerMakerApiError("conflict", status_code=409, path=path)
                return {"metadata": {"name": "b1"}}
            return None

        api._request = fake_request
        result = api.create_build("p", {"metadata": {"name": "b1"}, "spec": {}})
        assert result["metadata"]["name"] == "b1"
        assert calls == ["post", "get", "post"]

    def test_retry_post_failure_keeps_retrying(self):
        api = _api()
        posts = []
        gets = 0

        def fake_request(method, path, **kwargs):
            nonlocal gets
            if method == "post":
                posts.append(kwargs.get("json_body"))
                if len(posts) < 3:
                    raise EulerMakerApiError("boom", status_code=503, path=path)
                return {"metadata": {"name": "b1"}}
            gets += 1
            return None

        api._request = fake_request
        result = api.create_build("p", {"metadata": {"name": "b1"}, "spec": {}})
        assert result["metadata"]["name"] == "b1"
        assert len(posts) == 3
        assert gets == 2

    def test_non_retryable_4xx_is_not_retried(self):
        api = _api()
        calls = []

        def fake_request(method, path, **kwargs):
            calls.append(method)
            raise EulerMakerApiError("forbidden", status_code=403, path=path)

        api._request = fake_request
        with pytest.raises(EulerMakerApiError, match="forbidden"):
            api.create_build("p", {"metadata": {"name": "b1"}, "spec": {}})
        assert calls == ["post"]

    def test_exhausted_attempts_confirm_before_raising(self):
        api = _api()
        calls = []

        def fake_request(method, path, **kwargs):
            calls.append(method)
            if method == "post":
                raise EulerMakerApiError("boom", status_code=503, path=path)
            return None

        api._request = fake_request
        with pytest.raises(EulerMakerApiError, match="boom"):
            api.create_build("p", {"metadata": {"name": "b1"}, "spec": {}})
        assert calls.count("post") == eulermaker_module._CREATE_BUILD_ATTEMPTS
        assert calls.count("get") == eulermaker_module._CREATE_BUILD_ATTEMPTS


class TestCallWithRetry:
    def test_retries_transient_error(self, monkeypatch):
        monkeypatch.setattr(eulermaker_module.time, "sleep", lambda seconds: None)
        calls = []

        def query():
            calls.append(1)
            if len(calls) < 3:
                raise EulerMakerApiError("boom", status_code=503)
            return "ok"

        assert call_with_retry(query, "query") == "ok"
        assert len(calls) == 3

    def test_does_not_retry_non_transient_error(self, monkeypatch):
        monkeypatch.setattr(eulermaker_module.time, "sleep", lambda seconds: None)
        calls = []

        def query():
            calls.append(1)
            raise EulerMakerApiError("forbidden", status_code=403)

        with pytest.raises(EulerMakerApiError, match="forbidden"):
            call_with_retry(query, "query")
        assert len(calls) == 1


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


class TestArtifactInstance:
    def test_project_annotation_is_parsed_and_cached(self):
        api = _api()
        calls = []

        def fake_request(method, path, **kwargs):
            calls.append((method, path, kwargs))
            return {
                "metadata": {
                    "annotations": {"ebs.io/artifacts": "art-02"},
                }
            }

        api._request = fake_request
        assert api.get_artifact_instance("proj") == "art-02"
        assert api.get_artifact_instance("proj") == "art-02"
        assert calls == [
            (
                "get",
                "/apis/ebs/v1/projects/proj",
                {"auth": False, "allow_404": True},
            )
        ]

    def test_missing_or_default_annotation_returns_none(self):
        for annotations in ({}, {"ebs.io/artifacts": "default"}):
            api = _api()
            api._request = lambda method, path, **kwargs: {
                "metadata": {"annotations": annotations}
            }
            assert api.get_artifact_instance("proj") is None

    def test_list_job_artifacts_uses_instance_prefix(self):
        api = _api()
        paths = []

        def fake_request(method, path, **kwargs):
            paths.append(path)
            if path == "/apis/ebs/v1/projects/proj":
                return {"metadata": {"annotations": {"ebs.io/artifacts": "art-02"}}}
            return {"items": [{"id": "a1", "fileName": "x.rpm"}]}

        api._request = fake_request
        items = api.list_job_artifacts("proj", "job-a")
        assert items == [{"id": "a1", "fileName": "x.rpm"}]
        assert paths == [
            "/apis/ebs/v1/projects/proj",
            "/art-02/artifacts/v1/projects/proj/jobs/job-a/artifacts",
        ]

    def test_list_job_artifacts_without_instance_keeps_default_path(self):
        api = _api()
        paths = []

        def fake_request(method, path, **kwargs):
            paths.append(path)
            if path == "/apis/ebs/v1/projects/proj":
                return {"metadata": {"annotations": {}}}
            return {"items": []}

        api._request = fake_request
        assert api.list_job_artifacts("proj", "job-a") == []
        assert paths[-1] == "/artifacts/v1/projects/proj/jobs/job-a/artifacts"

    def test_download_artifact_uses_instance_prefix(self):
        api = _api()

        def fake_request(method, path, **kwargs):
            return {"metadata": {"annotations": {"ebs.io/artifacts": "art-02"}}}

        api._request = fake_request
        seen = {}

        def fake_download(url, dest_path, retries=3):
            seen.update(url=url, dest_path=dest_path)
            return dest_path

        api.download_url = fake_download
        dest = api.download_artifact("proj", "job-a", "art_1", "/tmp/x.rpm")
        assert dest == "/tmp/x.rpm"
        assert seen == {
            "url": (
                "http://gw/art-02/artifacts/v1/projects/proj/jobs/job-a"
                "/artifacts/art_1/content"
            ),
            "dest_path": "/tmp/x.rpm",
        }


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