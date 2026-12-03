# 平台发布与离线升级

平台更新包服务于已有 Compose 部署。平台 Docker 引擎决定后端架构，SSH 执行节点决定测评工具架构。先明确本次交付是发布包、在目标机应用包，还是另行更新执行器。

## 在发布机锁定源码

从仓库根目录执行。保留有改动的工作区。后续源码读取、前端构建、后端 wheel、迁移和部署脚本统一使用取出的完整提交。

```bash
set -euo pipefail
git status --short
git fetch origin refs/heads/main
REV=$(git rev-parse 'FETCH_HEAD^{commit}')
test "$REV" = "$(git ls-remote --exit-code origin refs/heads/main | cut -f1)"
STAGE=$(mktemp -d)
git archive "$REV" | tar -xf - -C "$STAGE"
```

在现有发布清单查 `source`。可复用与本次提交完全匹配且已校验的归档。例如，`ae4ea11328f9f8818c00332a0e2ff807b09d72a1` 的完整包位于 `obs://aisbench/images/autoeval/releases/20261202-ae4ea11/autoeval-upgrade-ae4ea11.zip`，对应前端 `0.9.20`、迁移头 `0050_report_execution_round`。每次“最新 main”均重新解析远端并检查清单。

## 构建与打包

1. 在快照的 `frontend/` 运行 `npm ci`、`npm run check:boundaries`、`npm run build`，归档 `dist/`，从 package.json 读取前端版本。按[内网构建步骤](intranet.md)制作固定依赖 wheel 和目标架构镜像。使用已发布镜像提供依赖时，核对旧镜像 ID、架构、Python、系统依赖、工具锁、pyproject.toml 和 uv.lock；依赖有变动时重新构建依赖层。同步源码、迁移和运行所需文件并清除旧版已删除的模块。
2. 给每个镜像写入 `org.opencontainers.image.revision=$REV`。常用交付角色为 `amd64`、`arm64`、`local-x86`，本地 x86 使用 Linux AMD64 容器。逐个运行 API 和 Worker 模块导入、`python -m pip check` 与 `alembic heads`。检查实际加载的源码及迁移与快照一致，分别记录原生和模拟架构的验证范围。
3. 在隔离 PostgreSQL 上先用上一个部署镜像迁移到其 head，再用新镜像执行 `alembic upgrade head` 和 `alembic current`。按本次迁移抽查历史数据。例如 `0050_report_execution_round` 会从已有报告的 version 回填 execution_round，后续同一轮次产生多个报告修订时，恢复旧版要用升级前备份。
4. 以已校验的上一版完整 ZIP 和轻量 ZIP 为格式参考，使用所选提交的 `deploy/intranet/update-platform.sh` 核对升级逻辑。沿用包内已有的离线读取、架构选择、外置 DB_CONTAINER、Compose 兼容和备份校验能力。所有固定版本、镜像 ID、目标 head、清单和 SHA-256 都从本次产物重新生成。先构建完整包，再将它的实际大小及摘要写入轻量包。

| 交付物 | 必须能验证的内容 |
| --- | --- |
| 完整 ZIP | `release.json` 记录 source、frontend_version、migration_head，以及各镜像的 platform、tag、image_id、uri、bytes 和 sha256。将平台归档和同版前端放入 `payload/<sha256>.tar.gz`。随包提供 prepare.py、upgrade.sh、update-platform.sh、KIT-SHA256SUMS 和中文部署说明。 |
| 轻量 ZIP | `offline-bundle.json` 指向完整 ZIP 的固定 OBS URI、长度和摘要。`download_offline.py` 在联网中转机下载到临时文件，校验成功后交付。两种 ZIP 分别生成外部 .sha256。 |

平台侧更新沿用目标的模型、SSH 资源、执行模板和数据卷。涉及 DeepSWE 时，读取所选提交的工具锁与执行器发布清单。在上述示例提交中，`deploy/executors/deepswe/native/release.json` 的 promotion 为 `blocked_upstream_pip_check`，包内附该清单供核对，现场继续用已验收的 Runner。只有执行器更新也在范围内并通过对应发布条件时，才交付新的执行模板和切换步骤。原生 Pier 使用[独立验收流程](deepswe-pier-x86.md)。

## 发布 OBS 并从中转机回读

在有授权的发布机使用 obsutil 或 OBS 兼容 SDK。凭据取自受保护的配置。按当次桶和前缀发布，例如 `images/autoeval/releases/<日期>-<短提交>/`。先上传各架构归档及前端到带内容摘要的对象键，再上传 ZIP、校验文件、清单与部署文档。对象已存在时比较长度并回读计算 SHA-256；内容冲突时使用新的发布前缀并同步更新清单。重试继续核对已完成的对象。

用空下载目录实测轻量包。在联网中转机解压并核对轻量包后执行以下命令。将 `FULL` 设为本次完整包的文件名，`VERIFY` 设为本 Skill 中 [verify_platform_release.py](../scripts/verify_platform_release.py) 的绝对路径，`LIGHT` 设为轻量 ZIP 的绝对路径，`REV` 取自本次锁定的 Git 提交。

```bash
set -eu
relay=$(mktemp -d)
python3 download_offline.py "$relay"
python3 "$VERIFY" "$REV" "$relay/$FULL" "$LIGHT"
```

在隔离环境从完整 ZIP 解压后逐个运行 `python3 prepare.py "$role" "$cache"`，每个角色使用独立的空缓存。关闭外网，使用 `docker load -i "$cache/platform.tar.gz"`，核对导入后的 ID、OS/Architecture 和提交标签。发布前再读取远端 main；若分支已移动，交付中写明构建提交和新 head，按请求决定是否针对新提交继续构建。最终提供两个 ZIP、完整包摘要、可复制的 OBS 路径、部署文档和实测范围。

## 在已有平台应用

仅在任务包含升级目标机时执行。将完整 ZIP 和单独交付的摘要转入目标机，在两者所在目录执行 `sha256sum -c "$FULL.sha256"`，校验通过后再解压。从解压目录，在原 Compose 账号和环境下执行。默认按 Docker 引擎选择 amd64 或 arm64，本地 x86 环境需要专用镜像时先执行 `export ROLE=local-x86`。

```bash
set -eu
sha256sum -c KIT-SHA256SUMS
docker ps --filter label=com.docker.compose.service=api --format '{{.Names}} {{.Label "com.docker.compose.project"}}'
: "${API_CONTAINER:?设置现场 API 容器名}" "${REL:?设置本次发布的绝对路径}"
export API_CONTAINER REL
bash upgrade.sh check
```

业务 PostgreSQL 位于独立项目时，同时导出 DB_CONTAINER、DB_NAME、DB_USER。check 应确认 API 与备份命令指向同一业务库、预期服务和唯一迁移头。待在途测评、续跑、探测及清理完成，确认相同停写点的可恢复备份后，设置并导出尚未创建的绝对路径 BACKUP_DIR，执行 `bash upgrade.sh apply`。保留输出的 Compose override 供后续启动使用。

启用 Langfuse 的目标还要核对导入 Worker 所属 Compose 项目、镜像和轮询队列，复用现场的服务地址及凭据。对 DeepSWE 做环境验收时，在选定的 SSH 节点按本次版本核对任务输出目录。示例提交使用 `/data/autoeval/outputs/<任务 UUID>/<子作业 UUID>/`，检查数据盘挂载和执行账号创建子目录的权限。

核对 API 与各 Worker 的镜像 ID、数据库 head、Temporal 轮询、经网关访问的首页版本与 API。抽查历史榜单、报告及 S3 对象。数据库迁移处理原业务库。迁到另一台空服务器时，需要从备份恢复相应数据和证据。失败时保留现场，按[验收与恢复](acceptance-recovery.md)在隔离环境验证旧发布及配套备份。
