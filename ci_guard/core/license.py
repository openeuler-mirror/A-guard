#!/usr/bin/python3
# ******************************************************************************
# Copyright (c) Huawei Technologies Co., Ltd. 2020-2022. All rights reserved.
# licensed under the Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#     http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND, EITHER EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT, MERCHANTABILITY OR FIT FOR A PARTICULAR
# PURPOSE.
# See the Mulan PSL v2 for more details.
# ******************************************************************************/
import time
from pathlib import Path

import constant
import requests
import yaml
from api.eulermaker import EulermakerApi, EulerMakerApiError, call_with_retry
from conf import config
from logger import logger
from requests.exceptions import RequestException

from core import (
    ProcessRecords,
    ebs_adapter,
    extract_repo_pull,
)
from core.ebs_project import load_build_ids, load_build_projects


class CheckLicense:
    """
    check package license

    single 构建没有 RpmRepo，检查对象改为本轮每个 Build 的 Job artifacts：
    遍历 build_ids -> jobs -> artifacts，把 rpm 产物的内容地址列表交给 sbom 服务。
    """

    # 源码包（*.src.rpm）同样参与 license 检查：安装阶段不装源码包，但许可证信息
    # 以源码包为准最完整，因此 rpm 产物（含 src.rpm）全部提交给 sbom 服务。
    def __init__(self, arch, variant=None, target_branch=None) -> None:
        self._arch = arch or config.arch
        self._variant = variant or config.variant
        self._branch = target_branch or config.branch
        self._pull = None
        self._repo = None
        self._license_url = f"{config.sbom_server}/sbom-repo-api/licenseCheckNew"
        self._exclude_repos = self._load_exclude_repos()

    @staticmethod
    def _load_exclude_repos():
        """
        Load the license exclude repository whitelist from yaml file.
        Returns:
            list: repo names, e.g. ["foo", "bar"]. Empty list if not found or error.
        """
        exclude_file = Path(__file__).parents[1].joinpath("conf", "license_exclude.yaml")
        if not exclude_file.exists():
            return []
        try:
            with open(exclude_file, encoding="utf-8") as f:
                content = yaml.safe_load(f) or {}
            repos = content.get("exclude_repos")
            return repos if isinstance(repos, list) else []
        except Exception as e:
            logger.warning(f"Failed to load license exclude file: {e}")
            return []

    def _record(self, license_results, steps):
        current_result = all(
            [
                True if license["result"] == "success" else False
                for license in license_results
            ]
        )

        setp_result = "success" if current_result else "failed"
        process_record = ProcessRecords(self._repo, self._pull)
        process_record.update_check_options(
            steps=steps,
            check_result=dict(
                license_detail=license_results, current_result=setp_result
            ),
        )
        logger.info(f"CURRENT RESULT:{current_result}")
        return current_result

    def _collect_rpm_urls(self):
        """
        遍历 build_ids -> jobs -> artifacts，收集本轮构建产物的 rpm 内容地址。

        :return: 去重后的 rpm 内容地址列表（保持 build/job/artifact 顺序）
        """
        build_ids = load_build_ids()
        if not build_ids:
            logger.error(
                "No build ids found in conf/config.yaml; cannot collect rpm urls"
            )
            return []

        build_projects = load_build_projects()
        api = EulermakerApi()
        urls = []
        seen = set()
        for build_id in build_ids:
            # 每个包构建在自己所属分组（everything / epol / factory）的工程里，
            # 产物必须按 build_id 各自工程查询，缺失时 fail-closed
            project = build_projects.get(str(build_id))
            if not project:
                raise RuntimeError(
                    f"No EulerMaker project recorded for build {build_id}: "
                    "conf/config.yaml build_projects is missing"
                )
            logger.info(
                f"Collecting rpm artifacts of build {build_id} in project {project}"
            )
            project_instance = getattr(api, "get_artifact_instance", None)
            project_instance = (
                call_with_retry(
                    lambda api=api, project=project: api.get_artifact_instance(project),
                    f"get artifact instance for project {project}",
                )
                if callable(project_instance)
                else None
            )
            jobs = call_with_retry(
                lambda api=api, project=project, build_id=build_id: api.list_build_jobs(
                    project, build_id
                ),
                f"list jobs for build {build_id} in project {project}",
            )
            for job in jobs:
                job_name = (job.get("metadata") or {}).get("name")
                if not job_name:
                    logger.warning(f"Job without metadata.name in build {build_id}")
                    continue
                job_instance = (
                    ebs_adapter.artifact_instance_from_object(job)
                    or project_instance
                )
                artifacts = call_with_retry(
                    lambda api=api, project=project, job_name=job_name: api.list_job_artifacts(
                        project, job_name
                    ),
                    f"list artifacts for job {job_name} in project {project}",
                )
                for artifact in artifacts:
                    filename = artifact.get("fileName") or ""
                    artifact_id = artifact.get("id")
                    # 二进制包与源码包都要检查 license
                    if not filename.endswith(".rpm"):
                        continue
                    if not artifact_id:
                        logger.warning(
                            f"Artifact {filename} of job {job_name} has no id, skipped"
                        )
                        continue
                    url = ebs_adapter.job_artifact_content_url(
                        api.public_gateway,
                        project,
                        job_name,
                        artifact_id,
                        job_instance,
                    )
                    if url in seen:
                        continue
                    seen.add(url)
                    urls.append(url)
        logger.info(f"Collected {len(urls)} rpm url(s) for license check")
        return urls

    def _license_sbom(self, rpm_urls):
        """
        Invoke the sbom service once with all rpm package links.
        :param rpm_urls: rpm package content URL list
        :return: check result string: success / failed / error
        """
        not_allow_list = []
        unknow_list = []
        allow_list = []

        # 远程服务要求请求体为 application/json
        data = dict(urls=rpm_urls)
        logger.info("license check request url: %s", self._license_url)
        logger.info("license check request json: %s", data)

        success_code = (
            requests.codes.ok,
            requests.codes.created,
            requests.codes.no_content,
        )
        response = None
        for attempt in range(1, constant.STOP_MAX_ATTEMPT_NUMBER + 1):
            try:
                http_response = requests.post(
                    self._license_url, json=data, timeout=900, verify=False
                )
            except RequestException as error:
                logger.error(
                    f"Call url {self._license_url} failed "
                    f"(attempt {attempt}/{constant.STOP_MAX_ATTEMPT_NUMBER}), "
                    f"message: {error}"
                )
            else:
                if http_response.status_code in success_code:
                    try:
                        response = http_response.json()
                    except ValueError as error:
                        logger.error(
                            f"license check response is not json, "
                            f"status code: {http_response.status_code}, "
                            f"response: {http_response.text}, message: {error}"
                        )
                        return "error"
                    break
                logger.error(
                    f"license check failed "
                    f"(attempt {attempt}/{constant.STOP_MAX_ATTEMPT_NUMBER}), "
                    f"status code: {http_response.status_code}, "
                    f"response: {http_response.text}"
                )
            if attempt < constant.STOP_MAX_ATTEMPT_NUMBER:
                time.sleep(constant.WAIT_FIXED)

        if not response:
            logger.error("Failed to check_license")
            return "error"
        logger.info(response)

        result = response.get("result")
        if result is None:
            logger.error("response.get('result') returned None")
            return "error"
        result = str(result).upper()
        if result == "FAILED":
            logger.error("result = %s", result)
            package_license_list = response.get("packageLicenseList") or []
            for one_lic in package_license_list:
                lic_result = one_lic.get("result")
                if lic_result is None:
                    logger.error("one_lic.get('result') returned None")
                    continue
                lic_result = lic_result.upper()
                if lic_result == "NOT_ALLOW":
                    not_allow_list.append(one_lic)
                elif lic_result == "UNKNOW":
                    unknow_list.append(one_lic)
                else:
                    allow_list.append(one_lic)
        elif result != "SUCCESS":
            # 只认 SUCCESS：其他取值（UNKNOWN/ERROR 等）一律按服务异常处理，不放行
            logger.error("Unexpected license check result = %s", result)
            return "error"
        else:
            logger.info("result = %s", result)

        if not_allow_list:
            logger.error("not_allow_list = %s", not_allow_list)
        if unknow_list:
            logger.error("unkown_list = %s", unknow_list)

        if not_allow_list or unknow_list:
            logger.error('Check license failed, please refer to this document to handle license:'
                    '"https://atomgit.com/openeuler/compliance/blob/master/doc/rectification/license-rectification.md"')
        else:
            logger.info("Check license successful.")

        return "success" if result == "SUCCESS" else "failed"

    def _exclude(self):
        """
        Mark license result as exclude and record it.
        """
        process_record = ProcessRecords(self._repo, self._pull)
        process_record.update_check_options(
            steps="package_license_check",
            check_result=dict(
                license_detail=[dict(arch=self._arch, result="exclude")],
                current_result="exclude",
            ),
        )
        return True

    def check_license(self, pull_request):
        """
        check package license
        :param pull_request: Submitted pull links
        """
        try:
            self._repo, self._pull = extract_repo_pull(pull_request)
        except TypeError:
            logger.warning(f"Not a valid pull link: {pull_request}.")
            return

        try:
            rpm_urls = self._collect_rpm_urls()
        except (EulerMakerApiError, RuntimeError) as error:
            # 产物地址收集失败（Gateway 不可用/无权限/工程未配置）不能静默放行
            logger.error(f"Failed to collect rpm urls for license check: {error}")
            return self._record(
                [dict(arch=self._arch, result="failed")],
                "package_license_check",
            )

        if not rpm_urls:
            # 没有可检查的产物时无法执行检查，不能按 exclude 静默放行
            logger.error("No rpm artifact url collected; license check cannot be performed")
            return self._record(
                [dict(arch=self._arch, result="failed")],
                "package_license_check",
            )

        logger.info(
            "Start invoke the sbom toll to check packages license, rpm count: %s",
            len(rpm_urls),
        )
        check_result = self._license_sbom(rpm_urls)

        result = "success" if check_result == "success" else "failed"

        # 白名单仓豁免：license 检查必然失败的 repo，标注 exclude（等同通过，不阻断门禁）。
        # 仅豁免“确实检查失败”，服务异常（error）不豁免。
        if check_result == "failed" and self._repo in self._exclude_repos:
            logger.warning(f"Repo {self._repo} is in the license exclude whitelist, "
                           "mark license check result as exclude.")
            return self._exclude()

        license_results = [
            dict(
                arch=self._arch,
                result=result,
            )
        ]
        return self._record(license_results, "package_license_check")