#!/usr/bin/python3
# ******************************************************************************
# Copyright (c) Huawei Technologies Co., Ltd. 2020-2020. All rights reserved.
# licensed under the Mulan PSL v2.
# You can use this software according to the terms and conditions of the Mulan PSL v2.
# You may obtain a copy of Mulan PSL v2 at:
#     http://license.coscl.org.cn/MulanPSL2
# THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND, EITHER EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT, MERCHANTABILITY OR FIT FOR A PARTICULAR
# PURPOSE.
# See the Mulan PSL v2 for more details.
# ******************************************************************************/
import os
import shutil

import constant
from api.atomgit import Atomgit
from api.eulermaker import EulermakerApi, EulerMakerApiError, call_with_retry
from command import command
from conf import config
from logger import logger

from core import (
    ProcessRecords,
    ebs_adapter,
    extract_repo_pull,
)
from core.ebs_project import (
    load_build_ids,
    load_build_projects,
    resolve_install_repos_for_projects,
)

from .pull_link import Pull


class InstallBase:
    """
    EBS software package installation check
    """

    install_cmds = os.path.join(os.path.dirname(__file__), "install.sh")

    def __init__(self, arch, target_branch, ignore=False, variant=None) -> None:
        self._platform = config.platform
        self._variant = variant or config.variant
        variant_suffix = f"_{self._variant}" if self._variant else ""
        comment = f"{config.repo}_{config.pr}_{arch}{variant_suffix}_comment/{config.commentid}"
        self.log = f"http://{config.files_server}/src-openeuler{self.platform_tail}/{target_branch}/{config.committer}/{config.repo}/{arch}{variant_suffix}/{config.pr}/{comment}/"
        self._arch = arch or config.arch
        self._pull = None
        self._repo = None
        self._target_branch = target_branch or config.branch
        self._ignore = ignore

    @property
    def platform_tail(self):
        if self._platform == "github":
            return "-github"
        else:
            return ""

    def _get_target_packages(self):
        """
        Read the target package names persisted by the build stage from ProcessRecords.
        Returns:
            List[str]: package names, e.g. ["python-kafka-python"]
        """
        try:
            process_record = ProcessRecords(self._repo, self._pull)
            target_data = process_record.content.get("target_packages", {})
            target_packages = target_data.get("packages", [])
            if target_packages:
                logger.info(f"Read target packages from ProcessRecords: {target_packages}")
            return target_packages if isinstance(target_packages, list) else []
        except Exception as e:
            logger.warning(f"Failed to read target packages from ProcessRecords: {e}")
            return []

    def _map_variant_package(self, package_name):
        """
        Map a package name to its variant package name.
        Only kernel packages with a variant (e.g. 64k) are affected.
        """
        if self._repo == "kernel" and self._variant:
            mapping = {
                "kernel": f"kernel-{self._variant}",
                "kernel-rt": f"kernel-rt-{self._variant}b",
            }
            return mapping.get(package_name, package_name)
        return package_name

    @staticmethod
    def repo_rpm_map():
        """
        Repo and rpm name mapping
        """
        repo_rpm_file = os.path.join(
            constant.PROJECT_WORK_DIR, "install-logs", "repo-rpm-map"
        )
        repo_rpm_map_dict = dict()
        if not os.path.exists(repo_rpm_file):
            logger.error(f"File not found: {repo_rpm_file}")
            return repo_rpm_map_dict
        try:
            with open(repo_rpm_file, "r", encoding="utf-8") as file:
                repo_rpms = [
                    repo_rpm.replace(os.linesep, "").split(":")
                    for repo_rpm in file.readlines()
                ]
        except IOError as error:
            logger.error(f"Failed to read the installation result file: {error}.")
            repo_rpms = []
        finally:
            os.remove(repo_rpm_file)
        logger.info(f"Repo RPMS:{repo_rpms}")
        for rpm_repo in repo_rpms:
            if len(rpm_repo) < 2:
                continue
            repo, rpm = rpm_repo[0], rpm_repo[1]
            if repo in repo_rpm_map_dict:
                repo_rpm_map_dict[repo].add(rpm)
            else:
                repo_rpm_map_dict[repo] = {rpm}
        return repo_rpm_map_dict

    @staticmethod
    def installed_checked():
        """
        Get the rpm installation result
        """
        successful, failed = dict(), dict()
        installed_file = os.path.join(
            constant.PROJECT_WORK_DIR, "install-logs", "installed"
        )
        if not os.path.exists(installed_file):
            return successful, failed
        try:
            with open(installed_file, "r", encoding="utf-8") as file:
                _installed_status = [
                    rpm.replace(os.linesep, "").split(":") for rpm in file.readlines()
                ]
        except IOError as error:
            logger.error(f"Failed to read the installation result file: {error}.")
            _installed_status = []
        for installed_status in _installed_status:
            rpm, start_time, end_time, state = installed_status
            if state == "success":
                successful[rpm] = int(end_time) - int(start_time)
            else:
                failed[rpm] = int(end_time) - int(start_time)
        return successful, failed

    def _record(self, install_results, steps):
        if steps == "single_install_check":
            current_result = all(
                [
                    True if installed["result"] == "success" else False
                    for installed in install_results
                ]
            )
        else:
            current_result = all(
                [
                    True if installed["install_result"] == "success" else False
                    for _, installed in install_results.items()
                ]
            )
        setp_result = "success" if current_result else "failed"
        process_record = ProcessRecords(self._repo, self._pull)
        process_record.update_check_options(
            steps=steps,
            check_result=dict(
                install_detail=install_results, current_result=setp_result
            ),
        )
        logger.info(f"CURRENT RESULT:{current_result}")
        return current_result

    def _record_download_failure(self, rpms, multiple, packages=None):
        """
        Record install failure when built rpms cannot be downloaded.
        Without this the records-course keeps only the build step and the PR
        comment silently loses the install conclusion.
        """
        keys = list(packages or rpms or [self._repo])
        if multiple:
            detail = {
                package: dict(
                    install_result="failed",
                    sig=None,
                    log_url=self.log,
                    commitor=None,
                )
                for package in keys
            }
            return self._record(detail, "multi_install_check")
        detail = [
            dict(
                arch=self._arch,
                package=package,
                result="failed",
                log_url=self.log,
                install_time=None,
            )
            for package in keys
        ]
        return self._record(detail, "single_install_check")

    def _multiple_install_check(
        self, rpms, archive_rpms: list = None, install_cmd_failed: bool = False
    ):
        installed_result = dict()
        successful, failed = self.installed_checked()
        archive_rpms.extend([rpm for rpm, _ in rpms.items()])

        installed_failed_rpms = dict()
        repo_rpm_map = self.repo_rpm_map()
        for package in archive_rpms:
            atomgit_api = Atomgit(repo=package)
            binary_rpms = repo_rpm_map.get(package)
            if binary_rpms is not None:
                # 归档包直接以包名记录安装结果，已构建包以 rpm 名记录，两者都要看
                install_failed = bool(binary_rpms.intersection(failed)) or (
                    package in failed
                )
                status = "failed" if install_failed else "success"
            elif package in failed:
                status = "failed"
            elif package in successful:
                status = "success"
            else:
                # 既没有下载记录也没有安装记录：不能默认放行，否则产物缺失会漏检
                logger.error(
                    f"Package {package} has no download/install record, "
                    f"treat as failed. log: {self.log}"
                )
                status = "failed"
            if install_cmd_failed:
                logger.error(
                    f"install.sh exited non-zero before/during installation, "
                    f"mark package {package} as failed. log: {self.log}"
                )
                status = "failed"
            commitor = atomgit_api.package_committer(
                package_names=[package]
            )
            if status == "failed":
                installed_failed_rpms[package] = False if package in rpms else True
            logger.info(
                f"The package '{package}' is {status} installed,log: {self.log}"
            )
            installed_result[package] = dict(
                install_result=status,
                sig=None,
                log_url=self.log,
                commitor=commitor.get(package),
            )
        if install_cmd_failed and not installed_result:
            # install.sh 中止且无任何包记录：合成失败条目，避免 all([]) 误判成功
            logger.error(
                f"install.sh exited non-zero with no package records, "
                f"synthesize failed entries. log: {self.log}"
            )
            for package in rpms:
                installed_result[package] = dict(
                    install_result="failed",
                    sig=None,
                    log_url=self.log,
                    commitor=None,
                )
        if self._record(installed_result, "multi_install_check"):
            logger.info("The multi package installation check succeeded.")
            return True

        if install_cmd_failed:
            # install.sh 中止属于环境级失败，逐包隔离重装无法恢复，直接判失败
            logger.error(
                "Multi package installation check failed due to install.sh failure, "
                "skip isolation verify."
            )
            return False

        return self._isolation_verify(installed_failed_rpms, installed_result)

    def _single_install_check(
        self, rpms: dict, target_packages: list = None, install_cmd_failed: bool = False
    ):
        """
        Check installation results.
        :param rpms: {repo: pr} dict
        :param target_packages: optional list of spec-level package names to check.
                                If provided, only check these packages instead of the whole repo.
        :param install_cmd_failed: True when install.sh exited non-zero;
                                   force every package to failed instead of trusting empty records.
        """
        install_results = []
        successful, failed = self.installed_checked()
        repo_rpm_map = self.repo_rpm_map()

        # 预期检查的包：spec 级目标包，否则为 repo 级全部
        expected_keys = set(target_packages) if target_packages else set(rpms.keys())
        # 实际下载的包：repo-rpm-map 的 key。fallback 全量下载时以 repo 名记录，
        # 一并纳入检查，避免下载了却漏检
        downloaded_keys = set(repo_rpm_map.keys())
        check_keys = list(expected_keys)
        check_keys.extend(k for k in downloaded_keys if k not in check_keys)
        logger.info(f"check installed packages: {check_keys}")
        
        for package in check_keys:
            binary_rpms = repo_rpm_map.get(package)
            fallback_key = None
            if binary_rpms is None:
                # 无 spec 级下载记录时，可能该包所属 repo 走了 fallback 全量下载
                # （repo-rpm-map 以 repo 名记录），用 repo 级 key 兜底判定
                fallback_key = package if package in rpms else self._repo
                binary_rpms = repo_rpm_map.get(fallback_key)
            if binary_rpms is None:
                # 仍无下载/安装记录：不静默放行，保守判失败
                logger.warning(
                    f"Package {package} has no download/install record, treat as failed. log: {self.log}"
                )
                status = "failed"
            else:
                if fallback_key is not None and fallback_key != package:
                    # spec 级包实际不存在，经 repo 级兜底判定；repo 级 key 会作为独立条目
                    # 被检查，这里不再重复生成误导性的 spec 级条目
                    logger.info(
                        f"Package {package} resolved to repo-level {fallback_key}, "
                        f"checked once under {fallback_key}"
                    )
                    continue
                status = "success" if not binary_rpms.intersection(failed) else "failed"

            if install_cmd_failed:
                logger.error(
                    f"install.sh exited non-zero before/during installation, "
                    f"mark package {package} as failed. log: {self.log}"
                )
                status = "failed"

            if status == "success":
                install_time = successful.get(package)
                logger.info(f"The package {package} is successfully installed.")
            else:
                install_time = failed.get(package)
                logger.error(f"Package {package} installation failed.")
            logger.info(
                f"Single package installation checked,package: {package} status: {status} log: {self.log} "
            )
            install_results.append(
                dict(
                    arch=self._arch,
                    package=package,
                    result=status,
                    log_url=self.log,
                    install_time=install_time,
                )
            )

        return self._record(install_results, "single_install_check")

    def _link_pull(self, link=True):
        """
        Gets the pr association or is associated with
        :param link: When link is True, the pr of the association is obtained, and vice versa
        """
        pull_links = Pull().relation_verify(pr_number=self._pull, repo=self._repo)
        key = "link_pr" if link else "be_link_pr"
        return [
            dict(pr=link_pr["pull"], repo=link_pr["package"])
            for link_pr in pull_links[key]
        ]

    def _isolation_verify(self, rpms, install_results):
        """
        When a multi package installation fails, use elimination for isolation verification
        :param rpms: List of rpms installed
        :param install_results: installed results
        """
        verify_result = dict()
        for package, is_archive in rpms.items():
            if is_archive:
                code, _, _ = command(
                    ["bash", self.install_cmds, "isolation_verify", package]
                )
            else:
                cmds = f"bash {self.install_cmds} isolation_verify {constant.DOWNLOAD_RPM_DIR} {package}"
                code, _, _ = command(cmds.split())
            verify_result[package] = False if code else True

            if code:
                logger.error(f"Isolation installation verification failed: {package}.")
        # As long as one successful installation is affected by the current PR
        # all isolated installation failures are irrelevant to the current PR
        if any([state for _, state in verify_result.items()]):
            logger.error(
                f"Isolation verify that a successfully installed package exists,\
                    please check the current pr: {self._pull}."
            )
            return False
        logger.warning(
            f"Isolation verify installed packages are failed:{' '.join(rpms.keys())}."
        )
        process_record = ProcessRecords(self._repo, self._pull)
        process_record.update_check_options(
            steps="multi_install_check",
            check_result=dict(install_detail=install_results, current_result=True),
        )
        return True

    def install(self, pull_request, multiple, packages: list):
        """
        Rpm installation verification
        :param pull_request: Submitted pull links
        :param multiple: single or mutiple package install check
        :param packages: List of packages to be installed
        """
        try:
            self._repo, self._pull = extract_repo_pull(pull_request)
        except TypeError:
            logger.warning(f"Not a valid pull link: {pull_request}.")
            return
        # update repo
        logger.info("=======================Start updating the repo source files=====================")
        build_ids = load_build_ids()
        logger.info(f"build_ids:{build_ids}")
        if not self.update_repo(build_ids):
            logger.error("Failed to generate the install repo source, skip install check")
            # 安装源缺失属于门禁失败：必须落安装结论，避免评论里缺少 install 结果
            self._record_download_failure(
                {self._repo: self._pull},
                multiple,
                packages=list(packages) if multiple else None,
            )
            return False
        logger.info("=============Update repo source successful=============")
        # install.sh install_rpms 非零退出（如环境异常中止）时，必须传导为检查失败，
        # 避免"无安装记录 → failed 集合为空 → 误判成功"
        install_cmd_failed = False
        # multiple package install
        if multiple:
            logger.info(
                f"Starts the multi package installation check,packages:{' '.join(packages)}."
            )
            be_link_pulls = self._link_pull(link=False)
            test_project_rpms = set(packages).intersection(
                set([rpm["repo"] for rpm in be_link_pulls])
            )
            if not test_project_rpms:
                logger.warning(
                    f"The currently validated '{self._repo} {self._pull}' does not have packages that are installed bedependent."
                )
            archive_rpms = set(packages).difference(set(test_project_rpms))
            download_rpms = {
                be_link_pr["repo"]: be_link_pr["pr"]
                for be_link_pr in be_link_pulls
                if be_link_pr["repo"] in test_project_rpms
            }
            # Install archived packages
            if archive_rpms:
                logger.info(
                    f"Start installing the archive rpm package: {' '.join(archive_rpms)}"
                )
                cmds = ["bash", self.install_cmds, "install_rpms"]
                cmds.extend(list(archive_rpms))
                code, _, error = command(cmds=cmds)
                if code:
                    install_cmd_failed = True
                    logger.error(
                        f"install.sh install_rpms exited with code {code}, detail: {error}."
                    )
                logger.info("The archive binary package installation is complete.")
        else:
            link_pulls = self._link_pull()
            download_rpms = {self._repo: self._pull}
            # exists link
            if link_pulls:
                download_rpms.update(
                    {link_pull["repo"]: link_pull["pr"] for link_pull in link_pulls}
                )

        # Read target packages from ProcessRecords (written by build stage)
        target_packages = self._get_target_packages() if not multiple else []
        packages_to_check = None
        if target_packages:
            packages_to_check = [self._map_variant_package(p) for p in target_packages]
            logger.info(
                f"Spec-level mode: target_packages={target_packages}, "
                f"packages_to_check={packages_to_check}"
            )

        if download_rpms:
            logger.info(f"download rpms:{download_rpms}")
            if self._all_builds_excluded():
                # 所有 Build 均因架构不支持被 excluded：按设计没有产物，
                # install/oecp 不适用，不能按“下载失败”判门禁失败
                logger.info(
                    f"All builds are excluded for arch {self._arch}, skip install check"
                )
                return True
            if not self._download_rpms(
                target_packages=packages_to_check if not multiple else None
            ):
                logger.error(
                    "Failed to download the built rpm packages, skip install check"
                )
                # 下载失败也要落安装结论，避免评论里缺少 install 结果
                self._record_download_failure(
                    download_rpms,
                    multiple,
                    packages=packages if multiple else packages_to_check,
                )
                return False
            # Install the rpm compiled by the test project
            code, _, error = command(
                cmds=[
                    "bash",
                    self.install_cmds,
                    "install_rpms",
                    constant.DOWNLOAD_RPM_DIR,
                    self.platform_tail,
                ]
            )
            if code:
                install_cmd_failed = True
                logger.error(
                    f"install.sh install_rpms exited with code {code}, detail: {error}."
                )
        # Single package installation, then directly check the results and update
        if not multiple:
            return self._single_install_check(
                download_rpms,
                target_packages=packages_to_check,
                install_cmd_failed=install_cmd_failed,
            )

        return self._multiple_install_check(
            download_rpms, list(archive_rpms), install_cmd_failed=install_cmd_failed
        )


class UnifyBuildInstallVerify(InstallBase):
    """
    共享工程 single 构建的安装验证：
    - 产物从每个 Build 的 Job artifacts 下载（按 build_id 各自所属工程查询）；
    - 安装依赖源来自 conf/eulermaker_projects.yaml 的分组配置，
      不再读取工程的 BuildInfo.spec.bootstrapRepos。
    """

    def __init__(self, arch=None, target_branch=None, ignore=False, variant=None) -> None:
        super().__init__(arch, target_branch, ignore, variant)
        self._ebs = EulermakerApi()
        self._build_ids = []
        self._build_projects = {}

    def _resolve(self, url):
        return ebs_adapter.resolve_artifact_url(url, self._ebs.gateway).rstrip("/")

    def _project_of(self, build_id):
        """
        取某个 Build 所属工程（build 阶段按包所属分组落盘到 conf/config.yaml）。
        """
        project = self._build_projects.get(str(build_id))
        if not project:
            raise RuntimeError(
                f"No EulerMaker project recorded for build {build_id}: "
                "conf/config.yaml build_projects is missing"
            )
        return project

    def _repo_baseurl(self, url):
        """
        补全安装源 baseurl：支持 {arch} 占位符，否则在末尾追加 /{arch}。
        """
        url = self._resolve(url)
        if not url:
            return url
        if "{arch}" in url:
            return url.replace("{arch}", self._arch)
        return f"{url.rstrip('/')}/{self._arch}"

    def get_repo_content(self, repos):
        """
        Generate the dnf repo sections for the configured install dependency repos.
        """
        repo_content = ""
        for index, url in enumerate(repos or [], start=1):
            baseurl = self._repo_baseurl(url)
            if not baseurl:
                continue
            name = f"gate-{index}"
            repo_content += f"""
[{name}]
name={name}
baseurl={baseurl}
enabled=1
gpgcheck=0
"""
        return repo_content

    def update_repo(self, build_ids):
        """
        Generate the repo source for installation.

        安装依赖源完全来自 conf/eulermaker_projects.yaml：按本轮每个 Build 所属分组
        （everything / epol / factory）取并集，不再读取工程的
        BuildInfo.spec.bootstrapRepos。single 构建没有 RpmRepo，本轮产物另由
        Job artifacts 下载后生成本地仓。
        """
        if isinstance(build_ids, str):
            build_ids = [build_ids]
        self._build_ids = list(build_ids or [])
        self._build_projects = load_build_projects()
        if not self._build_ids:
            logger.error("No build ids available for repo configuration")
            return False

        try:
            projects = [self._project_of(build_id) for build_id in self._build_ids]
            repos = resolve_install_repos_for_projects(self._target_branch, projects)
        except RuntimeError as error:
            logger.error(f"Failed to resolve install repos: {error}")
            return False
        if not repos:
            logger.error(
                f"No install repo configured for branch {self._target_branch} "
                f"(projects: {sorted(set(projects))})"
            )
            return False
        logger.info(
            f"Install repos for projects {sorted(set(projects))}: {repos}"
        )

        repo_content = self.get_repo_content(repos)

        try:
            with open(
                os.path.join(config.workspace, "ci-tools.repo"), "w", encoding="utf-8"
            ) as file:
                file.write(repo_content)
            logger.info(repo_content)
            return True
        except IOError as error:
            logger.error(error)
            return False

    @staticmethod
    def _append_repo_rpm_map(map_key, filename):
        log_dir = os.path.join(constant.PROJECT_WORK_DIR, "install-logs")
        os.makedirs(log_dir, exist_ok=True)
        right_rpm = os.path.basename(filename).rsplit("-", 2)[0]
        with open(
            os.path.join(log_dir, "repo-rpm-map"), "a", encoding="utf-8"
        ) as file:
            file.write(f"{map_key}:{right_rpm}\n")

    def _build_excluded(self, build_id):
        """
        Whether every spec of the Build was excluded because the current arch
        is unsupported; such Builds produce no rpm by design.
        """
        try:
            project = self._project_of(build_id)
            build_info = call_with_retry(
                lambda project=project, build_id=build_id: self._ebs.get_build_info_or_none(
                    project, build_id
                ),
                f"get BuildInfo for build {build_id} in project {project}",
            )
        except (EulerMakerApiError, RuntimeError) as error:
            logger.warning(f"Failed to get BuildInfo for build {build_id}: {error}")
            return False
        spec_results = ((build_info or {}).get("status") or {}).get(
            "specResults"
        ) or {}
        if not isinstance(spec_results, dict) or not spec_results:
            return False
        # 106 为适配层映射出的 EXCLUDED（ArchUnsupported）
        return all(
            ebs_adapter.to_legacy_package_status(
                (result or {}).get("status")
            ) == 106
            for result in spec_results.values()
        )

    def _all_builds_excluded(self):
        """
        Whether every triggered Build is excluded for the current arch.
        Such Builds produce no rpm by design, so install check should be skipped.
        """
        if not self._build_ids:
            return False
        return all(self._build_excluded(build_id) for build_id in self._build_ids)

    def _download_from_job_artifacts(self, specs=None):
        count = 0
        failures = 0
        for build_id in self._build_ids:
            build_count = 0
            try:
                project = self._project_of(build_id)
                jobs = call_with_retry(
                    lambda project=project, build_id=build_id: self._ebs.list_build_jobs(
                        project, build_id
                    ),
                    f"list jobs for build {build_id} in project {project}",
                )
            except (EulerMakerApiError, RuntimeError) as error:
                logger.error(f"Failed to list jobs for build {build_id}: {error}")
                failures += 1
                continue
            for job in jobs:
                job_name = (job.get("metadata") or {}).get("name")
                if not job_name:
                    continue
                payload = ebs_adapter.parse_job_payload(job)
                labels = (job.get("metadata") or {}).get("labels") or {}
                package_name = (
                    payload.get("package_name")
                    or labels.get("ebs.io/package-name")
                    or ""
                )
                try:
                    artifacts = call_with_retry(
                        lambda project=project, job_name=job_name: self._ebs.list_job_artifacts(
                            project, job_name
                        ),
                        f"list artifacts for job {job_name} in project {project}",
                    )
                except EulerMakerApiError as error:
                    # 部分 Job（如准备/校验类）可能没有产物列表，不能直接判失败；
                    # 真正的产物缺失由最终下载数量与 rpm 下载失败数兜底
                    logger.warning(
                        f"Failed to list artifacts for job {job_name}: {error}"
                    )
                    continue
                for artifact in artifacts:
                    filename = artifact.get("fileName") or ""
                    # 源码包不需要安装，只下载二进制 rpm
                    if not filename.endswith(".rpm") or filename.endswith(
                        ".src.rpm"
                    ):
                        continue
                    if not (
                        filename.endswith(f".{self._arch}.rpm")
                        or filename.endswith(".noarch.rpm")
                    ):
                        continue
                    map_key = package_name or self._repo
                    if specs:
                        # 按 spec 名长度倒序匹配，避免 foo 抢先命中 foo-bar 的 rpm
                        for spec in sorted(specs, key=len, reverse=True):
                            if filename.startswith(f"{spec}-"):
                                map_key = spec
                                break
                    dest = os.path.join(constant.DOWNLOAD_RPM_DIR, filename)
                    try:
                        if not os.path.exists(dest):
                            self._ebs.download_artifact(
                                project,
                                job_name,
                                artifact.get("id"),
                                dest,
                            )
                    except EulerMakerApiError as error:
                        logger.error(
                            f"Failed to download artifact {filename}: {error}"
                        )
                        failures += 1
                        continue
                    self._append_repo_rpm_map(map_key, filename)
                    count += 1
                    build_count += 1
            if not build_count:
                if self._build_excluded(build_id):
                    # 该架构不支持该 Build 的所有 spec，按设计不会产生产物
                    logger.info(
                        f"Build {build_id} is excluded for arch {self._arch}, "
                        "skip artifact requirement"
                    )
                else:
                    # 单个 Build 完全没有产物时不能静默跳过，否则多包场景会漏检
                    logger.error(
                        f"Build {build_id} produced no rpm artifact, mark as failed"
                    )
                    failures += 1
        return count, failures

    def _download_rpms(self, target_packages: list = None):
        """
        Download built rpms from the Job artifacts of every triggered single build.
        Returns:
            bool: 是否所有构建产物都下载成功
        """
        os.makedirs(constant.DOWNLOAD_RPM_DIR, exist_ok=True)
        if not self._build_ids:
            logger.error("No build ids available for downloading rpm packages")
            return False
        count, failures = self._download_from_job_artifacts(specs=target_packages)
        if not count:
            logger.error(
                f"Failed to download any rpm from builds {self._build_ids}"
            )
            return False
        if failures:
            # 缺少任意 rpm 都会让安装检查失真，不能让部分下载失败被静默放过
            logger.error(
                f"Failed to download {failures} rpm artifact(s) from builds "
                f"{self._build_ids}"
            )
            return False
        # 同批构建的子包之间互相 Requires 时，需要把 rpms 目录作为本地仓才能解析
        self._enable_local_repo()
        return True

    def _create_local_repo(self):
        """
        Generate repodata for downloaded rpms so dnf can resolve dependencies
        between packages built by this gate.
        """
        tool = shutil.which("createrepo_c") or shutil.which("createrepo")
        if not tool:
            logger.warning(
                "createrepo/createrepo_c not found; local built rpms will not "
                "participate in dependency resolution"
            )
            return False
        code, _, error = command([tool, "-q", constant.DOWNLOAD_RPM_DIR])
        if code:
            logger.error(f"Failed to create local rpm repo: {error}")
            return False
        return True

    def _enable_local_repo(self):
        """
        Append the local rpm repository to ci-tools.repo after repodata is ready.
        """
        if not self._create_local_repo():
            return
        repo_file = os.path.join(config.workspace, "ci-tools.repo")
        try:
            with open(repo_file, "a", encoding="utf-8") as file:
                file.write(
                    "\n[built-local]\n"
                    "name=built-local\n"
                    f"baseurl=file://{constant.DOWNLOAD_RPM_DIR}\n"
                    "enabled=1\n"
                    "gpgcheck=0\n"
                )
            logger.info(
                f"Enabled local rpm repo: file://{constant.DOWNLOAD_RPM_DIR}"
            )
        except IOError as error:
            logger.error(f"Failed to enable local rpm repo: {error}")
