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
EulerMaker Gateway HTTP 客户端（普通门禁专用）。

- 认证：机器账号（EULERMAKER_CLIENT_ID/EULERMAKER_CLIENT_SECRET）用
  POST /auth/machine-token 换 Token；也可直接注入 EULERMAKER_USER_TOKEN。
- 不使用密码登录：门禁不需要 /auth/login，preflight 也不要求该 operationId。
- 读接口按契约匿名调用（不携带 Authorization）：携带机器/Service 身份会被
  公开路由拒绝并返回 403 `identity is not allowed for this route`。
- 写接口（创建/中止构建）需要 Bearer Token。
"""
import atexit
import base64
import os
import sys
import time
from urllib.parse import quote

import requests
from conf import config
from logger import logger
from requests.exceptions import RequestException

AUTH_PREFIX = "/auth"
API_PREFIX = "/apis/ebs/v1"
ARTIFACT_PREFIX = "/artifacts/v1"

_RETRY_STATUS = frozenset({429, 500, 502, 503, 504})
_CREATE_BUILD_ATTEMPTS = 4
_METADATA_RETRY_ATTEMPTS = 3
_METADATA_RETRY_WAIT = 2
_REQUIRED_OPERATIONS = frozenset(
    {
        "postBuildsList",
        "getBuildsObject",
        "getBuildinfosObject",
        "getJobsList",
        "obtainMachineToken",
    }
)

# 进程级 API 统计，退出时统一输出
_SUMMARY = {
    "total": 0,
    "success": 0,
    "auth_refresh": 0,
    "retry": 0,
    "http4xx": 0,
    "http5xx": 0,
    "http403": 0,
    "http409": 0,
    "http422": 0,
    "rate_limited": 0,
}
_SUMMARY_REGISTERED = False


def _register_summary():
    global _SUMMARY_REGISTERED
    if _SUMMARY_REGISTERED:
        return
    _SUMMARY_REGISTERED = True

    def _dump():
        if "pytest" in sys.modules:
            return
        for handler in logger.handlers:
            stream = getattr(handler, "stream", None)
            if stream is not None and getattr(stream, "closed", False):
                return
        try:
            logger.info(
                "EULERMAKER_API_SUMMARY "
                + " ".join(f"{key}={value}" for key, value in _SUMMARY.items())
            )
        except Exception:  # noqa: BLE001 - 解释器退出阶段日志不可用时忽略
            pass

    atexit.register(_dump)


def _env_or_config(env_name, config_name, default=None):
    value = os.environ.get(env_name)
    if value not in (None, ""):
        return value
    value = getattr(config, config_name, None)
    if value not in (None, ""):
        return value
    return default


def _as_bool(value, default=True):
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() not in ("0", "false", "no", "off")


class EulerMakerApiError(RuntimeError):
    """
    Gateway 调用异常。携带状态码与响应摘要，便于门禁输出权限/契约诊断。
    """

    def __init__(self, message, status_code=None, path=None, body=None):
        self.status_code = status_code
        self.path = path
        self.body = body
        detail = f"{message}"
        if status_code is not None:
            detail += f" (status={status_code}, path={path})"
        if body:
            detail += f", body={str(body)[:500]}"
        super().__init__(detail)


def _is_transient_error(error):
    return error.status_code is None or error.status_code in _RETRY_STATUS


def call_with_retry(
    func,
    description,
    attempts=_METADATA_RETRY_ATTEMPTS,
    wait=_METADATA_RETRY_WAIT,
):
    """
    对 EulerMaker 元数据查询补充业务层重试。

    底层 _request 已做请求级重试，这里在其耗尽后再做一轮退避重试，
    仅重试网络异常/5xx/429 等瞬时错误，4xx 业务错误立即抛出。
    """
    for attempt in range(1, attempts + 1):
        try:
            return func()
        except EulerMakerApiError as error:
            if not _is_transient_error(error) or attempt >= attempts:
                raise
            delay = min(wait * (2 ** (attempt - 1)), 10)
            logger.warning(
                f"{description} failed (attempt {attempt}/{attempts}): {error}, "
                f"retry in {delay}s"
            )
            time.sleep(delay)


class EulermakerApi:
    """
    EulerMaker Gateway 客户端。
    """

    def __init__(self, gateway=None, token=None, verify=None, timeout=None):
        _register_summary()
        self.gateway = str(
            gateway
            or _env_or_config("EULERMAKER_GATEWAY", "eulermaker_gateway", "")
            or ""
        ).rstrip("/")
        self.public_gateway = str(
            _env_or_config(
                "EULERMAKER_PUBLIC_GATEWAY", "eulermaker_public_gateway", ""
            )
            or self.gateway
        ).rstrip("/")
        self.verify = (
            _as_bool(
                _env_or_config("EULERMAKER_TLS_VERIFY", "eulermaker_tls_verify", True),
                default=True,
            )
            if verify is None
            else verify
        )
        self.timeout = int(
            timeout
            or _env_or_config("EULERMAKER_TIMEOUT", "eulermaker_timeout", 30)
            or 30
        )
        self.client_id = _env_or_config(
            "EULERMAKER_CLIENT_ID", "eulermaker_client_id", ""
        )
        self.client_secret = _env_or_config(
            "EULERMAKER_CLIENT_SECRET", "eulermaker_client_secret", ""
        )
        self._static_token = (
            token
            or _env_or_config("EULERMAKER_USER_TOKEN", "eulermaker_user_token", "")
            or ""
        )
        self._token = self._static_token or None
        self._token_expires_at = 0.0 if not self._static_token else time.time() + 3600
        self._session = requests.Session()
        self._artifact_instances = {}

    # ------------------------------------------------------------------
    # 认证
    # ------------------------------------------------------------------
    def _ensure_token(self, force=False):
        if self._token and not force and time.time() < self._token_expires_at:
            return self._token

        if self._static_token and not force:
            self._token = self._static_token
            self._token_expires_at = time.time() + 3600
            return self._token

        if self.client_id and self.client_secret:
            basic = base64.b64encode(
                f"{self.client_id}:{self.client_secret}".encode("utf-8")
            ).decode("ascii")
            response = self._request(
                "post",
                f"{AUTH_PREFIX}/machine-token",
                json_body={},
                auth=False,
                basic=basic,
            )
            token = (response or {}).get("accessToken")
            expires_in = int((response or {}).get("expiresIn") or 300)
            if not token:
                raise EulerMakerApiError(
                    "Machine token response does not contain accessToken"
                )
            self._token = token
            self._token_expires_at = time.time() + max(expires_in - 30, 30)
            logger.info("Obtained EulerMaker Machine Token")
            return self._token

        if self._static_token:
            # 401 强制刷新时静态 token 无法换取新凭据：回退使用已配置的 token，
            # 让重试保留 401 原始状态码，而不是误报“无可用凭据”
            logger.warning(
                "EulerMaker token refresh requested but only a static token is "
                "configured; reuse the configured token"
            )
            self._token = self._static_token
            self._token_expires_at = time.time() + 3600
            return self._token

        raise EulerMakerApiError(
            "No usable EulerMaker credential: configure a machine account "
            "(EULERMAKER_CLIENT_ID/EULERMAKER_CLIENT_SECRET) with builds:create "
            "on the shared project, or inject EULERMAKER_USER_TOKEN. "
            "Password login is not used by the gate."
        )

    # ------------------------------------------------------------------
    # HTTP
    # ------------------------------------------------------------------
    def _url(self, path):
        if str(path).startswith("http"):
            return str(path)
        return f"{self.gateway}{path}"

    def _request(
        self,
        method,
        path,
        params=None,
        json_body=None,
        auth=True,
        allow_404=False,
        basic=None,
        retries=3,
    ):
        url = self._url(path)
        refreshed = False
        last_error = None
        attempt = 0

        while attempt < retries:
            attempt += 1
            headers = {}
            if basic:
                headers["Authorization"] = f"Basic {basic}"
            elif auth:
                headers["Authorization"] = f"Bearer {self._ensure_token()}"

            started = time.time()
            try:
                response = self._session.request(
                    method=method.upper(),
                    url=url,
                    params=params,
                    json=json_body,
                    headers=headers,
                    timeout=self.timeout,
                    verify=self.verify,
                )
            except RequestException as error:
                last_error = error
                logger.warning(
                    f"EulerMaker request failed: {method.upper()} {path} attempt "
                    f"{attempt}/{retries}: {error}"
                )
                if attempt < retries:
                    _SUMMARY["retry"] += 1
                    time.sleep(min(2 ** (attempt - 1), 10))
                    continue
                raise EulerMakerApiError(
                    f"EulerMaker request failed: {method.upper()} {path}: {error}"
                )

            status = response.status_code
            elapsed_ms = int((time.time() - started) * 1000)
            _SUMMARY["total"] += 1

            if status == 401 and auth and not refreshed:
                refreshed = True
                _SUMMARY["auth_refresh"] += 1
                logger.info("EulerMaker Token expired, refreshing once")
                self._ensure_token(force=True)
                # 刷新 token 的重试不占用 retries 预算：即使调用方传 retries=1，
                # 也能用新 token 重发一次，避免误报 exhausted retries
                attempt -= 1
                continue

            if status == 404 and allow_404:
                logger.info(
                    f"EulerMaker GET {path} -> 404 (allowed): {_body_text(response)}"
                )
                return None

            if status in _RETRY_STATUS and attempt < retries:
                _SUMMARY["retry"] += 1
                if status == 429:
                    _SUMMARY["rate_limited"] += 1
                else:
                    _SUMMARY["http5xx"] += 1
                wait = _retry_after(response) or min(2 ** (attempt - 1), 10)
                logger.warning(
                    f"EulerMaker {method.upper()} {path} -> {status}, retry in {wait}s"
                )
                time.sleep(wait)
                continue

            if 200 <= status < 300:
                _SUMMARY["success"] += 1
                logger.debug(
                    f"EulerMaker {method.upper()} {path} -> {status} in {elapsed_ms}ms"
                )
                if status == 204:
                    return {}
                return _parse_response(response)

            if 400 <= status < 500:
                _SUMMARY["http4xx"] += 1
                if status == 403:
                    _SUMMARY["http403"] += 1
                elif status == 409:
                    _SUMMARY["http409"] += 1
                elif status == 422:
                    _SUMMARY["http422"] += 1
            if status >= 500:
                _SUMMARY["http5xx"] += 1

            body = _body_text(response)
            raise EulerMakerApiError(
                f"EulerMaker {method.upper()} {path} failed",
                status_code=status,
                path=path,
                body=body,
            )

        raise EulerMakerApiError(
            f"EulerMaker {method.upper()} {path} exhausted retries: {last_error}"
        )

    # ------------------------------------------------------------------
    # Project
    # ------------------------------------------------------------------
    def get_project_or_none(self, project):
        return self._request(
            "get",
            f"{API_PREFIX}/projects/{quote(str(project), safe='')}",
            auth=False,
            allow_404=True,
        )

    def get_artifact_instance(self, project):
        """
        解析工程使用的 Artifact Manager 实例名。

        实例名来自工程注解 ``ebs.io/artifacts``（如 ``art-02``），
        未配置或为 ``default`` 时返回 None，沿用默认实例地址。
        """
        key = str(project)
        if key in self._artifact_instances:
            return self._artifact_instances[key]
        project_obj = self.get_project_or_none(key)
        metadata = (project_obj or {}).get("metadata") or {}
        annotations = metadata.get("annotations") or {}
        instance = str(annotations.get("ebs.io/artifacts") or "").strip()
        if instance in ("", "default"):
            instance = None
        self._artifact_instances[key] = instance
        return instance

    def _artifact_prefix(self, artifact_instance):
        instance = str(artifact_instance or "").strip().strip("/")
        if instance and instance != "default":
            return f"/{quote(instance, safe='')}"
        return ""

    # ------------------------------------------------------------------
    # Build / BuildInfo
    # ------------------------------------------------------------------
    def create_build(self, project, payload):
        """
        Create a Build.

        A 5xx/network failure leaves the write outcome unknown; confirm by name
        before retrying to avoid duplicate builds. The Build name is a UUID
        generated by CI, so a successful create can be found by GET.
        """
        path = (
            f"{API_PREFIX}/projects/{quote(str(project), safe='')}/builds"
        )
        build_name = ((payload or {}).get("metadata") or {}).get("name")
        last_error = None
        for attempt in range(1, _CREATE_BUILD_ATTEMPTS + 1):
            try:
                return self._request("post", path, json_body=payload, retries=1)
            except EulerMakerApiError as error:
                last_error = error
                status = error.status_code
                if (
                    status is not None
                    and 400 <= status < 500
                    and status not in (409, 429)
                ):
                    raise
                if status != 429 and build_name:
                    logger.warning(
                        f"Create build {build_name} outcome unknown ({error}), "
                        "checking whether it was created"
                    )
                    existing = self.get_build_or_none(project, build_name)
                    if existing:
                        logger.info(
                            f"Build {build_name} already exists after unknown "
                            "result, reuse it"
                        )
                        return existing
                if attempt >= _CREATE_BUILD_ATTEMPTS:
                    raise
                delay = min(_METADATA_RETRY_WAIT * (2 ** (attempt - 1)), 10)
                logger.warning(
                    f"Create build {build_name} failed "
                    f"(attempt {attempt}/{_CREATE_BUILD_ATTEMPTS}): {error}, "
                    f"retry in {delay}s"
                )
                time.sleep(delay)
        raise last_error

    def get_build(self, project, name, include_fields=None):
        params = {"includeFields": include_fields} if include_fields else None
        return self._request(
            "get",
            f"{API_PREFIX}/projects/{quote(str(project), safe='')}"
            f"/builds/{quote(str(name), safe='')}",
            params=params,
            auth=False,
        )

    def get_build_or_none(self, project, name, include_fields=None):
        params = {"includeFields": include_fields} if include_fields else None
        return self._request(
            "get",
            f"{API_PREFIX}/projects/{quote(str(project), safe='')}"
            f"/builds/{quote(str(name), safe='')}",
            params=params,
            auth=False,
            allow_404=True,
        )

    def list_builds(self, project, label_selector=None):
        items = []
        cont = None
        while True:
            params = {"limit": 100}
            if label_selector:
                params["labelSelector"] = label_selector
            if cont:
                params["continue"] = cont
            page = self._request(
                "get",
                f"{API_PREFIX}/projects/{quote(str(project), safe='')}/builds",
                params=params,
                auth=False,
            )
            items.extend((page or {}).get("items") or [])
            cont = ((page or {}).get("metadata") or {}).get("continue")
            if not cont:
                break
        return items

    def abort_build(self, project, name):
        return self._request(
            "post",
            f"{API_PREFIX}/projects/{quote(str(project), safe='')}"
            f"/builds/{quote(str(name), safe='')}/abort",
        )

    def get_build_info_or_none(self, project, name):
        return self._request(
            "get",
            f"{API_PREFIX}/projects/{quote(str(project), safe='')}"
            f"/buildinfos/{quote(str(name), safe='')}",
            auth=False,
            allow_404=True,
        )

    # ------------------------------------------------------------------
    # Job
    # ------------------------------------------------------------------
    def list_jobs(self, project, label_selector=None):
        items = []
        cont = None
        while True:
            params = {"limit": 100}
            if label_selector:
                params["labelSelector"] = label_selector
            if cont:
                params["continue"] = cont
            page = self._request(
                "get",
                f"{API_PREFIX}/projects/{quote(str(project), safe='')}/jobs",
                params=params,
                auth=False,
            )
            items.extend((page or {}).get("items") or [])
            cont = ((page or {}).get("metadata") or {}).get("continue")
            if not cont:
                break
        return items

    def list_build_jobs(self, project, build_name):
        return self.list_jobs(
            project, label_selector=f"ebs.io/build-name={build_name}"
        )

    # ------------------------------------------------------------------
    # Artifact Manager（公开只读）
    # ------------------------------------------------------------------
    def list_job_artifacts(self, project, job, artifact_instance=None):
        instance = (
            artifact_instance
            if artifact_instance is not None
            else self.get_artifact_instance(project)
        )
        response = self._request(
            "get",
            f"{self._artifact_prefix(instance)}{ARTIFACT_PREFIX}/projects/"
            f"{quote(str(project), safe='')}"
            f"/jobs/{quote(str(job), safe='')}/artifacts",
            auth=False,
        )
        if isinstance(response, dict):
            return response.get("items") or []
        return response or []

    def download_artifact(
        self, project, job, artifact_id, dest_path, artifact_instance=None
    ):
        instance = (
            artifact_instance
            if artifact_instance is not None
            else self.get_artifact_instance(project)
        )
        url = (
            f"{self.gateway}{self._artifact_prefix(instance)}"
            f"{ARTIFACT_PREFIX}/projects/"
            f"{quote(str(project), safe='')}/jobs/{quote(str(job), safe='')}"
            f"/artifacts/{quote(str(artifact_id), safe='')}/content"
        )
        return self.download_url(url, dest_path)

    def download_url(self, url, dest_path, retries=3):
        """
        流式下载公开 URL（仓库或 artifact）到本地文件。

        与 ``_request`` 保持一致：5xx/429 与网络异常按指数退避重试，
        避免瞬时故障直接让安装校验失败；失败时清理半截文件。
        """
        os.makedirs(os.path.dirname(dest_path) or ".", exist_ok=True)
        last_error = None
        for attempt in range(retries):
            completed = False
            try:
                with self._session.get(
                    url, stream=True, timeout=self.timeout, verify=self.verify
                ) as response:
                    status = response.status_code
                    if status != 200:
                        error = EulerMakerApiError(
                            "Download failed", status_code=status, path=url
                        )
                        if status in _RETRY_STATUS and attempt < retries - 1:
                            last_error = error
                            wait = _retry_after(response) or min(2 ** attempt, 10)
                            logger.warning(
                                f"Download {url} -> {status}, retry in {wait}s"
                            )
                            time.sleep(wait)
                            continue
                        raise error
                    with open(dest_path, "wb") as output:
                        for chunk in response.iter_content(chunk_size=1024 * 1024):
                            if chunk:
                                output.write(chunk)
                completed = True
                return dest_path
            except RequestException as error:
                last_error = error
                logger.warning(
                    f"Download {url} failed (attempt {attempt + 1}/{retries}): {error}"
                )
                if attempt < retries - 1:
                    time.sleep(min(2 ** attempt, 10))
                    continue
                raise EulerMakerApiError(f"Download failed: {url}: {error}")
            finally:
                if not completed and os.path.exists(dest_path):
                    try:
                        os.remove(dest_path)
                    except OSError:
                        pass
        raise EulerMakerApiError(
            f"Download failed after {retries} attempts: {url}: {last_error}"
        )

    # ------------------------------------------------------------------
    # 健康检查
    # ------------------------------------------------------------------
    def health(self):
        return self._request("get", "/healthz", auth=False)

    def preflight(self):
        """
        校验 Gateway 可用、包含普通门禁使用的 operationId，且机器账号/Token 可用。
        """
        self.health()
        spec = self._request("get", "/openapi.json", auth=False)
        if not isinstance(spec, dict):
            raise EulerMakerApiError("Invalid /openapi.json response")
        found = set()
        for methods in (spec.get("paths") or {}).values():
            if not isinstance(methods, dict):
                continue
            for operation in methods.values():
                if isinstance(operation, dict) and operation.get("operationId"):
                    found.add(operation["operationId"])
        missing = sorted(_REQUIRED_OPERATIONS - found)
        if missing:
            raise EulerMakerApiError(
                "EulerMaker Gateway is missing required operations: "
                + ", ".join(missing)
            )
        # 凭据预检：机器账号换 Token（或使用已注入的 Token），不走密码登录
        self._ensure_token()
        return True


def _parse_response(response):
    if not response.content:
        return {}
    content_type = response.headers.get("Content-Type", "")
    if "json" in content_type.lower():
        try:
            return response.json()
        except ValueError:
            pass
    try:
        return response.json()
    except ValueError:
        return response.text


def _body_text(response):
    try:
        return response.text
    except Exception:  # noqa: BLE001 - 诊断输出不能影响主流程
        return ""


def _retry_after(response):
    value = response.headers.get("Retry-After")
    if not value:
        return None
    try:
        return max(int(value), 1)
    except (TypeError, ValueError):
        return None


__all__ = ("EulerMakerApiError", "EulermakerApi")
