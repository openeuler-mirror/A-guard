import pytest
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
        assert verifier._repo_baseurl("artifact://inst/repositories/foo/") == (
            "https://gw/art-inst/repositories/foo/x86_64"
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
