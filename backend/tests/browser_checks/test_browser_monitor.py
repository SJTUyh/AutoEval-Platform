import re
from pathlib import Path

import pytest
from playwright.sync_api import expect

FIXTURE = Path(__file__).with_name("monitor.js")


def open_run(page, url):
    page.add_init_script(path=FIXTURE)
    page.goto(url + "/#run/fixture-run")


def test_host_output_paths_survive_cleanup_and_distinguish_jobs(browser_page):
    page, url, _ = browser_page
    page.context.grant_permissions(["clipboard-read", "clipboard-write"], origin=url)
    page.add_init_script(FIXTURE.read_text(encoding="utf-8") + """
        const env = {resource_id:'node',host:'fixture-node',tool:'aisbench',revision:'rev',
          container_id:'123456789abc',state:'running'};
        window.detail.datasets = [{id:'first',dataset:'GPQA',state:'running',execution_environment:env}];
        window.detail.job_environments = [1,2,3].map(round => ({
          round, job_id:'child-'+round, dataset:'GPQA', environment:{...env,
            host_output_path:round === 1 ? null : '/data/autoeval/outputs/test/child-'+round}
        }));
    """)
    page.goto(url + "/#run/fixture-run")
    page.get_by_role("button", name="监控快照", exact=True).click()
    expect(page.get_by_text("未记录", exact=True).first).to_be_visible()
    path = "/data/autoeval/outputs/test/child-3"
    expect(page.get_by_text(path, exact=True)).to_be_visible()
    page.evaluate("""() => {
        window.detail.job_environments.forEach(job => job.environment.state='cleaned');
        window.detail.state='completed';
    }""")
    expect(page.get_by_text("已回收", exact=True)).to_have_count(3)
    page.get_by_role("button", name="复制路径").last.click()
    assert page.evaluate("navigator.clipboard.readText()") == path


def test_monitor_loading_is_not_reported_as_not_collected(browser_page):
    page, url, _ = browser_page
    page.add_init_script(path=FIXTURE)
    page.add_init_script(
        "window.monitorDelay=500; window.monitor={collection_status:'not_collected',stale:false}"
    )
    page.goto(url + "/#run/fixture-run")
    navigation = page.get_by_role("group", name="任务详情视图")
    expect(navigation.get_by_role("button", name="运行概览")).to_have_attribute("aria-pressed", "true")
    navigation.get_by_role("button", name="监控快照").click()
    expect(page.get_by_text("正在读取工具监控…", exact=True)).to_be_visible()
    expect(page.get_by_text("本次运行未采集工具监控。", exact=True)).to_have_count(0)
    expect(page.get_by_text("本次运行未采集工具监控。", exact=True)).to_be_visible()
    expect(navigation.get_by_role("button", name="测评产物")).to_be_visible()
    expect(page.get_by_test_id("monitor-snapshots")).to_be_visible()
    navigation.get_by_role("button", name="执行日志", exact=True).click()
    expect(page.get_by_test_id("monitor-log")).to_contain_text("fixture archived log")


def test_monitor_polling_visibility_stale_terminal_and_controlled_evidence(browser_page):
    page, url, _ = browser_page
    open_run(page, url)
    expect(page.get_by_text("工具运行详情", exact=True)).to_have_count(0)
    expect(page.get_by_role("button", name="运行概览")).to_have_attribute("aria-pressed", "true")
    page.wait_for_function("window.monitorCalls >= 3")

    page.evaluate("window.fixtureHidden=true")
    hidden_calls = page.evaluate("window.monitorCalls")
    page.wait_for_timeout(2200)
    assert page.evaluate("window.monitorCalls") == hidden_calls
    page.evaluate("window.fixtureHidden=false")
    page.wait_for_function(f"window.monitorCalls > {hidden_calls}")

    page.evaluate("window.monitor.stale=true")
    expect(page.get_by_text("监控数据更新延迟，保留上次观测。", exact=True)).to_be_visible()
    expect(page.get_by_role("progressbar", name="样本进度")).to_have_attribute("aria-valuenow", "40")

    page.evaluate(
        "window.detail.state='completed'; window.monitor.stale=false; window.monitor.snapshot_kind='final'; window.monitor.tool_status='finish'; window.monitor.finish_count=5"
    )
    expect(page.get_by_role("progressbar")).to_have_attribute("aria-valuenow", "100")
    page.get_by_role("button", name="监控快照", exact=True).click()
    expect(page.get_by_text("终态已归档", exact=True)).to_be_visible()
    terminal_calls = page.evaluate("window.monitorCalls")
    page.wait_for_timeout(2200)
    assert page.evaluate("window.monitorCalls") == terminal_calls

    page.get_by_test_id("monitor-snapshots").get_by_role("button", name="终态快照", exact=False).click()
    expect(page.get_by_test_id("monitor-evidence")).to_contain_text('"snapshot_kind": "final"')

    page.get_by_role("button", name="执行日志", exact=True).click()
    expect(page.get_by_test_id("monitor-log")).to_contain_text("fixture archived log")
    page.evaluate("window.logFailure=true")
    page.get_by_role("button", name="运行概览", exact=True).click()
    page.get_by_role("button", name="执行日志", exact=True).click()
    expect(page.get_by_text("本次运行未归档执行日志，或日志校验未通过。", exact=True)).to_be_visible()


def test_monitor_last_observed_is_not_called_final(browser_page):
    page, url, _ = browser_page
    page.add_init_script(path=FIXTURE)
    page.add_init_script(
        "window.detail.state='completed'; window.monitor.snapshot_kind='last_observed'"
    )
    page.goto(url + "/#run/fixture-run")
    page.get_by_role("button", name="监控快照", exact=True).click()
    expect(page.get_by_text("仅最后观测（非终态）", exact=True)).to_be_visible()
    expect(page.get_by_text("终态已归档", exact=True)).to_have_count(0)


def test_case_detail_uses_server_state_filter_and_row_evidence(browser_page):
    page, url, _ = browser_page
    page.add_init_script(path=FIXTURE)
    page.goto(url + "/#run/fixture-run")
    expect(page.get_by_text("判分准确率", exact=True)).to_be_visible()
    expect(page.get_by_text("80.00%", exact=True)).to_be_visible()
    expect(page.get_by_test_id("run-progress")).to_be_visible()
    expect(page.get_by_role("progressbar")).to_have_attribute("aria-valuenow", "40")

    table = page.get_by_test_id("case-attempts")
    expect(table).to_contain_text("上游请求超时")
    expect(table).to_contain_text("执行成功")

    page.get_by_label("Case执行状态筛选").select_option("failed")
    expect(table).to_contain_text("上游请求超时")
    expect(table).not_to_contain_text("执行成功")
    assert any("state=failed" in query for query in page.evaluate("window.caseQueries"))

    page.get_by_role("button", name="查看第1次证据", exact=True).click()
    dialog = page.locator("dialog")
    expect(dialog).to_contain_text("Fixture prompt")
    expect(dialog).to_contain_text("UPSTREAM_TIMEOUT")
    expect(page.get_by_test_id("case-evidence")).to_contain_text('"state": "failed"')


def test_monitor_progress_unknown_zero_and_completed(browser_page):
    page, url, _ = browser_page
    page.add_init_script(path=FIXTURE)
    page.add_init_script("window.monitor.finish_count=null; window.detail.state='running'")
    page.goto(url + "/#run/fixture-run")
    bar = page.get_by_role("progressbar", name="样本进度")
    expect(page.get_by_text("等待样本计数", exact=True)).to_be_visible()
    assert bar.get_attribute("aria-valuenow") is None
    page.evaluate("window.monitor.finish_count=0")
    page.get_by_role("button", name="配置快照", exact=True).click()
    page.get_by_role("button", name="运行概览", exact=True).click()
    expect(bar).to_have_attribute("aria-valuenow", "0")
    expect(page.get_by_text("0 / 5 · 0%", exact=True)).to_be_visible()
    page.evaluate("window.monitor.finish_count=5;window.monitor.snapshot_kind='final'")
    page.get_by_role("button", name="配置快照", exact=True).click()
    page.get_by_role("button", name="运行概览", exact=True).click()
    expect(bar).to_have_attribute("aria-valuenow", "100")
    expect(page.get_by_text("5 / 5 · 100%", exact=True)).to_be_visible()


def test_completed_dataset_uses_archived_counts_in_overview_and_table(browser_page):
    page, url, _ = browser_page
    page.add_init_script(FIXTURE.read_text(encoding="utf-8") + """
        window.detail.datasets = [{id:'child',dataset:'DeepSWE',state:'running',
          selected_cases:5,summary:{progress:{finish_count:0,total_count:5}}}];
        window.monitor.finish_count = 0;
    """)
    page.goto(url + "/#run/fixture-run")
    expect(page.get_by_text("0 / 5 · 0%", exact=True)).to_be_visible()
    expect(page.get_by_role("region", name="数据集执行结果")).to_contain_text("— / 5")
    page.evaluate("""() => {
        window.detail.state = 'completed';
        window.detail.datasets[0].state = 'succeeded';
        window.detail.datasets[0].summary = {observed_cases:5,expected_cases:5};
    }""")
    expect(page.get_by_role("region", name="数据集执行结果")).to_contain_text("5 / 5", timeout=10000)
    expect(page.get_by_role("progressbar")).to_have_attribute("aria-valuenow", "100")


def test_terminal_overview_uses_saved_last_observation_without_monitor_counts(browser_page):
    page, url, _ = browser_page
    page.add_init_script(FIXTURE.read_text(encoding="utf-8") + """
        window.detail.state = 'cancelled';
        window.detail.datasets = [{id:'child',dataset:'DeepSWE',state:'cancelled',
          summary:{progress:{finish_count:2,total_count:5,stale:true,snapshot_kind:'last_observed'}}}];
        window.monitor.finish_count = null;
    """)
    page.goto(url + "/#run/fixture-run")
    expect(page.get_by_text("样本观测已过期", exact=True)).to_be_visible()
    expect(page.get_by_test_id("run-progress")).to_contain_text("最后观测")
    expect(page.get_by_role("progressbar")).to_have_attribute("aria-valuenow", "40")
    page.get_by_role("button", name="监控快照").click()
    expect(page.get_by_text("最后观测样本 2 / 5（已过期）", exact=True)).to_be_visible()


def test_case_list_explains_deepswe_verifier_failure(browser_page):
    page, url, _ = browser_page
    page.add_init_script(FIXTURE.read_text(encoding="utf-8") + """
        Object.assign(window.cases[0], {dataset_key: 'DeepSWE', error_code: 'DEEPSWE_VERIFIER_APPLY_FAILED'});
        window.cases[0].tool_metadata.score = null;
    """)
    page.goto(url + "/#run/fixture-run")
    row = page.get_by_role("row").filter(has_text="评分无效：验证器未能应用补丁")
    expect(row).to_contain_text("执行失败")
    expect(row).to_contain_text("未提供评分")


def test_case_list_refreshes_when_running_task_completes(browser_page):
    page, url, _ = browser_page
    page.add_init_script(FIXTURE.read_text(encoding="utf-8") + "\nwindow.savedCases=window.cases;window.cases=[];window.detail.report=null")
    page.goto(url + "/#run/fixture-run")
    expect(page.get_by_role("status").filter(has_text="该运行暂无 case 执行记录。")).to_be_visible()
    page.evaluate("window.cases=window.savedCases;window.detail.state='completed'")
    expect(page.get_by_test_id("case-attempts")).to_be_visible(timeout=10000)
    expect(page.get_by_test_id("case-attempts")).to_contain_text("上游请求超时")


def test_waiting_progress_has_phases_live_elapsed_and_terminal_freeze(browser_page):
    from datetime import UTC, datetime
    page, url, _ = browser_page
    page.clock.install(time=datetime(2026, 11, 12, 12, 0, tzinfo=UTC))
    page.add_init_script(path=FIXTURE)
    page.add_init_script("window.detail.state='queued';window.detail.created_at='2026-11-12T11:58:55Z';window.monitor={collection_status:'not_collected',stale:false}")
    page.goto(url + "/#run/fixture-run")
    panel = page.get_by_role("region", name="任务进度与耗时")
    expect(panel.get_by_text("提交与排队", exact=True)).to_be_visible()
    expect(panel.locator('[aria-current="step"]')).to_contain_text("提交与排队")
    expect(page.get_by_test_id("run-elapsed")).to_have_text("1m 05s")
    assert page.get_by_role("progressbar").get_attribute("aria-valuenow") is None
    page.clock.run_for(2000)
    expect(page.get_by_test_id("run-elapsed")).to_have_text("1m 07s")
    page.evaluate("window.detail.state='completed';window.detail.events=[{seq:2,type:'completed',created_at:'2026-11-12T12:00:02Z'}]")
    page.clock.run_for(3000)
    expect(panel.get_by_text("总耗时", exact=True)).to_be_visible()
    phases = panel.get_by_role("list", name="任务阶段")
    expect(phases.get_by_role("listitem", name=re.compile("已完成$"))).to_have_count(5)
    expect(phases.locator(".phase-spinner")).to_have_count(0)
    expect(page.get_by_test_id("run-elapsed")).to_have_text("1m 07s")
    page.clock.run_for(5000)
    expect(page.get_by_test_id("run-elapsed")).to_have_text("1m 07s")


def test_unknown_progress_is_empty_and_stage_animates_only_while_active(browser_page):
    page, url, _ = browser_page
    page.add_init_script(path=FIXTURE)
    page.add_init_script("window.detail.state='preparing';window.detail.events=[{type:'preparing',created_at:window.detail.created_at}];window.monitor.finish_count=null")
    page.goto(url + "/#run/fixture-run")
    panel = page.get_by_role("region", name="任务进度与耗时")
    expect(panel.locator(".phase-spinner")).to_have_count(1)
    expect(panel.get_by_text("等待样本计数", exact=True)).to_be_visible()
    bar = panel.get_by_role("progressbar")
    assert bar.get_attribute("aria-valuenow") is None
    assert bar.locator("i").evaluate("e => getComputedStyle(e).width") == "0px"
    page.evaluate("window.detail.state='failed'")
    expect(panel.locator(".phase-spinner")).to_have_count(0)
    expect(panel.get_by_role("listitem", name="环境准备，最后记录阶段")).to_be_visible()
    expect(panel.get_by_role("listitem", name="测评执行，无完成记录")).to_be_visible()
    expect(panel.get_by_text("未记录样本进度")).to_be_visible()
    expect(panel.get_by_role("progressbar")).to_have_count(0)
    expect(panel.get_by_text("总耗时", exact=True)).to_be_visible()


@pytest.mark.parametrize(
    ("events", "last_phase"),
    [(["aggregating", "failed", "follow_up_queued", "cancelled"], "提交与排队"),
     (["cancelled"], None)],
)
def test_cancelled_run_uses_latest_round_phase(browser_page, events, last_phase):
    page, url, _ = browser_page
    page.add_init_script(FIXTURE.read_text(encoding="utf-8") + f"""
        window.detail.state = 'cancelled';
        window.detail.events = {events!r}.map(type => ({{type, created_at: window.detail.created_at}}));
    """)
    page.goto(url + "/#run/fixture-run")
    phases = page.get_by_role("list", name="任务阶段")
    expect(phases.get_by_role("listitem")).to_have_count(5)
    expect(phases.locator(".phase-spinner")).to_have_count(0)
    if last_phase:
        expect(phases.get_by_role("listitem", name=f"{last_phase}，最后记录阶段")).to_be_visible()
    else:
        expect(phases.get_by_role("listitem", name=re.compile("无完成记录$"))).to_have_count(5)
        expect(page.get_by_text("未记录结束前的阶段")).to_be_visible()


def test_native_prediction_progress_updates_before_report_exists(browser_page):
    page, url, _ = browser_page
    page.add_init_script(path=FIXTURE)
    page.add_init_script("window.detail.report=null;window.monitor.source='aisbench_native_predictions';window.monitor.finish_count=0")
    page.goto(url + "/#run/fixture-run")
    bar = page.get_by_role("progressbar", name="样本进度")
    animation = "() => getComputedStyle(document.querySelector('[role=progressbar] i'), '::after').animationName"
    expect(bar).to_have_attribute("aria-valuenow", "0")
    assert page.evaluate(animation) == "none"
    page.evaluate("window.monitor.finish_count=2")
    expect(bar).to_have_attribute("aria-valuenow", "40", timeout=7000)
    expect(page.get_by_text("2 / 5 · 40%", exact=True)).to_be_visible()
    assert page.evaluate(animation) == "sample-progress-shimmer"
    page.emulate_media(reduced_motion="reduce")
    assert page.evaluate(animation) == "none"
    page.emulate_media(reduced_motion="no-preference")
    page.evaluate("window.monitor.stale=true")
    expect(page.get_by_test_id("run-progress")).to_have_class(re.compile(r"\bstale\b"))
    assert page.evaluate(animation) == "none"
    page.evaluate("window.monitor.stale=false")
    page.evaluate("window.monitor.finish_count=5;window.monitor.snapshot_kind='final'")
    expect(bar).to_have_attribute("aria-valuenow", "100", timeout=7000)
    expect(page.get_by_text("5 / 5 · 100%", exact=True)).to_be_visible()
    assert page.evaluate(animation) == "none"


def test_executor_files_open_directly_from_task_navigation(browser_page):
    page, url, _ = browser_page
    page.add_init_script("window.executorFilesEnabled = true")
    open_run(page, url)
    nav = page.get_by_role("group", name="任务详情视图")
    expect(nav.get_by_role("button")).to_have_text(
        ["运行概览", "执行日志", "测评产物", "监控快照", "配置快照"]
    )
    nav.get_by_role("button", name="测评产物").click()
    files = page.get_by_role("region", name="测评产物")
    expect(files.get_by_role("rowheader", name="output", exact=True)).to_have_count(1)
    expect(files.get_by_role("button", name="output/case.txt")).to_have_text("case.txt")
    expect(files.get_by_role("cell", name="1.5 MB", exact=True)).to_have_attribute("title", "1500000 B")
    expect(files.get_by_role("cell", name="2 GB", exact=True)).to_have_attribute("title", "2000000000 B")
    files.get_by_role("button", name="output/case.txt").click()
    preview = files.get_by_role("dialog", name="文件预览")
    expect(preview.get_by_label("文件内容")).to_have_text("sample")
    preview.get_by_role("button", name="关闭预览").click()
    expect(files.get_by_role("button", name="output/case.txt")).to_be_visible()

@pytest.mark.parametrize(("validity", "label"), [
    ("complete", "所选清单完整"), ("partial", "部分有效"), ("invalid", "评分无效"),
    ("failed", "执行失败"), ("failed_summary", "执行失败摘要"), ("unknown", "状态待确认"),
    (None, "未生成"),
])
def test_summary_cards_show_chinese_validity_and_preserve_zero(browser_page, validity, label):
    page, url, _ = browser_page
    setup = f"window.detail.report.validity = '{validity}'" if validity else "window.detail.report = null"
    page.add_init_script(FIXTURE.read_text(encoding="utf-8") + "\nwindow.detail.report.summary.accuracy = 0;\n" + setup)
    page.goto(url + "/#run/fixture-run")
    cards = page.get_by_label("样本与报告指标")
    expect(cards.locator("dt")).to_have_text(["计划样本", "执行成功", "执行异常", "缺测样本", "判分准确率", "报告有效性"])
    expected = ["5", "5", "0", "0", "0.00%", label] if validity else ["5", "—", "—", "—", "—", label]
    expect(cards.locator("dd")).to_have_text(expected)


@pytest.mark.parametrize(("scores", "report_status", "dataset_status", "expected"), [
    ([69.03], "verified", "verified", "69.03%"),
    ([0], "verified", "verified", "0.00%"),
    ([69.03, 50], "verified", "verified", "—"),
    ([69.03], "invalid", "verified", "—"),
    ([69.03], "verified", "missing", "—"),
])
def test_summary_uses_single_native_dataset_score_without_aggregating(
    browser_page, scores, report_status, dataset_status, expected
):
    page, url, _ = browser_page
    page.add_init_script(FIXTURE.read_text(encoding="utf-8") + f"""
        window.detail.state = 'failed';
        window.reportEvidenceStatus = '{report_status}';
        window.datasetEvidenceStatus = '{dataset_status}';
        window.detail.snapshot.sample_count = 113;
        window.detail.report.validity = 'partial';
        window.detail.report.summary = {{
            successful_samples: 112, failed_samples: 1, missing_samples: 0,
            expected_samples: 113, executed_attempts: 113, accuracy: null,
            dataset_results: {scores!r}.map((accuracy, index) => ({{
                dataset_key: index ? 'GPQA' : 'DeepSWE',
                summary: {{accuracy, validity: 'partial', metric_conversion: 'verified_native_summary'}}
            }}))
        }};
        window.detail.datasets = {scores!r}.map((accuracy, index) => ({{
            id: 'child-' + index, dataset: index ? 'GPQA' : 'DeepSWE', state: 'failed',
            summary: {{accuracy, observed_cases: 113, expected_cases: 113}}
        }}));
    """)
    page.goto(url + "/#run/fixture-run")
    cards = page.get_by_label("样本与报告指标")
    expect(cards.locator("dd").nth(4)).to_have_text(expected)
    rows = page.get_by_role("region", name="数据集执行结果").locator("tbody tr")
    expect(rows).to_have_count(len(scores))
    for index, score in enumerate(scores):
        value = f"{score:.2f}%" if report_status == dataset_status == "verified" else "—"
        expect(rows.nth(index).locator("td").nth(3)).to_have_text(value)


@pytest.mark.parametrize("count", [1, 3, 113])
def test_completed_task_shows_current_case_errors(browser_page, count):
    page, url, _ = browser_page
    page.add_init_script(FIXTURE.read_text(encoding="utf-8") + f"""
        const outcome = {{state:'completed', expected_cases:113, case_error_count:{count}}};
        const target = {{dataset_key:'DeepSWE', sample_id:'koota-composite-trait-aspects'}};
        Object.assign(window.detail, {{state:'completed', outcome, follow_up_enabled:true,
          single_error_case:{'target' if count == 1 else 'null'}, datasets:[
            {{id:'child',dataset:'DeepSWE',state:'succeeded',outcome:{{...outcome,state:'succeeded'}},
             summary:{{observed_cases:113,expected_cases:113}}}}
          ]}});
        window.detail.snapshot.sample_count = 113;
        window.detail.report.validity = 'partial';
        window.detail.report.summary = {{successful_samples:113-{count}, failed_samples:{count},
          missing_samples:0, accuracy:null, dataset_results:[{{dataset_key:'DeepSWE',
          summary:{{accuracy:{'67.26' if count == 1 else 'null'}}}}}]}};
    """)
    page.goto(url + "/#tasks")
    label = "已完成（全部 Case 异常）" if count == 113 else f"已完成（{count} 个 Case 异常）"
    cell = page.get_by_role("cell").filter(has=page.locator(".run-case-note"))
    expect(cell.locator(".run-status.success")).to_have_text("已完成")
    prefix = "全部 " if count == 113 else ""
    expect(cell.locator(".run-case-note")).to_have_text(f"{prefix}{count} 个 Case 异常")
    page.get_by_label("任务状态筛选").select_option("completed_with_errors")
    page.goto(url + "/#run/fixture-run")
    expect(page.get_by_test_id("evaluation-state")).to_have_text(label)
    expect(page.get_by_role("region", name="数据集执行结果")).to_contain_text(label)
    expect(page.get_by_label("任务阶段").locator("li.done")).to_have_count(5)
    expect(page.get_by_label("任务阶段")).to_contain_text(f"{count} 个 Case 异常")
    if count == 1:
        expect(page.get_by_label("样本与报告指标").locator("dd")).to_have_text(
            ["113", "112", "1", "0", "67.26%", "部分有效"]
        )
        retry = page.get_by_role("button", name="重试 1 个异常 Case")
        for theme in ("紫色", "金黄色"):
            page.get_by_role("button", name="外观设置", exact=True).click()
            page.get_by_role("button", name=theme, exact=True).click()
            page.get_by_role("button", name="关闭外观设置").click()
            retry.hover()
            retry.focus()
            expect(retry).to_be_focused()
            expect(page.get_by_test_id("evaluation-state")).to_have_text(label)
        retry.click()
        expect(page.get_by_role("dialog")).to_contain_text("DeepSWE · koota-composite-trait-aspects")
    else:
        page.get_by_role("button", name=f"查看 {count} 个异常 Case").click()
        expect(page.get_by_label("Case执行状态筛选")).to_have_value("current_errors")


def test_task_list_lifecycle_status_layout(browser_page):
    page, url, _ = browser_page
    page.add_init_script(FIXTURE.read_text(encoding="utf-8") + """
        const states = ['completed', 'completed', 'cancelling', 'cancelled', 'failed', 'running'];
        window.taskList = states.map((state, i) => ({
          ...window.detail, id:'task-' + i, state, datasets:['DeepSWE'],
          remote_model:'deepseek-flash', sample_count:113, resource_kind:'customer_ssh',
          outcome:i === 1 ? {state, expected_cases:113, case_error_count:1} : null,
        }));
    """)
    page.goto(url + "/#tasks")
    cells = page.locator("td.run-state-column")
    expect(cells.locator(".run-status")).to_have_text(
        ["已完成", "已完成", "取消确认中", "已取消", "执行失败", "执行中"]
    )
    expect(cells.locator(".run-case-note")).to_have_count(1)
    for i, tone in enumerate(["success", "success", "warning", "neutral", "error", "info"]):
        expect(cells.nth(i).locator(f".run-status.{tone}")).to_be_visible()
    for width in [1440, 390]:
        page.set_viewport_size({"width": width, "height": 900})
        cell = cells.nth(1)
        cell.scroll_into_view_if_needed()
        badge = cell.locator(".run-status").bounding_box()
        note = cell.locator(".run-case-note").bounding_box()
        assert badge["x"] == pytest.approx(note["x"], abs=1)
        assert note["y"] >= badge["y"] + badge["height"]
        assert note["x"] + note["width"] <= cell.bounding_box()["x"] + cell.bounding_box()["width"]


def test_summary_shortcuts_reset_filters_and_preserve_attempt_metadata(browser_page):
    page, url, _ = browser_page
    page.add_init_script(FIXTURE.read_text(encoding="utf-8") + """
        window.detail.state = 'failed';
        window.detail.report.validity = 'partial';
        window.detail.datasets = ['GPQA', 'DeepSWE'].map(dataset => ({
            id: dataset, dataset, state: 'failed', summary: {observed_cases: 5, expected_cases: 5}
        }));
        const [failed, succeeded] = window.cases;
        window.cases = Array.from({length: 21}, (_, i) => ({
            ...failed, id: 'attempt-' + i, sample_id: 'q-' + i, evidence_available: false,
            tool_metadata: {...failed.tool_metadata, score: 0, input_tokens: 0},
        }));
        window.cases.push({...succeeded, dataset_key: 'DeepSWE', sample_id: 'other'});
    """)
    page.goto(url + "/#run/fixture-run")
    table = page.get_by_test_id("case-attempts")
    datasets = page.get_by_role("region", name="数据集执行结果")
    select_dataset = page.get_by_label("Case数据集筛选")
    select_state = page.get_by_label("Case执行状态筛选")
    search = page.get_by_label("回溯样本ID")
    datasets.get_by_role("button", name="查看样本").last.click()
    expect(select_dataset).to_have_value("DeepSWE")
    expect(table).to_contain_text("other")
    search.fill("other")
    search.press("Enter")
    page.get_by_role("button", name="查看失败样本").click()
    expect(select_state).to_have_value("failed")
    expect(select_dataset).to_have_value("")
    expect(search).to_have_value("")
    page.get_by_role("button", name="下一页").click()
    expect(table.locator("tbody tr")).to_have_count(1)
    expect(table).to_contain_text("q-20")
    page.get_by_role("button", name="查看失败样本").click()
    expect(table.locator("tbody tr")).to_have_count(20)
    table.get_by_role("button", name="查看第1次尝试详情").first.click()
    dialog = page.get_by_role("dialog")
    expect(dialog).to_contain_text("证据尚未归档")
    expect(dialog).to_contain_text("输入 0 / 输出 未采集")
    expect(dialog).to_contain_text("UPSTREAM_TIMEOUT")
    expect(dialog.locator("div").filter(has=page.get_by_text("得分", exact=True)).last).to_contain_text("0")
    page.keyboard.press("Escape")
    datasets.get_by_role("button", name="查看样本").last.click()
    expect(select_state).to_have_value("")
    expect(table).to_contain_text("未提供评分")
    page.get_by_role("button", name="清除筛选").click()
    expect(select_dataset).to_have_value("")
    expect(page.get_by_text("部分有效", exact=True)).to_be_visible()


def test_cancelling_performance_task_keeps_resource_warning_and_load(browser_page):
    page, url, _ = browser_page
    page.add_init_script(FIXTURE.read_text(encoding="utf-8") + """
        window.detail.state = 'cancelling';
        window.detail.snapshot.dataset_configurations = [{config: {
            subcommand: 'llm_perf', params: {concurrency: 4, requests: 24}
        }}];
        window.detail.datasets = [{id: 'perf', dataset: 'llm_perf', state: 'running',
            execution_environment: {state: 'cleanup_pending', tool: 'aisbench', revision: 'fixture',
                host: 'fixture-host', resource_id: 'fixture-node'}}];
    """)
    page.goto(url + "/#run/fixture-run")
    expect(page.get_by_test_id("evaluation-state")).to_have_text("取消确认中")
    expect(page.get_by_text("正在确认远端停止，资源仍保留占用。")).to_be_visible()
    expect(page.get_by_role("heading", name="性能负载与执行记录")).to_be_visible()
    expect(page.get_by_label("样本与报告指标")).to_have_count(0)
    expect(page.get_by_text("配置请求数", exact=True)).to_be_visible()
    expect(page.get_by_role("button", name="查看失败样本")).to_have_count(0)
    expect(page.get_by_test_id("case-detail")).to_have_count(0)
    page.get_by_role("button", name="监控快照").click()
    expect(page.get_by_role("region", name="llm_perf", exact=True)).to_contain_text("fixture-host")
    expect(page.get_by_text("待清理", exact=True)).to_be_visible()

def test_failed_run_shows_progress_per_dataset_and_formats_durations(browser_page):
    page, url, _ = browser_page
    page.add_init_script(FIXTURE.read_text(encoding="utf-8") + """
        window.detail.state = 'failed';
        window.detail.datasets = [
            {id:'a', dataset:'GPQA', state:'failed', actual_duration_sec:90061,
                summary:{observed_cases:5, expected_cases:5}},
            {id:'b', dataset:'DeepSWE', state:'cancelled', actual_duration_sec:0,
                summary:{progress:{finish_count:0,total_count:3,snapshot_kind:'last_observed'}}},
            {id:'c', dataset:'MMMU-Pro', state:'cancelled'}
        ];
        window.cases[0].tool_metadata.duration_sec = 716.552;
        window.cases[1].tool_metadata.duration_sec = 11.15;
    """)
    page.goto(url + "/#run/fixture-run")
    summary = page.get_by_role("region", name="执行摘要")
    rows = summary.get_by_label("数据集最新执行进度").locator(":scope > div")
    expect(rows.nth(0)).to_contain_text("样本进度（已归档）")
    expect(rows.nth(0)).to_contain_text("5 / 5 · 100%")
    expect(rows.nth(1)).to_contain_text("0 / 3 · 0%")
    expect(rows.nth(2)).to_contain_text("未记录样本进度")
    expect(page.get_by_test_id("evaluation-state")).to_have_text("执行失败")
    datasets = page.get_by_role("region", name="数据集执行结果")
    expect(datasets).to_contain_text("25h 01m 01s")
    expect(datasets.get_by_role("cell", name="0s", exact=True)).to_be_visible()
    attempts = page.get_by_test_id("case-attempts")
    expect(attempts.get_by_role("cell", name="11m 56.552s", exact=True)).to_be_visible()
    expect(attempts.get_by_role("cell", name="11.15s", exact=True)).to_be_visible()
    attempts.get_by_role("button", name="查看第1次证据").click()
    expect(page.get_by_role("dialog").get_by_text("11m 56.552s", exact=True)).to_be_visible()

def test_live_log_and_outputs_in_production(browser_page):
    page, url, _ = browser_page
    page.add_init_script("window.liveJobs = [{id:'job-1', round:1, dataset:'DeepSWE', state:'running'}]")
    open_run(page, url)
    page.get_by_role("button", name="执行日志", exact=True).click()
    log = page.get_by_test_id("monitor-log")
    expect(log).to_contain_text("作业启动")
    page.evaluate("window.logLine = '首个样本完成'")
    expect(log).to_contain_text("首个样本完成")
    page.evaluate("window.logLine = '第二个样本完成'")
    log.evaluate("el => {el.scrollTop = 0; el.dispatchEvent(new Event('scroll'))}")
    expect(log).to_contain_text("第二个样本完成")
    assert log.evaluate("el => el.scrollTop") == 0
    page.evaluate("window.logFailure = true")
    expect(page.get_by_text("上次更新", exact=False)).to_be_visible()
    expect(log).to_contain_text("第二个样本完成")
    page.evaluate("window.logFailure = false; window.logLine = '已恢复连接'")
    expect(log).to_contain_text("已恢复连接")
    page.get_by_role("button", name="测评产物", exact=True).click()
    expect(page.get_by_role("button", name="作业目录")).to_have_count(0)
    page.get_by_role("button", name="output/case.txt").click()
    preview = page.get_by_label("文件内容")
    expect(preview).to_have_text("sample")
    page.evaluate("window.sampleText='updated sample file'")
    expect(preview).to_have_text("updated sample file", timeout=9000)
    expect(page.get_by_role("button", name="output/new.json")).to_be_visible()
    expect(page.get_by_role("cell", name="19 B", exact=True)).to_be_visible()
    page.get_by_role("button", name="执行日志", exact=True).click()
    page.evaluate("window.detail.state='failed'")
    expect(log).to_contain_text("归档终态")
    expect(page.get_by_test_id("evaluation-state")).to_contain_text("执行失败")
    page.wait_for_timeout(200)
    reads = page.evaluate("window.logReads")
    page.wait_for_timeout(2400)
    assert page.evaluate("window.logReads") == reads


def test_running_harbor_lists_finished_samples_before_archive(browser_page):
    page, url, _ = browser_page
    page.add_init_script(FIXTURE.read_text(encoding="utf-8") + """
        window.detail.state = 'running';
        window.detail.datasets = [{id:'child',dataset:'DeepSWE',state:'running',
          selected_cases:5,summary:{progress:{finish_count:2,total_count:5,
          finished_sample_ids:['observed-one','observed-two']}}}];
    """)
    page.goto(url + "/#run/fixture-run")
    expect(page.get_by_text("DeepSWE 已结束的样本（2）", exact=True)).to_be_visible()
    expect(page.get_by_text("observed-one", exact=True)).to_be_visible()
    expect(page.get_by_text("observed-two", exact=True)).to_be_visible()

def test_execution_log_selects_a_single_round(browser_page):
    page, url, _ = browser_page
    page.add_init_script(FIXTURE.read_text(encoding="utf-8") + """
        window.detail.current_round = 2;
        window.detail.state = 'completed';
        window.liveJobs = [{id:'first', dataset:'DeepSWE', round:1}, {id:'second', dataset:'DeepSWE', round:2}];
        window.roundLogs = {first:'first job log', second:'second job log'};
    """)
    page.goto(url + "/#run/fixture-run")
    page.get_by_role("button", name="执行日志", exact=True).click()
    log = page.get_by_test_id("monitor-log")
    expect(log).to_have_text("second job log")
    expect(page.get_by_text("归档于", exact=False)).to_be_visible()
    picker = page.get_by_label("执行作业", exact=True)
    picker.select_option("first")
    expect(log).to_have_text("first job log")
    page.evaluate("delete window.roundLogs.second")
    picker.select_option("second")
    expect(page.get_by_text("本次作业暂无可读日志。")).to_be_visible()
    expect(log).to_have_count(0)
