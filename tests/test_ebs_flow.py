import pytest
from api import eulermaker as eulermaker_module
from api.eulermaker import EulerMakerApiError
from core import ebs_project
from core.build import EbsBuildVerify


class FakeEbs:
    def __init__(self):
        self.builds = []

    def create_build(self, project, payload):
        self.builds.append((project, payload))
        return payload

    def list_build_jobs(self, project, build_id):
        return []


class FakePull:
    def __init__(self, relations=None):
        self.relations = relations or {"be_link_pr": []}

    def relation_verify(self, pr_number, repo):
        return self.relations


class FakeApi:
    def _get(self, url, **kwargs):
        return "ok"


def make_verifier(ebs=None, relations=None):
    verifier = object.__new__(EbsBuildVerify)
    verifier.target_branch = "openEuler-24.03-LTS"
    verifier.arch = "x86_64"
    verifier.variant = None
    verifier.platform = "atomgit"
    verifier.origin_package = "kernel"
    verifier.pr_num = "123"
    verifier.ebs = ebs or FakeEbs()
    verifier.pull = FakePull(relations)
    verifier.api = FakeApi()
    return verifier


BRANCH_CONFIG = """
branches:
  openEuler-24.03-LTS:
    package_lists:
      epol: epol/pckg-mgmt.yaml
      factory: factory/pckg-mgmt.yaml
    groups:
      everything:
        project: shared-project
        repos:
          - https://repo/everything/
      epol:
        project: shared-epol
        repos:
          - https://repo/everything/
          - https://repo/epol/
      factory:
        project: shared-factory
        repos:
          - https://repo/everything/
          - https://repo/epol/
          - https://repo/factory/
"""

PACKAGE_LISTS = {
    "epol/pckg-mgmt.yaml": {"epol-pkg"},
    "factory/pckg-mgmt.yaml": {"factory-pkg"},
}


@pytest.fixture(autouse=True)
def shared_project(monkeypatch, tmp_path):
    # 本组单测固定使用临时配置（分支 -> 分组 -> 工程），避免仓库内真实配置影响断言
    mapping = tmp_path / "eulermaker_projects.yaml"
    mapping.write_text(BRANCH_CONFIG, encoding="utf-8")
    monkeypatch.setattr(ebs_project, "_PROJECT_MAP_FILE", mapping)
    ebs_project._PACKAGE_LIST_CACHE.clear()

    def _fake_package_list(path, ref):
        names = PACKAGE_LISTS[path]
        return names, {ebs_project._normalize_name(name) for name in names}

    monkeypatch.setattr(ebs_project, "_fetch_package_list", _fake_package_list)
    yield
    ebs_project._PACKAGE_LIST_CACHE.clear()


class TestProject:
    def test_project_per_package_group(self):
        branch = make_verifier().target_branch
        assert ebs_project.resolve_project(branch, "kernel") == "shared-project"
        assert ebs_project.resolve_project(branch, "epol-pkg") == "shared-epol"
        assert ebs_project.resolve_project(branch, "factory-pkg") == "shared-factory"

    def test_unmapped_branch_raises(self, monkeypatch, tmp_path):
        empty_mapping = tmp_path / "empty.yaml"
        empty_mapping.write_text("branches: {}\n", encoding="utf-8")
        monkeypatch.setattr(ebs_project, "_PROJECT_MAP_FILE", empty_mapping)
        with pytest.raises(RuntimeError, match="not configured for branch"):
            ebs_project.resolve_project(
                make_verifier().target_branch, "kernel"
            )

    def test_project_of_unknown_build_raises(self):
        with pytest.raises(RuntimeError, match="No EulerMaker project recorded"):
            make_verifier()._project_of("b-unknown")


class TestTriggerBuilds:
    def test_single_build_payload_uses_git_ref(self):
        verifier = make_verifier()
        build_ids = verifier.trigger_builds(
            [{"package": "kernel", "ref": "refs/merge-requests/123/head"}]
        )

        assert len(build_ids) == 1
        project, payload = verifier.ebs.builds[0]
        assert project == "shared-project"
        assert build_ids == [payload["metadata"]["name"]]
        assert payload["metadata"]["namespace"] == "shared-project"
        assert payload["metadata"]["labels"] == {
            "ebs.io/target-arch": "x86_64",
            "ebs.io/build-type": "single",
        }
        assert payload["metadata"]["annotations"] == {
            "ebs.io/git-ref": "refs/merge-requests/123/head"
        }
        assert payload["spec"] == {
            "arch": "x86_64",
            "buildType": "single",
            "packages": ["kernel"],
        }

    def test_each_package_uses_its_group_project(self):
        verifier = make_verifier()
        build_ids = verifier.trigger_builds(
            [
                {"package": "kernel", "ref": "pr-ref"},
                {"package": "epol-pkg", "ref": "pr-ref"},
                {"package": "factory-pkg", "ref": "pr-ref"},
            ]
        )

        assert [project for project, _ in verifier.ebs.builds] == [
            "shared-project",
            "shared-epol",
            "shared-factory",
        ]
        assert [
            payload["metadata"]["namespace"] for _, payload in verifier.ebs.builds
        ] == ["shared-project", "shared-epol", "shared-factory"]
        assert verifier._build_projects == dict(
            zip(build_ids, ["shared-project", "shared-epol", "shared-factory"])
        )

    def test_missing_ref_defaults_to_branch_ref(self):
        verifier = make_verifier()
        verifier.trigger_builds([{"package": "glibc"}])
        payload = verifier.ebs.builds[0][1]
        assert payload["metadata"]["annotations"]["ebs.io/git-ref"] == (
            "refs/heads/openEuler-24.03-LTS"
        )

    def test_empty_specs_raise(self):
        with pytest.raises(RuntimeError, match="empty build spec list"):
            make_verifier().trigger_builds([])


class TestBuildSpecs:
    def test_target_specs_use_origin_and_pr_ref(self):
        verifier = make_verifier()
        assert verifier._target_build_specs() == [
            {"package": "kernel", "ref": "refs/merge-requests/123/head"}
        ]

    def test_relation_specs_use_relation_pr_ref(self):
        verifier = make_verifier(
            relations={
                "be_link_pr": [
                    {"package": "glibc", "pull": "7"},
                    {"package": "missing", "pull": "8"},
                ]
            }
        )
        verifier._check_warehouse_exists = lambda package: package != "missing"
        specs = verifier._relation_build_specs("123", "kernel")
        assert specs == [
            {"package": "glibc", "ref": "refs/merge-requests/7/head"}
        ]

    def test_depend_specs_use_branch_ref(self):
        verifier = make_verifier()
        verifier._check_warehouse_exists = lambda package: True
        specs = verifier._depend_build_specs(["glibc", "zlib"])
        assert specs == [
            {"package": "glibc", "ref": "refs/heads/openEuler-24.03-LTS"},
            {"package": "zlib", "ref": "refs/heads/openEuler-24.03-LTS"},
        ]

    def test_depend_specs_use_repository_name(self):
        """依赖分析给的是 rpm 包名，Build 必须使用仓库名。"""
        verifier = make_verifier()
        checked = []

        def exists(package):
            checked.append(package)
            return True

        verifier._check_warehouse_exists = exists
        specs = verifier._depend_build_specs(["python3-requests"])
        assert checked == ["python-requests"]
        assert specs == [
            {"package": "python-requests", "ref": "refs/heads/openEuler-24.03-LTS"}
        ]

    def test_merge_specs_keeps_first_ref(self):
        merged = EbsBuildVerify._merge_specs(
            [{"package": "kernel", "ref": "pr-ref"}],
            [{"package": "kernel", "ref": "branch-ref"}],
            [{"package": "glibc", "ref": "branch-ref"}],
        )
        assert merged == [
            {"package": "kernel", "ref": "pr-ref"},
            {"package": "glibc", "ref": "branch-ref"},
        ]


def _make_job(name="job-1", spec_name="kernel"):
    return {
        "metadata": {
            "name": name,
            "labels": {
                "ebs.io/spec-name": spec_name,
                "ebs.io/package-name": spec_name,
            },
        },
        "status": {"phase": "Succeeded", "result": {"status": "Succeeded"}},
    }


def _make_detail_verifier(ebs):
    verifier = make_verifier(ebs=ebs)
    verifier._build_projects = {"b1": "proj"}
    verifier._record_build_ids = lambda build_ids: None
    return verifier


class TestQueryProjectDetailResult:
    @pytest.fixture(autouse=True)
    def _no_sleep(self, monkeypatch):
        monkeypatch.setattr(eulermaker_module.time, "sleep", lambda seconds: None)

    def test_list_build_jobs_transient_error_is_retried(self):
        class FlakyEbs(FakeEbs):
            public_gateway = "https://gw"

            def __init__(self):
                super().__init__()
                self.calls = 0

            def list_build_jobs(self, project, build_id):
                self.calls += 1
                if self.calls < 3:
                    raise EulerMakerApiError("boom", status_code=503)
                return [_make_job()]

            def get_artifact_instance(self, project):
                return "art-02"

        ebs = FlakyEbs()
        verifier = _make_detail_verifier(ebs)
        detail = verifier.query_project_detail_result(
            [{"package": "kernel", "result": "success"}], ["b1"]
        )
        assert detail[0]["result"] == "success"
        assert ebs.calls == 3
        assert detail[0]["log_url"].startswith(
            "https://gw/art-02/artifacts/v1/projects/proj/jobs/job-1/"
        )

    def test_list_build_jobs_exhausted_error_is_not_marked_failed(self):
        class FailingEbs(FakeEbs):
            public_gateway = "https://gw"

            def __init__(self):
                super().__init__()
                self.calls = 0

            def list_build_jobs(self, project, build_id):
                self.calls += 1
                raise EulerMakerApiError("boom", status_code=503)

        ebs = FailingEbs()
        verifier = _make_detail_verifier(ebs)
        with pytest.raises(EulerMakerApiError, match="boom"):
            verifier.query_project_detail_result(
                [{"package": "kernel", "result": "success"}], ["b1"]
            )
        assert ebs.calls == eulermaker_module._METADATA_RETRY_ATTEMPTS

    def test_artifact_instance_failure_only_omits_log_url(self):
        class FailingInstanceEbs(FakeEbs):
            public_gateway = "https://gw"

            def list_build_jobs(self, project, build_id):
                return [_make_job()]

            def get_artifact_instance(self, project):
                raise EulerMakerApiError("forbidden", status_code=403)

        verifier = _make_detail_verifier(FailingInstanceEbs())
        detail = verifier.query_project_detail_result(
            [{"package": "kernel", "result": "success"}], ["b1"]
        )
        assert detail[0]["result"] == "success"
        assert "log_url" not in detail[0]
