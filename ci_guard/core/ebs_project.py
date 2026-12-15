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
EulerMaker 工程 / 安装依赖源解析（build / install / license 共用）。

唯一配置来源：``conf/eulermaker_projects.yaml``::

    branches:
      <目标分支>:
        package_lists:            # 包归属判定来源（openeuler/release-management 仓库内路径）
          epol: master/openEuler-Epol/pckg-mgmt.yaml
          factory: master/openEuler-Factory/pckg-mgmt.yaml
        kernel64k_packages:       # 64k 内核及相关包（显式包名，不走 release-management）
          - kernel
        groups:                   # 分组 -> 工程 + 安装依赖源
          everything: {project: ..., repos: [...]}
          epol: {project: ..., repos: [...]}
          factory: {project: ..., repos: [...]}
          kernel64k: {project: ..., repos: [...]}

- 包归属分组：命中 kernel64k_packages 的包同时属于 kernel64k 和普通分组（两个工程各构建
  一次）；普通分组判定为命中 factory 列表 -> factory；否则命中 epol 列表 -> epol；
  都没命中 -> everything（默认分组，并输出告警）。
- 分组决定构建打到哪个工程：一个工程只对应一个 distro/buildArches，分错组会把 PR
  构建到错误的 distro，因此分组列表拉取失败时直接抛 RuntimeError（fail-closed）。
- 安装依赖源完全由本文件配置，不再读取工程的 ``BuildInfo.spec.bootstrapRepos``；
  一次门禁涉及多个分组时取并集（去重，顺序 everything -> epol -> factory -> kernel64k）。
- 分支未配置时抛 RuntimeError，不做任何兜底。
"""
import base64
import os
import time
from pathlib import Path
from urllib.parse import quote

import requests
import yaml
from conf import config
from logger import logger

_CONF_DIR = Path(__file__).parents[1].joinpath("conf")
_PROJECT_MAP_FILE = _CONF_DIR.joinpath("eulermaker_projects.yaml")
_CONFIG_FILE = _CONF_DIR.joinpath("config.yaml")

GROUP_EVERYTHING = "everything"
GROUP_EPOL = "epol"
GROUP_FACTORY = "factory"
GROUP_KERNEL64K = "kernel64k"
# 安装源合并顺序：everything -> epol -> factory -> kernel64k
GROUPS = (GROUP_EVERYTHING, GROUP_EPOL, GROUP_FACTORY, GROUP_KERNEL64K)
# 分组命中优先级：factory > epol > everything（everything 为默认分组）
# kernel64k 不在此列：它由本文件 kernel64k_packages 显式包名判定，优先级最高
_GROUP_PRIORITY = (GROUP_FACTORY, GROUP_EPOL)

# 包归属列表来源：openeuler/release-management（匿名 AtomGit contents API）
_RELEASE_MGMT_OWNER = "openeuler"
_RELEASE_MGMT_REPO = "release-management"
_RELEASE_MGMT_API = "https://api.atomgit.com/api/v5/repos/{owner}/{repo}/contents/{path}"
_DEFAULT_PACKAGE_LIST_REF = "master"
_PACKAGE_LIST_TIMEOUT = 30
_PACKAGE_LIST_ATTEMPTS = 3
_PACKAGE_LIST_MAX_RETRY_AFTER = 30

# 进程内缓存：(ref, path) -> (包名集合, 归一化包名集合)
_PACKAGE_LIST_CACHE = {}


def _read_yaml(path):
    with open(path, encoding="utf-8") as file:
        return yaml.safe_load(file) or {}


def load_branch_configs():
    """
    读取 目标分支 -> 分组配置 映射。

    文件缺失、解析失败或结构不符时返回空 dict，由 _branch_config 报错。
    """
    if not _PROJECT_MAP_FILE.exists():
        logger.warning(f"Project mapping file not found: {_PROJECT_MAP_FILE}")
        return {}
    try:
        content = _read_yaml(_PROJECT_MAP_FILE)
    except (OSError, yaml.YAMLError) as error:
        logger.warning(f"Failed to load {_PROJECT_MAP_FILE.name}: {error}")
        return {}
    branches = content.get("branches") if isinstance(content, dict) else None
    if not isinstance(branches, dict):
        logger.warning(f"{_PROJECT_MAP_FILE.name} has no valid 'branches' mapping")
        return {}
    return {
        str(branch): branch_config
        for branch, branch_config in branches.items()
        if branch and isinstance(branch_config, dict)
    }


def _branch_config(branch=None):
    """
    取目标分支的分组配置，未配置时抛 RuntimeError（无兜底）。
    """
    branch = str(branch or getattr(config, "branch", "") or "").strip()
    configs = load_branch_configs()
    branch_config = configs.get(branch)
    if not branch_config:
        raise RuntimeError(
            f"EulerMaker project is not configured for branch '{branch}': add "
            f"'{branch}' to conf/{_PROJECT_MAP_FILE.name} "
            f"(branches.<branch>.groups). Mapped branches: {sorted(configs) or 'none'}"
        )
    return branch, branch_config


def _groups(branch, branch_config):
    """
    归一化 groups：{分组名: {"project": 工程名, "repos": [安装源]}}。
    """
    groups = branch_config.get("groups")
    if not isinstance(groups, dict) or not groups:
        raise RuntimeError(
            f"conf/{_PROJECT_MAP_FILE.name} has no valid 'groups' for branch '{branch}'"
        )
    normalized = {}
    for name, group in groups.items():
        if not name or not isinstance(group, dict):
            continue
        project = str(group.get("project") or "").strip()
        if not project:
            continue
        repos = group.get("repos") or []
        if isinstance(repos, str):
            repos = [repos]
        normalized[str(name)] = {
            "project": project,
            "repos": [str(repo).strip() for repo in repos if str(repo).strip()],
        }
    if not normalized:
        raise RuntimeError(
            f"conf/{_PROJECT_MAP_FILE.name} has no group with a valid 'project' "
            f"for branch '{branch}'"
        )
    return normalized


def _group_entry(branch, groups, group):
    entry = groups.get(group)
    if not entry:
        raise RuntimeError(
            f"Group '{group}' of branch '{branch}' has no project configured in "
            f"conf/{_PROJECT_MAP_FILE.name}"
        )
    return entry


def _as_paths(value):
    if not value:
        return []
    if isinstance(value, str):
        return [value]
    return [str(item) for item in value if item]


def _normalize_name(name):
    return str(name).strip().lower().replace("_", "-")


def _parse_package_list(response, path):
    """
    解析 release-management 的 pckg-mgmt.yaml 响应，返回包名集合。
    """
    try:
        data = response.json()
    except ValueError as error:
        raise RuntimeError(f"Package list '{path}' response is not json: {error}")
    if isinstance(data, list):
        raise RuntimeError(f"Package list path '{path}' is a directory, not a file")
    content = data.get("content") if isinstance(data, dict) else None
    if content:
        try:
            raw = base64.b64decode(content).decode("utf-8")
        except (ValueError, UnicodeDecodeError) as error:
            raise RuntimeError(
                f"Package list '{path}' content is not valid base64/utf-8: {error}"
            )
    else:
        download_url = data.get("download_url") if isinstance(data, dict) else None
        if not download_url:
            raise RuntimeError(f"Package list '{path}' response has no content")
        try:
            raw = requests.get(
                download_url, timeout=_PACKAGE_LIST_TIMEOUT
            ).text
        except requests.RequestException as error:
            raise RuntimeError(
                f"Failed to download package list '{path}': {error}"
            )
    try:
        document = yaml.safe_load(raw) or {}
    except yaml.YAMLError as error:
        raise RuntimeError(f"Package list '{path}' is not valid yaml: {error}")
    packages = document.get("packages") if isinstance(document, dict) else None
    if not isinstance(packages, list):
        raise RuntimeError(f"Package list '{path}' has no 'packages' list")
    names = {
        str(item["name"]).strip()
        for item in packages
        if isinstance(item, dict) and item.get("name")
    }
    return names


def _package_list_headers():
    """
    优先携带门禁已注入的 AtomGit 读 token。

    匿名 contents API 走平台 p_repoRobot 账号，高峰期会返回 429
    （10W 次/小时），会让分组判定 fail-closed 误伤门禁。
    """
    token = (
        getattr(config, "atomgit_token", "")
        or os.environ.get("GITCODE_TOKEN_READ", "")
        or ""
    )
    return {"Authorization": f"Bearer {token}"} if token else {}


def _retry_after(response):
    value = (getattr(response, "headers", None) or {}).get("Retry-After")
    try:
        return min(max(int(value), 1), _PACKAGE_LIST_MAX_RETRY_AFTER)
    except (TypeError, ValueError):
        return None


def _fetch_package_list(path, ref):
    """
    拉取 release-management 的包归属列表，返回 (包名集合, 归一化包名集合)。

    拉取/解析失败直接抛 RuntimeError：分组判错会把 PR 构建到错误的 distro。
    """
    key = (ref, path)
    cached = _PACKAGE_LIST_CACHE.get(key)
    if cached is not None:
        return cached
    url = _RELEASE_MGMT_API.format(
        owner=_RELEASE_MGMT_OWNER,
        repo=_RELEASE_MGMT_REPO,
        path=quote(str(path), safe="/"),
    )
    last_error = None
    headers = _package_list_headers()
    for attempt in range(1, _PACKAGE_LIST_ATTEMPTS + 1):
        wait = None
        try:
            response = requests.get(
                url,
                params={"ref": ref},
                timeout=_PACKAGE_LIST_TIMEOUT,
                headers=headers,
            )
        except requests.RequestException as error:
            last_error = error
        else:
            if response.status_code == 200:
                names = _parse_package_list(response, path)
                result = (names, {_normalize_name(name) for name in names})
                _PACKAGE_LIST_CACHE[key] = result
                logger.info(
                    f"Loaded {len(names)} package name(s) from "
                    f"{_RELEASE_MGMT_OWNER}/{_RELEASE_MGMT_REPO}:{path} (ref={ref})"
                )
                return result
            if headers and response.status_code in (401, 403):
                # 读 token 无权访问该公开仓时回退匿名，避免把鉴权问题变成门禁失败
                logger.warning(
                    f"AtomGit read token rejected for {path} "
                    f"(status={response.status_code}), retry anonymously"
                )
                headers = {}
                continue
            last_error = f"status={response.status_code}, body={response.text[:200]}"
            wait = _retry_after(response)
        if attempt < _PACKAGE_LIST_ATTEMPTS:
            time.sleep(wait or 2 * attempt)
    raise RuntimeError(
        f"Failed to load package list '{path}' (ref={ref}) from "
        f"{_RELEASE_MGMT_OWNER}/{_RELEASE_MGMT_REPO}: {last_error}"
    )


def _match_package(package_list, package):
    """
    :return: "exact" / "loose" / None
    """
    names, normalized = package_list
    if package in names:
        return "exact"
    if _normalize_name(package) in normalized:
        return "loose"
    return None


def _explicit_package_list(packages):
    """
    本文件内显式维护的包名列表 -> (包名集合, 归一化包名集合)。
    """
    names = {str(item).strip() for item in _as_paths(packages) if str(item).strip()}
    return names, {_normalize_name(name) for name in names}


def _resolve_listed_group(branch, branch_config, package):
    """
    按 release-management 包列表解析分组（factory > epol，未命中归 everything）。
    """
    package_lists = branch_config.get("package_lists") or {}
    ref = str(branch_config.get("package_list_ref") or _DEFAULT_PACKAGE_LIST_REF)
    for group in _GROUP_PRIORITY:
        for path in _as_paths(package_lists.get(group)):
            matched = _match_package(_fetch_package_list(path, ref), package)
            if matched == "exact":
                logger.info(
                    f"Package '{package}' belongs to group '{group}' (matched {path})"
                )
                return group
            if matched == "loose":
                logger.warning(
                    f"Package '{package}' matched {path} only after name "
                    f"normalization (case/underscore), treat as group '{group}'"
                )
                return group
    logger.warning(
        f"Package '{package}' is not listed in any package list of branch "
        f"'{branch}', default to group '{GROUP_EVERYTHING}'"
    )
    return GROUP_EVERYTHING


def resolve_groups(branch=None, package=None):
    """
    解析包本次门禁需要构建的分组列表。

    命中 kernel64k_packages 的包需要同时构建 64k 工程和普通分组工程，
    因此返回 [kernel64k, <普通分组>]；其余包只返回普通分组。

    :param branch: PR 目标分支，缺省取 config.branch
    :param package: 包名（src-openeuler 仓库名）
    :return: 分组名列表
    """
    branch, branch_config = _branch_config(branch)
    package = str(package or "").strip()
    if not package:
        raise RuntimeError("package name is required to resolve the EulerMaker group")
    groups = []
    matched = _match_package(
        _explicit_package_list(branch_config.get("kernel64k_packages")), package
    )
    if matched:
        logger.info(
            f"Package '{package}' also belongs to group '{GROUP_KERNEL64K}' "
            f"(matched kernel64k_packages, {matched})"
        )
        groups.append(GROUP_KERNEL64K)
    listed = _resolve_listed_group(branch, branch_config, package)
    if listed not in groups:
        groups.append(listed)
    return groups


def resolve_group(branch=None, package=None):
    """
    解析包的主分组（命中 kernel64k_packages 时为 kernel64k）。

    需要全部构建分组时用 resolve_groups。

    :param branch: PR 目标分支，缺省取 config.branch
    :param package: 包名（src-openeuler 仓库名）
    :return: 分组名
    """
    return resolve_groups(branch, package)[0]


def resolve_projects(branch=None, package=None):
    """
    解析包本次门禁需要构建的工程名列表（按分组顺序，去重）。

    :param branch: PR 目标分支，缺省取 config.branch
    :param package: 包名（src-openeuler 仓库名）
    :return: 工程名列表
    """
    branch, branch_config = _branch_config(branch)
    groups = _groups(branch, branch_config)
    projects = []
    for group in resolve_groups(branch, package):
        entry = _group_entry(branch, groups, group)
        if entry["project"] not in projects:
            projects.append(entry["project"])
    logger.info(
        f"EulerMaker projects for branch '{branch}' package '{package}': {projects}"
    )
    return projects


def resolve_project(branch=None, package=None):
    """
    解析包本次门禁的主工程名（按分支 + 包所属分组）。
    """
    return resolve_projects(branch, package)[0]


def resolve_install_repos(branch=None, package=None):
    """
    解析单个包所属分组的安装依赖源列表。
    """
    branch, branch_config = _branch_config(branch)
    group = resolve_group(branch, package)
    entry = _group_entry(branch, _groups(branch, branch_config), group)
    return list(entry["repos"])


def resolve_install_repos_for_projects(branch, projects):
    """
    按本轮涉及的所有工程反查分组，取安装依赖源并集（去重）。

    :param branch: PR 目标分支
    :param projects: 本轮各 Build 使用的工程名列表
    :return: 安装依赖源 URL 列表
    """
    branch, branch_config = _branch_config(branch)
    groups = _groups(branch, branch_config)
    groups_by_project = {}
    for name, entry in groups.items():
        groups_by_project.setdefault(entry["project"], set()).add(name)
    wanted = set()
    for project in projects or []:
        names = groups_by_project.get(str(project))
        if not names:
            raise RuntimeError(
                f"EulerMaker project '{project}' is not configured under branch "
                f"'{branch}' in conf/{_PROJECT_MAP_FILE.name}"
            )
        wanted.update(names)
    ordered = [name for name in GROUPS if name in wanted]
    ordered.extend(sorted(name for name in wanted if name not in GROUPS))
    repos, seen = [], set()
    for name in ordered:
        for url in groups[name]["repos"]:
            if url in seen:
                continue
            seen.add(url)
            repos.append(url)
    return repos


def _read_config_yaml():
    try:
        with open(_CONFIG_FILE, encoding="utf-8") as file:
            content = yaml.load(file.read(), Loader=yaml.SafeLoader) or {}
    except (OSError, yaml.YAMLError) as error:
        logger.error(f"Failed to read {_CONFIG_FILE.name}: {error}")
        return {}
    if not isinstance(content, dict):
        logger.error(f"{_CONFIG_FILE.name} is not a mapping")
        return {}
    return content


def load_build_ids():
    """
    读取 build 阶段落盘的 build_ids（兼容只有单个 build_id 的情况）。

    :return: build 名称列表，读取失败时返回空列表
    """
    content = _read_config_yaml()
    build_ids = content.get("build_ids") or []
    if not build_ids and content.get("build_id"):
        build_ids = [content["build_id"]]
    if isinstance(build_ids, str):
        build_ids = [build_ids]
    return [str(build_id) for build_id in build_ids if build_id]


def load_build_projects():
    """
    读取 build 阶段落盘的 build_id -> 工程 映射。

    install / license 必须按每个 Build 各自所属分组对应的工程查询产物。

    :return: {build_id: project}，缺失时返回空 dict（由调用方 fail-closed）
    """
    content = _read_config_yaml()
    projects = content.get("build_projects") or {}
    if not isinstance(projects, dict):
        logger.error(f"{_CONFIG_FILE.name} build_projects is not a mapping")
        return {}
    return {
        str(build_id): str(project)
        for build_id, project in projects.items()
        if build_id and project
    }


__all__ = (
    "GROUP_EVERYTHING",
    "GROUP_EPOL",
    "GROUP_FACTORY",
    "GROUP_KERNEL64K",
    "GROUPS",
    "load_branch_configs",
    "resolve_group",
    "resolve_groups",
    "resolve_project",
    "resolve_projects",
    "resolve_install_repos",
    "resolve_install_repos_for_projects",
    "load_build_ids",
    "load_build_projects",
)