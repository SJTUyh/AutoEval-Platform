# Browser regression checks

These pytest checks replace the temporary `verify_*.py` scripts. They use the existing
Playwright development dependency, automatic browser lifecycle management, locator waits,
and fresh isolated contexts. They do not launch on import or use fixed debugging ports,
machine-specific Chrome paths, or historical report IDs.

Run from `backend/` after starting the Vite dev frontend. Install the locked dependencies
with `uv sync --frozen --python 3.12`. Use an installed Chrome via `AE_CHROME_PATH`, or install
Playwright Chromium with `uv run playwright install chromium`.

```powershell
$env:AE_BROWSER_TEST = '1'
$env:AE_BROWSER_URL = 'http://127.0.0.1:5173'
# Optional: point to an existing Chrome executable on this machine.
# $env:AE_CHROME_PATH = '<absolute executable path>'
uv run pytest -q tests/browser_checks/test_mocked_flows.py

# Backend, PostgreSQL, object storage and current migrations are required for live reads.
$env:AE_BROWSER_LIVE_TEST = '1'
uv run pytest -q tests/browser_checks
```

| Check | Data | Coverage |
| --- | --- | --- |
| 外观设置 | 模拟读取 | 三种菜单布局、窄屏回退、自定义色对比度、键盘操作、刷新恢复和存储异常。单独运行 `tests/browser_checks/test_appearance.py` |
| Preflight | Mock JavaScript fixture | Failed resource blocks submission, successful recheck enables submission, changed selection invalidates |
| Report charts | Mock JavaScript fixture | Matched baseline, genuine zero, missing baseline, partial coverage, unavailable evidence |
| Report analysis | Mock JavaScript fixture | Independent start route, all Demo state labels, and no start action for non-real reports |
| Detail navigation | Read-only local API | Discover a report, task overview/dataset/cases/snapshot, report drilldown and return |
| Workbench | Read-only local API | Dev menu, input form, unavailable evidence blocks nomination, import template, diagnostics and board |
| Standard inputs | Intercepted API fixtures | Preview, differences, import, model/target mapping, compilation drawer, stale-result invalidation; no real writes |

Both flags default to off; report navigation skips if no report exists. It never creates
an evaluation to populate data. The live workbench check requires a development frontend.
Browser requests outside the configured local origin and all real write requests are blocked.
A blocked write fails teardown. API GET discovery also uses that local origin. No approve,
import, diagnostic submission, model generation, or real analysis start/retry request is made.
Mocked analysis checks may click start only when the JavaScript fixture intercepts the request.

Screenshots (including failure state) go to `.screenshots/browser-checks/` in the repository
root, or `AE_BROWSER_ARTIFACT_DIR`. Browser profiles are ephemeral. Generated screenshots,
reports and local editor/share files are ignored; JavaScript fixtures and reusable tests are
tracked. Fixtures are synthetic UI inputs, never evidence of real scores or resource access.

Mock checks do not replace SSH, model correctness, object durability, or real-report acceptance.

### 执行器文件与容器重建

启动本地 Vite 后，从 backend 目录运行以下专项。使用本机 Docker 的 `python:3.12-slim`、可创建临时数据库的 PostgreSQL 连接及 Playwright Chromium（或 `AE_CHROME_PATH`）。测试为每条路径创建专用卷、断网执行容器和数据库。SSH 用固定主机指纹的回环测试服务控制同一 Docker，测试结束时回收夹具。

```powershell
$env:AE_DOCKER_TEST = '1'
$env:AE_SSH_SIM_TEST = '1'
$env:AE_INFRA_TEST = '1'
$env:AE_BROWSER_URL = 'http://127.0.0.1:5173'
uv run pytest -q tests/test_executor_files_live.py
```

浏览器请求交给测试数据库对应的真实 FastAPI 应用。固定产物覆盖运行中读取、终态清理、密钥脱敏、重建后从原任务回看和挂错卷提示。仅设置 Docker 标志时运行本地传输测试。
