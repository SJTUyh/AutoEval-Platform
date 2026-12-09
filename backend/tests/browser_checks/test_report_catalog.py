from urllib.parse import urlsplit

from playwright.sync_api import expect

FIXTURE_USER = {
    "id": "fixture-user",
    "provider": "local",
    "login": "fixture",
    "display_name": "Fixture",
    "email": None,
    "avatar_url": None,
    "role": "regular",
}


def test_catalog_scores_and_history_actions(browser_page):
    page, url, _ = browser_page
    records = []
    for key, successful, expected, accuracy, evidence, validity in [
        ("failed", 0, 5, None, "verified", "failed"),
        ("complete", 5, 5, None, "not_checked", "complete"),
        ("empty", 0, 0, None, "verified", "partial"),
        ("zero", 2, 5, 0, "not_checked", "partial"),
        ("missing", 5, 5, 80, "missing", "complete"),
    ]:
        records.append(
            {
                "id": key,
                "run_id": f"task-{key}",
                "task_type": "accuracy",
                "dataset_key": "DeepSWE",
                "remote_model": "test-model",
                "evidence_status": evidence,
                "validity": validity,
                "review_status": "pending",
                "analysis_status": "queued",
                "created_at": "2026-11-30T00:00:00Z",
                "summary": {
                    "successful_samples": successful,
                    "expected_samples": expected,
                    "executed_attempts": expected,
                    "failed_samples": expected - successful,
                    "missing_samples": 0,
                    "accuracy": accuracy,
                    "subset_scope": None,
                },
            }
        )
    records[1]["updated_at"] = "2026-12-01T01:00:00Z"
    records[2].update(updated_at="invalid", reviewed_at="2026-12-01T02:00:00Z")
    decisions = []

    def respond(route):
        request = route.request
        path = urlsplit(request.url).path
        if path.endswith("/auth/me"):
            return route.fulfill(json={"data": FIXTURE_USER})
        if request.method == "POST":
            record = next(r for r in records if path.endswith(f"/reports/{r['id']}/review"))
            if record["validity"] == "partial":
                assert request.post_data_json["accept_partial"] is True
            decision = request.post_data_json["decision"]
            decisions.append(decision)
            record["review_status"] = {"approve": "approved", "revoke": "revoked"}[decision]
            return route.fulfill(json={"data": record})
        if path.endswith("/reports"):
            return route.fulfill(json={"data": records, "total": len(records), "next_offset": None})
        return route.fulfill(json={"data": {"evaluation_enabled": True}})

    page.route("**/api/autoeval/v1/**", respond)
    page.goto(url + "/#reports")
    rows = page.locator(".reports-table tbody tr")
    expect(rows).to_have_count(5)
    expect(rows.nth(3)).to_contain_text("证据待校验")
    updates = rows.locator("td:nth-last-child(2) time")
    for index, field in [(0, "created_at"), (1, "updated_at"), (2, "reviewed_at")]:
        expect(updates.nth(index)).to_have_attribute("datetime", records[index][field])
    expect(page.locator(".reports-table")).not_to_contain_text("Invalid Date")
    expect(rows.locator(".report-model small")).to_have_text(["DeepSWE"] * 5)
    expect(rows.locator(".report-coverage > span")).to_have_text(
        ["成功 0/5", "成功 5/5", "成功 0/0", "成功 2/5", "成功 5/5"]
    )
    expect(rows.locator(".report-accuracy")).to_have_text(["—", "—", "—", "0.00%仅成功样本", "—"])
    expect(rows.last).to_contain_text("原始证据暂不可用")

    for row, reason in [(rows.first, "缺少可审核"), (rows.last, "原始证据不可用")]:
        trigger = row.get_by_role("button", name="更多")
        trigger.press("Enter")
        menu = page.get_by_role("menu")
        expect(menu).to_be_in_viewport()
        expect(menu).to_contain_text(reason)
        item = menu.get_by_role("menuitem")
        expect(item).to_be_disabled()
        expect(item).to_be_focused()
        item.press("Enter")
        page.keyboard.press("Escape")
        expect(menu).to_have_count(0)
        expect(trigger).to_be_focused()
    assert decisions == []

    complete = rows.nth(1)
    trigger = complete.get_by_role("button", name="更多")
    for action, state in [("录入为有效历史", "已录入有效历史"), ("撤销有效历史", "已撤销")]:
        trigger.press("Space")
        item = page.get_by_role("menuitem", name=action)
        expect(item).to_be_focused()
        item.press("Enter")
        expect(complete.locator(".badge")).to_have_text(state)
        expect(trigger).to_be_focused()
    assert decisions == ["approve", "revoke"]

    partial = rows.nth(3)
    for confirm in (False, True):
        partial.get_by_role("button", name="更多").click()
        page.once("dialog", lambda dialog, accept=confirm: dialog.accept() if accept else dialog.dismiss())
        page.get_by_role("menuitem", name="录入为有效历史").click()
        if confirm:
            expect(partial.locator(".badge")).to_have_text("已录入有效历史")
        else:
            assert decisions == ["approve", "revoke"]
    assert decisions == ["approve", "revoke", "approve"]


def test_native_summary_score_is_not_labeled_as_successful_samples_only(browser_page):
    page, url, _ = browser_page
    comparison = {
        "status": "incomparable",
        "baseline_key": None,
        "baseline_version": None,
        "baseline_value": None,
        "baseline_unit": None,
        "baseline_direction": None,
        "measured_value": None,
        "difference": None,
    }
    metric = {
        "successful_samples": 112,
        "expected_samples": 113,
        "executed_attempts": 113,
        "failed_samples": 1,
        "missing_samples": 0,
        "accuracy": 67.25999999999999,
        "subset_scope": "full",
        "dataset_samples": 113,
        "validity": "partial",
        "metric_scope": "selected_manifest",
        "metric_conversion": "verified_native_summary",
        "scoring_status": "succeeded",
    }
    record = {
        "id": "native",
        "run_id": "task-native",
        "task_type": "accuracy",
        "dataset_key": "多个数据集",
        "remote_model": "test-model",
        "evidence_status": "verified",
        "validity": "partial",
        "review_status": "pending",
        "analysis_status": "queued",
        "created_at": "2026-12-01T00:00:00Z",
        "dataset_concurrency": 1,
        "execution_origin": "real",
        "execution_kind": "planned",
        "gate_status": "not_applicable",
        "sha256": "a" * 64,
        "snapshot_sha256": "b" * 64,
        "run_mode": "exploration",
        "reviewed_by": None,
        "reviewed_at": None,
        "review_note": None,
        "baseline_comparison": comparison,
        "summary": {
            "successful_samples": 112,
            "expected_samples": 113,
            "executed_attempts": 113,
            "failed_samples": 1,
            "missing_samples": 0,
            "accuracy": None,
            "subset_scope": "full",
            "dataset_samples": 113,
            "metric_scope": "selected_manifest",
            "dataset_results": [{"dataset_key": "DeepSWE", "summary": metric}],
        },
        "dataset_results": [
            {
                "dataset_key": "DeepSWE",
                "summary": metric,
                "validity": "partial",
                "evidence_status": "verified",
                "baseline_comparison": comparison,
            }
        ],
    }

    def respond(route):
        path = urlsplit(route.request.url).path
        if path.endswith("/auth/me"):
            return route.fulfill(json={"data": FIXTURE_USER})
        if path.endswith("/reports/native"):
            return route.fulfill(json={"data": record})
        if path.endswith("/reports"):
            return route.fulfill(json={"data": [record], "total": 1, "next_offset": None})
        return route.fulfill(json={"data": {"evaluation_enabled": True}})

    page.route("**/api/autoeval/v1/**", respond)
    page.goto(url + "/#reports")
    row = page.locator(".reports-table tbody tr")
    expect(row.locator(".report-model small")).to_have_text("DeepSWE · full")
    expect(row.locator(".report-accuracy")).to_have_text("67.26%AISBench 原生总分")
    expect(row.locator(".report-accuracy")).not_to_contain_text("仅成功样本")
    row.get_by_role("button", name="查看报告", exact=True).click()
    expect(page.locator(".report-score-strip")).to_contain_text("67.26%")
    expect(page.get_by_role("meter")).to_have_attribute("aria-valuetext", "67.26%")
    page.get_by_role("tab", name="数据集结果", exact=True).click()
    expect(page.get_by_role("cell", name="67.26%", exact=True)).to_be_visible()
    page.get_by_role("button", name="查看详情", exact=True).click()
    metrics = page.locator(".report-quality-metrics")
    expect(metrics).to_contain_text("准确率（AISBench 原生总分）")
    expect(metrics).to_contain_text("67.26%")
    expect(metrics).not_to_contain_text("仅成功样本")
