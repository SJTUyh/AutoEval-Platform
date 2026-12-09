"""首页模拟读取，验证任务与报告各自的入口、列表和恢复状态。"""

from urllib.parse import parse_qs, urlsplit

import pytest
from playwright.sync_api import expect


@pytest.fixture
def home(browser_page):
    page, url, _ = browser_page
    created = "2026-12-03T03:06:49Z"
    tasks = [
        {
            "id": "task-accuracy",
            "remote_model": "长模型名" * 18,
            "datasets": ["DeepSWE", "MMMU-Pro"],
            "state": "running",
            "created_at": created,
        },
        {
            "id": "task-perf",
            "remote_model": "性能模型",
            "datasets": ["AgentX"],
            "state": "completed",
            "created_at": created,
        },
        {"id": "12345678-legacy", "remote_model": None, "state": "failed", "created_at": created},
    ]
    reports = [
        {
            "id": "report-version-2",
            "run_id": "task-accuracy",
            "task_type": "accuracy",
            "remote_model": "精度模型",
            "validity": "partial",
            "created_at": created,
            "summary": {
                "dataset_results": [
                    {"dataset_key": "DeepSWE", "summary": {"subset_scope": "lite"}},
                    {"dataset_key": "MMMU-Pro", "summary": {"subset_scope": "full"}},
                ]
            },
        },
        {
            "id": "report-perf",
            "run_id": "task-perf",
            "remote_model": "性能模型",
            "task_type": "performance",
            "validity": "complete",
            "summary": {},
            "created_at": created,
        },
        {
            "id": "legacy-report",
            "remote_model": "旧模型",
            "validity": "failed_summary",
            "created_at": created,
        },
    ]
    lists = {"evaluation-tasks": tasks, "reports": reports}
    failed = set()

    def respond(route):
        request = route.request
        assert request.method == "GET"
        target = urlsplit(request.url)
        path = target.path.removeprefix("/api/autoeval/v1/")
        if path == "auth/me":
            data = {
                "id": "user",
                "provider": "local",
                "login": "user",
                "display_name": "User",
                "role": "regular",
            }
        elif path == "system/capabilities":
            data = {"evaluation_enabled": True}
        elif path in lists:
            params = parse_qs(target.query)
            assert params["limit"] == ["3"] and params["offset"] == ["0"]
            if path == "reports":
                assert params["evidence_check"] == ["deferred"]
                assert params["summary_only"] == ["true"] and "task_type" not in params
            else:
                assert params["include_test"] == ["false"]
            if path in failed:
                return route.fulfill(status=503, json={"error": {"message": "暂不可用"}})
            data = lists[path]
        elif path == "reports/report-perf":
            data = reports[1]
        elif path == "planning/options":
            data = {"compilations": [], "manifests": [], "curves": []}
        else:
            data = []
        route.fulfill(json={"data": data, "next_offset": None})

    page.route("**/api/autoeval/v1/**", respond)
    return page, url, lists, failed


def test_home_records_and_navigation(home, browser_page):
    page, url, _, _ = home
    page.goto(url + "/#home")
    tasks = page.get_by_role("region", name="最近任务")
    reports = page.get_by_role("region", name="最近测评报告")
    task_rows = tasks.get_by_role("listitem")
    report_rows = reports.get_by_role("listitem")
    expect(task_rows).to_have_count(3)
    expect(report_rows).to_have_count(3)
    expect(task_rows.first).to_contain_text("DeepSWE、MMMU-Pro")
    expect(task_rows.first).to_contain_text("执行中")
    expect(task_rows.nth(1).get_by_role("link")).to_have_attribute("href", "#run/task-perf")
    expect(task_rows.last).to_contain_text("任务 12345678")
    expect(report_rows.first).to_contain_text("精度测评 · DeepSWE · Lite、MMMU-Pro · 全量")
    expect(report_rows.first.get_by_role("link")).to_have_attribute(
        "href", "#report/report-version-2"
    )
    expect(report_rows.last).to_contain_text("执行失败摘要")
    expect(report_rows.last).not_to_contain_text("Lite")
    expect(reports).not_to_contain_text("GPQA")
    expect(tasks.get_by_role("link", name="查看全部")).to_have_attribute("href", "#tasks")
    expect(reports.get_by_role("link", name="查看全部")).to_have_attribute("href", "#reports")
    expect(page.locator('a[href="#console/performance"]')).to_have_count(0)
    expect(page.get_by_role("button", name="发起")).to_have_count(1)
    hero = page.locator(".overview-hero")
    expect(hero.get_by_role("button", name="发起精度测评")).to_be_visible()
    expect(hero.get_by_role("button", name="查看测评报告")).to_be_visible()
    expect(hero.locator(".workflow-step")).to_have_count(3)
    expect(page.locator(".overview .stats .card")).to_have_count(4)
    expect(page.locator(".overview-scope")).to_contain_text("AutomationBench")
    quick = page.get_by_role("heading", name="快速入口")
    assert quick.bounding_box()["x"] > reports.bounding_box()["x"] + reports.bounding_box()["width"]
    page.screenshot(path=browser_page[2] / "home-overview-desktop.png", full_page=True)
    page.set_viewport_size({"width": 390, "height": 844})
    assert quick.bounding_box()["y"] >= reports.bounding_box()["y"] + reports.bounding_box()["height"]
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    page.screenshot(path=browser_page[2] / "home-overview-mobile.png", full_page=True)
    report_rows.nth(1).get_by_role("link").click()
    expect(page).to_have_url(url + "/#report/report-perf")
    expect(page.get_by_role("heading", name="性能报告", exact=True)).to_be_visible()
    page.go_back()
    page.get_by_role("button", name="发起精度测评").press("Enter")
    expect(page).to_have_url(url + "/#console")
    expect(page.get_by_role("tab", name="精度测评")).to_have_attribute("aria-selected", "true")


def test_home_theme_and_keyboard(home):
    page, url, _, _ = home
    page.goto(url + "/#home")
    action = page.get_by_role("button", name="发起精度测评")
    row = page.get_by_role("region", name="最近任务").get_by_role("listitem").first.get_by_role("link")
    for theme, background in [("紫色", "rgb(81, 56, 255)"), ("金黄色", "rgb(255, 215, 0)")]:
        page.get_by_role("button", name="外观设置").click()
        page.get_by_role("dialog").get_by_role("button", name=theme).click()
        page.keyboard.press("Escape")
        expect(action).to_have_css("background-color", background)
        ink = page.locator(".sidebar .selected svg").evaluate("e => getComputedStyle(e).color")
        row.hover()
        expect(row).not_to_have_css("background-color", "rgba(0, 0, 0, 0)")
        page.get_by_role("region", name="最近任务").get_by_role("link", name="查看全部").focus()
        page.keyboard.press("Tab")
        expect(row).to_be_focused()
        expect(row).to_have_css("outline-color", ink)


@pytest.mark.parametrize(
    "endpoint,title,other,empty",
    [
        ("evaluation-tasks", "最近任务", "最近测评报告", "暂无测评任务。"),
        ("reports", "最近测评报告", "最近任务", "暂无已归档报告。"),
    ],
)
def test_home_list_retry(home, endpoint, title, other, empty):
    page, url, lists, failed = home
    failed.add(endpoint)
    page.goto(url + "/#home")
    panel = page.get_by_role("region", name=title)
    healthy = page.get_by_role("region", name=other)
    expect(panel.get_by_role("status")).to_contain_text("读取失败")
    expect(healthy.get_by_role("listitem")).to_have_count(3)
    failed.clear()
    lists[endpoint] = []
    panel.get_by_role("button", name="重试").click()
    expect(panel.get_by_role("status")).to_have_text(empty)
    expect(healthy.get_by_role("listitem")).to_have_count(3)
