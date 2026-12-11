# ccb 迁移到 EulerMaker Gateway 接口替换方案（按分支 + 包分组映射工程版）

> 依据：EulerMaker Gateway 的 OpenAPI 3.0.3 契约（`GET /openapi.json`）与当前仓库全部 `ccb` 调用点。
>
> **策略变更（2026-11-28，已确认）**：
> 1. 普通门禁使用**预先创建好的 EulerMaker 工程**，门禁**不再创建/更新/清空工程**。
> 2. **每次 PR 门禁 = 触发一次 EulerMaker 构建**。由于 Build 接口只有 `single` 支持 `ebs.io/git-ref` 覆盖源码引用，门禁对**每个目标仓库各触发一次 `single` Build**：PR 仓库/关联 PR 仓库使用各自的 PR ref，依赖仓库使用目标分支 ref，最后汇总多个 Build 的结果。
> 3. 其他前提保持不变：普通门禁一次性硬替换、不保留 ccb 兜底；不改变 PR 评论格式、`records-course` 格式与退出码语义。
>
> **后续修订（2026-12-10，已落地）**：
> 1. **按分支映射工程**：一个工程只对应一个 distro/buildArches，因此改为 `conf/eulermaker_projects.yaml` 作为唯一来源；分支未映射时门禁直接失败，不再提供兜底工程参数 `eulermaker_project`。（2026-12-11 起细化为“分支 + 包分组”，见下方修订。）
> 2. **只认机器账号/Token**：门禁不再使用密码登录（删除 `/auth/providers` 探测与 `/auth/login`）；`preflight` 的必需 operationId 去掉 `login`/`oauthProviders`，并在预检时真实换取一次机器 Token（或使用注入的 `EULERMAKER_USER_TOKEN`）。
> 3. **license 检查对象改为本轮产物**：遍历 `build_ids → jobs → artifacts`，把 rpm（二进制包与 `*.src.rpm`）的内容地址列表提交 `licenseCheckNew`；判定只认 `SUCCESS`。
> 4. **源码包不安装**：安装阶段跳过 `*.src.rpm`（`core/install.py` 与 `core/install.sh` 双重过滤），但源码包仍参与 license 检查。
> 5. **热补丁链路整体删除**：`core/hotpatch.py`、`make_hotpatch.sh`、`conf/ebs_config.yaml` 与 `hotpatch` 命令均已移除，仅保留 `verify_meta`；仓库内不再有任何 ccb 调用。
> 6. **地基工程（ground project）逻辑删除**：安装依赖不再查询 RpmRepo（2026-12-11 起依赖源改由 `conf/eulermaker_projects.yaml` 配置，见下方修订第 3 条，原“仅取 `BuildInfo.spec.bootstrapRepos`”已废止）。
>
> **后续修订（2026-12-11，已落地）**：
> 1. **按包分组触发不同工程**：everything / epol / factory 三个分组各用一个工程。分组由 `openeuler/release-management` 的 `pckg-mgmt.yaml` 判定（命中 factory → factory；否则命中 epol → epol；都没命中 → everything 并告警）。PR 包、关联包、依赖包各自按所属分组选工程。
> 2. **分组列表读取 fail-closed**：通过 AtomGit contents API 读取，优先携带门禁已注入的读 token（`GITCODE_TOKEN_READ` / `atomgit_token`），401/403 回退匿名；拉取或解析失败直接失败——分错组会把 PR 构建到错误的 distro。
> 3. **安装依赖源改为配置项**：不再读取工程的 `BuildInfo.spec.bootstrapRepos`，完全由 `conf/eulermaker_projects.yaml` 的 `groups.<分组>.repos` 提供：everything 只配 everything 源，epol 配 everything + epol，factory 配 everything + epol + factory；一次门禁涉及多个分组时取并集（去重，顺序 everything → epol → factory）。baseurl 由代码追加 `/{arch}`（也支持 `{arch}` 占位符）。
> 4. **`build_id → 工程` 落盘**：build 阶段把每个 Build 所属工程写入 `conf/config.yaml` 的 `build_projects`；install / license 按各自工程查询 Job 与 artifacts，缺失时 fail-closed（不再回退到单一工程）。
>
> **实施状态：代码已按本方案（含上述修订）落地**（详见第 9 节与附录 A）。

---

## 1. 目标与范围

### 1.1 目标

- 删除普通门禁中的全部 `ccb` 调用，改为 Gateway HTTP。
- 使用按分支映射的预置工程触发构建，不再有“按 PR 动态建工程/传包”的动作。
- 保持门禁语义：单包/多包/关联 PR 的编译结果、日志链接、安装验证、旧包下载。
- 热补丁链路整体删除，仓库内不再保留 ccb 调用。

### 1.2 不在范围

- Gateway 侧代码实现与各分支工程的前置创建（由运维执行）。
- `oecp`、MySQL、文件服务器、AtomGit API 等非 EBS 依赖。

> 热补丁（`core/hotpatch.py`、`make_hotpatch.sh`）原计划不在范围、继续使用 ccb；2026-12-10 修订为**整体删除**，仅保留 `verify_meta`。

### 1.3 关键约束（源码确认）

- `single` Build 必须恰好一个 package、必须省略 `spec.publish`，且可使用 `ebs.io/git-ref`（完整 ref）。
- 非 single Build 不支持 `ebs.io/git-ref`；`spec.packages` 必须属于工程的 `spec.packageRepos`。
- Build 名称必须是 canonical lowercase UUID；必须写 `ebs.io/target-arch`、`ebs.io/build-type` 标签。
- `single` 不创建 RpmRepo/正式仓，构建产物只能从 Artifact Manager 的 Job artifacts 获取。
- Job `spec.timeoutSeconds` 固定 10800（3h），Project/BuildInfo 无覆盖字段。
- `POST /projects` 只允许 User；本方案不再调用该接口，因此不依赖 `projects:create`。但创建 Build 仍需要 `builds:create` 权限，且 Service Token 的 `MachineAccount.spec.projects` 必须包含对应分支的工程名。
- 认证只用机器账号 `POST /auth/machine-token`（`EULERMAKER_CLIENT_ID/EULERMAKER_CLIENT_SECRET`）或直接注入 `EULERMAKER_USER_TOKEN`；门禁不再使用 `/auth/login` 与 `/auth/providers`，也不复用 ccb OAuth 账号。

---

## 2. Ops 前置条件（上线前必须完成）

1. 按分支 + 包分组创建 EulerMaker 工程（一个工程只对应一个 distro/buildArches）：
   - `metadata.name` 写入 `conf/eulermaker_projects.yaml` 的 `branches.<目标分支>.groups.<everything|epol|factory>.project`；未映射的分支/分组门禁直接失败（无兜底工程）；
   - `spec.distro`、`spec.buildArches` 必须覆盖该分支的 distro 与架构；
   - `spec.packageRepos` 必须覆盖所有门禁可能构建的仓库名（PR 包、关联包、依赖包）；
   - `spec.defaultRef` 建议为目标分支完整 ref；
   - `spec.buildPayload` 预置宏（含 64k 等 variant 宏）；`spec.bootstrapRepos` 仅供构建期依赖，安装阶段不再读取；
   - 如需门禁专属资源池，由 Ops/Admin 设置 `ebs.io/build-purpose=gating`。
2. 为 CI 准备凭据（机器账号或预签发 Token，二选一）：
   - 机器账号：注入 `EULERMAKER_CLIENT_ID/EULERMAKER_CLIENT_SECRET`，`MachineAccount.spec.projects` 精确包含该分支全部分组工程名，权限含 `builds:create`；
   - 预签发 Token：注入 `EULERMAKER_USER_TOKEN`，此时不再用机器账号换 Token。
   - 门禁不再支持密码登录；`preflight` 会真实换取/校验一次 Token，缺凭据直接失败。
3. 配置安装依赖源（`conf/eulermaker_projects.yaml` 的 `groups.<分组>.repos`）：
   - 安装阶段的基础依赖完全来自该配置（不再读取工程的 `spec.bootstrapRepos`，地基工程已删除）；
   - everything 只配 everything 源；epol 配 everything + epol；factory 配 everything + epol + factory；
   - 源地址必须能按 `{baseurl}/{arch}/repodata/repomd.xml` 访问（部分仓在仓名后还有子仓层级，例如 `openEuler-master:factory/openEuler%3Amainline/`）；
   - 门禁读 token（`GITCODE_TOKEN_READ`）需能访问 `openeuler/release-management`（分组列表读取）。
   - SBOM license 检查使用本轮每个 Build 的 Job artifacts **rpm 内容地址列表**（`{public_gateway}/artifacts/v1/projects/{project}/jobs/{job}/artifacts/{id}/content`），由门禁枚举后提交。

---

## 3. 接口与命令映射

### 3.1 命令 → 接口

| 旧 ccb 动作 | 新实现 | 说明 |
| --- | --- | --- |
| `ccb create/update projects`、`my_specs+/-` | **删除** | 工程由 Ops 预先创建，门禁不再读写 `packageRepos` |
| `ccb build-single packages=p` | `POST /apis/ebs/v1/projects/{shared}/builds` | 每个仓库一个 Build：`buildType=single`、`packages=[repo]`、`ebs.io/git-ref=<ref>` |
| `ccb build build_type=full` | 同上，逐仓库扇出 | PR 仓库用 PR ref，关联 PR 用各自 PR ref，依赖仓库用分支 ref |
| `ccb select builds` | `GET /projects/{shared}/builds/{name}` + `GET /projects/{shared}/buildinfos/{name}` | 工程级 phase + 包级 `specResults` |
| `ccb select jobs` | `GET /projects/{shared}/jobs?labelSelector=ebs.io/build-name=<name>` | 日志 job 与耗时 |
| `ccb download`（安装） | Artifact Manager `GET /artifacts/v1/projects/{p}/jobs/{job}/artifacts` + `.../{id}/content` | single 产物逐个下载 |
| `ccb download`（归档旧包） | CI 文件服务器目录：`http://{files_server}/src-openeuler{platform_tail}/{branch}/0X080480000XC0000000/{package}/{arch}{variant_suffix}/` | 解析目录 HTML 的 `href`，下载 `*.rpm` |
| `ccb select rpm_repos` | **删除** | 地基工程（ground project）逻辑已移除，不再查询 RpmRepo |
| `ccb query -f job_id`、`published_status`、`makehotpatch` | **删除** | 热补丁链路整体删除，仅保留 `verify_meta` |

### 3.2 ref 规则

| 场景 | ref |
| --- | --- |
| 当前 PR 的变更包 | `refs/merge-requests/<pr>/head`（GitHub 为 `refs/pull/<pr>/head`） |
| 关联 PR 的包 | 关联 PR 的 `refs/merge-requests/<pull>/head` |
| 依赖包 | `refs/heads/<target_branch>` |

> 包名使用工程 `packageRepos[].name`（即仓库名）；PR 变更的 spec 文件名只用于结果过滤与 `spec_name_mapping.yaml` 校正，不作为 Build 的 package 名。

---

## 4. 构建流程

```
[1] POST /auth/machine-token（机器账号）；或直接使用注入的 EULERMAKER_USER_TOKEN
[2] 确定 PR 仓库（pull link 中的 repo）
[3] 组装构建清单（每项 = 仓库名 + ref）：
      当前 PR 仓库（PR ref）
      + 关联 PR 仓库（各自 PR ref）
      + 多包场景的依赖仓库（分支 ref）
      同仓库去重，优先 PR ref
[4] 对清单中每个仓库 POST /projects/{project}/builds（project = 该包所属分组的工程）：
      metadata.name = UUID
      metadata.namespace = 该包所属分组（everything/epol/factory）的工程
      labels: ebs.io/target-arch, ebs.io/build-type=single
      annotations: ebs.io/git-ref = ref
      spec: {arch, buildType: single, packages: [repo]}
[5] 轮询（10s），按每个 Build 各自工程：
      GET /projects/{project}/builds/{id}
      GET /projects/{project}/buildinfos/{id}
      GET /projects/{project}/jobs?labelSelector=ebs.io/build-name=<id>
      所有 Build 终态 / 目标包终态提前退出 / 最长 3h10m
[6] 汇总 build_packages → records-course → PR 评论
```

关键点：

- **不再创建/更新工程**，`packageRepos` 由 Ops 预置；若包不在工程中，Build 创建会 422，门禁判失败并输出诊断。
- `single` 不受“同工程同架构非 single 未终态返回 409”的并发限制，重复触发不会互相阻塞。
- 构建名 UUID 生成后，创建 Build 若遇 5xx/网络异常，先用名称 `GET` 确认，避免重复构建。
- 轮询状态映射沿用适配层：Build phase → 旧工程级码；BuildInfo `specResults` → 旧包级码。
- 日志地址：`{gateway}/artifacts/v1/projects/{project}/jobs/{job}/logs/content`（公开只读）。
- `build_id → 工程` 落盘到 `conf/config.yaml` 的 `build_projects`，install / license 按各自工程查询，缺失时 fail-closed。

---

## 5. 安装验证

```
[1] 从 config.yaml 读取 build_ids 与 build_projects（本轮全部 single Build 及其工程）
[2] 按 build_projects 反查分组，取 conf/eulermaker_projects.yaml 中各分组 repos 的并集
[3] 生成 ci-tools.repo：
      - [gate-N]              baseurl=配置源 + /{arch}（不再读取 BuildInfo.spec.bootstrapRepos）
      - [built-local]         产物下载完成后追加，baseurl=file://{WORKSPACE}/rpms
[4] 产物下载：
      遍历每个 Build 的 Job（labelSelector=ebs.io/build-name）
      → GET /artifacts/v1/projects/{p}/jobs/{job}/artifacts
      → 过滤 .rpm/.noarch/.{arch}.rpm，跳过 *.src.rpm（源码包不安装）→ .../{id}/content
      → 写 install-logs/repo-rpm-map
[5] dnf localinstall + 隔离验证（install.sh 逻辑不变）
```

- `single` 没有 RpmRepo，安装验证不再依赖项目正式仓。
- 安装的基础依赖必须能从 `eulermaker_projects.yaml` 配置的源获得；否则 dnf 会报缺依赖，属于前置配置问题。
- 源码包（`*.src.rpm`）不下载、不安装；license 检查仍会覆盖源码包。
- spec 级下载概念已不适用：每个 Build 就是一个包，按 Build 的 Job artifacts 下载即可。

---

## 6. 归档旧包（oecp）

```
[1] 旧包目录：http://{files_server}/src-openeuler{platform_tail}/{branch}/
      0X080480000XC0000000/{package}/{arch}{variant_suffix}/
[2] GET 目录索引，解析 href 中的 *.rpm（github 平台 platform_tail=-github）
[3] 下载到 WORKSPACE/old_rpms；随后 oecp 与 WORKSPACE/rpms（本轮新包）对比
[4] 目录不可访问或为空：明确 error，跳过 oecp（不使用本轮新包冒充旧包）
```

- 旧包来自 CI 文件服务器的归档目录，与 `ci_server_dir` 的 scp 路径一致（HTTP 侧不带 `/repo/openeuler` 前缀）。
- scp 与 HTTP 目录列举/下载均对同一地址重试 3 次（间隔 10s），仍失败才跳过 oecp。
- 旧包来源与 EulerMaker 仓库（ground 等）无关，不依赖其 repodata。
- `spec_name_mapping.yaml` 的仓库名/源码包名映射不再参与旧包下载。

---

## 7. 鉴权与环境

| 配置项 | 说明 |
| --- | --- |
| `eulermaker_gateway` | Gateway 根地址 |
| `eulermaker_public_gateway` | PR 评论可见链接基地址，空则等于 gateway |
| `eulermaker_tls_verify` / `eulermaker_timeout` | TLS 校验 / 请求超时 |
| `eulermaker_client_id` / `eulermaker_client_secret` | **机器账号凭据（必需）**，preflight 与触发构建都用它换 Token |
| `eulermaker_user_token` | 预签发 Token（可选）；配置后不再用机器账号换 Token |

- 环境变量：`ACTION_EULERMAKER_*` 由 workflow 注入，`build_entry.sh` 映射为 `eulermaker_*`/`EULERMAKER_*`，`ci-guard.sh update_config` 写入 `config.yaml`（密钥/Token 字段做 YAML 安全引号，退出时 `clean_secrets` 擦除）。
- `config_ebs`/`update_ccb` 已删除（连同热补丁链路），普通门禁不再有任何 ccb 调用。
- `ci-guard.sh` 在 build 前执行 `python3 ci.py ebs-health` 预检：`/healthz` + `/openapi.json` 必需 operationId（`postBuildsList`/`getBuildsObject`/`getBuildinfosObject`/`getJobsList`/`obtainMachineToken`，**不含 `login`/`oauthProviders`**）+ 真实换取一次机器 Token。
- Token 仅进程内缓存，401 自动重换一次；日志不输出 Token/Secret。

---

## 8. 文件级改造

| 文件 | 改造内容 |
| --- | --- |
| [api/eulermaker.py](../ci_guard/api/eulermaker.py) | HTTP 客户端：机器账号/Token 认证、重试、Build 创建（5xx 幂等确认）、Build/BuildInfo/Job 查询、Artifact 下载、`preflight`（含凭据预检） |
| [core/ebs_adapter.py](../ci_guard/core/ebs_adapter.py) | Build/BuildInfo→旧状态码、Job payload、时间、`artifact://` URL、日志 URL |
| [core/ebs_naming.py](../ci_guard/core/ebs_naming.py) | PR ref / 分支 ref 生成（工程名不再由门禁生成） |
| [core/build.py](../ci_guard/core/build.py) | 删除工程创建/更新/清空；按包扇出 single Build；汇总多个 Build 的轮询与明细；`build_ids` 落盘 |
| [core/install.py](../ci_guard/core/install.py) | 多 Build 的 Job artifacts 下载（跳过 src.rpm）；ci-tools.repo 仅含 bootstrapRepos + 本地 built-local |
| [core/install.sh](../ci_guard/core/install.sh) | 删除 `ccb_download_binarys` |
| [cli/download.py](../ci_guard/cli/download.py) | 归档旧包从 CI 文件服务器归档目录下载 |
| [core/license.py](../ci_guard/core/license.py) | 遍历 build_ids→jobs→artifacts，提交 rpm 内容地址列表；判定只认 `SUCCESS` |
| [conf/config.yaml](../ci_guard/conf/config.yaml) | 新增 `build_ids`、`eulermaker_client_id/secret`、`eulermaker_user_token` |
| [conf/eulermaker_projects.yaml](../ci_guard/conf/eulermaker_projects.yaml) | **新增**：目标分支 → 分组（everything/epol/factory）→ 工程名 + 安装依赖源；分组判定用的 release-management 包列表路径 |
| [core/ebs_project.py](../ci_guard/core/ebs_project.py) | **新增**：分组判定（release-management 包列表，fail-closed）、工程解析、安装源解析与 `build_ids` / `build_projects` 读取，build/install/license 共用 |
| [build_entry.sh](../ci_guard/build_entry.sh) / [ci-guard.sh](../ci_guard/ci-guard.sh) | 注入 `ACTION_EULERMAKER_*`（去掉用户名/密码）；普通门禁预检；删除 `config_ebs`/`update_ccb` |
| [cli/ebs.py](../ci_guard/cli/ebs.py) | 新增 `ebs-health` 预检命令 |

热补丁文件（`core/hotpatch.py`、`make_hotpatch.sh`、`conf/ebs_config.yaml`）与 `hotpatch` 命令**已删除**，仅保留 `verify_meta`。

---

## 9. 测试与验收

已补充并执行：

- `tests/test_ebs_naming.py`：PR ref / 分支 ref。
- `tests/test_ebs_adapter.py`：状态映射、时间、Job payload、artifact URL、日志 URL。
- `tests/test_eulermaker_api.py`：机器账号换 Token、静态 Token、Build 5xx 幂等确认、preflight（必需 operationId + 凭据预检、不要求 `login`）。
- `tests/test_ebs_project.py`：分支→分组→工程解析、包列表解析与缓存、读 token 与匿名回退、拉取失败 fail-closed、安装源并集与顺序、`build_ids` / `build_projects` 读取。
- `tests/test_license_urls.py`：按 `build_projects` 逐 Build 收集 rpm 内容地址（去重、跳过非 rpm/无 id、缺工程 fail-closed）、license 判定只认 `SUCCESS`。
- `tests/test_ebs_flow.py`：按包分组选工程、single Build 载荷（git-ref/labels/packages/namespace）、目标/关联/依赖 ref、依赖包 rpm 名→仓库名归一化、去重。
- `tests/test_install_repos.py`：安装源 baseurl 补架构 / `{arch}` 占位符 / `artifact://` 解析、repos 只来自配置、缺工程与未配置分支失败。

验收标准：

- 普通门禁模块不再出现 `ccb`（已通过 grep 验证）。
- 单包/多包/关联 PR：每个包一个 Build，结果与 Job 日志汇总。
- 安装：按各 Build 所属工程下载本轮所有 Build 的二进制 rpm（跳过 src.rpm），repo 文件仅含配置源与本地 built-local。
- 归档：从 CI 文件服务器归档目录下载旧包，缺失时明确失败并跳过 oecp。
- 热补丁：链路已删除，仓库内无 ccb 调用（已通过 grep 验证）。

---

## 10. 风险与限制

| 风险/限制 | 影响 | 应对 |
| --- | --- | --- |
| 分支工程未包含目标包 | Build 422 | Ops 预置完整 `packageRepos`；门禁输出 422 诊断 |
| 多包/关联/依赖包扇出 Build 数量多 | 触发与轮询开销 | 并发有限；轮询合并；依赖包仅在 multi 场景触发 |
| single 无 RpmRepo | 无法从仓库安装/license | 安装用 Job artifacts；license 用门禁枚举出的 rpm 内容地址列表 |
| PR ref 仅 single 可用 | 无法一次构建多包 PR | 逐包 single，符合本方案 |
| 3h Job 超时 | 长包失败 | 轮询 3h10m；长包需 EBS 侧调优或拆分 |
| 归档旧包来源变更 | oecp 旧包来源 | 旧包改从 CI 文件服务器归档目录下载；目录不可访问或为空时跳过 oecp |
| Service Token 未包含对应分支/分组工程 | 403 | 上线前核对 `MachineAccount.spec.projects` 覆盖三个分组工程、`builds:create` |
| 门禁不启用密码登录 | 需机器账号或预签发 Token | 注入 `EULERMAKER_CLIENT_ID/SECRET` 或 `EULERMAKER_USER_TOKEN`；preflight 会校验 |
| 分支/分组未在 `eulermaker_projects.yaml` 配置 | 门禁在编译前直接失败（无兜底工程） | 上线前补齐分支与三个分组的工程、安装源 |
| 分组判定依赖 release-management 列表 | 匿名 API 走平台 p_repoRobot 账号，高峰期 429 限流 | 请求优先携带门禁读 token，401/403 回退匿名；拉取失败 fail-closed（不猜分组） |
| 包不在任何分组列表（新建仓） | 默认归 everything | 输出告警；需归 epol/factory 时先在 release-management 补列表 |
| 分组工程未包含目标包 | Build 422 | Ops 为每个分组工程预置完整 `packageRepos` |

---

## 11. 回滚

- 回退到上一版本即可恢复 ccb（含热补丁链路）与原有工程创建/更新逻辑；工程不被门禁修改，无数据迁移。
- 注意：回退后 `--phase=config-ebs` 与 `make_hotpatch`/`approve_hotpatch` 的调用方需同步恢复。
- 回滚验证：重新触发单包门禁，确认 ccb 调用恢复、结果正常。

---

## 12. 配置变更清单（新增 / 删除 / 需同步动作）

### 12.1 新增配置（缺失即 fail-closed）

**A. 仓库内配置 `ci_guard/conf/eulermaker_projects.yaml`（非密钥，随代码维护）**

```yaml
branches:
  <目标分支>:
    package_list_ref: master            # 可选，release-management 的 ref，默认 master
    package_lists:                      # 可选；不配则该分支所有包归 everything
      epol: <release-management 内路径>    # 字符串或路径列表
      factory: <release-management 内路径>
    groups:                             # 必填；用到的分组缺 project 即失败
      everything:
        project: <工程名>
        repos: [<everything 源 baseurl>]
      epol:
        project: <工程名>
        repos: [<everything 源>, <epol 源>]
      factory:
        project: <工程名>
        repos: [<everything 源>, <epol 源>, <factory 源>]
```

当前 `master` 取值：everything=`gate-openeuler-master`、epol=`gate-openeuler-master-epol`、factory=`gate-openeuler-master-factory`；分组列表取 `master/openEuler-Epol/pckg-mgmt.yaml` 与 `master/openEuler-Factory/pckg-mgmt.yaml`；安装源见文件内注释（factory 源需带 `openEuler%3Amainline/` 子层级，否则追加 `/{arch}` 后 404）。

**B. `ci_guard/conf/config.yaml` 新增键**

| 键 | 来源 | 说明 |
| --- | --- | --- |
| `build_ids` | build 阶段自动落盘 | 本轮触发的全部 single Build |
| `build_projects` | build 阶段自动落盘 | `build_id → 工程`，install / license 按各自工程查询，缺失 fail-closed |
| `eulermaker_gateway` | `ACTION_EULERMAKER_GATEWAY`（有默认值） | Gateway 根地址 |
| `eulermaker_public_gateway` | `ACTION_EULERMAKER_PUBLIC_GATEWAY` | 评论可见链接基地址，空则同 gateway |
| `eulermaker_tls_verify` / `eulermaker_timeout` | `ACTION_EULERMAKER_TLS_VERIFY` / `ACTION_EULERMAKER_TIMEOUT` | TLS 校验与请求超时 |
| `eulermaker_client_id` / `eulermaker_client_secret` | `ACTION_EULERMAKER_CLIENT_ID` / `ACTION_EULERMAKER_CLIENT_SECRET` | 机器账号（必需，Secret 注入、禁止入库；`clean_secrets` 退出时擦除） |
| `eulermaker_user_token` | `ACTION_EULERMAKER_USER_TOKEN` | 可选预签发 Token；配置后不再用机器账号换 Token（同样被擦除） |

**C. CI / Action 侧环境变量**（`build_entry.sh` 映射，`ci-guard.sh update_config` 写入 `config.yaml`；未注入的 `eulermaker_*` 保留默认值）

- 必需（二选一）：`ACTION_EULERMAKER_CLIENT_ID` + `ACTION_EULERMAKER_CLIENT_SECRET`，或 `ACTION_EULERMAKER_USER_TOKEN`。
- 可选：`ACTION_EULERMAKER_GATEWAY`、`ACTION_EULERMAKER_PUBLIC_GATEWAY`、`ACTION_EULERMAKER_TLS_VERIFY`、`ACTION_EULERMAKER_TIMEOUT`。
- 复用既有：`GITCODE_TOKEN_READ`（读取 `openeuler/release-management` 分组列表；401/403 自动回退匿名）。

### 12.2 删除的配置（CI / 部署侧需同步清理）

| 删除项 | 位置 | 说明 |
| --- | --- | --- |
| `eulermaker_project` / `EULERMAKER_PROJECT` | `conf/config.yaml`、`build_entry.sh`、`ci-guard.sh`、`core/ebs_project.py` | 兜底工程参数彻底移除；即使保留也不再生效，分支/分组未配置直接失败 |
| `eulermaker_username` / `eulermaker_password`；`ACTION_OAUTH_ACCOUNT` / `ACTION_OAUTH_PASSWORD`（`OauthAccount` / `OauthPassword`） | `conf/config.yaml`、`build_entry.sh`、`ci-guard.sh` | 密码登录已删除，改机器账号 / 预签发 Token |
| `bootstrap_nodes` | `conf/config.yaml` | EMS bootstrap 节点映射不再使用（`constant.py` 的 `BOOTSTRAP_MAP`、`OS_VARIANR_MAP` 一并删除） |
| `variant_macros` | `conf/config.yaml` | 变体宏不再由门禁注入，改由工程 `spec.buildPayload` 预置 |
| `conf/ebs_config.yaml` | 仓库文件 | 原含 OAuth 账号密码与 Gateway 地址，已删除 |
| `core/hotpatch.py`、`make_hotpatch.sh`、`hotpatch` 命令 | 仓库文件 / CLI | 热补丁链路整体删除，仅保留 `verify_meta` |
| shell 函数 `config_ebs`、`update_ccb` | `ci-guard.sh` | 由 `check_eulermaker`（`ci.py ebs-health` 预检）替代；`run_phase` 只接受 `--phase=build\|install\|verify` |

### 12.3 上线前需同步的动作

1. **建工程**：每个分支的三个分组各一个工程（master：everything=`gate-openeuler-master`、epol=`gate-openeuler-master-epol`、factory=`gate-openeuler-master-factory`），机器账号 `MachineAccount.spec.projects` 覆盖全部工程，权限含 `builds:create`。
2. **配安装源**：`groups.<分组>.repos` 的 baseurl 必须能按 `{baseurl}/{arch}/repodata/repomd.xml` 访问。
3. **注入凭据**：`ACTION_EULERMAKER_CLIENT_ID/SECRET` 或 `ACTION_EULERMAKER_USER_TOKEN`；确认 `GITCODE_TOKEN_READ` 可读 `openeuler/release-management`（不可读时回退匿名，匿名撞平台 429 限流会 fail-closed）。
4. **清理旧参数**：12.2 清单中的 Secret/参数，以及 `--phase=config-ebs`、`make_hotpatch` / `approve_hotpatch` 等旧调用方。

---

## 附录 A：改造前后对照

| 业务动作 | 改造前 | 改造后 |
| --- | --- | --- |
| 工程准备 | 门禁按 PR 创建/清空/传包 | Ops 预置工程，门禁按分支映射只读配置 |
| 触发编译 | `ccb build-single` / `ccb build` | 每包一个 `POST /builds`（single + git-ref） |
| 查工程状态 | `ccb select builds` | `GET /builds/{name}`（多个 Build 汇总） |
| 查包级状态 | `build_packages` | `GET /buildinfos/{name}` → `specResults` |
| 查日志 job | `ccb select jobs` | `GET /jobs?labelSelector=...` |
| 安装产物 | `ccb download` | Artifact Manager Job artifacts |
| 归档旧包 | `ccb download`（ground_projects） | CI 文件服务器归档目录（HTTP 下载 rpm）；地基工程逻辑已删除 |
| 工程字段维护 | `ccb update projects` | 无（Ops 预置） |
| 热补丁 | ccb | 已删除（仅保留 `verify_meta`） |
