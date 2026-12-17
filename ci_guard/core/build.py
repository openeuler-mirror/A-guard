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
import datetime
import glob
import os
import time
import uuid
from abc import ABCMeta, abstractmethod
from pathlib import Path

import yaml
from api import Api
from api.atomgit import Atomgit
from api.eulermaker import EulermakerApi, EulerMakerApiError, call_with_retry
from conf import config
from logger import logger
from retrying import RetryError

from core import (
    ProcessRecords,
    ebs_adapter,
    extract_repo_pull,
)
from core.ebs_naming import branch_ref, pull_ref
from core.ebs_project import resolve_project, resolve_projects
from core.pull_link import Pull


def catch_error(func):
    def warp(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except (
            RetryError,
            AttributeError,
            IndexError,
            TypeError,
            RuntimeError,
            KeyError,
        ) as error:
            raise RuntimeError(f"An error occurred while building the package {error}")

    return warp


class BuildMeta(metaclass=ABCMeta):
    """
    Build abstract classes that define build methods, single-package builds, and multi-package builds
    """
    @abstractmethod
    def build(self):
        """
        Rpm package building
        """
        pass

    @abstractmethod
    def build_prep_single(self):
        """
        Single rpm build
        """
        pass

    @abstractmethod
    def build_prep_multi(self):
        """
        Multi rpm build
        """
        pass

    @staticmethod
    def _load_spec_name_mapping():
        """
        Load spec file name → actual spec package name mapping from yaml file.
        Returns:
            dict: mapping dict, e.g. {"foo": "bar"}. Empty dict if file not found or error.
        """
        mapping_file = Path(__file__).parents[1].joinpath("conf", "spec_name_mapping.yaml")
        if not mapping_file.exists():
            return {}
        try:
            with open(mapping_file, encoding="utf-8") as f:
                mapping = yaml.safe_load(f)
            return mapping if isinstance(mapping, dict) else {}
        except Exception as e:
            logger.warning(f"Failed to load spec name mapping file: {e}")
            return {}

    def _get_target_packages(self):
        """
        Get the list of package names corresponding to the .spec files changed in the PR.
        Applies spec_name_mapping.yaml to correct file names that differ from actual package names.
        Returns:
            List[str]: target package names, e.g. ["bar", "kernel-rt"]
        """
        spec_files = self._get_pr_spec_names()
        mapping = self._load_spec_name_mapping()
        if mapping:
            target_packages = [mapping.get(name, name) for name in spec_files]
            if target_packages != spec_files:
                logger.info(
                    f"Spec name mapping applied: {spec_files} → {target_packages}"
                )
            return target_packages
        return spec_files

    def _get_pr_spec_names(self):
        """
        Get raw spec file basenames changed in the PR (no name mapping).
        These are the packageRepos names used as Build targets.
        """
        try:
            atomgit_api = Atomgit(self.origin_package, owner=config.warehouse_owner)
            files = atomgit_api.get_pr_files(self.pr_num)
            if not files or not isinstance(files, list):
                return []
            return [
                os.path.basename(f.get("filename", ""))[:-5]
                for f in files
                if f.get("filename", "").endswith(".spec")
            ]
        except Exception as e:
            logger.warning(f"Failed to get PR changed files: {e}")
            return []

    def _map_variant_package(self, package_name):
        """
        Map a package name to its variant package name in build results.
        Only kernel packages with a variant (e.g. 64k) are affected.
        """
        if self.origin_package == "kernel" and self.variant:
            mapping = {
                "kernel": f"kernel-{self.variant}",
                "kernel-rt": f"kernel-rt-{self.variant}b",
            }
            return mapping.get(package_name, package_name)
        return package_name

    def filter_by_changed_specs(self, package_build_results):
        """
        Filter build results to only include packages corresponding to
        spec files changed in the PR.

        Falls back to original results if:
        - No spec files were changed
        - Filtered results are empty (mapping mismatch)

        Args:
            package_build_results: list or dict of build results
        Returns:
            Filtered build results
        """
        target_packages = self._get_target_packages()
        if not target_packages:
            logger.info("No changed spec files found, using all build results")
            return package_build_results

        variant_packages = [self._map_variant_package(p) for p in target_packages]
        logger.info(
            f"Target packages: {target_packages}, variant packages: {variant_packages}"
        )

        if isinstance(package_build_results, list):
            available_packages = {r.get("package") for r in package_build_results}
            filtered = [
                r for r in package_build_results
                if r.get("package") in variant_packages
            ]
        elif isinstance(package_build_results, dict):
            available_packages = set(package_build_results.keys())
            filtered = {
                k: v for k, v in package_build_results.items()
                if k in variant_packages
            }
        else:
            return package_build_results

        # If any variant package is not found in build results, mapping may be wrong,
        # fallback to all results to avoid silently dropping packages
        missing = set(variant_packages) - available_packages
        if missing:
            logger.warning(
                f"Target packages {variant_packages} not fully found in build results, "
                f"missing: {missing}, falling back to all results"
            )
            return package_build_results

        if not filtered:
            logger.warning(
                f"No build results match target packages {variant_packages}, "
                f"falling back to all results"
            )
            return package_build_results

        logger.info(f"Filtered build results by target packages: {variant_packages}")
        return filtered

    def _get_target_packages_for_polling(self):
        """
        Get the list of target package names to wait for during build polling.
        Based on PR changed spec files, mapped to package names.
        Returns empty list if no spec info available (fallback to waiting for all).
        """
        target_packages = self._get_target_packages()
        if not target_packages:
            return []
        return [self._map_variant_package(p) for p in target_packages]


class EbsBuildVerify(BuildMeta):
    """
    EulerMaker 共享工程构建验证。

    工程按 目标分支 + 包所属分组（everything / epol / factory）从
    ``conf/eulermaker_projects.yaml`` 解析（未映射的分支/分组直接失败），
    门禁不再创建/更新工程。
    每次门禁对每个目标包触发一次 ``single`` Build，并通过
    ``ebs.io/git-ref`` 指定 PR ref；依赖包使用分支 ref。每个包使用自己所属分组的
    工程，因此轮询/明细/落盘阶段都按 ``build_id -> 工程`` 逐个查询。
    """
    def __init__(
        self, pull_request, target_branch, arch, multiple, ignore=False, variant=None
    ) -> None:
        super(EbsBuildVerify).__init__()
        self.pull_request = pull_request
        self.target_branch = target_branch
        self.arch = arch
        self.multiple = multiple
        self.ignore = ignore
        self.variant = variant or config.variant
        self.platform = config.platform
        self.pull = Pull()
        self.api = Api()
        self.ebs = EulermakerApi()
        self.origin_package, self.pr_num = extract_repo_pull(pull_request)
        self.agent = "https://gh-proxy.test.osinfra.cn"

    # build_id -> 工程：同一轮门禁的包可能分属不同分组（不同工程）
    _build_projects = None

    def _record_build_project(self, build_id, project):
        """
        记录 build_id -> 工程，供轮询/明细/落盘阶段按 Build 各自工程查询。
        """
        if self._build_projects is None:
            self._build_projects = {}
        self._build_projects[str(build_id)] = str(project)

    def _project_of(self, build_id):
        """
        取某个 Build 所属工程，缺失时抛 RuntimeError（不允许回退到单一工程）。
        """
        project = (self._build_projects or {}).get(str(build_id))
        if not project:
            raise RuntimeError(
                f"No EulerMaker project recorded for build {build_id}: the build "
                "stage must record it via _record_build_project"
            )
        return project

    @property
    def platform_url(self):
        """
        platform url
        Returns:
            platform_url: github/gitee/atomgit
        """
        if self.platform == "github":
            return "https://github.com"
        elif self.platform == "gitee":
            return "https://gitee.com"
        else:
            return "https://atomgit.com"

    def _build_payload(self, package, ref, project):
        """
        Build one single-Build request payload.
        ``ebs.io/git-ref`` is only valid for single builds with exactly one package.
        """
        build_name = str(uuid.uuid4())
        payload = {
            "apiVersion": "ebs/v1",
            "kind": "Build",
            "metadata": {
                "name": build_name,
                "namespace": project,
                "labels": {
                    "ebs.io/target-arch": self.arch,
                    "ebs.io/build-type": "single",
                },
                "annotations": {"ebs.io/git-ref": ref},
            },
            "spec": {
                "arch": self.arch,
                "buildType": "single",
                "packages": [package],
            },
        }
        return build_name, payload

    def trigger_builds(self, build_specs):
        """
        Trigger one single Build per package.
        Args:
            build_specs: list of {"package": name, "ref": full_git_ref}
        Returns:
            list[str]: build names
        """
        build_ids = []
        for item in build_specs or []:
            package = item.get("package")
            if not package:
                continue
            ref = item.get("ref") or branch_ref(self.target_branch)
            # 每个包按自己所属分组（everything / epol / factory）选择工程；
            # 64k 包需要同时在 64k 工程和普通工程各触发一次构建
            for project in resolve_projects(self.target_branch, package):
                build_name, payload = self._build_payload(package, ref, project)
                try:
                    self.ebs.create_build(project, payload)
                except EulerMakerApiError as error:
                    raise RuntimeError(
                        f"Failed to trigger build for {package} in project "
                        f"{project}: {error}"
                    )
                self._record_build_project(build_name, project)
                logger.info(
                    f"Triggered EulerMaker build {build_name} for {package} ({ref}) "
                    f"in project {project}"
                )
                build_ids.append(build_name)
        if not build_ids:
            raise RuntimeError("No build was triggered: empty build spec list")
        return build_ids

    def _target_build_specs(self):
        """
        The PR package is the origin repository itself (packageRepos name).
        A repository may contain multiple spec files; Build targets the repository.
        """
        return [
            {
                "package": self.origin_package,
                "ref": pull_ref(self.platform, self.pr_num),
            }
        ]

    def _relation_build_specs(self, pr_number, repo):
        """
        Related PR packages, each built with its own PR ref.
        """
        relation_specs = []
        relations = self.pull.relation_verify(pr_number, repo)
        for relation_pr in relations.get("be_link_pr", list()):
            package = relation_pr.get("package")
            if not package:
                continue
            if not self._check_warehouse_exists(package):
                logger.info(f"This {package} repository does not exist")
                continue
            relation_specs.append(
                {
                    "package": package,
                    "ref": pull_ref(self.platform, relation_pr.get("pull")),
                }
            )
        return relation_specs

    def _depend_build_specs(self, depend_list):
        """
        Dependency packages use the target branch ref.
        """
        specs = []
        ref = branch_ref(self.target_branch)
        for package in depend_list or []:
            if not package:
                continue
            # 依赖分析输出的是 rpm 包名（如 python3-foo），而 Build 的
            # packages 必须精确等于 packageRepos[].name（仓库名，如 python-foo）。
            # 只替换开头的前缀；派生仓库名不存在时回退到原包名，避免依赖被静默漏掉
            repo_name = package
            if package.startswith("python3-"):
                repo_name = f"python-{package[len('python3-'):]}"
            candidates = [repo_name]
            if repo_name != package:
                candidates.append(package)
            repo_name = next(
                (name for name in candidates if self._check_warehouse_exists(name)),
                None,
            )
            if not repo_name:
                logger.info(f"This {package} repository does not exist")
                continue
            specs.append({"package": repo_name, "ref": ref})
        return specs

    @staticmethod
    def _merge_specs(*groups):
        """
        Merge build specs, keeping the first ref for each package.
        """
        merged = {}
        for group in groups:
            for item in group or []:
                package = item.get("package")
                if package and package not in merged:
                    merged[package] = item
        return list(merged.values())

    def _package_build_time(self, close_time, boot_time):
        """
        Calculates the compilation time of the package
        Args:
            close_time: build end time
            boot_time: build start time

        Returns:
            build_time: The build time of the package
        """
        build_time = 0
        try:
            if not boot_time or not close_time:
                return build_time
            boot_time = datetime.datetime.strptime(boot_time, "%Y-%m-%dT%H:%M:%S+0800")
            close_time = datetime.datetime.strptime(
                close_time, "%Y-%m-%dT%H:%M:%S+0800"
            )
            build_time = (close_time - boot_time).seconds
        except TypeError as error:
            logger.error(f"{boot_time} {close_time} Time parsing failed {error}")
        return build_time

    def query_project_detail_result(self, build_detail, build_ids):
        """
        Query the compilation details (log address and compilation time) of all builds.
        Args:
            build_detail: package build detail
            build_ids: triggered build names

        Returns:
            final_build_detail_results: final package build detail results
        """
        jobs_by_spec = {}
        for build_id in build_ids:
            project = self._project_of(build_id)
            jobs = call_with_retry(
                lambda project=project, build_id=build_id: self.ebs.list_build_jobs(
                    project, build_id
                ),
                f"list jobs for build {build_id} in project {project}",
            )
            for build_detail_result in ebs_adapter.legacy_jobs(jobs):
                source = build_detail_result["_source"]
                spec_name = source.get("spec_name")
                if spec_name:
                    # 同一包可能在多个工程各有一个 Job，全部保留
                    jobs_by_spec.setdefault(spec_name, []).append((source, project))

        def _pick_job(candidates, result):
            """
            同一包有多个 Job 时，失败结果优先取失败 Job 的日志链接。
            """
            if result == "failed":
                for source, project in candidates:
                    status = str(source.get("result") or "").strip().lower()
                    if status and status not in ("succeeded", "success"):
                        return source, project
            return candidates[0]

        final_build_detail_results = list()
        for _build_detail in build_detail:
            matched = jobs_by_spec.get(_build_detail["package"])
            if not matched:
                # 匹配不到 Job 时不能丢弃该包：除 excluded 外一律按失败处理，
                # 避免构建失败被静默剔除后整体误判成功
                if _build_detail.get("result") != "excluded":
                    logger.error(
                        f"Package {_build_detail['package']} has no matching "
                        "build job, mark as failed"
                    )
                    _build_detail["result"] = "failed"
                final_build_detail_results.append(_build_detail)
                continue
            source, project = _pick_job(matched, _build_detail.get("result"))
            try:
                artifact_instance = call_with_retry(
                    lambda project=project: self.ebs.get_artifact_instance(project),
                    f"get artifact instance for project {project}",
                )
            except (EulerMakerApiError, RuntimeError) as error:
                logger.warning(
                    f"Failed to resolve log url for package "
                    f"{_build_detail['package']} in project {project}: {error}"
                )
            else:
                _build_detail["log_url"] = ebs_adapter.job_log_url(
                    self.ebs.public_gateway,
                    project,
                    source.get("id"),
                    artifact_instance,
                )
            _build_detail["build_time"] = self._package_build_time(
                source.get("close_time"), source.get("boot_time")
            )
            final_build_detail_results.append(_build_detail)

        logger.info("Record the build ids in the configuration file.")
        self._record_build_ids(build_ids)
        return final_build_detail_results

    def query_build_project_result(self, build_ids):
        """
        Query the compilation results of multiple single builds.

        package build code interpretation:
                BLOCKED = 100 # build
                BUILDING = 101 # build
                SIGNING = 102 # build
                SUCCESS = 103 # build/install
                FAILED = 104 # build/install
                UNRESOLVABLE = 105 # build/install
                EXCLUDED = 106 # build/install
                ABORTED = 107 # build
                UNKNOWN = 108 # install
                CYCLE_SUCCESS = 109 # build/install
                CYCLE_FAILED = 110 # build/install
                OOM = 112 # build/install
        project build code interpretation:
                BUILDING = 200
                SUCCESS = 201
                FAILED = 202
                ABORTED = 203
                BLOCKED = 204
                EXCLUDED = 205
        Args:
            build_ids: triggered build names
        Returns:
            build_detail: package build detail
        """
        if isinstance(build_ids, str):
            build_ids = [build_ids]
        package_build_status_stop, project_build_status_stop = [
            103,
            104,
            105,
            106,
            107,
            112,
        ], [201, 202, 203, 205]
        package_statuses, project_statuses = [101], [200]
        logger.info("The packages under the project are building, please wait...")
        build_detail = []
        target_packages = self._get_target_packages_for_polling()
        if target_packages:
            logger.info(f"Polling will wait for target packages: {target_packages}")

        logged_packages = set()
        poll_start_time = time.time()
        last_wait_log_time = poll_start_time
        wait_log_interval = 300
        # EBS Job 固定 3h 超时，轮询最多等待 3h + 10min 缓冲
        max_wait_seconds = 3 * 60 * 60 + 600
        timed_out = False
        poll_failures = 0
        build_states = []
        # 日志链接查询节流：避免目标包始终无 Job 时每轮全量查询 Job 列表
        log_query_stopped = False
        last_log_query_time = 0.0
        log_query_interval = 60
        # Build 终态后 BuildInfo 可能尚未就绪，允许短暂重试，避免误判失败
        missing_build_info_rounds = 0
        # 状态连续不在已知范围内（未知 phase / specResult status）的轮询次数
        unknown_status_rounds = 0
        unknown_status_failure = False

        def _fetch_states():
            states = []
            unknown = []
            for build_id in build_ids:
                project = self._project_of(build_id)
                build_state = self.ebs.get_build(project, build_id)
                build_info = self.ebs.get_build_info_or_none(project, build_id)
                states.append(ebs_adapter.legacy_build(build_state, build_info))
                unknown.extend(ebs_adapter.unknown_statuses(build_state, build_info))
            return states, unknown

        def _merged_packages(states):
            """
            package -> 该包在所有 Build 中的状态列表。
            同一个包可能在多个工程各有一个 Build（64k 包），全部终态才算完成。
            """
            merged = {}
            for state in states:
                for package, detail in (
                    state.get("_source", {}).get("build_packages", {}) or {}
                ).items():
                    merged.setdefault(package, []).append(
                        detail.get("build", {}).get("status", 101)
                    )
            return merged

        def _try_get_log_urls():
            if len(logged_packages) >= len(target_packages):
                return
            try:
                for build_id in build_ids:
                    project = self._project_of(build_id)
                    jobs = self.ebs.list_build_jobs(project, build_id)
                    artifact_instance = self.ebs.get_artifact_instance(project)
                    for job in ebs_adapter.legacy_jobs(jobs):
                        source = job.get("_source", {})
                        spec_name = source.get("spec_name")
                        job_id = source.get("id")
                        if (
                            not spec_name
                            or not job_id
                            or spec_name in logged_packages
                        ):
                            continue
                        if target_packages and spec_name not in target_packages:
                            continue
                        public_log_url = ebs_adapter.job_log_url(
                            self.ebs.public_gateway,
                            project,
                            job_id,
                            artifact_instance,
                        )
                        logger.info(
                            f"The package '{spec_name}' build log==>'{public_log_url}'"
                        )
                        logged_packages.add(spec_name)
            except Exception as error:  # noqa: BLE001 - 日志链接失败不影响主流程
                logger.debug(f"Failed to collect build log urls: {error}")

        while package_statuses or project_statuses:
            if time.time() - poll_start_time >= max_wait_seconds:
                timed_out = True
                logger.error(
                    f"Build polling timed out after {max_wait_seconds // 3600} hours, "
                    "marking unfinished packages as failed"
                )
                break
            time.sleep(10)
            package_statuses = list()
            try:
                build_states, unknown_statuses = _fetch_states()
                poll_failures = 0
            except EulerMakerApiError as error:
                poll_failures += 1
                logger.warning(
                    f"Failed to query build status ({poll_failures}/6): {error}"
                )
                if poll_failures >= 6:
                    logger.error(
                        "Too many consecutive build status query failures, "
                        "stopping polling and marking as failed"
                    )
                    timed_out = True
                    break
                continue

            # 未知状态会被映射成非终态码，轮询永远等不到结束；连续 3 次则直接判失败
            if unknown_statuses:
                unknown_status_rounds += 1
                logger.warning(
                    "Build status is out of the known range "
                    f"({unknown_status_rounds}/3): {unknown_statuses}"
                )
                if unknown_status_rounds >= 3:
                    logger.error(
                        "Build status stayed out of the known range for 3 "
                        "consecutive queries, stopping polling and marking as failed"
                    )
                    unknown_status_failure = True
                    break
            else:
                unknown_status_rounds = 0
            logger.debug("the build states are {}".format(build_states))

            current_time = time.time()
            elapsed = current_time - poll_start_time
            if current_time - last_wait_log_time >= wait_log_interval:
                logger.info(
                    f"Build is still in progress, waited {int(elapsed // 60)} minutes..."
                )
                last_wait_log_time = current_time

            merged_packages = _merged_packages(build_states)
            # 依赖包/关联包是独立的 single Build，目标包完成不代表它们已完成；
            # 提前退出前必须确认所有 Build 都到达终态，否则未完成的包会被判为 unknown
            all_builds_done = all(
                state["_source"].get("status") in project_build_status_stop
                for state in build_states
            )

            # 日志链接按固定间隔节流，且所有 Build 终态后不再重复查询 Job 列表
            if (
                not log_query_stopped
                and current_time - last_log_query_time >= log_query_interval
            ):
                last_log_query_time = current_time
                if (
                    all_builds_done
                    and target_packages
                    and len(logged_packages) < len(target_packages)
                ):
                    log_query_stopped = True
                    logger.warning(
                        "All builds reached terminal state, stop querying job log urls"
                    )
                else:
                    _try_get_log_urls()

            if target_packages:
                target_done = all(
                    bool(merged_packages.get(pkg))
                    and all(
                        status in package_build_status_stop
                        for status in merged_packages[pkg]
                    )
                    for pkg in target_packages
                )
                if target_done and all_builds_done:
                    logger.info(
                        f"Target packages {target_packages} all reached terminal "
                        "state, exiting polling early"
                    )
                    package_statuses = []
                    project_statuses = []
                    break
                # Build 已终态但 BuildInfo 未就绪时短暂宽限，避免终态瞬间 404 误判失败
                if (
                    all_builds_done
                    and not target_done
                    and missing_build_info_rounds < 3
                ):
                    missing_build_info_rounds += 1
                    logger.warning(
                        "All builds reached terminal state but BuildInfo is not "
                        f"ready yet, retry ({missing_build_info_rounds}/3)"
                    )
                    package_statuses = [101]
                    continue

            for statuses in merged_packages.values():
                for status in statuses:
                    if status not in package_build_status_stop:
                        package_statuses.append(status)
            project_statuses = [
                state["_source"].get("status")
                for state in build_states
                if state["_source"].get("status") not in project_build_status_stop
            ]

        merged_packages = _merged_packages(build_states)
        for build_package, statuses in merged_packages.items():
            if any(status in [104, 105, 107, 108, 110, 112] for status in statuses):
                # 同一包有多个 Build 时，任一失败即失败
                resulte = "failed"
            elif all(status in [103, 109] for status in statuses):
                resulte = "success"
            elif all(status == 106 for status in statuses):
                resulte = "excluded"
            elif any(
                status not in package_build_status_stop for status in statuses
            ):
                resulte = (
                    "failed" if (timed_out or unknown_status_failure) else "unknown"
                )
            else:
                # 终态混合（如一个 excluded 一个 success）：未全部成功，按失败处理
                resulte = "failed"
            build_detail.append(
                {"package": build_package, "arch": self.arch, "result": resulte}
            )
        if target_packages:
            # 期望的变更包必须出现在结果中，缺失时按失败处理，避免误判成功
            for package in target_packages:
                if package in merged_packages:
                    continue
                logger.error(
                    f"Target package {package} is missing from BuildInfo, "
                    "mark as failed"
                )
                build_detail.append(
                    {"package": package, "arch": self.arch, "result": "failed"}
                )
        logger.info("Full compilation results completed")
        logger.info(f"the build detail is {build_detail}")
        return build_detail

    def _record_build_ids(self, build_ids):
        """
        record build ids for the install/download stages
        """
        try:
            yaml_path = Path(__file__).parents[1].joinpath("conf", "config.yaml")
            with open(yaml_path, encoding="utf-8") as file:
                content = yaml.load(file.read(), Loader=yaml.SafeLoader)
            content["build_id"] = build_ids[0]
            content["build_ids"] = list(build_ids)
            # install / license 按每个 Build 各自所属分组对应的工程查询产物
            content["build_projects"] = dict(self._build_projects or {})
            with open(yaml_path, "w", encoding="utf-8") as f:
                yaml.dump(data=content, stream=f, allow_unicode=True)
        except (FileNotFoundError, yaml.YAMLError) as error:
            raise RuntimeError(f"data write yaml error {error}")

    def _check_warehouse_exists(self, package_name):
        """
        Check whether the warehouse exists
        Args:
            package_name: package_name

        Returns:
            True or False: Presence returns true Non-existent returns false
        """
        if self.api._get(
            f"{self.platform_url}/{config.warehouse_owner}/{package_name}", text=True
        ):
            return True
        return False

    # 快速验证流程预置build_id（不实际触发新的编译），键为架构或架构-variant，比如
    # QUICK_VERIFY_BUILD_IDS = {
    #     "x86_64": "8c66251e-a68a-11f1-b034-fa163e4741d2",
    #     "aarch64": "92d127f0-a68a-11f1-b48c-fa163e4741d2",
    #     "aarch64-64k": "917ff2d2-a68a-11f1-b48c-fa163e4741d2",
    # }
    # QUICK_VERIFY_BUILD_IDS为空时会实际触发新的编译
    QUICK_VERIFY_BUILD_IDS = {}

    def _quick_verify_build_id(self):
        arch_key = f"{self.arch}-{self.variant}" if self.variant else self.arch
        build_id = self.QUICK_VERIFY_BUILD_IDS.get(arch_key)
        if not build_id:
            return None
        logger.info(
            f"Quick verify mode enabled, skip triggering build, "
            f"use preset build_id: {build_id}"
        )
        return [build_id]

    def build_prep_single(self):
        """
        Single-package build process: fan out one single Build per package.
        Raises:
            RuntimeError: The package triggered compilation failure

        Returns:
            packages_build_results: packages build results
        """
        if config.platform == "gitee" and not self._check_warehouse_exists(
            self.origin_package
        ):
            raise RuntimeError(f"This {self.origin_package} repository does not exist")

        build_specs = self._merge_specs(
            self._target_build_specs(),
            self._relation_build_specs(self.pr_num, self.origin_package),
        )
        logger.info("================= start build =================")
        build_ids = self._quick_verify_build_id()
        if build_ids:
            # 预置 build_id 不经过 trigger_builds，按 PR 包所属分组补记工程
            project = resolve_project(self.target_branch, self.origin_package)
            logger.warning(
                f"Quick verify build ids {build_ids} are assumed to live in project "
                f"{project} (group of {self.origin_package})"
            )
            for build_id in build_ids:
                self._record_build_project(build_id, project)
        else:
            build_ids = self.trigger_builds(build_specs)
        build_detail = self.query_build_project_result(build_ids)
        packages_build_results = self.query_project_detail_result(
            build_detail, build_ids
        )
        logger.info("================= build finished =================")
        return packages_build_results

    def build_prep_multi(self, depend_list):
        """
        Multi-package build: fan out one single Build per changed/related/depend package.
        Args:
            depend_list: a list of dependent packages

        Raises:
            RuntimeError: The package triggered build failure

        Returns:
            build_detail: package build result
        """
        build_specs = self._merge_specs(
            self._target_build_specs(),
            self._relation_build_specs(self.pr_num, self.origin_package),
            self._depend_build_specs(depend_list),
        )
        logger.info(
            f"Triggering {len(build_specs)} single builds for multi-package check"
        )
        build_ids = self.trigger_builds(build_specs)
        build_detail = self.query_build_project_result(build_ids)
        packages_results = self.query_project_detail_result(build_detail, build_ids)
        build_detail = dict()
        for packages_result in packages_results:
            _result = dict(
                build_result=packages_result.get("result"),
                log_url=packages_result.get("log_url"),
            )
            build_detail.update({packages_result.get("package"): _result})
        return build_detail

    def _correct_excluded_by_support_arch(self, package_build_results):
        """
        对构建失败的包，读取 per-spec support_arch 文件：
        当前 arch 不在该 spec 的支持列表 → 结果为因架构不支持而失败，修正为 excluded。
        """
        support_arch_map = self._load_support_arch_map()
        if not support_arch_map:
            return package_build_results

        base_arch = self.arch.split("_64k")[0] if "_64k" in self.arch else self.arch

        def _correct_one(package, result):
            spec_name = package
            support_content = support_arch_map.get(spec_name)
            if support_content is None:
                return result
            # 按空白拆分后做精确成员检查，避免子串误匹配（如 aarch64 命中 aarch64_64k）
            supported_arches = support_content.split()
            if result in ["failed", "unresolvable"] and base_arch not in supported_arches:
                logger.info(
                    "package %s failed on %s but ExclusiveArch not support, "
                    "correct to excluded", package, base_arch
                )
                return "excluded"
            return result

        if isinstance(package_build_results, dict):
            corrected = {}
            for pkg, res in package_build_results.items():
                corrected[pkg] = dict(res)
                corrected[pkg]["build_result"] = _correct_one(pkg, res.get("build_result"))
            return corrected
        if isinstance(package_build_results, list):
            corrected = []
            for item in package_build_results:
                item = dict(item)
                item["result"] = _correct_one(
                    item.get("package"), item.get("result")
                )
                corrected.append(item)
            return corrected
        return package_build_results

    def _get_excluded_packages(self, package_build_results):
        """
        从构建结果中提取被判定为 excluded（ExclusiveArch 不支持当前架构）的包名。
        这些包没有构建产物，不应参与后续 install/oecp 阶段。
        """
        excluded_packages = set()
        if isinstance(package_build_results, dict):
            for pkg, res in package_build_results.items():
                if res.get("build_result") == "excluded":
                    excluded_packages.add(pkg)
        elif isinstance(package_build_results, list):
            for item in package_build_results:
                if item.get("result") == "excluded":
                    excluded_packages.add(item.get("package"))
        return excluded_packages

    def _load_support_arch_map(self):
        """
        读取当前工作目录下所有 support_arch_* 文件。
        兼容两种文件名：ci-guard.sh 下载的带 {repo}_{prid}_ 前缀文件，
        以及 comment.sh/验证环境中的不带前缀文件。
        Returns:
            dict: {spec_base_name: "x86_64 aarch64 ..."}，无文件时返回空 dict
        """
        support_arch_map = {}
        for f in glob.glob("*support_arch_*"):
            spec_name = os.path.basename(f).split("support_arch_")[-1]
            if not spec_name:
                continue
            try:
                with open(f, "r") as sf:
                    support_arch_map[spec_name] = sf.readline().strip()
            except IOError:
                logger.warning("failed to read support_arch file: %s", f)
        return support_arch_map

    def build(self):
        """
        The package compiles the entire process
        Returns:
            check_result: The result of the entire process of package build
        """
        process_record = ProcessRecords(self.origin_package, self.pr_num)
        if self.multiple:
            depend_list, _ = process_record.depend()
            steps = "multi_build_check"
            try:
                package_build_results = self.build_prep_multi(depend_list)
            except Exception as error:
                # EBS 工程操作/编译触发阶段异常（如无权限更新工程、Gateway 调用失败）：
                # 打印 error 并按构建失败返回，确保评论文件能记录 build_check 失败结果
                logger.error(f"Multi package build failed: {error}")
                package_build_results = []
        else:
            steps = "single_build_check"
            try:
                package_build_results = self.build_prep_single()
            except Exception as error:
                # 同上：构建准备阶段任何异常都收敛为构建失败
                logger.error(f"Single package build failed: {error}")
                package_build_results = []
        # 按 PR 实际变更的 spec 文件过滤编译结果
        package_build_results = self.filter_by_changed_specs(package_build_results)
        # 关键修正：因 ExclusiveArch 不支持当前架构而失败的包 → 修正为 excluded
        package_build_results = self._correct_excluded_by_support_arch(
            package_build_results
        )
        result_field, package_build_resultes = (
            ("build_result", list(package_build_results.values()))
            if isinstance(package_build_results, dict)
            else ("result", package_build_results)
        )
        if not package_build_resultes:
            # 构建未真正执行（查询无数据）时结果为空，不能误判为成功
            current_result = "failed"
            logger.error(
                "No package build results returned, build may not have actually executed"
            )
        else:
            current_result_judge = any(
                package_build_result.get(result_field) not in ["success", "excluded"]
                for package_build_result in package_build_resultes
            )
            current_result = "failed" if current_result_judge else "success"
        if current_result == "failed":
            logger.error(f"Package build failed:{package_build_results}")
        check_result = dict(
            build_detail=package_build_results, current_result=current_result
        )
        process_record.update_check_options(steps=steps, check_result=check_result)
        target_packages = self._get_target_packages()
        if target_packages:
            # 因 ExclusiveArch 不支持当前架构而 excluded 的包没有构建产物，
            # 不应参与后续 install/oecp 阶段，从 target_packages 中剔除
            excluded_packages = self._get_excluded_packages(package_build_results)
            if excluded_packages:
                target_packages = [
                    p for p in target_packages
                    if self._map_variant_package(p) not in excluded_packages
                ]
                logger.info(
                    "Excluded packages (ExclusiveArch not supported) removed from "
                    "target_packages: %s", sorted(excluded_packages)
                )
            if target_packages:
                process_record.update_check_options(
                    steps="target_packages",
                    check_result=dict(packages=target_packages),
                )
        return check_result


class BuildVerify:
    """
    Package compilation factory functions
    """

    def __init__(
        self, pull_request, target_branch, arch, multiple, ignore=False, variant=None
    ) -> None:
        self.pull_request = pull_request
        self.target_branch = target_branch
        self.arch = arch
        self.multiple = multiple
        self.ignore = ignore
        self.variant = variant

    def build(self):
        """
        Factory function general entry
        Raises:
            RuntimeError: The build platform selection error

        Returns:
            check_result: The result of the entire process of package compilation
        """
        buildverify = EbsBuildVerify(
            self.pull_request, self.target_branch, self.arch, self.multiple, self.ignore, variant=self.variant
        )
        check_result = buildverify.build()
        build_details = check_result.get("build_detail")
        if isinstance(build_details, dict):
            build_details = list(build_details.values())
        for build_detail in build_details or []:
            package_name = build_detail.get("package")
            log_url = build_detail.get("log_url")
            if not log_url:
                continue
            logger.info(f"The package '{package_name}' build log==>'{log_url}'")
        return check_result
