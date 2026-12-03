"""Browser contracts for confirming follow-ups from the original task."""

import os

import pytest
from playwright.sync_api import sync_playwright


@pytest.mark.skipif(not os.getenv("AE_BROWSER_URL"), reason="Explicit browser URL required")
@pytest.mark.parametrize("operation", ["resume", "case-retry", "blocked-case", "batch", "job"])
def test_confirm_from_original_task(operation):
    requests = []
    blocked = operation == "blocked-case"
    base = "/evaluation-tasks/task"
    target = {"dataset_key": "GPQA", "sample_id": "q2"}
    missing = {**target, "category": "unknown" if blocked else "remaining", "has_attempts": False}

    other = {"dataset_key": "MMMU-Pro", "sample_id": "q2"}
    batch = [target, other]

    def api(route):
        path = route.request.url.split("/api/autoeval/v1", 1)[-1].split("?", 1)[0]
        data = []
        if path == "/auth/me":
            data = {
                "id": "fixture-user", "provider": "local", "login": "fixture",
                "display_name": "Fixture", "role": "regular",
            }
        elif path == "/evaluation-tasks":
            data = [
                {
                    "id": "task",
                    "state": "cancelled",
                    "created_at": "2026-11-20T00:00:00Z",
                    "follow_up_enabled": True,
                }
            ]
        elif path == base:
            data = {
                "id": "task",
                "state": "failed" if blocked else "cancelled",
                "run_mode": "exploration",
                "job_retry_enabled": True,
                "follow_up_enabled": True,
                "snapshot": {"parameters": {}, "sample_count": 2, "remote_model": "Fixture"},
                "cleanup": {"state": "cleaned", "attempt_count": 1},
                "report": None,
                "datasets": [{"id": "g", "dataset": "GPQA", "state": "cancelled"}],
            }
            if operation == "batch":
                data["datasets"].append({"id": "m", "dataset": "MMMU-Pro", "state": "failed"})
        elif path == base + "/jobs/g/retry-preview":
            data = {"source_round": 2, "job": {"job_round": 1, "dataset": "GPQA",
                    "tool_revision": "fixture-v1"}, "scope_sha256": "a"*64, "sample_count": 2,
                    "blockers": [], "samples": []}
        elif path == base + "/batch-case-retry-preview":
            assert route.request.post_data_json == {"cases": batch}
            data = {"source_round": 1, "scope_sha256": "a" * 64, "sample_count": 2,
                    "blockers": [], "samples": []}
        elif path in {base + "/resume-preview", base + "/case-retry-preview"}:
            data = {
                "source_round": 1,
                "scope_sha256": ("b" if "case-retry" in path else "a") * 64,
                "sample_count": 1,
                "blockers": ["samples_unresolved"] if blocked else [],
                "warnings": ["previous_dispatch_unknown", "using_current_template"]
                if operation == "case-retry" else [],
                "samples": [missing, {**missing, **other}] if operation == "batch" else [missing],
            }
        elif route.request.method == "POST":
            requests.append((route.request.post_data_json, route.request.headers))
            route.fulfill(status=202, json={"data": {"run_id": "task", "round": 2}})
            return
        elif path == base + "/rounds":
            data = {
                "rounds": [
                    {"number": 1, "operation": "initial", "state": "cancelled"},
                    {
                        "number": 2,
                        "operation": "case_retry",
                        "state": "completed",
                        "shards": [{"id": "shard", "dataset": "GPQA", "state": "succeeded"}],
                    },
                ]
            }
        elif path == base + "/jobs":
            data = [{"id": "g", "dataset": "GPQA", "round": 1},
                    {"id": "shard", "dataset": "GPQA", "round": 2}]
        elif path == base + "/jobs/shard/log":
            data = {"state": "text", "content": "已归档的分片日志", "source": "archive",
                    "sha256": "a" * 64, "start": 0, "end": 24, "size": 24}
        elif path == "/runs/task/monitor/log":
            data = {"content": "任务日志", "sha256": "a" * 64}
        route.fulfill(status=200, json={"data": data, "next_offset": None, "total": 0})

    with sync_playwright() as p:
        browser = p.chromium.launch(
            **(
                {"executable_path": os.environ["AE_CHROME_PATH"]}
                if os.getenv("AE_CHROME_PATH")
                else {}
            )
        )
        page = browser.new_page()
        page.route("**/api/autoeval/v1/**", api)
        origin = os.environ["AE_BROWSER_URL"].rstrip("/")
        if operation == "job":
            page.goto(origin + "/#run/task")
            page.get_by_role("button", name="测评产物", exact=True).click()
            page.get_by_label("执行作业").select_option("g")
            page.get_by_role("button", name="按此作业重试", exact=True).click()
            dialog = page.get_by_role("dialog", name="按此作业重试")
            dialog.get_by_text("承接第 2 轮报告", exact=False).wait_for()
            dialog.get_by_role("button", name="确认按此作业重试").click()
        elif operation == "batch":
            page.goto(origin + "/#run/task")
            page.get_by_label("Case数据集筛选").select_option("GPQA")
            page.get_by_role("checkbox", name="选择本页 Case").check()
            page.get_by_label("Case数据集筛选").select_option("MMMU-Pro")
            page.get_by_role("checkbox", name="选择 MMMU-Pro · q2").check()
            page.get_by_text("已选 2 项", exact=True).wait_for()
            page.get_by_role("button", name="批量重试", exact=True).click()
            dialog = page.get_by_role("dialog", name="批量重试")
            dialog.get_by_text("已选择 2 个样本").click()
            for item in batch:
                dialog.get_by_text(f"{item['dataset_key']} · q2", exact=True).wait_for()
            assert not requests
            dialog.get_by_role("button", name="确认批量重试").click()
        elif operation != "resume":
            page.goto(origin + "/#run/task")
            page.get_by_role("button", name="执行日志", exact=True).click()
            page.get_by_text("第 1 轮 · 首次执行", exact=True).wait_for()
            page.get_by_role("button", name="查看分片日志", exact=True).click()
            page.get_by_text("已归档的分片日志", exact=True).wait_for()
            page.get_by_role("button", name="运行概览", exact=True).click()
            assert page.get_by_role("region", name="执行轮次").count() == 0
            page.get_by_role("button", name="查看样本", exact=True).click()
            table = page.get_by_test_id("case-attempts")
            table.get_by_role("columnheader", name="证据与轨迹", exact=True).wait_for()
            table.get_by_role("columnheader", name="重试", exact=True).wait_for()
            pending = table.get_by_role("row").filter(has_text="q2")
            pending.get_by_text("待核对" if blocked else "待执行", exact=True).wait_for()
            pending.get_by_role("button", name="重试此 Case", exact=True).click()
            page.get_by_role("dialog", name="重试此 Case").get_by_text(
                "GPQA · q2", exact=False
            ).wait_for()
            dialog = page.get_by_role("dialog", name="重试此 Case")
            bounds = dialog.bounding_box()
            viewport = page.viewport_size
            assert abs(bounds["x"] + bounds["width"] / 2 - viewport["width"] / 2) < 2
            assert abs(bounds["y"] + bounds["height"] / 2 - viewport["height"] / 2) < 2
            confirm = page.get_by_role("button", name="确认重试此 Case", exact=True)
            if blocked:
                dialog.get_by_text("当前无法重试此 Case。", exact=True).wait_for()
                assert "重新执行 0 个样本" not in dialog.inner_text()
                assert confirm.is_disabled()
                assert not requests
                browser.close()
                return
            dialog.get_by_text("本次重试可能产生重复费用", exact=False).wait_for()
            dialog.get_by_text("该资源当前的执行配置", exact=False).wait_for()
            confirm.click()
        else:
            page.goto(origin + "/#tasks")
            page.get_by_role("row").get_by_role("button", name="续跑测评", exact=True).click()
            page.get_by_role("button", name="确认续跑测评", exact=True).click()
        page.get_by_text("执行请求已受理，任务详情将显示本轮状态。", exact=True).wait_for()
        assert len(requests) == 1
        payload, headers = requests[0]
        expected = {"source_round": 1, "scope_sha256": "a" * 64}
        if operation == "job":
            expected["source_round"] = 2
        if operation == "batch":
            expected["cases"] = batch
        if operation == "case-retry":
            expected.update(target, scope_sha256="b" * 64)
        assert payload == expected
        assert headers.get("idempotency-key")
        browser.close()
