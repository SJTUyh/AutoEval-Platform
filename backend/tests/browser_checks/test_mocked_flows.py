"""UI contract checks; all API responses are simulated, never real model requests."""

import json
from pathlib import Path

import pytest
from playwright.sync_api import expect


def test_preflight_blocks_requires_confirmation_and_invalidates(browser_page):
    page, url, _ = browser_page
    page.add_init_script(path=Path(__file__).with_name("preflight.js"))
    page.goto(url + "/#console")
    def choose(label, value):
        select = page.get_by_label(label, exact=True)
        select.locator("xpath=ancestor::details[1]").locator("summary").click()
        select.select_option(value)
    choose("控制台模型服务", "target-1")
    choose("控制台执行资源", "resource-1")
    check = page.get_by_role("button", name="检查服务、资源与配置", exact=True)
    submit = page.get_by_role("button", name="发起测评", exact=True)
    check.click()
    expect(page.get_by_text("资源未就绪", exact=False)).to_be_visible()
    expect(submit).to_be_disabled()
    page.evaluate("window.hostReady = true")
    check.click()
    expect(page.get_by_text("容器就绪", exact=False)).to_be_visible()
    expect(submit).to_be_disabled()
    page.locator(".submission-review input[type=checkbox]").check()
    expect(submit).to_be_enabled()
    choose("控制台执行资源", "resource-2")
    expect(submit).to_be_disabled()
    assert page.evaluate("window.generated") == 0


def test_report_charts_comparison_and_missing_values(browser_page):
    page, url, _ = browser_page
    page.add_init_script(path=Path(__file__).with_name("charts.js"))
    page.goto(url + "/#report/chart-fixture")
    expect(page.locator(".report-charts")).to_contain_text("+5.00 个百分点")
    meters = page.locator(".report-charts [role=meter]")
    expect(meters).to_have_count(2)

    def change(code, name):
        # A new route forces a fresh report request without arbitrary sleeps.
        page.evaluate(code + f'; location.hash="report/{name}"')
        expect(page.locator(".breadcrumb")).to_contain_text("测评报告")

    change("window.chartReport.summary.accuracy=0;"
           "window.chartReport.baseline_comparison.measured_value=0;"
           "window.chartReport.baseline_comparison.baseline_value=0", "zero")
    expect(page.locator('.report-charts [aria-valuenow="0"]')).to_have_count(2)
    change('window.chartReport.baseline_comparison.status="missing"', "missing")
    expect(meters).to_have_count(1)
    change('window.chartReport.baseline_comparison.status="matched";'
           'window.chartReport.validity="partial"', "partial")
    expect(page.locator(".report-validity-badge")).to_have_text("部分有效")
    expect(meters).to_have_count(1)
    change('window.chartReport.evidence_status="missing"', "unverified")
    expect(meters).to_have_count(0)
    expect(page.locator(".report-score-empty")).to_contain_text("暂无可展示的准确率")
    expect(page.locator(".axis-plot")).to_have_count(0)


def test_dataset_row_opens_its_result_and_case_history(browser_page):
    page, url, _ = browser_page
    page.add_init_script(Path(__file__).with_name("charts.js").read_text(encoding="utf-8") + """
        const report = window.chartReport;
        report.dataset_results = ['A', 'B'].map((key, i) => ({
            dataset_key: key, validity: 'complete', evidence_status: 'verified',
            summary: {...report.summary, accuracy: i ? 0 : 100, subset_scope: i ? 'full' : 'lite'},
            baseline_comparison: {...report.baseline_comparison, baseline_key: 'baseline-' + key,
                measured_value: i ? 0 : 100, difference: i ? -70 : 30},
        }));
        window.reads = [];
        const read = window.fetch;
        window.fetch = async (url, options) => {
            window.reads.push(String(url));
            if (String(url).includes('/runs/')) return new Response(JSON.stringify({data:[]}));
            return read(url, options);
        };
    """)
    page.goto(url + "/#report/chart-fixture")
    expect(page.get_by_role("tab", name="总览")).to_have_attribute("aria-selected", "true")
    expect(page.get_by_role("button", name="查看详情")).to_have_count(0)
    datasets = page.get_by_role("tab", name="数据集结果")
    datasets.click()
    for key, score in [("B", "0.00%"), ("A", "100.00%")]:
        row = page.get_by_role("row").filter(has=page.get_by_role("cell", name=key, exact=True))
        row.get_by_role("button", name="查看详情").click()
        expect(page.get_by_role("heading", name=key, exact=True)).to_be_visible()
        expect(page.locator(".report-quality-metrics strong").first).to_have_text(score)
        expect(page.get_by_test_id("baseline-comparison")).to_contain_text(f"baseline-{key}")
        page.get_by_role("button", name="样本明细").click()
        page.wait_for_function(
            "key => window.reads.some(u => u.includes('/case-executions?') && "
            "new URL(u, location.origin).searchParams.get('dataset_key') === key)", arg=key,
        )
        expect(page.get_by_label("Case数据集筛选")).to_have_count(0)
        page.get_by_role("button", name="报告证据").click()
        expect(page.get_by_role("button", name="读取并校验报告证据")).to_be_visible()
        assert not page.evaluate("window.reads.some(u => u.endsWith('/evidence'))")
        page.get_by_role("button", name="返回数据集结果").click()
        expect(datasets).to_have_attribute("aria-selected", "true")
    reads = page.evaluate("window.reads.filter(u => u.includes('/case-executions?'))")
    assert all("dataset_key=" in request for request in reads)


def test_analysis_start_uses_independent_start_contract(browser_page):
    page, url, _ = browser_page
    page.add_init_script(path=Path(__file__).with_name("analysis.js"))
    page.goto(url + "/#report/analysis-fixture")
    page.get_by_role("tab", name="智能分析").click()
    expect(page.get_by_text("可能产生模型调用费用", exact=True)).to_be_visible()
    page.get_by_role("button", name="开始智能分析", exact=True).click()
    expect(page.get_by_text("状态：排队中", exact=False)).to_be_visible()
    calls = page.evaluate("window.analysisCalls")
    assert len(calls) == 1
    assert calls[0]["href"].endswith("/reports/analysis-fixture/analysis:start")
    assert calls[0]["method"] == "POST"


def test_report_summary_mixed_scores_and_help(browser_page):
    page, url, _ = browser_page
    page.add_init_script(Path(__file__).with_name("charts.js").read_text(encoding="utf-8") + """
        const report = window.chartReport;
        report.dataset_results = ['scored', 'missing'].map((key, i) => ({
            ...report, dataset_key: key, evidence_status: i ? 'missing' : 'verified',
            summary: {...report.summary, accuracy: i ? 93 : 0},
        }));
    """)
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(url + "/#report/chart-fixture")
    scores = page.get_by_role("table", name="各数据集成绩")
    expect(scores.locator("tbody tr").first.locator("td").nth(1)).to_have_text("0.00%")
    expect(scores.locator("tbody tr").last.locator("td").nth(1)).to_have_text("—")
    expect(page.get_by_role("meter")).to_have_attribute("aria-valuenow", "0")
    expect(page.locator(".axis-group").last).to_contain_text("缺测")
    hint = scores.get_by_role("button", name="证据说明")
    hint.scroll_into_view_if_needed()
    hint.hover()
    tooltip = page.get_by_role("tooltip")
    expect(tooltip).to_contain_text("当前归档")
    bounds = tooltip.bounding_box()
    assert 0 <= bounds["x"] and bounds["x"] + bounds["width"] <= 390
    assert tooltip.evaluate("""e => {
        const r = e.getBoundingClientRect();
        return e.contains(document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2));
    }""")
    page.keyboard.press("Escape")
    expect(tooltip).to_have_count(0)
    page.mouse.move(0, 0)
    hint.focus()
    expect(tooltip).to_be_visible()
    page.get_by_role("heading", name="测评报告", exact=True).click()
    expect(tooltip).to_have_count(0)


def test_analysis_retry_shows_cost_and_requires_confirmation(browser_page):
    page, url, _ = browser_page
    page.add_init_script(Path(__file__).with_name("analysis.js").read_text(encoding="utf-8")
                         + "\nsessionStorage.setItem('analysisState', 'failed')")
    page.goto(url + "/#report/analysis-fixture")
    page.get_by_role("tab", name="智能分析").click()
    retry = page.get_by_role("button", name="重新分析")
    expect(page.get_by_text("可能产生模型调用费用", exact=True)).to_be_visible()
    page.once("dialog", lambda dialog: dialog.dismiss())
    retry.click()
    assert page.evaluate("window.analysisCalls") == []
    page.once("dialog", lambda dialog: dialog.accept())
    retry.click()
    expect(page.get_by_text("状态：排队中", exact=False)).to_be_visible()
    assert page.evaluate("window.analysisCalls.map(c => c.href)") == [
        "/api/autoeval/v1/reports/analysis-fixture/analysis:retry"
    ]


def test_analysis_catalog_labels_cover_demo_states(browser_page):
    page, url, _ = browser_page
    page.add_init_script(path=Path(__file__).with_name("analysis.js"))
    page.goto(url + "/#reports")
    labels = {
        "queued": "排队中",
        "not_enabled": "未启用",
        "not_queued": "待排队",
        "unresolved": "待查证",
        "running": "分析中",
        "succeeded": "分析成功",
        "failed": "分析失败",
    }
    for state, label in labels.items():
        page.evaluate(
            "value => sessionStorage.setItem('analysisState', value)",
            state,
        )
        page.reload()
        expect(page.get_by_test_id("real-report-catalog")).to_be_visible()
        expect(page.locator(".report-analysis-status")).to_have_text(f"分析 · {label}")


def test_non_real_report_does_not_offer_analysis_start(browser_page):
    page, url, _ = browser_page
    page.add_init_script(path=Path(__file__).with_name("analysis.js"))
    page.goto(url + "/#reports")
    page.evaluate(
        "sessionStorage.setItem('analysisOrigin', 'simulation');"
        "sessionStorage.setItem('analysisState', 'not_queued')"
    )
    page.goto(url + "/#report/analysis-fixture")
    page.get_by_role("tab", name="智能分析").click()
    expect(page.get_by_text("非真实执行来源，不启用智能分析", exact=False)).to_be_visible()
    expect(page.get_by_role("button", name="开始智能分析", exact=True)).to_have_count(0)
    assert page.evaluate("window.analysisCalls") == []


def test_dataset_parallel_strategy_and_summary(browser_page):
    page, url, _ = browser_page
    page.route("**/api/**", lambda route: route.fulfill(json={"data": [], "next_offset": None}))
    page.goto(url + "/#console")
    table = page.locator(".planning-table")
    checkboxes = table.get_by_role("checkbox")
    checkboxes.first.check()
    table.get_by_role("button", name="全选", exact=True).click()
    expect(table.get_by_role("checkbox", checked=True)).to_have_count(4)
    table.get_by_role("button", name="取消全选", exact=True).click()
    expect(table.get_by_role("checkbox", checked=False)).to_have_count(4)
    table.get_by_role("button", name="全选", exact=True).click()

    card = page.get_by_role("region", name="数据集执行设置")
    summary = page.get_by_role("complementary", name="任务摘要")
    count = card.get_by_label("数据集同时运行数")
    card.get_by_role("button", name="并行执行").click()
    expect(count).to_have_value("4")
    expect(card.get_by_text("并行运行计划")).to_be_visible()
    expect(card.get_by_role("list", name="并行数据集").get_by_role("listitem")).to_have_count(4)
    expect(card.get_by_role("button", name="前移")).to_have_count(0)
    expect(summary).to_contain_text("最多 4 个")

    count.select_option("2")
    expect(card.get_by_text("启动优先级")).to_be_visible()
    card.get_by_role("button", name="MMMU-Pro 前移").click()
    card.get_by_role("button", name="串行执行").click()
    expect(card.get_by_text("执行顺序")).to_be_visible()
    expect(card.get_by_role("listitem").first).to_contain_text("MMMU-Pro")

    card.get_by_role("button", name="并行执行").click()
    page.get_by_role("checkbox", name="启用 AutomationBench").uncheck()
    expect(count).to_have_value("3")
    expect(count.locator("option")).to_have_count(2)
    expect(summary).to_contain_text("最多 3 个")


@pytest.mark.parametrize(
    ("snapshot", "label"),
    [({"dataset_concurrency": 3}, "并行"), ({"dataset_concurrency": 1}, "串行"), ({}, "待确认")],
)
def test_task_detail_shows_frozen_dataset_strategy(browser_page, snapshot, label):
    page, url, _ = browser_page
    page.route("**/api/**", lambda route: route.fulfill(json={"data": [], "next_offset": None}))
    user = {"login": "tester", "display_name": "Tester", "role": "admin", "provider": "local"}
    page.route("**/auth/me", lambda route: route.fulfill(json={"data": user}))
    task = {
        "id": "strategy-task",
        "state": "accepted",
        "snapshot": snapshot,
        "datasets": [
            {"id": "gpqa", "dataset": "GPQA", "state": "accepted"},
            {"id": "mmmu", "dataset": "MMMU-Pro", "state": "accepted"},
        ],
        "cleanup": {"state": "not_scheduled", "attempt_count": 0},
    }
    page.route("**/evaluation-tasks/strategy-task", lambda route: route.fulfill(json={"data": task}))
    page.goto(url + "/#run/strategy-task")
    expect(page.get_by_text(f"运行方式 {label} · 探索", exact=True)).to_be_visible()


@pytest.mark.parametrize(
    ("scopes", "label"),
    [([], "Lite"), (["full", "full"], "全量"), (["full", "lite"], "全量与 Lite")],
)
def test_report_overview_shows_dataset_scope(browser_page, scopes, label):
    page, url, _ = browser_page
    page.add_init_script(path=Path(__file__).with_name("charts.js"))
    page.add_init_script(
        """document.addEventListener('DOMContentLoaded', () => {
            const report = window.chartReport;
            const scopes = JSON.parse(decodeURIComponent(location.search.slice(1)));
            if (scopes.length) {
                report.dataset_results = scopes.map((scope, index) => ({
                    ...report,
                    dataset_key: String(index),
                    summary: {...report.summary, subset_scope: scope},
                }));
                delete report.summary.subset_scope;
            }
        });"""
    )
    page.goto(f"{url}/?{json.dumps(scopes, separators=(',', ':'))}#report/chart-fixture")
    if scopes:
        table = page.get_by_role("table", name="各数据集成绩")
        for index, scope in enumerate(scopes):
            expect(table.locator("tbody tr").nth(index).locator("td").nth(3)).to_have_text(
                "Lite" if scope == "lite" else "全量"
            )
    else:
        expect(page.locator(".report-score-strip")).to_contain_text(label)
