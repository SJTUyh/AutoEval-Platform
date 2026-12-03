"""End-to-end import into a dedicated, initially empty local PostgreSQL database."""

import json
import os
import zipfile

import pytest
from playwright.sync_api import expect, sync_playwright


@pytest.mark.skipif(
    os.getenv("AE_EMPTY_LIBRARY_TEST") != "1", reason="Requires isolated empty library"
)
def test_offline_library(tmp_path):
    url = os.environ["AE_BROWSER_URL"]
    assert url.startswith("http://127.0.0.1:")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=os.getenv("AE_CHROME_PATH"))
        page = browser.new_page(accept_downloads=True)
        page.add_init_script(r"""const originalFetch = window.fetch;
          window.fetch = async (...args) => {
            const response = await originalFetch(...args);
            if (response.ok && /standard-inputs\/(archive-)?preview/.test(response.url))
              window.lastPreview = (await response.clone().json()).data;
            return response;
          };""")
        page.goto(url + "/#config")
        api = url + "/api/autoeval/v1/standard-inputs"

        def rows():
            return page.request.get(api + "?revision=all").json()["data"]

        assert rows() == []
        page.get_by_role("button", name="外观设置", exact=True).click()
        page.get_by_role("button", name="紫色", exact=True).click()
        page.get_by_role("button", name="关闭外观设置").click()
        link = page.get_by_role("link", name="下载 JSON 模板")
        link.focus()
        expect(link).to_be_focused()
        with page.expect_download() as download:
            link.press("Enter")
        template = tmp_path / download.value.suggested_filename
        download.value.save_as(template)
        source = json.loads(template.read_text(encoding="utf8"))
        root = tmp_path / "standard"
        for path, raw in source["files"].items():
            target = root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(raw.encode())
        (root / "README.md").write_text("ignored")
        archives = []
        for wrapper in ("standard/", ""):
            archive = tmp_path / ("github.zip" if wrapper else "local.zip")
            with zipfile.ZipFile(archive, "w") as zipped:
                if wrapper:
                    zipped.comment = source["revision"].encode()
                for path, raw in source["files"].items():
                    zipped.writestr(wrapper + path, raw)
            archives.append(archive)
        upload = page.get_by_label("选择离线输入包")
        folder = page.get_by_label("选择仓库文件夹")
        commit = page.get_by_label("离线仓库提交号")
        confirm = page.get_by_role("button", name="确认登记输入版本")
        digest = None
        for index, path in enumerate([template, *archives, root]):
            if index == 2:
                page.get_by_role("button", name="外观设置", exact=True).click()
                page.get_by_role("button", name="金黄色", exact=True).click()
                page.get_by_role("button", name="关闭外观设置").click()
                upload.set_input_files(path)
                expect(page.get_by_role("status").filter(has_text="40 位")).to_be_visible()
                commit.fill(source["revision"])
            control = folder if index == 3 else upload
            control.focus()
            expect(control).to_be_focused()
            with page.expect_response(
                lambda r: r.url.split("?")[0].endswith(("/preview", "/archive-preview"))
            ) as preview:
                control.set_input_files(path)
            assert preview.value.ok, preview.value.text()
            expect(confirm).to_be_visible()
            data = page.evaluate("window.lastPreview")
            assert data["bundle"] == source
            assert len(data["entries"]) == 6
            if digest:
                assert data["sha256"] == digest
            digest = data["sha256"]
            if index == 0:
                assert rows() == []
            with page.expect_response(lambda r: r.url.endswith("/import")) as imported:
                confirm.click()
            assert imported.value.status == 201
            expect(confirm).to_have_count(0)
            assert len(rows()) == 6
        page.reload()
        expect(page.get_by_role("button", name="查看输入详情", exact=True)).to_have_count(6)
        upload.set_input_files(template)
        expect(confirm).to_be_visible()
        upload.set_input_files(
            {"name": "large.zip", "mimeType": "application/zip", "buffer": bytes(8_000_001)}
        )
        expect(confirm).to_have_count(0)
        expect(page.get_by_role("status").filter(has_text="8 MB")).to_be_visible()
        commit.fill(source["revision"])
        wrong = tmp_path / "wrong"
        wrong.mkdir()
        (wrong / "README.md").write_text("empty library")
        folder.set_input_files(wrong)
        expect(page.get_by_role("status").filter(has_text="根目录")).to_be_visible()
        before = rows()
        changed = dict(source["files"])
        changed.update({"AAA/" + k.split("/", 1)[1]: v for k, v in source["files"].items()})
        key = next(iter(source["files"]))
        changed[key] += " "
        bundle = {**source, "files": changed}
        preview = page.request.post(api + "/preview", data=bundle).json()["data"]
        failed = page.request.post(
            api + "/import", data={"bundle": bundle, "expected_sha256": preview["sha256"]}
        )
        assert failed.status == 409
        assert rows() == before
        browser.close()
