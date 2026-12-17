import pytest
from api.eulermaker import EulerMakerApiError
from core import license as license_module


class FakeApi:
    def __init__(self, jobs=None, artifacts=None, error=None, artifact_instances=None):
        self.public_gateway = "https://gw"
        self._jobs = jobs or {}
        self._artifacts = artifacts or {}
        self._error = error
        self._artifact_instances = artifact_instances or {}
        self.job_calls = []

    def list_build_jobs(self, project, build_id):
        if self._error:
            raise self._error
        self.job_calls.append((project, build_id))
        return self._jobs.get(build_id, [])

    def list_job_artifacts(self, project, job):
        return self._artifacts.get(job, [])

    def get_artifact_instance(self, project):
        return self._artifact_instances.get(project)


def _job(name):
    return {"metadata": {"name": name}}


def _artifact(filename, artifact_id):
    return {"fileName": filename, "id": artifact_id}


@pytest.fixture
def checker(monkeypatch):
    monkeypatch.setattr(license_module.time, "sleep", lambda seconds: None)
    monkeypatch.setattr(license_module, "load_build_ids", lambda: ["b1", "b2"])
    # 每个 Build 属于自己分组（everything / epol / factory）的工程
    monkeypatch.setattr(
        license_module,
        "load_build_projects",
        lambda: {"b1": "proj-1", "b2": "proj-2"},
    )
    return license_module.CheckLicense(arch="x86_64", target_branch="master")


class TestCollectRpmUrls:
    def test_collects_dedup_rpm_content_urls(self, checker, monkeypatch):
        api = FakeApi(
            jobs={"b1": [_job("job-1")], "b2": [_job("job-2")]},
            artifacts={
                "job-1": [
                    _artifact("foo-1.0-1.x86_64.rpm", "a1"),
                    _artifact("foo-1.0-1.src.rpm", "a2"),
                    _artifact("README.md", "a3"),
                    _artifact("no-id.rpm", None),
                ],
                "job-2": [_artifact("bar-2.0-1.x86_64.rpm", "a4")],
            },
        )
        monkeypatch.setattr(license_module, "EulermakerApi", lambda: api)

        assert checker._collect_rpm_urls() == [
            "https://gw/artifacts/v1/projects/proj-1/jobs/job-1/artifacts/a1/content",
            "https://gw/artifacts/v1/projects/proj-1/jobs/job-1/artifacts/a2/content",
            "https://gw/artifacts/v1/projects/proj-2/jobs/job-2/artifacts/a4/content",
        ]
        assert api.job_calls == [("proj-1", "b1"), ("proj-2", "b2")]

    def test_no_build_ids_returns_empty(self, checker, monkeypatch):
        monkeypatch.setattr(license_module, "load_build_ids", lambda: [])
        monkeypatch.setattr(license_module, "EulermakerApi", lambda: FakeApi())
        assert checker._collect_rpm_urls() == []

    def test_gateway_error_propagates(self, checker, monkeypatch):
        api = FakeApi(error=EulerMakerApiError("boom", status_code=503))
        monkeypatch.setattr(license_module, "EulermakerApi", lambda: api)
        with pytest.raises(EulerMakerApiError):
            checker._collect_rpm_urls()

    def test_transient_gateway_error_is_retried(self, checker, monkeypatch):
        class FlakyApi(FakeApi):
            def __init__(self):
                super().__init__(
                    jobs={"b1": [_job("job-1")], "b2": []},
                    artifacts={
                        "job-1": [_artifact("foo-1.0-1.x86_64.rpm", "a1")]
                    },
                )
                self.attempts = 0

            def list_build_jobs(self, project, build_id):
                self.attempts += 1
                if self.attempts < 3:
                    raise EulerMakerApiError("boom", status_code=503)
                return super().list_build_jobs(project, build_id)

        api = FlakyApi()
        monkeypatch.setattr(license_module, "EulermakerApi", lambda: api)
        assert checker._collect_rpm_urls() == [
            "https://gw/artifacts/v1/projects/proj-1/jobs/job-1/artifacts/a1/content"
        ]
        assert api.attempts == 3

    def test_missing_build_project_is_fatal(self, checker, monkeypatch):
        """build_id 没有落盘工程时不能回退到单一工程，必须 fail-closed。"""
        monkeypatch.setattr(license_module, "load_build_projects", lambda: {})
        monkeypatch.setattr(license_module, "EulermakerApi", lambda: FakeApi())
        with pytest.raises(RuntimeError, match="No EulerMaker project recorded"):
            checker._collect_rpm_urls()

    def test_job_without_name_is_skipped(self, checker, monkeypatch):
        api = FakeApi(
            jobs={"b1": [{"metadata": {}}], "b2": []},
            artifacts={},
        )
        monkeypatch.setattr(license_module, "EulermakerApi", lambda: api)
        assert checker._collect_rpm_urls() == []

    def test_collects_urls_with_project_artifact_instance(self, checker, monkeypatch):
        api = FakeApi(
            jobs={"b1": [_job("job-1")], "b2": []},
            artifacts={"job-1": [_artifact("foo-1.0-1.x86_64.rpm", "a1")]},
            artifact_instances={"proj-1": "art-02"},
        )
        monkeypatch.setattr(license_module, "EulermakerApi", lambda: api)
        assert checker._collect_rpm_urls() == [
            "https://gw/art-02/artifacts/v1/projects/proj-1/jobs/job-1"
            "/artifacts/a1/content"
        ]

    def test_job_artifact_instance_overrides_project(self, checker, monkeypatch):
        job = {
            "metadata": {
                "name": "job-1",
                "annotations": {"ebs.io/artifacts": "art-09"},
            }
        }
        api = FakeApi(
            jobs={"b1": [job], "b2": []},
            artifacts={"job-1": [_artifact("foo-1.0-1.x86_64.rpm", "a1")]},
            artifact_instances={"proj-1": "art-02"},
        )
        monkeypatch.setattr(license_module, "EulermakerApi", lambda: api)
        assert checker._collect_rpm_urls() == [
            "https://gw/art-09/artifacts/v1/projects/proj-1/jobs/job-1"
            "/artifacts/a1/content"
        ]


class _FakeResponse:
    def __init__(self, payload, status_code=200, text=""):
        self._payload = payload
        self.status_code = status_code
        self.text = text

    def json(self):
        return self._payload


class TestLicenseSbomResult:
    @staticmethod
    def _patch_post(monkeypatch, payload):
        monkeypatch.setattr(license_module.time, "sleep", lambda seconds: None)
        monkeypatch.setattr(
            license_module.requests,
            "post",
            lambda *args, **kwargs: _FakeResponse(payload),
        )

    def test_success(self, checker, monkeypatch):
        self._patch_post(monkeypatch, {"result": "SUCCESS"})
        assert checker._license_sbom(["u1"]) == "success"

    def test_failed(self, checker, monkeypatch):
        self._patch_post(
            monkeypatch,
            {"result": "FAILED", "packageLicenseList": [{"result": "NOT_ALLOW"}]},
        )
        assert checker._license_sbom(["u1"]) == "failed"

    def test_unknown_result_is_error(self, checker, monkeypatch):
        self._patch_post(monkeypatch, {"result": "UNKNOWN"})
        assert checker._license_sbom(["u1"]) == "error"

    def test_missing_result_is_error(self, checker, monkeypatch):
        self._patch_post(monkeypatch, {})
        assert checker._license_sbom(["u1"]) == "error"

    def test_request_body_is_json_url_list(self, checker, monkeypatch):
        captured = {}

        def fake_post(url, **kwargs):
            captured.update(kwargs)
            return _FakeResponse({"result": "SUCCESS"})

        monkeypatch.setattr(license_module.time, "sleep", lambda seconds: None)
        monkeypatch.setattr(license_module.requests, "post", fake_post)
        assert checker._license_sbom(["u1", "u2"]) == "success"
        assert captured["json"] == {"urls": ["u1", "u2"]}