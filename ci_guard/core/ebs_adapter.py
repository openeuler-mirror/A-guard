#!/usr/bin/python3
# ******************************************************************************
# Copyright (c) Huawei Technologies Co., Ltd. 2020-2026. All rights reserved.
# licensed under the Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#     http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND, EITHER EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT, MERCHANTABILITY OR FIT FOR A PARTICULAR
# PURPOSE.
# See the Mulan PSL v2 for more details.
# ******************************************************************************/
"""
EulerMaker Gateway 资源对象到旧门禁数据形状的转换。

目标：尽量保持 core/build.py、core/install.py 现有的解析与轮询逻辑不变。
缺字段必须 warning，禁止静默返回错误语义。
"""
import datetime
import json
import re
from urllib.parse import quote

from logger import logger

# Build.status.phase -> 旧工程级数字码
_BUILD_PHASE_TO_LEGACY = {
    "Pending": 200,
    "Prepared": 200,
    "Processing": 200,
    "Success": 201,
    "Failed": 202,
    "Aborted": 203,
}

# BuildInfo.status.specResults[*].status -> 旧包级数字码
_SPEC_STATUS_TO_LEGACY = {
    "Pending": 101,
    "Prepared": 101,
    "Running": 101,
    "Succeeded": 103,
    "InstallFailed": 104,
    "PrepareFailed": 104,
    "BuildFailed": 104,
    "RpmDependsMissing": 105,
    "ArchUnsupported": 106,
}

_FRACTION_RE = re.compile(r"(\.\d{6})\d+")


def to_legacy_project_status(phase):
    """
    Build.status.phase -> 旧工程级状态码
    """
    if not phase:
        return 200
    if phase in _BUILD_PHASE_TO_LEGACY:
        return _BUILD_PHASE_TO_LEGACY[phase]
    logger.warning(f"Unknown Build phase '{phase}', treat as building")
    return 200


def to_legacy_package_status(status):
    """
    BuildInfo.specResults[*].status -> 旧包级状态码
    """
    if not status:
        logger.warning("Empty specResult status, treat as unknown")
        return 108
    if status in _SPEC_STATUS_TO_LEGACY:
        return _SPEC_STATUS_TO_LEGACY[status]
    logger.warning(f"Unknown specResult status '{status}', treat as unknown")
    return 108


def unknown_statuses(build, build_info):
    """
    汇总本次响应中不在映射范围内的状态，供轮询做连续异常判定。

    未知 phase 会被映射成 200（building）、未知 specResult status 会被映射成 108，
    两者都不在轮询终态集合内，会让轮询一直等到超时，因此需要单独识别出来。
    口径与转换函数的告警保持一致：phase 为空时按 building 处理不计入，
    specResult status 为空或未知都计入。

    :return: 状态描述列表，空列表表示本次响应全部在已知范围内
    """
    unknown = []
    phase = ((build or {}).get("status") or {}).get("phase")
    if phase and phase not in _BUILD_PHASE_TO_LEGACY:
        unknown.append(f"build phase '{phase}'")
    spec_results = ((build_info or {}).get("status") or {}).get("specResults") or {}
    for key, result in spec_results.items():
        spec_status = (result or {}).get("status")
        if spec_status not in _SPEC_STATUS_TO_LEGACY:
            unknown.append(f"specResult '{key}' status '{spec_status}'")
    return unknown


def rfc3339_to_legacy_time(value):
    """
    RFC3339（含 Z / 时区 / 纳秒） -> %Y-%m-%dT%H:%M:%S+0800
    """
    if not value:
        return None
    text = str(value).strip()
    if text.endswith("Z"):
        text = f"{text[:-1]}+00:00"
    text = _FRACTION_RE.sub(r"\1", text)
    try:
        parsed = datetime.datetime.fromisoformat(text)
    except ValueError:
        logger.warning(f"Failed to parse time '{value}'")
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=datetime.timezone.utc)
    parsed = parsed.astimezone(datetime.timezone(datetime.timedelta(hours=8)))
    return parsed.strftime("%Y-%m-%dT%H:%M:%S+0800")


def parse_job_payload(job):
    """
    解析 Job.spec.payload（JSON 字符串）。
    """
    spec = (job or {}).get("spec") or {}
    payload = spec.get("payload")
    if not payload:
        return {}
    if isinstance(payload, dict):
        return payload
    try:
        parsed = json.loads(payload)
    except (TypeError, ValueError):
        logger.warning(f"Failed to parse Job payload for {_job_name(job)}")
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _job_name(job):
    return ((job or {}).get("metadata") or {}).get("name") or "<unknown>"


def legacy_build(build, build_info):
    """
    Gateway Build + BuildInfo -> 旧 ``select builds`` 数据项。

    ``build_packages`` 的 key 优先取 specResults 的 specName，缺失时取
    ``仓库名/spec文件名`` 的仓库名前缀，与旧结果过滤逻辑保持兼容。
    """
    status = (build or {}).get("status") or {}
    meta = (build or {}).get("metadata") or {}
    build_packages = {}

    if build_info:
        spec_results = (build_info.get("status") or {}).get("specResults") or {}
        for key, result in spec_results.items():
            result = result or {}
            repo_name = str(key).split("/", 1)[0]
            package = result.get("specName") or repo_name
            if not package:
                logger.warning(f"specResult '{key}' has no specName and no repo prefix")
                continue
            build_packages[package] = {
                "build": {
                    "status": to_legacy_package_status(result.get("status")),
                    "message": result.get("message"),
                }
            }
    else:
        logger.warning("BuildInfo is unavailable, package statuses are unknown")

    return {
        "_source": {
            "name": meta.get("name"),
            "status": to_legacy_project_status(status.get("phase")),
            "phase": status.get("phase"),
            "stage": status.get("stage"),
            "build_packages": build_packages,
            "base_build_ref": (status.get("baseBuildRef") or {}).get("name"),
            "start_time": status.get("startTime"),
            "end_time": status.get("endTime"),
        }
    }


def legacy_jobs(jobs):
    """
    Gateway Job 列表 -> 旧 ``select jobs`` 数据项列表。

    返回字段：id / spec_name / package_name / boot_time / close_time / phase / result。
    """
    result = []
    for job in jobs or []:
        meta = (job.get("metadata") or {})
        status = (job.get("status") or {})
        labels = meta.get("labels") or {}
        payload = parse_job_payload(job)

        spec_name = payload.get("spec_name") or labels.get("ebs.io/spec-name") or ""
        package_name = (
            payload.get("package_name") or labels.get("ebs.io/package-name") or ""
        )
        if not spec_name:
            logger.warning(
                f"Job {meta.get('name')} has no spec_name in payload or labels"
            )
        result.append(
            {
                "_source": {
                    "id": meta.get("name"),
                    "spec_name": spec_name,
                    "package_name": package_name,
                    "spec_file_name": payload.get("spec_file_name"),
                    "boot_time": rfc3339_to_legacy_time(status.get("startTime")),
                    "close_time": rfc3339_to_legacy_time(status.get("endTime")),
                    "phase": status.get("phase"),
                    "result": (status.get("result") or {}).get("status"),
                }
            }
        )
    return result


def resolve_artifact_url(url, gateway):
    """
    将 artifact:// 地址解析为 Artifact Manager 的 HTTP 地址。

    artifact://{instance}/repositories/... -> {gateway}/{instance}/repositories/...
    artifact:///repositories/...           -> {gateway}/repositories/...
    """
    if not url:
        return url
    gateway = str(gateway or "").rstrip("/")
    prefix = "artifact://"
    if not str(url).startswith(prefix):
        return url

    rest = str(url)[len(prefix):]
    instance, _, path = rest.partition("/")
    if not instance:
        return f"{gateway}/{path}"
    return f"{gateway}/{instance}/{path}"


ARTIFACT_INSTANCE_ANNOTATION = "ebs.io/artifacts"


def artifact_instance_from_object(obj):
    """
    从工程或 Job 对象的 metadata.annotations 解析 Artifact Manager 实例名。
    """
    if not isinstance(obj, dict):
        return None
    metadata = obj.get("metadata") or {}
    annotations = metadata.get("annotations") or {}
    instance = str(annotations.get(ARTIFACT_INSTANCE_ANNOTATION) or "").strip()
    if instance in ("", "default"):
        return None
    return instance


def artifact_root_url(gateway, instance=None):
    """
    生成 Artifact Manager 地址前缀，带实例名时形如 ``{gateway}/{instance}``。
    """
    root = str(gateway or "").rstrip("/")
    instance = str(instance or "").strip().strip("/")
    if instance in ("", "default"):
        return root
    return f"{root}/{quote(instance, safe='')}"


def job_log_url(gateway, project, job, instance=None):
    """
    生成 Artifact Manager 公开只读日志地址。
    """
    root = artifact_root_url(gateway, instance)
    return (
        f"{root}/artifacts/v1/projects/{quote(str(project), safe='')}"
        f"/jobs/{quote(str(job), safe='')}/logs/content"
    )


def job_artifacts_url(gateway, project, job, instance=None):
    """
    生成 Job artifacts 列表公开只读地址。

    只到 ``/artifacts`` 这一级，不包含具体 artifact id 与 ``/content``，
    供外部服务（如 sbom license 检查）自行枚举并下载产物。
    """
    root = artifact_root_url(gateway, instance)
    return (
        f"{root}/artifacts/v1/projects/{quote(str(project), safe='')}"
        f"/jobs/{quote(str(job), safe='')}/artifacts"
    )


def job_artifact_content_url(gateway, project, job, artifact_id, instance=None):
    """
    生成 Job 单个产物内容的公开只读地址。

    形如 ``{gateway}/{instance}/artifacts/v1/projects/{project}/jobs/{job}
    /artifacts/{artifact_id}/content``，供外部服务直接下载该产物。
    """
    root = artifact_root_url(gateway, instance)
    return (
        f"{root}/artifacts/v1/projects/{quote(str(project), safe='')}"
        f"/jobs/{quote(str(job), safe='')}"
        f"/artifacts/{quote(str(artifact_id), safe='')}/content"
    )


__all__ = (
    "ARTIFACT_INSTANCE_ANNOTATION",
    "to_legacy_project_status",
    "to_legacy_package_status",
    "unknown_statuses",
    "rfc3339_to_legacy_time",
    "parse_job_payload",
    "legacy_build",
    "legacy_jobs",
    "artifact_instance_from_object",
    "artifact_root_url",
    "resolve_artifact_url",
    "job_log_url",
    "job_artifacts_url",
    "job_artifact_content_url",
)
