import json

from core import ebs_adapter


class TestStatusMapping:
    def test_build_phase(self):
        assert ebs_adapter.to_legacy_project_status("Pending") == 200
        assert ebs_adapter.to_legacy_project_status("Success") == 201
        assert ebs_adapter.to_legacy_project_status("Failed") == 202
        assert ebs_adapter.to_legacy_project_status("Aborted") == 203
        assert ebs_adapter.to_legacy_project_status("Unknown") == 200

    def test_spec_status(self):
        assert ebs_adapter.to_legacy_package_status("Running") == 101
        assert ebs_adapter.to_legacy_package_status("Succeeded") == 103
        assert ebs_adapter.to_legacy_package_status("BuildFailed") == 104
        assert ebs_adapter.to_legacy_package_status("InstallFailed") == 104
        assert ebs_adapter.to_legacy_package_status("RpmDependsMissing") == 105
        assert ebs_adapter.to_legacy_package_status("ArchUnsupported") == 106
        assert ebs_adapter.to_legacy_package_status("") == 108


class TestTime:
    def test_utc_to_plus8(self):
        assert (
            ebs_adapter.rfc3339_to_legacy_time("2026-01-01T00:00:00Z")
            == "2026-01-01T08:00:00+0800"
        )

    def test_nanoseconds_are_truncated(self):
        assert (
            ebs_adapter.rfc3339_to_legacy_time(
                "2026-01-01T00:00:00.123456789Z"
            )
            == "2026-01-01T08:00:00+0800"
        )

    def test_none(self):
        assert ebs_adapter.rfc3339_to_legacy_time(None) is None


class TestLegacyBuild:
    def test_spec_results_map_to_build_packages(self):
        build = {
            "metadata": {"name": "b1"},
            "status": {"phase": "Failed"},
        }
        build_info = {
            "status": {
                "specResults": {
                    "kernel/kernel.spec": {
                        "specName": "kernel",
                        "status": "BuildFailed",
                    },
                    "foo/foo.spec": {"status": "Succeeded"},
                }
            }
        }
        legacy = ebs_adapter.legacy_build(build, build_info)["_source"]
        assert legacy["status"] == 202
        assert legacy["build_packages"]["kernel"]["build"]["status"] == 104
        # 缺失 specName 时回退到仓库名前缀
        assert legacy["build_packages"]["foo"]["build"]["status"] == 103

    def test_missing_build_info_is_unknown(self):
        legacy = ebs_adapter.legacy_build(
            {"status": {"phase": "Success"}}, None
        )["_source"]
        assert legacy["build_packages"] == {}
        assert legacy["status"] == 201


class TestLegacyJobs:
    def test_payload_fields(self):
        job = {
            "metadata": {"name": "job-1"},
            "spec": {
                "payload": json.dumps(
                    {
                        "spec_name": "kernel",
                        "spec_file_name": "kernel.spec",
                        "package_name": "kernel",
                    }
                )
            },
            "status": {
                "startTime": "2026-01-01T00:00:00Z",
                "endTime": "2026-01-01T01:00:00Z",
            },
        }
        source = ebs_adapter.legacy_jobs([job])[0]["_source"]
        assert source["id"] == "job-1"
        assert source["spec_name"] == "kernel"
        assert source["package_name"] == "kernel"
        assert source["boot_time"] == "2026-01-01T08:00:00+0800"
        assert source["close_time"] == "2026-01-01T09:00:00+0800"

    def test_invalid_payload_falls_back_to_labels(self):
        job = {
            "metadata": {
                "name": "job-2",
                "labels": {"ebs.io/spec-name": "foo"},
            },
            "spec": {"payload": "not-json"},
            "status": {},
        }
        source = ebs_adapter.legacy_jobs([job])[0]["_source"]
        assert source["spec_name"] == "foo"


class TestArtifactUrl:
    def test_named_instance(self):
        assert ebs_adapter.resolve_artifact_url(
            "artifact://art-01/repositories/p/x86_64/", "http://gw"
        ) == "http://gw/art-01/repositories/p/x86_64/"

    def test_empty_instance(self):
        assert ebs_adapter.resolve_artifact_url(
            "artifact:///repositories/p/x86_64/", "http://gw"
        ) == "http://gw/repositories/p/x86_64/"

    def test_http_url_is_unchanged(self):
        assert ebs_adapter.resolve_artifact_url(
            "https://example.com/x", "http://gw"
        ) == "https://example.com/x"

    def test_job_log_url(self):
        assert ebs_adapter.job_log_url("http://gw", "p 1", "j/1") == (
            "http://gw/artifacts/v1/projects/p%201/jobs/j%2F1/logs/content"
        )

    def test_job_artifacts_url_stops_at_artifacts(self):
        assert ebs_adapter.job_artifacts_url(
            "https://gw.example/", "proj", "expat-abc"
        ) == (
            "https://gw.example/artifacts/v1/projects/proj"
            "/jobs/expat-abc/artifacts"
        )

    def test_job_log_url_with_artifact_instance(self):
        assert ebs_adapter.job_log_url(
            "http://gw", "proj", "job-a", "art-02"
        ) == "http://gw/art-02/artifacts/v1/projects/proj/jobs/job-a/logs/content"

    def test_job_artifacts_url_with_artifact_instance(self):
        assert ebs_adapter.job_artifacts_url(
            "http://gw", "proj", "job-a", "art-02"
        ) == "http://gw/art-02/artifacts/v1/projects/proj/jobs/job-a/artifacts"

    def test_job_artifact_content_url_with_artifact_instance(self):
        assert ebs_adapter.job_artifact_content_url(
            "http://gw", "proj", "job-a", "art_1", "art-02"
        ) == (
            "http://gw/art-02/artifacts/v1/projects/proj/jobs/job-a"
            "/artifacts/art_1/content"
        )

    def test_artifact_instance_from_object(self):
        obj = {"metadata": {"annotations": {"ebs.io/artifacts": "art-02"}}}
        assert ebs_adapter.artifact_instance_from_object(obj) == "art-02"
        assert ebs_adapter.artifact_instance_from_object({}) is None
        assert (
            ebs_adapter.artifact_instance_from_object(
                {"metadata": {"annotations": {"ebs.io/artifacts": "default"}}}
            )
            is None
        )
