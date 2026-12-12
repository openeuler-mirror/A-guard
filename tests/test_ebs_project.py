import base64

import pytest
from conf import config
from core import ebs_project

BRANCH_CONFIG = """
branches:
  master:
    package_lists:
      epol: master/openEuler-Epol/pckg-mgmt.yaml
      factory: master/openEuler-Factory/pckg-mgmt.yaml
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

EPOL_LIST = "master/openEuler-Epol/pckg-mgmt.yaml"
FACTORY_LIST = "master/openEuler-Factory/pckg-mgmt.yaml"
PACKAGE_LISTS = {
    EPOL_LIST: {"Lmod", "blackbox_exporter"},
    FACTORY_LIST: {"A-Tune-UI", "ament_cmake"},
}


@pytest.fixture(autouse=True)
def clear_cache():
    ebs_project._PACKAGE_LIST_CACHE.clear()
    yield
    ebs_project._PACKAGE_LIST_CACHE.clear()


@pytest.fixture
def mapping_file(tmp_path, monkeypatch):
    def _write(content):
        path = tmp_path / "eulermaker_projects.yaml"
        path.write_text(content, encoding="utf-8")
        monkeypatch.setattr(ebs_project, "_PROJECT_MAP_FILE", path)
        return path

    return _write


@pytest.fixture
def package_lists(monkeypatch):
    """桩掉 release-management 拉取，记录被请求的 (path, ref)。"""
    calls = []

    def _fake(path, ref):
        calls.append((path, ref))
        names = PACKAGE_LISTS[path]
        return names, {ebs_project._normalize_name(name) for name in names}

    monkeypatch.setattr(ebs_project, "_fetch_package_list", _fake)
    return calls


class _FakeResponse:
    def __init__(self, payload=None, status_code=200, text=""):
        self._payload = payload
        self.status_code = status_code
        self.text = text

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


class TestLoadBranchConfigs:
    def test_missing_file_returns_empty(self, tmp_path, monkeypatch):
        monkeypatch.setattr(ebs_project, "_PROJECT_MAP_FILE", tmp_path / "nope.yaml")
        assert ebs_project.load_branch_configs() == {}

    def test_loads_branch_configs(self, mapping_file):
        mapping_file(BRANCH_CONFIG)
        configs = ebs_project.load_branch_configs()
        assert set(configs) == {"master"}
        assert configs["master"]["groups"]["epol"]["project"] == "proj-epol"

    def test_invalid_structure_returns_empty(self, mapping_file):
        mapping_file("branches: [1, 2]\n")
        assert ebs_project.load_branch_configs() == {}

    def test_legacy_projects_mapping_is_not_supported(self, mapping_file):
        """旧的 branches->project 单一映射不再被识别，必须显式配置 groups。"""
        mapping_file("projects:\n  master: proj-main\n")
        assert ebs_project.load_branch_configs() == {}


class TestResolveGroup:
    def test_factory_list_wins(self, mapping_file, package_lists):
        mapping_file(BRANCH_CONFIG)
        assert ebs_project.resolve_group("master", "A-Tune-UI") == "factory"
        assert package_lists == [(FACTORY_LIST, "master")]

    def test_epol_list(self, mapping_file, package_lists):
        mapping_file(BRANCH_CONFIG)
        assert ebs_project.resolve_group("master", "Lmod") == "epol"
        assert package_lists == [(FACTORY_LIST, "master"), (EPOL_LIST, "master")]

    def test_unlisted_package_defaults_to_everything(self, mapping_file, package_lists):
        mapping_file(BRANCH_CONFIG)
        assert ebs_project.resolve_group("master", "kernel") == "everything"

    def test_name_normalization_fallback(self, mapping_file, package_lists):
        mapping_file(BRANCH_CONFIG)
        assert ebs_project.resolve_group("master", "blackbox-exporter") == "epol"

    def test_unmapped_branch_raises_without_fallback(self, mapping_file, monkeypatch):
        mapping_file(BRANCH_CONFIG)
        # 旧的兜底参数即使还在环境/配置里，也不再回退
        monkeypatch.setenv("EULERMAKER_PROJECT", "env-project")
        monkeypatch.setattr(config, "eulermaker_project", "fallback", raising=False)
        with pytest.raises(RuntimeError, match="not configured for branch"):
            ebs_project.resolve_group("openEuler-24.03-LTS-SP1", "kernel")

    def test_package_is_required(self, mapping_file):
        mapping_file(BRANCH_CONFIG)
        with pytest.raises(RuntimeError, match="package name is required"):
            ebs_project.resolve_group("master", "")

    def test_package_list_failure_is_fatal(self, mapping_file, monkeypatch):
        """分组判错会把 PR 构建到错误的 distro，拉取失败必须 fail-closed。"""
        mapping_file(BRANCH_CONFIG)

        def _boom(path, ref):
            raise RuntimeError(f"Failed to load package list '{path}'")

        monkeypatch.setattr(ebs_project, "_fetch_package_list", _boom)
        with pytest.raises(RuntimeError, match="Failed to load package list"):
            ebs_project.resolve_group("master", "kernel")

    def test_defaults_to_config_branch(self, mapping_file, package_lists, monkeypatch):
        mapping_file(BRANCH_CONFIG)
        monkeypatch.setattr(config, "branch", "master", raising=False)
        assert ebs_project.resolve_group(package="Lmod") == "epol"

    def test_package_list_ref_override(self, mapping_file, package_lists):
        mapping_file(
            BRANCH_CONFIG.replace(
                "  master:\n    package_lists:",
                "  master:\n    package_list_ref: openEuler-24.03-LTS-SP5\n    package_lists:",
            )
        )
        ebs_project.resolve_group("master", "Lmod")
        assert package_lists[0][1] == "openEuler-24.03-LTS-SP5"


class TestResolveProject:
    def test_project_per_group(self, mapping_file, package_lists):
        mapping_file(BRANCH_CONFIG)
        assert ebs_project.resolve_project("master", "kernel") == "proj-everything"
        assert ebs_project.resolve_project("master", "Lmod") == "proj-epol"
        assert ebs_project.resolve_project("master", "A-Tune-UI") == "proj-factory"

    def test_group_without_project_raises(self, mapping_file, package_lists):
        mapping_file(
            BRANCH_CONFIG.replace("        project: proj-factory\n", "")
        )
        with pytest.raises(RuntimeError, match="no project configured"):
            ebs_project.resolve_project("master", "A-Tune-UI")

    def test_branch_without_groups_raises(self, mapping_file):
        mapping_file("branches:\n  master:\n    package_lists: {}\n")
        with pytest.raises(RuntimeError, match="no valid 'groups'"):
            ebs_project.resolve_project("master", "kernel")

    def test_empty_branch_config_is_not_configured(self, mapping_file):
        mapping_file("branches:\n  master: {}\n")
        with pytest.raises(RuntimeError, match="not configured for branch"):
            ebs_project.resolve_project("master", "kernel")


class TestResolveInstallRepos:
    def test_repos_of_single_package(self, mapping_file, package_lists):
        mapping_file(BRANCH_CONFIG)
        assert ebs_project.resolve_install_repos("master", "kernel") == [
            "https://repo/everything/"
        ]
        assert ebs_project.resolve_install_repos("master", "Lmod") == [
            "https://repo/everything/",
            "https://repo/epol/",
        ]
        assert ebs_project.resolve_install_repos("master", "A-Tune-UI") == [
            "https://repo/everything/",
            "https://repo/epol/",
            "https://repo/factory/",
        ]

    def test_union_of_projects_is_deduplicated_and_ordered(
        self, mapping_file, package_lists
    ):
        mapping_file(BRANCH_CONFIG)
        assert ebs_project.resolve_install_repos_for_projects(
            "master", ["proj-factory", "proj-everything"]
        ) == [
            "https://repo/everything/",
            "https://repo/epol/",
            "https://repo/factory/",
        ]

    def test_unknown_project_raises(self, mapping_file):
        mapping_file(BRANCH_CONFIG)
        with pytest.raises(RuntimeError, match="is not configured under branch"):
            ebs_project.resolve_install_repos_for_projects("master", ["proj-unknown"])

    def test_unmapped_branch_raises(self, mapping_file):
        mapping_file(BRANCH_CONFIG)
        with pytest.raises(RuntimeError, match="not configured for branch"):
            ebs_project.resolve_install_repos_for_projects("nope", ["proj-epol"])


class TestFetchPackageList:
    def test_parses_base64_content(self, monkeypatch):
        yaml_text = (
            "packages:\n"
            "- name: Lmod\n"
            "  obs_from: openEuler:Factory\n"
            "  obs_to: openEuler:Epol\n"
            "- name: blackbox_exporter\n"
            "  obs_to: openEuler:Epol\n"
        )
        payload = {"content": base64.b64encode(yaml_text.encode()).decode()}
        monkeypatch.setattr(
            ebs_project.requests, "get", lambda *a, **k: _FakeResponse(payload)
        )
        names, normalized = ebs_project._fetch_package_list(EPOL_LIST, "master")
        assert names == {"Lmod", "blackbox_exporter"}
        assert normalized == {"lmod", "blackbox-exporter"}

    def test_uses_read_token_when_available(self, monkeypatch):
        captured = {}

        def _get(url, **kwargs):
            captured.update(kwargs)
            return _FakeResponse(
                {"content": base64.b64encode(b"packages:\n- name: Lmod\n").decode()}
            )

        monkeypatch.setattr(ebs_project.requests, "get", _get)
        monkeypatch.setattr(config, "atomgit_token", "read-token", raising=False)
        ebs_project._fetch_package_list(EPOL_LIST, "master")
        assert captured["headers"] == {"Authorization": "Bearer read-token"}

    def test_anonymous_without_token(self, monkeypatch):
        captured = {}

        def _get(url, **kwargs):
            captured.update(kwargs)
            return _FakeResponse(
                {"content": base64.b64encode(b"packages:\n- name: Lmod\n").decode()}
            )

        monkeypatch.setattr(ebs_project.requests, "get", _get)
        monkeypatch.setattr(config, "atomgit_token", "", raising=False)
        monkeypatch.delenv("GITCODE_TOKEN_READ", raising=False)
        ebs_project._fetch_package_list(EPOL_LIST, "master")
        assert captured["headers"] == {}

    def test_token_rejected_falls_back_to_anonymous(self, monkeypatch):
        calls = []

        def _get(url, **kwargs):
            calls.append(kwargs.get("headers"))
            if len(calls) == 1:
                return _FakeResponse(status_code=403, text="forbidden")
            return _FakeResponse(
                {"content": base64.b64encode(b"packages:\n- name: Lmod\n").decode()}
            )

        monkeypatch.setattr(ebs_project.requests, "get", _get)
        monkeypatch.setattr(config, "atomgit_token", "read-token", raising=False)
        names, _ = ebs_project._fetch_package_list(EPOL_LIST, "master")
        assert names == {"Lmod"}
        assert calls == [{"Authorization": "Bearer read-token"}, {}]

    def test_retry_after_is_honoured(self, monkeypatch):
        sleeps = []
        monkeypatch.setattr(ebs_project.time, "sleep", sleeps.append)
        monkeypatch.setattr(
            ebs_project.requests,
            "get",
            lambda *a, **k: _FakeResponse(status_code=429, text="limited"),
        )
        with pytest.raises(RuntimeError, match="Failed to load package list"):
            ebs_project._fetch_package_list(EPOL_LIST, "master")
        assert sleeps == [2, 4]

    def test_caches_per_ref_and_path(self, monkeypatch):
        calls = []

        def _get(url, **kwargs):
            calls.append((url, kwargs.get("params")))
            return _FakeResponse(
                {"content": base64.b64encode(b"packages:\n- name: Lmod\n").decode()}
            )

        monkeypatch.setattr(ebs_project.requests, "get", _get)
        ebs_project._fetch_package_list(EPOL_LIST, "master")
        ebs_project._fetch_package_list(EPOL_LIST, "master")
        assert len(calls) == 1

    def test_http_error_is_fatal(self, monkeypatch):
        monkeypatch.setattr(ebs_project.time, "sleep", lambda seconds: None)
        monkeypatch.setattr(
            ebs_project.requests,
            "get",
            lambda *a, **k: _FakeResponse(status_code=500, text="boom"),
        )
        with pytest.raises(RuntimeError, match="Failed to load package list"):
            ebs_project._fetch_package_list(EPOL_LIST, "master")

    def test_network_error_is_fatal(self, monkeypatch):
        monkeypatch.setattr(ebs_project.time, "sleep", lambda seconds: None)

        def _boom(*args, **kwargs):
            raise ebs_project.requests.RequestException("no route")

        monkeypatch.setattr(ebs_project.requests, "get", _boom)
        with pytest.raises(RuntimeError, match="Failed to load package list"):
            ebs_project._fetch_package_list(EPOL_LIST, "master")

    def test_directory_listing_is_fatal(self, monkeypatch):
        monkeypatch.setattr(
            ebs_project.requests, "get", lambda *a, **k: _FakeResponse([{"name": "x"}])
        )
        with pytest.raises(RuntimeError, match="is a directory"):
            ebs_project._fetch_package_list(EPOL_LIST, "master")

    def test_invalid_yaml_is_fatal(self, monkeypatch):
        monkeypatch.setattr(
            ebs_project.requests,
            "get",
            lambda *a, **k: _FakeResponse(
                {"content": base64.b64encode(b"packages: [\n").decode()}
            ),
        )
        with pytest.raises(RuntimeError, match="not valid yaml"):
            ebs_project._fetch_package_list(EPOL_LIST, "master")


class TestLoadBuildIds:
    @staticmethod
    def _config(tmp_path, monkeypatch, content):
        path = tmp_path / "config.yaml"
        path.write_text(content, encoding="utf-8")
        monkeypatch.setattr(ebs_project, "_CONFIG_FILE", path)
        return path

    def test_reads_build_ids(self, tmp_path, monkeypatch):
        self._config(tmp_path, monkeypatch, "build_ids:\n  - b1\n  - b2\nbuild_id: b1\n")
        assert ebs_project.load_build_ids() == ["b1", "b2"]

    def test_falls_back_to_single_build_id(self, tmp_path, monkeypatch):
        self._config(tmp_path, monkeypatch, "build_id: b1\n")
        assert ebs_project.load_build_ids() == ["b1"]

    def test_missing_file_returns_empty(self, tmp_path, monkeypatch):
        monkeypatch.setattr(ebs_project, "_CONFIG_FILE", tmp_path / "nope.yaml")
        assert ebs_project.load_build_ids() == []


class TestLoadBuildProjects:
    @staticmethod
    def _config(tmp_path, monkeypatch, content):
        path = tmp_path / "config.yaml"
        path.write_text(content, encoding="utf-8")
        monkeypatch.setattr(ebs_project, "_CONFIG_FILE", path)
        return path

    def test_reads_build_projects(self, tmp_path, monkeypatch):
        self._config(
            tmp_path,
            monkeypatch,
            "build_ids:\n  - b1\n  - b2\n"
            "build_projects:\n  b1: proj-everything\n  b2: proj-epol\n",
        )
        assert ebs_project.load_build_projects() == {
            "b1": "proj-everything",
            "b2": "proj-epol",
        }

    def test_missing_returns_empty(self, tmp_path, monkeypatch):
        self._config(tmp_path, monkeypatch, "build_ids:\n  - b1\n")
        assert ebs_project.load_build_projects() == {}

    def test_invalid_structure_returns_empty(self, tmp_path, monkeypatch):
        self._config(tmp_path, monkeypatch, "build_projects: [b1, b2]\n")
        assert ebs_project.load_build_projects() == {}
