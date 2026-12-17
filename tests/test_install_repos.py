import pytest
from api import eulermaker as eulermaker_module
from api.eulermaker import EulerMakerApiError
from conf import config
from core import ebs_project

# core.install 依赖 pyrpm（与 tests/test_ebs_flow.py 一致），缺失时整组跳过
pytest.importorskip("pyrpm.spec", reason="core.install requires pyrpm")

from core import install as install_module  # noqa: E402, I001
from core.install import UnifyBuildInstallVerify  # noqa: E402


BRANCH_CONFIG = """
branches:
  master:
    groups:
      everything:
        project: proj-everything
        repos:
          - https://repo/everything/
      epol:
        project: proj-epol
        repos:
          - https://repo/everything/
          - https://repo/epol/
      factory:
        project: proj-factory
        repos:
          - https://repo/everything/
          - https://repo/epol/
          - https://repo/factory/
"""


class _FakeEbs:
    gateway = "https://gw"


def make_verifier(arch="x86_64", branch="master"):
    verifier = object.__new__(UnifyBuildInstallVerify)
    verifier._arch = arch
    verifier._target_branch = branch
    verifier._build_ids = []
    verifier._build_projects = {}
    verifier._ebs = _FakeEbs()
    return verifier


@pytest.fixture(autouse=True)
def branch_config(monkeypatch, tmp_path):
    mapping = tmp_path / "eulermaker_projects.yaml"
    mapping.write_text(BRANCH_CONFIG, encoding="utf-8")
    monkeypatch.setattr(ebs_project, "_PROJECT_MAP_FILE", mapping)
    ebs_project._PACKAGE_LIST_CACHE.clear()
    yield
    ebs_project._PACKAGE_LIST_CACHE.clear()


class TestRepoBaseurl:
    def test_appends_arch(self):
        verifier = make_verifier()
        assert verifier._repo_baseurl("https://repo/everything/") == (
            "https://repo/everything/x86_64"
        )

    def test_appends_arch_without_trailing_slash(self):
        verifier = make_verifier()
        assert verifier._repo_baseurl("https://repo/everything") == (
            "https://repo/everything/x86_64"
        )

    def test_arch_placeholder(self):
        verifier = make_verifier(arch="aarch64")
        assert verifier._repo_baseurl("https://repo/{arch}/main") == (
            "https://repo/aarch64/main"
        )

    def test_artifact_url_is_resolved(self):
        verifier = make_verifier()
        assert verifier._repo_baseurl("artifact://art-01/repositories/foo/") == (
            "https://gw/art-01/repositories/foo/x86_64"
        )

    def test_repo_content_sections(self):
        content = make_verifier().get_repo_content(
            ["https://repo/everything/", "https://repo/epol/"]
        )
        assert "[gate-1]" in content
        assert "baseurl=https://repo/everything/x86_64" in content
        assert "[gate-2]" in content
        assert "baseurl=https://repo/epol/x86_64" in content
        assert "bootstrap" not in content


class TestUpdateRepo:
    @staticmethod
    def _prepare(monkeypatch, tmp_path, build_projects):
        monkeypatch.setattr(
            install_module, "load_build_projects", lambda: dict(build_projects)
        )
        monkeypatch.setattr(config, "workspace", str(tmp_path), raising=False)
        return tmp_path / "ci-tools.repo"

    def test_repos_come_from_config_not_project(self, monkeypatch, tmp_path):
        repo_file = self._prepare(
            monkeypatch,
            tmp_path,
            {"b1": "proj-everything", "b2": "proj-epol"},
        )
        verifier = make_verifier()

        assert verifier.update_repo(["b1", "b2"]) is True
        content = repo_file.read_text(encoding="utf-8")
        # everything + epol 分组并集，且不再读取 BuildInfo.spec.bootstrapRepos
        assert "baseurl=https://repo/everything/x86_64" in content
        assert "baseurl=https://repo/epol/x86_64" in content
        assert "https://repo/factory/" not in content
        assert "bootstrap" not in content

    def test_factory_group_gets_all_repos(self, monkeypatch, tmp_path):
        repo_file = self._prepare(monkeypatch, tmp_path, {"b1": "proj-factory"})
        verifier = make_verifier()

        assert verifier.update_repo(["b1"]) is True
        content = repo_file.read_text(encoding="utf-8")
        assert "baseurl=https://repo/everything/x86_64" in content
        assert "baseurl=https://repo/epol/x86_64" in content
        assert "baseurl=https://repo/factory/x86_64" in content

    def test_missing_build_project_fails(self, monkeypatch, tmp_path):
        repo_file = self._prepare(monkeypatch, tmp_path, {"b1": "proj-everything"})
        verifier = make_verifier()

        assert verifier.update_repo(["b1", "b2"]) is False
        assert not repo_file.exists()

    def test_unconfigured_project_fails(self, monkeypatch, tmp_path):
        self._prepare(monkeypatch, tmp_path, {"b1": "proj-unknown"})
        verifier = make_verifier()

        assert verifier.update_repo(["b1"]) is False

    def test_unmapped_branch_fails(self, monkeypatch, tmp_path):
        self._prepare(monkeypatch, tmp_path, {"b1": "proj-everything"})
        verifier = make_verifier(branch="openEuler-24.03-LTS-SP5")

        assert verifier.update_repo(["b1"]) is False

    def test_no_build_ids_fails(self, monkeypatch, tmp_path):
        self._prepare(monkeypatch, tmp_path, {})
        assert make_verifier().update_repo([]) is False


class TestInstallMetadataRetry:
    @pytest.fixture(autouse=True)
    def _patch_env(self, monkeypatch, tmp_path):
        monkeypatch.setattr(eulermaker_module.time, "sleep", lambda seconds: None)
        monkeypatch.setattr(
            install_module.constant,
            "DOWNLOAD_RPM_DIR",
            str(tmp_path / "rpms"),
        )
        monkeypatch.setattr(
            install_module.constant,
            "PROJECT_WORK_DIR",
            str(tmp_path / "work"),
        )

    def test_download_metadata_transient_errors_are_retried(self, tmp_path):
        class FlakyEbs(_FakeEbs):
            def __init__(self):
                self.jobs_attempts = 0
                self.artifacts_attempts = 0

            def list_build_jobs(self, project, build_id):
                self.jobs_attempts += 1
                if self.jobs_attempts < 3:
                    raise EulerMakerApiError("boom", status_code=503)
                return [
                    {
                        "metadata": {
                            "name": "job-1",
                            "labels": {"ebs.io/package-name": "kernel"},
                        }
                    }
                ]

            def list_job_artifacts(self, project, job_name):
                self.artifacts_attempts += 1
                if self.artifacts_attempts < 3:
                    raise EulerMakerApiError("boom", status_code=503)
                return [
                    {"fileName": "kernel-1.0-1.x86_64.rpm", "id": "a1"}
                ]

            def download_artifact(self, project, job_name, artifact_id, dest):
                with open(dest, "w", encoding="utf-8") as file:
                    file.write("rpm")

        verifier = make_verifier()
        ebs = FlakyEbs()
        verifier._ebs = ebs
        verifier._build_ids = ["b1"]
        verifier._build_projects = {"b1": "proj-everything"}

        count, failures = verifier._download_from_job_artifacts(specs=["kernel"])

        assert (count, failures) == (1, 0)
        assert ebs.jobs_attempts == 3
        assert ebs.artifacts_attempts == 3
        assert (tmp_path / "rpms" / "kernel-1.0-1.x86_64.rpm").exists()

    def test_list_jobs_exhausted_marks_failure(self):
        class FailingEbs(_FakeEbs):
            def __init__(self):
                self.attempts = 0

            def list_build_jobs(self, project, build_id):
                self.attempts += 1
                raise EulerMakerApiError("boom", status_code=503)

        verifier = make_verifier()
        ebs = FailingEbs()
        verifier._ebs = ebs
        verifier._build_ids = ["b1"]
        verifier._build_projects = {"b1": "proj-everything"}

        assert verifier._download_from_job_artifacts() == (0, 1)
        assert ebs.attempts == eulermaker_module._METADATA_RETRY_ATTEMPTS

    def test_build_info_transient_error_is_retried(self):
        class FlakyEbs(_FakeEbs):
            def __init__(self):
                self.attempts = 0

            def get_build_info_or_none(self, project, build_id):
                self.attempts += 1
                if self.attempts < 3:
                    raise EulerMakerApiError("boom", status_code=503)
                return {
                    "status": {
                        "specResults": {
                            "kernel/kernel.spec": {"status": "ArchUnsupported"}
                        }
                    }
                }

        verifier = make_verifier()
        ebs = FlakyEbs()
        verifier._ebs = ebs
        verifier._build_projects = {"b1": "proj-everything"}

        assert verifier._build_excluded("b1") is True
        assert ebs.attempts == 3
