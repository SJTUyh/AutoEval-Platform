from urllib.parse import parse_qs, urlsplit

from playwright.sync_api import expect


def test_mine_reads_past_fifty_pages_and_saves_against_latest(browser_page):
    page, url, _ = browser_page
    writes = []

    def mock(route):
        request = route.request
        parsed = urlsplit(request.url)
        query = parse_qs(parsed.query)
        data = []
        next_offset = None
        if parsed.path.endswith("/auth/me"):
            data = {
                "login": "alice",
                "display_name": "Alice",
                "role": "regular",
                "provider": "local",
            }
        elif parsed.path.endswith("/standard-inputs/filters"):
            data = {"latest_revision": None, "revisions": [], "models": [], "datasets": []}
        elif parsed.path.endswith("/standard-inputs/tags"):
            data = {"status": "available", "tags": []}
        elif parsed.path.endswith("/test-configs") and request.method == "POST":
            writes.append(request.post_data_json)
            data = {"version": 3, "created_by_name": "alice"}
        elif parsed.path.endswith("/test-configs") and query.get("mine") == ["true"]:
            offset = int(query["offset"][0])
            limit = int(query["limit"][0])
            # 最后一页的共享配置只有自己的 v1 可见，其他作者已发布 v2。
            total = 10001
            end = min(offset + limit, total)
            next_offset = end if end < total else None
            data = [
                {
                    "config_key": f"config-{i}",
                    "display_name": f"配置-{i}",
                    "version": 1,
                    "version_label": "v1",
                    "latest_version": 2,
                    "kind": "custom",
                    "items": {
                        "GPQA": {
                            "output": 100,
                            "concurrency": 1,
                            "temperature": 0.5,
                            "top_p": 1,
                            "scope": "全量",
                        }
                    },
                }
                for i in range(offset, end)
            ]
        route.fulfill(json={"data": data, "next_offset": next_offset})

    page.route("**/api/autoeval/v1/**", mock)
    page.goto(url + "/#config")
    page.get_by_role("tab", name="自定义配置").click()
    page.get_by_label("配置创建人筛选").select_option("mine")
    page.get_by_label("搜索配置").fill("配置-10000")
    expect(page.get_by_label("配置-10000版本")).to_have_value("v1")
    page.get_by_role("button", name="维护配置").click()
    page.get_by_label("保存方式").select_option("config-10000")
    page.get_by_placeholder("例如：多模态验证-第三版").fill("v3")
    page.get_by_role("button", name="保存配置", exact=True).click()
    expect(page.get_by_label("配置-10000版本")).to_have_value("v3")
    assert len(writes) == 1
    assert writes[0]["expected_version"] == 2
