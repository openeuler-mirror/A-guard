import importlib.util
import pathlib
import urllib.error

import pytest

from conf import config

# 直接加载模块，避免 cli 包 __init__ 引入 pyrpm 等运行时依赖
_MODULE_PATH = (
    pathlib.Path(__file__).parents[1] / "ci_guard" / "cli" / "download.py"
)
_spec = importlib.util.spec_from_file_location("cli_download", _MODULE_PATH)
download = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(download)

_old_rpm_release_url = download._old_rpm_release_url


class TestArchiveUrl:
    @staticmethod
    def set_config(monkeypatch, platform="atomgit", variant=None):
        monkeypatch.setattr(
            config, "files_server", "repo.example", raising=False
        )
        monkeypatch.setattr(
            config, "branch", "openEuler-24.03-LTS-Next", raising=False
        )
        monkeypatch.setattr(config, "platform", platform, raising=False)
        monkeypatch.setattr(config, "variant", variant, raising=False)

    def test_builds_ci_server_url(self, monkeypatch):
        self.set_config(monkeypatch)
        assert _old_rpm_release_url("expat", "x86_64") == (
            "http://repo.example/src-openeuler/openEuler-24.03-LTS-Next/"
            "0X080480000XC0000000/expat/x86_64/"
        )

    def test_github_tail_and_variant(self, monkeypatch):
        self.set_config(monkeypatch, platform="github", variant="64k")
        assert _old_rpm_release_url("kernel", "aarch64") == (
            "http://repo.example/src-openeuler-github/openEuler-24.03-LTS-Next/"
            "0X080480000XC0000000/kernel/aarch64_64k/"
        )

    def test_missing_files_server(self, monkeypatch):
        self.set_config(monkeypatch)
        monkeypatch.setattr(config, "files_server", "", raising=False)
        assert _old_rpm_release_url("expat", "x86_64") is None


class _FakeResponse:
    def __init__(self, data):
        self._data = data

    def read(self):
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class TestRetry:
    @staticmethod
    def no_sleep(monkeypatch):
        monkeypatch.setattr(download.time, "sleep", lambda seconds: None)

    def test_list_retries_then_succeeds(self, monkeypatch):
        self.no_sleep(monkeypatch)
        calls = {"count": 0}

        def fake_urlopen(url, timeout=None):
            calls["count"] += 1
            if calls["count"] == 1:
                raise urllib.error.URLError("temporary failure")
            return _FakeResponse(b'<a href="expat-1.x86_64.rpm">expat</a>')

        monkeypatch.setattr(download.urllib.request, "urlopen", fake_urlopen)
        assert download._list_rpms("http://repo.example/") == [
            "expat-1.x86_64.rpm"
        ]
        assert calls["count"] == 2

    def test_empty_listing_is_retried(self, monkeypatch):
        self.no_sleep(monkeypatch)
        responses = [b"<html></html>", b'<a href="a.rpm">a</a>']
        calls = {"count": 0}

        def fake_urlopen(url, timeout=None):
            index = min(calls["count"], len(responses) - 1)
            calls["count"] += 1
            return _FakeResponse(responses[index])

        monkeypatch.setattr(download.urllib.request, "urlopen", fake_urlopen)
        assert download._list_rpms("http://repo.example/") == ["a.rpm"]
        assert calls["count"] == 2

    def test_list_gives_up_after_max_attempts(self, monkeypatch):
        self.no_sleep(monkeypatch)
        calls = {"count": 0}

        def fake_urlopen(url, timeout=None):
            calls["count"] += 1
            raise urllib.error.URLError("down")

        monkeypatch.setattr(download.urllib.request, "urlopen", fake_urlopen)
        with pytest.raises(urllib.error.URLError):
            download._list_rpms("http://repo.example/")
        assert calls["count"] == download._MAX_ATTEMPTS
