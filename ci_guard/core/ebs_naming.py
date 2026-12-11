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
EulerMaker 构建 ref 工具。

普通门禁共用固定工程，不再动态生成工程名；每次门禁对每个包触发一次
single Build，并通过 ``ebs.io/git-ref`` 指定完整 git ref。
"""


def pull_ref(platform, pr, template=None):
    """
    生成 PR 的完整 git ref。
    :param platform: 代码平台
    :param pr: PR 编号
    :param template: 可选的 ref 模板，需包含 {pr}
    :return: 完整 ref 字符串
    """
    if template:
        try:
            return template.format(pr=pr)
        except (KeyError, IndexError):
            pass
    platform = (platform or "").lower()
    if platform == "github":
        return f"refs/pull/{pr}/head"
    return f"refs/merge-requests/{pr}/head"


def branch_ref(branch):
    """
    生成分支完整 ref。
    """
    branch = str(branch or "master").strip()
    if branch.startswith("refs/"):
        return branch
    return f"refs/heads/{branch}"


__all__ = ("pull_ref", "branch_ref")
