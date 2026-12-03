# AiClusterHub 专属认证模式部署指南（`AE_AUTH_MODE=aiclusterhub`）

本指南面向部署 AutoEval 的 Agent/运维人员，说明如何以第三种启动方式 `aiclusterhub` 运行 AutoEval，使其作为 AiClusterHub 子应用时自动识别平台用户并跳过登录页，同时保留管理员从原生入口登录后台的能力。

## 1. 适用场景

- AutoEval 由 AiClusterHub 统一入口访问（`/autoeval`）。
- 平台用户身份由 AiClusterHub 对接层通过请求头透传。
- 管理员仍从 AutoEval 原生入口登录，使用用户管理、平台配置等后台功能。
- 不需要在 AiClusterHub 内做任务归属或按用户筛选；归属由 AutoEval 自行实现（本模式只负责“身份识别”）。

## 2. 三种模式对比

| 模式 | 值 | 行为 | 适用 |
| --- | --- | --- | --- |
| 本地免登录 | `local`（默认） | 所有请求视为“本地操作员 / 超级管理员” | 单机开发、调试 |
| 常规登录 | `oauth` | Cookie 会话 + OAuth/用户名密码登录 | 独立部署、生产 |
| AiClusterHub | `aiclusterhub` | 会话优先，其次校验对接层透传 token 并自动建号 | 作为 AiClusterHub 子应用 |

## 3. 前置条件

- Python 3.12、PostgreSQL、Temporal、S3 可用（与常规部署一致）。
- 已完成数据库迁移到本功能所需版本（见第 5 节）。
- 已有一个 AutoEval 管理员账号（`provider=password`，角色 `superadmin` 或 `admin`）。
  - 生产环境注意：`ensure_superadmin_bootstrap` 不会用 `aiclusterhub` 用户引导超管。请先以 `local`（非生产）或 `oauth` 模式创建 password 超管，再切换到 `aiclusterhub`。
- 与 AiClusterHub 对接层约定同一个预共享 token。

## 4. 配置项

在 AutoEval 后端环境变量（`backend/.env` 或部署编排的 environment）中设置：

| 变量 | 必填 | 说明 |
| --- | --- | --- |
| `AE_AUTH_MODE` | 是 | 固定为 `aiclusterhub` |
| `AE_AICLUSTERHUB_TOKEN` | 是 | 预共享 token；该模式下为空会拒绝启动 |
| `AE_ENVIRONMENT` | 是 | `development` / `test` / `production` |
| `AE_FRONTEND_ORIGIN` | 生产必填 | 前端访问源，生产必须为 HTTPS 且非回环地址 |
| `AE_OAUTH_REDIRECT_BASE` | 生产必填 | 与 `AE_FRONTEND_ORIGIN` 同主机名的 HTTPS 地址 |
| `AE_DATABASE_URL` | 是 | PostgreSQL 连接串 |
| `AE_FRONTEND_URL` 等其余项 | 按部署 | 与常规部署一致 |

示例：

```bash
AE_AUTH_MODE=aiclusterhub
AE_AICLUSTERHUB_TOKEN=<与 AiClusterHub 的 AE_AUTH_TOKEN 相同>
AE_ENVIRONMENT=production
AE_FRONTEND_ORIGIN=https://autoeval.example.com
AE_OAUTH_REDIRECT_BASE=https://autoeval.example.com
```

#### 生成 `AE_AICLUSTERHUB_TOKEN`

该值是一个预共享密钥（PSK），不是代码自动生成的，也不要求固定格式；使用密码学安全随机数即可，建议至少 32 字节：

```bash
# Linux / macOS
openssl rand -hex 32

# Python
python -c "import secrets; print(secrets.token_hex(32))"
```

```powershell
# Windows PowerShell
$b = New-Object byte[] 32
[System.Security.Cryptography.RandomNumberGenerator]::Create().GetBytes($b)
-join ($b | ForEach-Object { $_.ToString('x2') })
```

生成后：

1. 写入 AutoEval 的 `AE_AICLUSTERHUB_TOKEN`；
2. 把**同一个值**写入 AiClusterHub 对接层的 `AE_AUTH_TOKEN`；
3. 重启 AutoEval API 与对接层。

轮换时两边必须同时更新；只改一边会出现 AutoEval 401、对接层转 502（`AutoEval upstream auth failed`）。

> token 只配置在服务端环境变量中，不要写入前端代码、浏览器存储或日志。

## 5. 部署步骤

### 5.1 数据库迁移

在 `backend/` 执行：

```bash
uv run alembic upgrade head
uv run alembic current
```

预期最后一个迁移为 `0053_merge_hub_preflight (head)`。

从早期预览版升级（`alembic_version` 中记录为 `0050_aiclusterhub_provider`）时：

```bash
# psql 只接受 postgresql:// 连接串，不能直接使用 AE_DATABASE_URL 的
# postgresql+asyncpg://（SQLAlchemy 专用）。
PSQL_URL="postgresql://<user>:<password>@<host>:5432/<database>"

# 1) 确认当前版本确实是预览版 revision
psql "$PSQL_URL" -c "SELECT version_num FROM alembic_version;"

# 2) 仅当输出为 0050_aiclusterhub_provider 时，回到 0049 再升级
psql "$PSQL_URL" -c "UPDATE alembic_version SET version_num='0049_host_output_path' WHERE version_num='0050_aiclusterhub_provider';"
uv run alembic upgrade head
```

若 `alembic heads` 出现多个 head，通常是镜像/部署目录残留了旧迁移文件；确认 `backend/migrations/versions/` 下只有仓库当前文件后重新构建镜像。

### 5.2 启动后端进程

API（所有模式都需要）：

```bash
uv run uvicorn autoeval.entrypoints.api:app --host 0.0.0.0 --port 8000
```

执行角色按部署需要启动（与常规部署一致，认证模式不影响这些进程）：

```bash
uv run python -m autoeval.entrypoints.dispatcher
uv run python -m autoeval.entrypoints.worker workflow
uv run python -m autoeval.entrypoints.worker planning-execution
uv run python -m autoeval.entrypoints.worker result
uv run python -m autoeval.entrypoints.worker io
uv run python -m autoeval.planning.planning_worker
uv run python -m autoeval.entrypoints.reconciler
```

### 5.3 前端与管理员原生入口

```bash
cd frontend
npm ci
npm run build
```

`dist/` 需要由静态服务器托管，并把 `/api/autoeval/` 反向代理到 API（默认 8000）。管理员原生入口建议使用 HTTPS：

```nginx
server {
    listen 18444 ssl;
    server_name autoeval-admin.example.com;
    ssl_certificate     /path/cert.pem;
    ssl_certificate_key /path/key.pem;
    root /var/www/autoeval-admin;
    index index.html;

    location /api/autoeval/ {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_read_timeout 300s;
        proxy_buffering off;
    }

    location / {
        try_files $uri $uri/ /index.html;
    }
}
```

> 必须使用 HTTPS（或 `localhost`/`127.0.0.1`）。用 `http://<内网IP>` 访问时浏览器不提供 `crypto.randomUUID`，会导致“数据工作台”等页面直接空白。

## 6. 与 AiClusterHub 对接层的约定

对接层转发 `/api/autoeval/*` 时注入以下请求头：

| 请求头 | 说明 |
| --- | --- |
| `X-AE-Auth-Token` | 与 `AE_AICLUSTERHUB_TOKEN` 相同 |
| `X-AE-User-Id` | 平台用户 ID（稳定标识，写入 `provider_uid`） |
| `X-AE-User-Name` | 平台用户名按 UTF-8 字节传输（写入 `login` / `display_name`） |
| `X-AE-User-Roles` | 仅用于日志排查，不参与授权 |

AutoEval 的行为：

- token 缺失：视为未登录（`/auth/me` 返回 401），前端显示登录页。
- token 错误：返回 401。
- token 正确且带 `X-AE-User-Id`：按 `(provider=aiclusterhub, provider_uid=user_id)` 查询，不存在则自动创建普通用户。
- 透传用户的角色固定为 `regular`；即使后台把角色改成 admin，经透传访问仍无后台权限。
- AutoEval 自身会话（如管理员密码登录）优先于透传身份。
- 被停用的接入用户返回 401。

## 7. 验证清单

```bash
BASE=http://127.0.0.1:8000/api/autoeval/v1
# 使用已在当前 shell 设置的接入密钥及专用验收账号的真实平台 ID、UTF-8 姓名。
# 首次验证会创建普通账号，后续请求会同步姓名。
TOKEN=${AE_AICLUSTERHUB_TOKEN:?请设置接入密钥}
: "${HUB_TEST_USER_ID:?请设置专用验收账号的平台 ID}" "${HUB_TEST_USER_NAME:?请设置专用验收账号的姓名}"

# 1) 健康检查
curl -s http://127.0.0.1:8000/health/ready        # 期望 200，checks 均为 ready

# 2) 未携带身份 -> 401
curl -s -o /dev/null -w '%{http_code}\n' $BASE/auth/me

# 3) 携带身份 -> 200，provider=aiclusterhub，role=regular
curl -s -H "X-AE-Auth-Token: $TOKEN" \
     -H "X-AE-User-Id: $HUB_TEST_USER_ID" -H "X-AE-User-Name: $HUB_TEST_USER_NAME" \
     $BASE/auth/me

# 4) token 错误 -> 401
curl -s -o /dev/null -w '%{http_code}\n' \
     -H "X-AE-Auth-Token: wrong" -H "X-AE-User-Id: $HUB_TEST_USER_ID" $BASE/auth/me

# 5) 业务接口可用（200）
curl -s -o /dev/null -w '%{http_code}\n' \
     -H "X-AE-Auth-Token: $TOKEN" -H "X-AE-User-Id: $HUB_TEST_USER_ID" \
     "$BASE/evaluation-tasks?limit=5"
```

管理员登录（`aiclusterhub` 模式允许用户名密码登录）：

```bash
curl -s -c /tmp/ae-cookie.txt -H 'Content-Type: application/json' \
  -d '{"username":"<admin>","password":"<password>"}' $BASE/auth/password      # 200
curl -s -b /tmp/ae-cookie.txt -o /dev/null -w '%{http_code}\n' $BASE/admin/users  # 200
```

通过标准：

- `health/ready` 200。
- 无身份 401；有效身份 200 且 `provider=aiclusterhub`、`role=regular`。
- 管理员登录 200，`/admin/users`、`/admin/config` 200。
- 浏览器打开原生入口：登录后右上角显示管理员芯片，用户管理页可打开并显示用户列表。

## 8. 切回原生登录

生产环境先确认原生入口有可登录的超级管理员，并核对 OAuth 模式的提供方、回调及 HTTPS 配置。将部署配置中的 `AE_AUTH_MODE` 切回 `oauth`，重启 API，再用原生管理员登录并打开用户管理页。开发环境可按原配置切回 `local`。

切换认证模式只涉及配置。保留当前数据库迁移版本、已登记的接入用户、作业重试记录和预检历史。

## 9. 故障排查

| 现象 | 排查方向 |
| --- | --- |
| 启动报 `AiClusterHub auth mode requires AE_AICLUSTERHUB_TOKEN` | 该模式必须配置 token |
| 所有业务接口 401 | 对接层未注入 `X-AE-Auth-Token`，或两边 token 不一致 |
| 401 且日志显示 token 不匹配 | 检查 AutoEval 与对接层的环境变量是否同一值 |
| 502 / 上游不可达 | 检查对接层的 `AE_REMOTE_BASE_URL` 是否指向 AutoEval API |
| 开发或测试环境中数据工作台空白 | 管理员入口使用了 HTTP+IP，改用 HTTPS 或 `127.0.0.1` |
| 管理员登录返回 409 | 当前仍是 `local` 模式，改为 `aiclusterhub` 或 `oauth` |
| 迁移报多个 head | 部署目录/镜像残留旧迁移文件，清理后重建镜像 |

## 10. 安全注意事项

- token 只存服务端，长度足够随机（建议 32 字节以上），定期轮换时两边同时更新。
- 对接层必须剔除浏览器传入的同名 `X-AE-*` 头后再注入，AutoEval 不应直接暴露到不可信网络。
- 管理员入口必须 HTTPS；生产环境 `AE_FRONTEND_ORIGIN` / `AE_OAUTH_REDIRECT_BASE` 必须是 HTTPS 非回环地址。
- 日志只记录 `user_id` 与 `provider`，不要打印 token 或用户密码。
