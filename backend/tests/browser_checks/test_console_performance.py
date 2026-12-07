import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import expect


@pytest.mark.parametrize("submit_agentx", [True, False])
def test_console_tabs_drafts_pool_and_explicit_submit(browser_page, submit_agentx):
    page, url, artifacts = browser_page
    writes = []

    def mock(route):
        request = route.request
        path = urlsplit(request.url).path.split("/api/autoeval/v1")[-1]
        data = []
        if path == "/auth/me":
            route.fulfill(json={"data": {"id": "fixture-user", "provider": "local", "login": "fixture",
                                         "display_name": "Fixture User", "role": "superadmin"}})
            return
        if request.method == "POST":
            writes.append((path, request.post_data_json))
        if path == "/ssh-resources":
            data = [
                {"id": "node", "binding_key": "CPU Client", "host": "fixture.invalid", "port": 22}
            ]
        elif path == "/target-bindings":
            data = [
                {"id": "model", "remote_model": "Fixture", "base_url": "https://fixture.invalid"}
            ]
        elif path == "/planning/options":
            data = {"compilations": [], "manifests": [], "curves": []}
        elif path == "/planning/resources/preflight":
            data = {"id": "check", "state": "pending"}
        elif path == "/planning/probes/check":
            data = {"id": "check", "state": "completed", "result": {"execution_ready": True}}
        elif path == "/evaluation-tasks" and request.method == "POST":
            data = {"run_id": "performance-run"}
        elif path == "/planning/active-probe":
            data = None
        route.fulfill(json={"data": data, "next_offset": None})

    page.route("**/api/autoeval/v1/**", mock)
    page.goto(url + "/#console")
    accuracy = page.get_by_role("tab", name="精度测评")
    perf = page.get_by_role("tab", name="性能测评")
    expect(accuracy).to_have_attribute("aria-selected", "true")
    page.get_by_label("规划模型服务", exact=True).click()
    page.get_by_role("tabpanel", name="精度测评").get_by_text("Fixture", exact=True).click()
    perf.click()
    expect(page).to_have_url(url + "/#console/performance")
    page.reload()
    expect(perf).to_have_attribute("aria-selected", "true")
    expect(page.get_by_role("link", name="控制台")).to_have_class("selected")
    page.get_by_label("模型服务", exact=True).select_option("model")
    page.get_by_label("SSH 执行节点").select_option("node")
    page.get_by_label("最大输出长度（token）").fill("45")
    page.get_by_role("radio", name="AgentX 轨迹回放").check()
    expect(page.get_by_text("smoke 用于验证回放链路", exact=False)).to_be_visible()
    page.get_by_label("运行模式").select_option("benchmark")
    page.get_by_label("会话并发档位").fill("1,4,8")
    expect(page.get_by_text("仅供内部对比（internal_only）", exact=False)).to_be_visible()
    expect(page.get_by_text("测量时长合计 45 分钟", exact=False)).to_be_visible()
    page.get_by_label("每档测量时长（秒）").fill("1000")
    expect(page.get_by_text("测量时长合计 50 分钟", exact=False)).to_be_visible()
    page.get_by_label("会话并发档位").fill("1,1")
    expect(page.get_by_text("测量时长合计", exact=False)).to_have_count(0)
    page.get_by_label("运行模式").select_option("smoke")
    page.get_by_label("会话并发档位").fill("1,4")
    page.get_by_label("Trace 数量上限", exact=False).fill("2")
    accuracy.click()
    page.get_by_label("规划模型服务", exact=True).click()
    page.get_by_role("tabpanel", name="精度测评").get_by_text("Fixture", exact=True).click()
    page.go_back()
    expect(page.get_by_label("Trace 数量上限", exact=False)).to_have_value("2")
    page.go_forward()
    expect(page.get_by_label("规划模型服务", exact=True)).to_contain_text("Fixture")
    perf.click()
    page.get_by_role("button", name="管理 SSH 资源池").click()
    page.go_back()
    expect(perf).to_have_attribute("aria-selected", "true")
    page.go_forward()
    page.get_by_role("button", name="返回控制台").click()
    expect(perf).to_have_attribute("aria-selected", "true")
    expect(page.get_by_label("模型服务", exact=True)).to_have_value("model")
    if submit_agentx:
        page.screenshot(path=str(artifacts / "console-performance.png"), full_page=True)
    else:
        page.get_by_role("radio", name="普通推理").check()
        expect(page.get_by_label("最大输出长度（token）")).to_have_value("45")
        page.get_by_label("目标输入长度（token）").fill("32")
        page.get_by_label("并发数", exact=True).fill("2")
        page.get_by_label("请求数", exact=True).fill("3")
    assert writes == []
    page.get_by_role("button", name="环境预检").click()
    page.get_by_role("button", name="提交性能测评").click()
    expect(page).to_have_url(url + "/#run/performance-run")
    assert [p for p, _ in writes] == ["/planning/resources/preflight", "/evaluation-tasks"]
    assert writes[0][1] == writes[1][1]
    if not submit_agentx:
        assert writes[1][1]["performance"] == {
            "kind": "inference",
            "input_tokens": 32,
            "max_output_tokens": 45,
            "concurrency": 2,
            "requests": 3,
        }
        return
    assert writes[1][1]["performance"] == {
        "kind": "agentx",
        "duration": 60,
        "run_mode": "smoke",
        "variant": "256k",
        "concurrency": [1, 4],
        "trace_limit": 2,
    }


def test_preflight_host_capacity_read_error_and_recovery(browser_page):
    page, url, _ = browser_page
    reason = "host_capacity"
    created = "2026-12-01T02:00:00Z"
    started = "2026-12-01T02:00:05Z"

    def mock(route):
        path = urlsplit(route.request.url).path.split("/api/autoeval/v1")[-1]
        data = []
        if path == "/auth/me":
            route.fulfill(json={"data": {"id": "fixture-user", "provider": "local", "login": "fixture",
                                         "display_name": "Fixture User", "role": "superadmin"}})
            return
        if path == "/target-bindings":
            data = [{"id": "model", "remote_model": "Fixture"}]
        elif path == "/ssh-resources":
            data = [{"id": "node", "binding_key": "Node"}]
        elif path == "/planning/resources/preflight":
            data = {"id": "check", "state": "pending"}
        elif path == "/planning/probes/check":
            if reason == "unavailable":
                route.fulfill(status=503)
                return
            data = {"id": "check", "state": "pending", "created_at": created}
            if reason == "passed":
                data.update(state="completed", started_at=started, updated_at="2026-12-01T02:00:12Z",
                            result={"execution_ready": True})
            elif reason == "checking":
                data.update(state="running", started_at=started, result={"preflight_progress": {
                    "assignments": {"AISBench": "node"},
                    "events": [{"stage": "checking", "at": started, "dataset": "AISBench"}],
                }})
            else:
                data["queue"] = {"reason": reason, "host_in_use": 2, "host_limit": 2}
                if reason == "cleanup_pending":
                    data["queue"]["worker_online"] = False
                    data.update(state="running", started_at=started)
        route.fulfill(json={"data": data, "next_offset": None})

    page.route("**/api/autoeval/v1/**", mock)
    page.goto(url + "/#console/performance")
    package = Path(__file__).resolve().parents[3] / "frontend/package.json"
    expect(page.get_by_text("v" + json.loads(package.read_bytes())["version"], exact=True)).to_be_visible()
    page.get_by_label("模型服务", exact=True).select_option("model")
    page.get_by_label("SSH 执行节点").select_option("node")
    page.get_by_role("button", name="环境预检").click()
    submit = page.get_by_role("button", name="提交性能测评")
    expect(page.get_by_text("等待主机预检名额 · 2/2 已占用")).to_be_visible()
    expect(page.get_by_role("timer", name="排队耗时")).to_be_visible()
    reason = "worker_offline"
    expect(page.get_by_text("未检测到预检 Worker")).to_be_visible()
    reason = "matching_check"
    expect(page.get_by_text("等待相同配置的预检结果")).to_be_visible()
    reason = "unavailable"
    expect(page.get_by_text("最近成功刷新", exact=False)).to_be_visible()
    expect(submit).to_be_disabled()
    reason = "checking"
    expect(page.get_by_text("校验工具与数据")).to_be_visible()
    expect(page.get_by_text("最近成功刷新", exact=False)).not_to_be_visible()
    reason = "cleanup_pending"
    expect(page.get_by_text("等待清理确认")).to_be_visible()
    expect(page.get_by_text("未检测到预检 Worker")).to_be_visible()
    expect(submit).to_be_disabled()
    reason = "passed"
    expect(submit).to_be_enabled()
    expect(page.get_by_text("排队耗时 5秒", exact=True)).to_be_visible()
    expect(page.get_by_text("检查耗时 7秒", exact=True)).to_be_visible()


def test_filter_and_view_performance_csv(browser_page):
    page, url, _ = browser_page
    filters = []
    row = {
        "id": "perf",
        "run_id": "perf-run",
        "remote_model": "Fixture",
        "task_type": "performance",
        "evidence_status": "verified",
        "validity": "complete",
        "analysis_status": "not_requested",
        "review_status": "pending",
        "created_at": "2026-11-23T00:00:00Z",
        "summary": {
            "accuracy": None,
            "performance": {
                "config": {"kind": "agentx"},
                "parse_status": "success",
                "comparison_scope": "smoke",
                "metrics": [["TTFT", "p90", 0.25, "s"]],
                "files": [{"path": "agentx_summary.csv"}],
                "csv_preview": [["metric", "p90"], ["TTFT", "0.25"]],
            },
        },
    }

    def mock(route):
        incoming = urlsplit(route.request.url)
        next_offset = None
        if incoming.path.endswith("/reports"):
            params = parse_qs(incoming.query)
            filters.append(params)
            records = [
                *[{**row, "id": f"older-{i}"} for i in range(5)],
                {**row, "id": "other-model", "remote_model": "Another model"},
                {**row, "id": "other-analysis", "analysis_status": "completed"},
                row,
            ]
            for param, field in (("model", "remote_model"), ("analysis_status", "analysis_status")):
                if param in params:
                    records = [r for r in records if r[field] == params[param][0]]
            offset, limit = int(params["offset"][0]), int(params["limit"][0])
            route.fulfill(json={
                "data": records[offset:offset + limit],
                "total": len(records),
                "next_offset": offset + limit if offset + limit < len(records) else None,
                "filters": {"models": ["Another model", "Fixture"], "analysis_statuses": ["not_requested", "completed"]},
            })
            return
        elif incoming.path.endswith("/auth/me"):
            data = {"login": "fixture", "display_name": "Fixture", "role": "regular"}
        elif incoming.path.endswith("/reports/perf"):
            data = row
        else:
            data = {}
        route.fulfill(json={"data": data, "next_offset": next_offset})

    page.route("**/api/autoeval/v1/**", mock)
    catalog_requests = []

    def track_catalog(request):
        if urlsplit(request.url).path == "/api/autoeval/v1/reports":
            catalog_requests.append(request.url)

    page.on("request", track_catalog)
    page.goto(url + "/#reports")
    expect(page.locator(".reports-table tbody tr")).to_have_count(8)
    [initial_url] = catalog_requests
    with page.expect_response(lambda response: response.url == initial_url):
        page.get_by_role("button", name="刷新", exact=True).click()
    expect(page.locator(".reports-table tbody tr")).to_have_count(8)
    assert catalog_requests == [initial_url, initial_url]
    page.get_by_label("任务类型").select_option("performance")
    page.get_by_label("模型").select_option("Fixture")
    page.get_by_label("分析状态").select_option("not_requested")
    page.get_by_label("报告每页条数").select_option("5")
    expect(page.get_by_text("共 6 条 · 第 1 / 2 页")).to_be_visible()
    assert all(request["offset"] == ["0"] for request in filters)
    page.get_by_role("button", name="下一页").click()
    expect(page.get_by_text("共 6 条 · 第 2 / 2 页")).to_be_visible()
    more = page.get_by_role("button", name="更多", exact=True)
    more.click()
    expect(page.get_by_role("menu")).to_contain_text("性能报告不参与有效历史评审")
    expect(page.get_by_role("menuitem")).to_be_disabled()
    more.click()
    expect(page.get_by_role("menu")).to_have_count(0)
    page.get_by_role("button", name="查看报告").click()
    expect(page.get_by_role("heading", name="AgentX 轨迹回放性能报告")).to_be_visible()
    expect(page.get_by_text("可比范围 · smoke", exact=False)).to_be_visible()
    expect(page.get_by_role("link", name="下载 agentx_summary.csv")).to_have_attribute(
        "href", "/api/autoeval/v1/reports/perf/performance-csv?path=agentx_summary.csv"
    )
    assert filters[-1] == {
        "evidence_check": ["deferred"], "summary_only": ["true"], "task_type": ["performance"], "model": ["Fixture"],
        "analysis_status": ["not_requested"], "limit": ["5"], "offset": ["5"],
    }
    page.get_by_role("button", name="CSV 预览").click()
    expect(page.get_by_role("table").get_by_text("0.25")).to_be_visible()
    page.get_by_role("button", name="指标明细").click()
    page.get_by_label("筛选指标或统计口径").fill("unmatched")
    expect(page.get_by_text("没有匹配的指标")).to_be_visible()
    page.get_by_role("button", name="返回报告列表").click()
    expect(page.get_by_label("任务类型")).to_have_value("performance")
    expect(page.get_by_text("共 6 条 · 第 2 / 2 页")).to_be_visible()
