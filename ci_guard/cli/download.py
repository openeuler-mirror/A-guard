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
import http.client
import os
import re
import shutil
import time
import urllib.error
import urllib.request

import click

from conf import config
from logger import logger

# github 平台的文件服务器路径带 -github 后缀，其他平台无后缀
_GITHUB_PLATFORM_TAIL = "-github"
_RPM_HREF = re.compile(r'href="([^"?]+\.rpm)"', re.IGNORECASE)
# 同一地址下载失败时的重试次数与间隔，避免瞬时失败直接跳过 oecp
_MAX_ATTEMPTS = 3
_RETRY_WAIT_SECONDS = 10
# 截断传输会抛 http.client.IncompleteRead（HTTPException，不是 OSError），
# 必须一并纳入重试，否则该场景会直接抛栈而不是同地址重试
_RETRYABLE_ERRORS = (urllib.error.URLError, OSError, http.client.HTTPException)


def _old_rpm_release_url(package, arch):
    """
    CI 文件服务器上的旧包（归档包）目录地址。

    形如：
    http://{files_server}/src-openeuler{platform_tail}/{branch}/
    0X080480000XC0000000/{package}/{arch}{variant_suffix}/
    """
    files_server = getattr(config, "files_server", None)
    branch = getattr(config, "branch", None)
    if not files_server or not branch:
        return None
    platform_tail = (
        _GITHUB_PLATFORM_TAIL
        if getattr(config, "platform", None) == "github"
        else ""
    )
    variant = getattr(config, "variant", None)
    variant_suffix = f"_{variant}" if variant else ""
    return (
        f"http://{files_server}/src-openeuler{platform_tail}/{branch}/"
        f"0X080480000XC0000000/{package}/{arch}{variant_suffix}/"
    )


def _with_retry(func, description):
    """
    同一地址重试，避免第一次瞬时失败就直接跳过。
    """
    for attempt in range(1, _MAX_ATTEMPTS + 1):
        try:
            return func()
        except _RETRYABLE_ERRORS as error:
            if attempt >= _MAX_ATTEMPTS:
                raise
            logger.warning(
                f"{description} failed (attempt {attempt}/{_MAX_ATTEMPTS}): "
                f"{error}; retry in {_RETRY_WAIT_SECONDS}s"
            )
            time.sleep(_RETRY_WAIT_SECONDS)


def _list_rpms(release_url):
    """
    列出旧包目录下的 rpm 文件名（解析 HTML 目录索引的 href）。
    目录为空也视为一次可重试的失败，避免文件服务器尚未同步时直接跳过 oecp。
    """
    def fetch():
        with urllib.request.urlopen(release_url, timeout=60) as response:
            html = response.read().decode("utf-8", errors="replace")
        names = {os.path.basename(href) for href in _RPM_HREF.findall(html)}
        names = sorted(name for name in names if name)
        if not names:
            raise urllib.error.URLError(f"No rpm in {release_url}")
        return names

    return _with_retry(fetch, f"List archive rpms from {release_url}")


def _clear_old_rpms(dest_dir):
    """
    清除整个旧包目录。

    上层 ci-guard.sh 依据 old_rpms 内是否存在 rpm 决定是否执行 oecp，
    只清理本次下载的文件会让之前残留的旧包继续参与对比，导致结果失真。
    """
    shutil.rmtree(dest_dir, ignore_errors=True)


def _download(url, dest):
    def fetch():
        try:
            with urllib.request.urlopen(url, timeout=300) as response:
                with open(dest, "wb") as output:
                    shutil.copyfileobj(response, output, length=1024 * 1024)
        except BaseException:
            # 清理半截文件，避免下次因文件已存在被误判为下载成功
            if os.path.exists(dest):
                os.remove(dest)
            raise

    _with_retry(fetch, f"Download {url}")


def ebs_binary_rpm_download(package, arch):
    """
    Download the archive binary package for oecp comparison from the CI server.
    :param package: package name (repository name in ci-guard.sh)
    :param arch: system architecture
    """
    dest_dir = os.path.join(config.workspace, "old_rpms")
    os.makedirs(dest_dir, exist_ok=True)

    release_url = _old_rpm_release_url(package, arch)
    if not release_url:
        logger.error(
            "files_server or branch is not configured; cannot locate the "
            f"archive rpms of {package}"
        )
        _clear_old_rpms(dest_dir)
        return

    logger.info(f"Download archive rpms for {package} from {release_url}")
    try:
        filenames = _list_rpms(release_url)
    except _RETRYABLE_ERRORS as error:
        logger.error(f"Failed to list archive rpms from {release_url}: {error}")
        _clear_old_rpms(dest_dir)
        return

    count = 0
    for filename in filenames:
        dest = os.path.join(dest_dir, filename)
        if os.path.exists(dest):
            count += 1
            continue
        try:
            _download(f"{release_url}{filename}", dest)
        except _RETRYABLE_ERRORS as error:
            logger.error(f"Failed to download {filename}: {error}")
            # 缺任意一个旧包都会让 oecp 结果失真：清除整个 old_rpms 目录，
            # 让上层据此跳过本次对比
            _clear_old_rpms(dest_dir)
            logger.error(
                f"Archive rpms of {package} are incomplete, abort oecp comparison"
            )
            return
        count += 1

    if count:
        logger.info(f"Downloaded {count} archive rpm(s) for {package}")
    else:
        logger.error(f"Failed to download any archive rpm for {package}")


@click.command("download", help="Download binary package")
@click.option("-p", "--package", help="Package name")
@click.option(
    "-a",
    "--arch",
    help="System architecture",
    type=click.Choice(["x86_64", "aarch64"], case_sensitive=False),
    default="x86_64",
    show_default=True,
    required=True,
)
def download_rpm(package, arch):
    """
    Download binary packages for oecp comparison
    :param package: package name
    :param arch: system architecture
    """
    click.echo("Start download binary rpm")
    ebs_binary_rpm_download(package, arch)


__all__ = ("download_rpm",)
