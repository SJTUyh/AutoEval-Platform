"""Exercise SSH pool navigation with mocked API responses and no remote writes."""

import os
from datetime import UTC, datetime, timedelta

import pytest
from playwright.sync_api import expect, sync_playwright


def mock_signed_in_api(page, mock):
    page.route("**/api/autoeval/v1/**", mock)
    page.route("**/api/autoeval/v1/auth/me", lambda route: route.fulfill(json={"data": {
        "id": "fixture-user", "login": "fixture", "display_name": "Fixture User",
        "provider": "local", "role": "superadmin", "email": None, "avatar_url": None,
    }}))


def test_legacy_host_has_one_row_and_one_choice(browser_page):
    page, url, _ = browser_page
    login = "tester@worker.test:22"
    bindings = ["accuracy-old", "agent-old", "shared-old"]
    base = {"host": "worker.test", "username": "tester", "port": 22,
            "fingerprint": "pin-one", "auth_kind": "password"}
    nodes = [
        {**base, "id": name, "binding_key": name, "workdir": "/work/" + name}
        for name in bindings
    ]
    for name, change in [("other-user", {"username": "reader"}), ("new-pin", {"fingerprint": "pin-two"}),
                         ("other-port", {"port": 2222}), ("key-login", {"auth_kind": "private_key"})]:
        nodes.append({**base, **change, "id": name, "binding_key": name, "workdir": "/work"})
    validated = []
    preflights = []

    def mock(route):
        path = route.request.url.split("/api/autoeval/v1", 1)[1].split("?")[0]
        data = []
        if path == "/ssh-resources":
            data = nodes
        elif path.endswith("/validate"):
            node = path.split("/")[-2]
            validated.append(node)
            if node == "agent-old":
                route.fulfill(status=422, json={"detail": "工作目录不可用"})
                return
            data = {"evaluation_ready": False}
        elif path == "/target-bindings":
            data = [{"id": "model", "remote_model": "Host grouping fixture"}]
        elif path == "/planning/standard-configs":
            data = [{
                "input_id": "standard", "revision": "a" * 40, "version_name": "2026-RP0",
                "source_model": "Host grouping fixture", "benchmark": "GPQA_Diamond",
                "dataset": "GPQA", "has_standard_config": True,
                "created_at": "2026-11-01T00:00:00Z",
            }]
        elif path == "/planning/options":
            data = {"compilations": [{
                "id": "config", "dataset": "GPQA", "target_id": "model", "input_ready": True,
                "runtime_config": {"resource_ids": ["agent-old"]},
                "config": {"subcommand": "llm_accuracy", "params": {}},
            }], "manifests": [{"id": "full", "dataset": "GPQA", "scope": "full", "sample_count": 1}],
                "curves": []}
        elif path == "/planning/resources/preflight":
            preflights.append(route.request.post_data_json)
            data = {"id": "check", "state": "completed", "result": {"dataset_checks": []}}
        route.fulfill(json={"data": data, "next_offset": None})

    mock_signed_in_api(page, mock)
    page.goto(url + "/#config/ssh-pool")
    table = page.get_by_role("table")
    expect(table.get_by_role("row")).to_have_count(6)
    row = table.get_by_role("row").filter(has=page.get_by_text("3 项执行配置", exact=True))
    expect(row.get_by_role("cell").first).to_have_text(login)
    expect(row.get_by_text("accuracy-old", exact=True)).not_to_be_visible()
    page.get_by_role("searchbox").fill("agent-old")
    expect(table.get_by_role("row")).to_have_count(2)
    row.get_by_text("3 项执行配置").click()
    expect(row.get_by_text("工作目录 /work/agent-old")).to_be_visible()
    row.get_by_role("button", name="验证 3 项连接").click()
    expect(row.get_by_text("1 项验证失败")).to_be_visible()
    expect(row.get_by_role("button")).to_be_enabled()
    assert validated == bindings

    page.goto(url + "/#console")
    page.get_by_label("规划模型服务", exact=True).click()
    page.get_by_text("Host grouping fixture", exact=True).click()
    picker = page.get_by_label("规划执行资源", exact=True)
    picker.click()
    menu = page.get_by_role("group", name="候选 SSH 主机")
    expect(menu.get_by_role("checkbox")).to_have_count(5)
    menu.get_by_role("checkbox", name=login, exact=True).check()
    menu.get_by_role("button", name="完成选择").click()
    expect(picker).to_contain_text("已选 1 台主机")
    page.get_by_label("启用 GPQA").check()
    expect(page.get_by_label("GPQA 执行配置")).to_have_value("standard")
    page.get_by_role("button", name="环境检查", exact=True).click()
    expect(page.get_by_text("查看环境检查详情")).to_be_visible()
    assert preflights[-1]["resource_ids"] == bindings


def test_unified_pool_and_dataset_preview(browser_page):
    page, url, _ = browser_page
    previews = []
    detector_supported = False
    submitted = []
    image_id = "sha256:" + "a" * 64
    mount = {"source": "/mnt/gpqa", "target": "/data/gpqa"}
    datasets = {"GPQA": "llm_accuracy", "DeepSWE": "harbor_agent"}

    def mock(route):
        request = route.request
        path = request.url.split("/api/autoeval/v1", 1)[1].split("?")[0]
        data = []
        if path == "/ssh-resources":
            assert "nodes=true" in request.url
            data = [{
                "id": "node", "binding_key": "worker", "display_name": "测评机 01",
                "host": "example.invalid", "port": 22, "username": "tester",
                "legacy_ids": ["old"], "shared_image": {"version": "pilot", "image_id": image_id},
                "datasets": {"GPQA": {"mounts": [mount], "last_passed_at": "2026-11-27T08:00:00Z"}},
            }]
        elif path == "/target-bindings":
            data = [{"id": "model", "remote_model": "Fixture model"}]
        elif path == "/planning/options":
            data = {
                "compilations": [
                    {"id": d, "target_id": "model", "dataset": d, "input_ready": True,
                     "runtime_config": {"resource_ids": ["old"]},
                     "config": {"subcommand": mode, "params": {}}} for d, mode in datasets.items()
                ],
                "manifests": [
                    {"id": d, "dataset": d, "scope": "full", "sample_count": 1} for d in datasets
                ],
                "curves": [],
            }
        elif path == "/planning/resources/preview":
            body = request.post_data_json
            previews.append(body)
            data = [
                {"dataset": d, "assigned_resource_id": "node", "execution_mode": datasets[d],
                 "image_id": image_id if d == "GPQA" else None,
                 "readonly_mounts": [mount] if d == "GPQA" else [],
                 "blocking_reasons": [] if d == "GPQA" else ["dataset_mount_missing"]}
                for task in body["tasks"] for d in [task["dataset"]]
            ]
        elif path == "/planning/resources/preflight":
            data = {
                "id": "check",
                "state": "completed",
                "result": {
                    "execution_ready": True,
                    "supported_datasets": ["GPQA"],
                    "blocking_reasons": [],
                    "dataset_checks": [
                        {
                            "task_id": "GPQA",
                            "dataset": "GPQA",
                            "tool_revision": "a" * 40,
                            "blocking_reasons": [],
                            "online_badcase_supported": detector_supported,
                        }
                    ],
                },
            }
        elif path == "/evaluation-tasks" and request.method == "POST":
            submitted.append(request.post_data_json)
            data = {"run_id": "fixture", "state": "accepted"}
        elif request.method == "POST":
            pytest.fail(f"Unexpected write to {path}")
        route.fulfill(json={"data": data, "next_offset": None})

    mock_signed_in_api(page, mock)
    page.goto(url + "/#config/ssh-pool")
    pool = page.get_by_role("table")
    expect(pool.get_by_role("row")).to_have_count(2)
    expect(pool).to_contain_text("测评机 01")
    pool.get_by_text("AISBench · pilot · 1 个数据集").click()
    expect(pool.get_by_text("/mnt/gpqa → /data/gpqa")).to_be_visible()
    expect(pool.get_by_text("最近预检通过", exact=False)).to_be_visible()
    page.goto(url + "/#console")
    page.get_by_label("规划模型服务", exact=True).click()
    page.get_by_text("Fixture model", exact=True).click()
    for dataset in datasets:
        page.get_by_label("启用 " + dataset).check()
    expect(page.get_by_label("GPQA 执行配置").locator("..")).to_contain_text("/data/gpqa")
    expect(page.get_by_label("DeepSWE 执行配置").locator("..")).to_contain_text("尚未登记此数据集的挂载")
    assert previews[-1]["resource_ids"] == ["node"]
    assert {task["dataset"] for task in previews[-1]["tasks"]} == set(datasets)
    page.get_by_label("启用 DeepSWE").uncheck()
    detector = page.get_by_role("checkbox", name="启用在线 badcase 检测")
    expect(detector).to_be_disabled()
    submit = page.get_by_role("button", name="提交测评", exact=True)
    page.get_by_role("button", name="环境检查", exact=True).click()
    expect(submit).to_be_enabled()
    expect(detector).to_be_disabled()
    detector_supported = True
    page.get_by_role("button", name="重新检查", exact=True).click()
    expect(detector).to_be_enabled()
    detector.check()
    submit.click()
    expect(page).to_have_url(url + "/#run/fixture")
    assert submitted[0]["tasks"][0]["online_badcase"] is True


@pytest.mark.skipif(not os.getenv("AE_BROWSER_URL"), reason="Explicit local browser URL required")
def test_add_ssh_node_preserves_planning_form():
    nodes = []
    checks = []
    submissions = []

    def mock(route):
        request = route.request
        path = request.url.split("/api/autoeval/v1", 1)[1].split("?", 1)[0]
        data = []
        if path == "/target-bindings":
            data = [
                {"id": "model", "remote_model": "Test model", "base_url": "https://example.invalid"}
            ]
        elif path == "/planning/standard-configs":
            data = [
                {"input_id": "standard", "revision": "d" * 40, "version_name": "2026-RP0",
                 "source_model": "Test model", "benchmark": "GPQA_Diamond", "dataset": "GPQA",
                 "has_standard_config": True, "created_at": "2026-11-02T00:00:00Z"},
                {"input_id": "standard-old", "revision": "e" * 40, "version_name": "2026-RP0-old",
                 "source_model": "Test model", "benchmark": "GPQA_Diamond", "dataset": "GPQA",
                 "has_standard_config": True, "created_at": "2026-10-01T00:00:00Z"},
            ]
        elif path == "/planning/options":
            data = {
                "compilations": [
                    {
                        "id": "config",
                        "sha256": "a" * 64,
                        "target_id": "model",
                        "dataset": "GPQA",
                        "input_ready": True,
                        "config": {"subcommand": "llm_accuracy", "params": {}},
                    },
                    {
                        "id": "duplicate",
                        "sha256": "b" * 64,
                        "target_id": "model",
                        "dataset": "GPQA",
                        "input_ready": True,
                        "config": {"subcommand": "llm_accuracy", "params": {}},
                    },
                    {
                        "id": "alternative",
                        "sha256": "c" * 64,
                        "target_id": "model",
                        "dataset": "GPQA",
                        "input_ready": True,
                        "config": {"subcommand": "llm_accuracy", "params": {"batch_size": 2}},
                    },
                ],
                "manifests": [
                    {"id": "full", "dataset": "GPQA", "scope": "full", "sample_count": 2}
                ],
                "curves": [],
            }
        elif path == "/ssh-resources/credentials":
            data = {"credential_ref": "test-reference"}
        elif path == "/ssh-resources":
            if request.method == "POST":
                data = {"id": "node", **request.post_data_json}
                nodes.append(data)
            else:
                data = nodes
        elif path == "/ssh-resources/node/validate":
            checks.append(path)
            data = {"evaluation_ready": False}
        elif path == "/planning/active-probe":
            data = None
        elif path == "/planning/resources/preflight":
            data = {
                "id": "preflight",
                "state": "completed",
                "result": {
                    "execution_ready": True,
                    "supported_datasets": ["GPQA"],
                    "dataset_checks": [
                        {
                            "task_id": "GPQA",
                            "dataset": "GPQA",
                            "assigned_resource_id": "node",
                            "tool_revision": "a" * 40,
                            "blocking_reasons": [],
                        }
                    ],
                },
            }
        elif path == "/evaluation-tasks" and request.method == "POST":
            submissions.append(request.post_data_json)
            data = {"run_id": "run"}
        route.fulfill(json={"data": data, "next_offset": None})

    with sync_playwright() as playwright:
        chrome = os.getenv("AE_CHROME_PATH")
        browser = playwright.chromium.launch(**({"executable_path": chrome} if chrome else {}))
        page = browser.new_page(viewport={"width": 1440, "height": 1000})
        mock_signed_in_api(page, mock)
        page.goto(os.environ["AE_BROWSER_URL"].split("#")[0] + "#console")
        page.get_by_label("规划模型服务", exact=True).click()
        page.get_by_text("Test model", exact=True).click()
        page.get_by_label("启用 GPQA").check()
        config = page.get_by_label("GPQA 执行配置")
        expect(config).to_have_value("standard")
        expect(config.locator("option")).to_have_count(3)
        expect(config.locator("option:checked")).to_have_text("2026-RP0 · Test model")
        expect(page.get_by_label("GPQA 样本范围")).to_have_value("full")

        page.get_by_role("button", name="添加 SSH 节点").click()
        for label, value in {
            "节点名称": "test-node",
            "主机地址": "example.invalid",
            "用户名": "tester",
            "已批准主机指纹": "SHA256:" + "a" * 43,
            "SSH 执行目录": "/tmp/autoeval",
            "SSH 凭据": "synthetic-test-password",
        }.items():
            page.get_by_label(label, exact=True).fill(value)
        page.get_by_role("button", name="保存节点").click()
        page.get_by_role("button", name="验证 SSH 连接").click()
        expect(page.get_by_text("主机指纹、Python 3 和 SFTP 已通过检查。")).to_be_visible()
        page.get_by_role("button", name="返回控制台").click()

        expect(page.get_by_label("启用 GPQA")).to_be_checked()
        expect(page.get_by_label("GPQA 样本范围")).to_have_value("full")
        selector = page.get_by_label("规划执行资源", exact=True)
        submit = page.get_by_role("button", name="提交测评")
        page.get_by_role("button", name="环境检查", exact=True).click()
        expect(submit).to_be_enabled()
        expect(page.get_by_text("计划启动 1 个独立容器")).to_be_visible()
        expect(config.locator("../small")).to_contain_text("AISBench " + "a" * 12)
        assert not submissions
        selector.click()
        page.get_by_role("checkbox", name="test-node").uncheck()
        page.get_by_role("button", name="完成选择").click()
        expect(submit).to_be_disabled()
        assert len(checks) == 1
        selector.click()
        page.get_by_role("checkbox", name="test-node").check()
        page.get_by_role("button", name="完成选择").click()
        page.get_by_role("button", name="环境检查", exact=True).click()
        expect(submit).to_be_enabled()
        submit.click()
        expect(page).to_have_url(page.url.split("#")[0] + "#run/run")
        assert len(submissions) == 1
        assert submissions[0]["resource_kind"] == "customer_ssh"
        assert submissions[0]["resource_ids"] == ["node"]


@pytest.mark.skipif(not os.getenv("AE_BROWSER_URL"), reason="Explicit local browser URL required")
def test_preflight_elapsed_and_all_pool_nodes():
    datasets = ["GPQA", "MMMU-Pro", "DeepSWE", "AutomationBench"]
    node_ids = ["worker", "standby", "unused"]
    attempts = []
    estimates = []
    finish = False
    path_missing = False
    submissions = []

    def mock(route):
        path = route.request.url.split("/api/autoeval/v1", 1)[1].split("?")[0]
        data = []
        if path == "/target-bindings":
            data = [{"id": "model", "remote_model": "Test model"}]
        elif path == "/planning/options":
            data = {
                "compilations": [
                    {"id": d, "dataset": d, "target_id": "model", "input_ready": True,
                     "config": {"subcommand": "llm_accuracy", "params": {}},
                     "runtime_config": {"resource_ids": node_ids[:2]}}
                    for d in datasets
                ],
                "manifests": [
                    {"id": d, "dataset": d, "scope": "full", "sample_count": 1} for d in datasets
                ],
                "curves": [{"id": "curve", "target_id": "model", "resource_id": "worker",
                            "resource_kind": "customer_ssh", "measured_at": "2026-11-21T00:00:00Z"}],
            }
        elif path == "/ssh-resources":
            data = [{"id": n, "binding_key": n, "host": "shared.test", "port": 22} for n in node_ids]
        elif path == "/planning/active-probe":
            data = {"id": "other-probe", "state": "running"}
        elif path == "/planning/probes/other-probe":
            route.fulfill(status=503)
            return
        elif path == "/planning/resources/preflight":
            assert route.request.post_data_json["resource_ids"] == ["worker", "standby"]
            attempts.append(datetime.now(UTC))
            data = {"id": str(len(attempts)), "state": "pending"}
        elif path == "/planning/plans":
            estimates.append(route.request.post_data_json)
            data = {"id": "estimate", "state": "completed"}
        elif path.startswith("/planning/probes/"):
            index = int(path.rsplit("/", 1)[1])
            start = attempts[index - 1]
            data = {"id": str(index), "state": "running", "created_at": start.isoformat()}
            assigned = {d: ("standby" if d == "MMMU-Pro" else "worker") for d in datasets}
            progress = {"assignments": assigned, "events": [
                {"stage": "started", "dataset": None, "at": start.isoformat()},
                {"stage": "checking", "dataset": "GPQA", "at": start.isoformat()},
            ]}
            data["result"] = {"preflight_progress": progress}
            if finish:
                data.update(state="completed", updated_at=(start + timedelta(seconds=7)).isoformat(),
                            result={"preflight_progress": progress, "execution_ready": not path_missing, "supported_datasets": datasets,
                                    "dataset_checks": [
                                        {"task_id": d, "dataset": d, "assigned_resource_id": assigned[d],
                                         "warnings": ["dataset_not_validated"] if d == "GPQA" else [],
                                         "data_path": "/data/" + d,
                                         "blocking_reasons": ["dataset_path_missing"]
                                         if path_missing and d == "MMMU-Pro" else [],
                                         "blocking_details": [
                                             {"code": "dataset_path_missing", "title": "数据目录缺失",
                                              "detail": "执行容器未配置 MMMU-Pro 数据目录",
                                              "action": "在节点登记数据挂载"}
                                         ] if path_missing and d == "MMMU-Pro" else []}
                                        for d in datasets
                                    ]})
                if len(attempts) == 1:
                    data["result"]["preflight_valid_until"] = (start + timedelta(minutes=5)).isoformat()
        elif path == "/evaluation-tasks" and route.request.method == "POST":
            submissions.append(route.request.post_data_json)
            data = {"run_id": "four-datasets"}
        route.fulfill(json={"data": data, "next_offset": None})

    with sync_playwright() as playwright:
        chrome = os.getenv("AE_CHROME_PATH")
        browser = playwright.chromium.launch(**({"executable_path": chrome} if chrome else {}))
        page = browser.new_page()
        page.clock.install()
        mock_signed_in_api(page, mock)
        page.goto(os.environ["AE_BROWSER_URL"].split("#")[0] + "#console")
        page.get_by_label("规划模型服务", exact=True).click()
        page.get_by_text("Test model", exact=True).click()
        for dataset in datasets:
            page.get_by_label("启用 " + dataset).check()
        page.get_by_role("button", name="环境检查", exact=True).click()
        timer = page.get_by_role("timer", name="检查耗时")
        expect(timer).to_be_visible()
        expect(timer).not_to_have_text(timer.inner_text())
        nodes = page.get_by_role("region", name="数据集执行节点")
        expect(nodes.get_by_text("GPQA · 校验工具与数据")).to_be_visible()
        expect(nodes.get_by_text("等待检查", exact=True)).to_have_count(3)
        finish = True
        expect(nodes.get_by_text("预检通过", exact=True)).to_have_count(4)
        expect(nodes.get_by_role("row")).to_have_count(5)
        expect(nodes.get_by_role("rowheader", name="shared.test:22")).to_have_count(1)
        for dataset in datasets:
            expect(nodes.get_by_role("cell", name=dataset, exact=True)).to_have_count(1)
        expect(timer).not_to_be_visible()
        summary = page.get_by_role("complementary", name="任务摘要")
        expect(summary.get_by_text("已选 1 台")).to_be_visible()
        expect(summary.get_by_text("4/4 通过")).to_be_visible()
        # A strategy edit must retain the same evidence across the auto-check debounce.
        check_count = len(attempts)
        page.locator(".planning-throughput > summary").click()
        page.get_by_label("吞吐来源").select_option("curve")
        page.get_by_role("button", name="MMMU-Pro 前移").click()
        page.get_by_role("button", name="GPQA 前移").click()
        page.get_by_role("group", name="GPQA 样本执行策略").get_by_role("button", name="并行执行").click()
        page.get_by_label("GPQA case 并发", exact=True).fill("6")
        with page.expect_response(lambda response: "/planning/plans" in response.url
                                  and any(t.get("dataset") == "GPQA" and t.get("concurrency") == 6
                                          for t in (response.request.post_data_json or {}).get("tasks", []))):
            page.clock.run_for(700)
        assert len(attempts) == check_count
        assert next(t for t in estimates[-1]["tasks"] if t["dataset"] == "GPQA")["concurrency"] == 6
        expect(summary.get_by_text("4/4 通过")).to_be_visible()
        expect(summary.get_by_text("排队耗时 0秒")).to_be_visible()
        expect(summary.get_by_text("检查耗时 7秒")).to_be_visible()
        expect(page.get_by_text("规划作业状态暂不可读，正在重试。")).to_be_visible()
        expect(summary.locator(".planning-blocker")).to_have_count(0)
        expect(summary.get_by_role("button", name="提交测评")).to_be_enabled()
        details = page.locator(".preflight-details")
        expect(details).not_to_have_attribute("open", "")
        expect(page.get_by_text("GPQA 尚无小样本验收记录，首次试跑由你决定。")).to_be_visible()
        summary.get_by_text("执行说明", exact=True).click()
        expect(summary.get_by_text("标准参数校验", exact=False)).to_be_visible()
        path_missing = True
        finish = False
        page.clock.fast_forward(5 * 60 * 1000)
        expect(summary.get_by_text("已过期", exact=True)).to_be_visible()
        expect(summary.get_by_role("button", name="提交测评")).to_be_disabled()
        page.get_by_role("group", name="数据集执行策略").get_by_role("button", name="并行执行").click()
        page.get_by_role("button", name="重新检查", exact=True).click()
        expect(timer).to_be_visible()
        expect(nodes.get_by_text("预检通过", exact=True)).to_have_count(0)
        finish = True
        blocked_dataset = details.locator("details").filter(has_text="MMMU-Pro")
        expect(blocked_dataset.get_by_text("/data/MMMU-Pro", exact=True)).to_be_visible()
        expect(details.get_by_text("/data/GPQA", exact=True)).not_to_be_visible()
        expect(summary.get_by_text("MMMU-Pro · 配置缺少数据目录")).to_be_visible()
        expect(summary.get_by_role("button", name="提交测评")).to_be_disabled()
        blocked_dataset.locator("summary").click()
        details.get_by_text("查看环境检查详情", exact=True).click()
        summary.get_by_role("button", name="查看阻塞项").click()
        expect(blocked_dataset.locator("summary")).to_be_focused()
        expect(blocked_dataset.get_by_text("数据目录缺失", exact=True)).to_be_visible()
        expect(blocked_dataset.get_by_text("执行容器未配置 MMMU-Pro 数据目录", exact=True)).to_be_visible()
        expect(blocked_dataset.get_by_text("在节点登记数据挂载", exact=False)).to_be_visible()
        path_missing = False
        page.get_by_role("group", name="数据集执行策略").get_by_role("button", name="并行执行").click()
        expect(page.get_by_label("数据集同时运行数")).to_have_value("4")
        page.get_by_role("button", name="重新检查").click()
        summary.get_by_role("button", name="提交测评").click()
        assert len(submissions) == 1
        assert submissions[0]["resource_ids"] == ["worker", "standby"]
        assert submissions[0]["dataset_concurrency"] == 4
        assert submissions[0]["tasks"][0]["concurrency"] == 6
        assert submissions[0]["resource_id"] == "worker"
        assert [t["dataset"] for t in submissions[0]["tasks"]] == datasets
        browser.close()


@pytest.mark.skipif(not os.getenv("AE_BROWSER_URL"), reason="Explicit local browser URL required")
def test_dataset_environment_waits_for_allocation_and_reports_cleanup():
    run_id = "fixture-containers"
    environment = {"host": "worker.test", "resource_id": "node", "tool": "aisbench",
                   "revision": "a" * 40, "container_id": None, "state": "waiting_capacity"}
    child = {"id": "child", "dataset": "GPQA", "state": "pending", "selected_cases": 2,
             "execution_environment": environment}
    run = {"id": run_id, "state": "queued", "datasets": [child], "snapshot": None, "report": None,
           "events": [], "cleanup": {"state": "pending"}, "created_at": "2026-11-20T00:00:00Z"}

    def mock(route):
        path = route.request.url.split("/api/autoeval/v1", 1)[-1].split("?")[0]
        data = run if path == "/evaluation-tasks/" + run_id else []
        route.fulfill(json={"data": data, "next_offset": None, "statistics": {
            "total": 0, "active": 0, "completed": 0, "failed_cancelled": 0,
        }})

    with sync_playwright() as playwright:
        chrome = os.getenv("AE_CHROME_PATH")
        browser = playwright.chromium.launch(**({"executable_path": chrome} if chrome else {}))
        page = browser.new_page()
        mock_signed_in_api(page, mock)
        page.goto(os.environ["AE_BROWSER_URL"].split("#")[0] + "#run/" + run_id)
        page.get_by_role("button", name="监控快照", exact=True).click()
        group = page.get_by_role("region", name="GPQA", exact=True)
        expect(group.get_by_text("等待容量", exact=True)).to_be_visible()
        expect(group.get_by_text("worker.test", exact=True)).to_be_visible()
        expect(group.get_by_text("容器", exact=True)).to_have_count(0)
        run["state"] = "completed"
        child.update(state="succeeded", summary={"observed_cases": 2})
        environment.update(state="cleanup_pending", container_id="0123456789ab")
        expect(group.get_by_text("0123456789ab", exact=True)).to_be_visible()
        expect(group.get_by_text("待清理", exact=True)).to_be_visible()
        environment["state"] = "cleaned"
        expect(group.get_by_text("已回收", exact=True)).to_be_visible()
        page.get_by_role("button", name="运行概览", exact=True).click()
        expect(page.get_by_role("region", name="数据集执行结果")).to_contain_text("2 / 2")
        browser.close()
