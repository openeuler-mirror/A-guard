#! /usr/bin/env python
# coding=utf-8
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
# ******************************************************************************

import re


class CompareVersion:
    @staticmethod
    def vr_compare(x_version, comparison_operator, y_version):
        def fields(version):
            if ":" not in version:
                version = "0:" + version
            return version.split("-")

        def compare_field(left, right):
            left_parts = re.split(r"[.:]", left)
            right_parts = re.split(r"[.:]", right)
            for x, y in zip(left_parts, right_parts):
                if x == y:
                    continue
                if x.isdigit() and y.isdigit() and not x.startswith("0") and not y.startswith("0"):
                    x, y = int(x), int(y)
                if x != y:
                    return 1 if x > y else -1
            return len(left_parts) - len(right_parts)

        left, right = fields(x_version), fields(y_version)
        for x_field, y_field in zip(left, right):
            order = compare_field(x_field, y_field)
            if order:
                break
        else:
            order = len(left) - len(right)

        if order < 0:
            return comparison_operator in ("LT", "LE")
        if order > 0:
            return comparison_operator in ("GT", "GE")
        return comparison_operator in ("EQ", "LE", "GE")
