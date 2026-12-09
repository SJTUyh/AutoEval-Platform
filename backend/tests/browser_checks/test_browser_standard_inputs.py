"""Simulated input management only: all API writes intercepted before networking."""

import json
from pathlib import Path

import pytest
from playwright.sync_api import expect


def test_one_click_preserves_manifest_and_ignores_previous_service(browser_page):
    page, url, _ = browser_page
    page.add_init_script("""(() => {
      let configured = false;
      const mkConfig = (id, target) => ({id, dataset:'DeepSWE', target_id:target, input_ready:true,
        sha256:id, config:{subcommand:'harbor_agent',params:{}}, runtime_config:{},
        display_name:id === 'ready' ? '2026-RP0-alpha5' : '原配置'});
      window.fetch = async (input, init={}) => {
        const path = new URL(input, location.href).pathname;
        let data = [];
        if(path.endsWith('/auth/me')) data = {id:'user',role:'admin',login:'tester',display_name:'Tester',provider:'local'};
        if(path.endsWith('/target-bindings')) data = ['A','B'].map(id => ({
          id, model_id:id, remote_model:'deepseek-flash', service_name:'服务 '+id}));
        if(path.endsWith('/planning/standard-configs')) {
          const target = new URL(input, location.href).searchParams.get('target_id');
          const mkStandard = (id, name, created) => ({input_id:id, revision:(id === 'std-a' ? 'a' : 'b').repeat(40),
            version_name:name, source_model:'deepseek-flash', benchmark:'DeepSWE', dataset:'DeepSWE',
            has_standard_config:true, created_at:created});
          data = target === 'B' ? [mkStandard('std-b','2026-RP0-alpha4','2026-11-02T00:00:00Z')]
            : [mkStandard('std-old','2026-RP0-alpha4','2026-10-01T00:00:00Z'),
               mkStandard('std-a','2026-RP0-alpha5','2026-11-02T00:00:00Z'),
               {input_id:'gpqa-std',revision:'c'.repeat(40),version_name:'2026-RP0-alpha5',
                source_model:'deepseek-flash',benchmark:'GPQA_Diamond',dataset:'GPQA',
                has_standard_config:true,created_at:'2026-11-02T00:00:00Z'}];
        }
        if(path.endsWith('/planning/options')) data = {compilations:[
          mkConfig('old-a','A'),mkConfig('old-b','B'),...(configured?[mkConfig('ready','A')]:[])],
          curves:[],manifests:[{id:'full',dataset:'DeepSWE',scope:'full',sample_count:113,sha256:'113'},
          {id:'lite',dataset:'DeepSWE',scope:'lite',sample_count:5,sha256:'5'}]};
        if(path.endsWith('/batch-configure')) {
          window.lastBatch = JSON.parse(init.body);
          if(window.delayBatch) await new Promise(resolve => {window.finishBatch=resolve;});
          configured = true;
          data = [{dataset:'DeepSWE',compilation_id:'ready',display_name:'2026-RP0-alpha5',blocking_reasons:[]},
                  {dataset:'GPQA',compilation_id:null,blocking_reasons:['datasets_dir_missing']}];
        }
        return new Response(JSON.stringify({data,next_offset:null}),{status:200});
      };
    })()""")
    page.goto(url + "/#console")
    pick = page.get_by_role("button", name="规划模型服务")
    pick.click()
    page.get_by_text("服务 A", exact=True).click()
    page.get_by_label("启用 DeepSWE", exact=True).check()
    page.get_by_label("启用 GPQA", exact=True).check()
    manifest = page.get_by_label("DeepSWE 样本范围", exact=True)
    config = page.get_by_label("DeepSWE 执行配置", exact=True)
    expect(manifest.locator("option:checked")).to_contain_text("113")
    button = page.get_by_role("button", name="重新生成全部", exact=True)
    button.click()
    expect(config).to_have_value("std-a")
    expect(config.locator("option:checked")).to_have_text("2026-RP0-alpha5 · deepseek-flash")
    expect(page.get_by_label("GPQA 执行配置", exact=True)).to_have_value("gpqa-std")
    expect(manifest).to_have_value("full")
    expect(page.get_by_text("数据集目录", exact=True)).to_be_visible()
    assert set(page.evaluate("window.lastBatch.datasets")) == {"DeepSWE", "GPQA"}
    # Switching one dataset recompiles only that dataset with an explicit input_id.
    config.select_option("std-old")
    page.wait_for_function("window.lastBatch.input_ids && window.lastBatch.input_ids.DeepSWE === 'std-old'")
    assert page.evaluate("window.lastBatch.datasets") == ["DeepSWE"]
    expect(page.get_by_label("GPQA 执行配置", exact=True)).to_have_value("gpqa-std")
    manifest.select_option("lite")
    button.click()
    expect(button).to_be_enabled()
    expect(manifest).to_have_value("lite")
    page.evaluate("window.delayBatch=true")
    button.click()
    page.wait_for_function("typeof window.finishBatch === 'function'")
    pick.click()
    page.get_by_text("服务 B", exact=True).click()
    page.evaluate("window.finishBatch()")
    expect(config).to_have_value("std-b")
    expect(page.get_by_text("数据集目录", exact=True)).to_have_count(0)


def test_console_prefills_standard_filters_on_each_open(browser_page):
    page, url, _ = browser_page
    page.add_init_script("""(() => {
      const model = 'DeepSeek-V4.1-Flash-1017';
      const benchmarks = ['DeepSWE', 'GPQA_Diamond', 'MMMU-Pro'];
      const entry = (m, b) => ({id:m+b, source_model:m, benchmark:b, revision:'abc',
        mapping:{dataset:b}, files:{}, locked_fields:{}});
      window.fetch = async (input, init={}) => {
        const u = new URL(input, location.href);
        let data = [];
        if (u.pathname.endsWith('/auth/me')) data = {id:'1', login:'fixture', display_name:'Fixture admin', role:'admin', provider:'local'};
        if (u.pathname.endsWith('/planning/options')) data = {compilations:[], manifests:[], curves:[]};
        if (u.pathname.endsWith('/target-bindings')) data = [
          {id:'another-a', model_id:'ma', remote_model:'deepseek-flash', service_name:'推理服务 A 备用'},
          {id:'a', model_id:'ma', remote_model:'deepseek-flash', service_name:'推理服务 A'},
          {id:'b', model_id:'mb', model_key:'org/Kimi-K3', remote_model:'inference-b', service_name:'推理服务 B'},
        ];
        if (u.pathname.endsWith('/models')) data = [
          {id:'ma', model_id:'deepseek-flash', name:'Flash'}, {id:'mb', model_id:'org/Kimi-K3', name:'Kimi-K3'}
        ];
        if (u.pathname.endsWith('/standard-inputs/tags')) data = {status:'available', tags:[{name:'alpha5',revision:'abc'}]};
        if (u.pathname.endsWith('/standard-inputs/filters')) data = {
          latest_revision:'abc', revisions:['abc'], models:[model,'Kimi-K3'], datasets:benchmarks
        };
        if (u.pathname.endsWith('/standard-inputs')) {
          const models = u.searchParams.get('source_model') ? [u.searchParams.get('source_model')] : [model,'Kimi-K3'];
          const selected = u.searchParams.getAll('dataset');
          data = models.flatMap(m => benchmarks.filter(b => !selected.length || selected.includes(b))
            .map(b => entry(m,b)));
        }
        if (u.pathname.endsWith('/standard-inputs/'+model+'DeepSWE')) data=entry(model,'DeepSWE');
        if (u.pathname.endsWith('/standard-inputs/Kimi-K3DeepSWE')) data=entry('Kimi-K3','DeepSWE');
        if (u.pathname.endsWith('/autocomplete')) {
          const body=JSON.parse(init.body);
          window.previewMapping=[body.model_id,body.target_id];
          data={candidate:{...body,template:{},template_version:'fixture'},preview:{blocking_reasons:[]},notes:[]};
        }
        if (u.pathname.endsWith('/compile')) {
          const body=JSON.parse(init.body);
          window.savedMapping=[body.model_id,body.target_id];
          data={...body,input_ready:true,blocking_reasons:[],sha256:'abc'};
        }
        return new Response(JSON.stringify({data, next_offset:null}), {status:200});
      };
    })()""")
    page.goto(url + "/#console")
    package = Path(__file__).resolve().parents[3] / "frontend/package.json"
    expect(page.get_by_text("v" + json.loads(package.read_bytes())["version"], exact=True)).to_be_visible()
    service = page.get_by_role("button", name="规划模型服务")
    service.click()
    page.get_by_text("推理服务 A", exact=True).click()
    page.get_by_label("启用 DeepSWE", exact=True).check()
    page.get_by_text("管理配置与清单 · 缺少配置时在此维护").click()
    open_filters = page.get_by_role("button", name="配置标准", exact=True)
    open_filters.click()
    drawer = page.get_by_role("dialog", name="配置标准", exact=True)
    version = drawer.get_by_label("筛选标准版本")
    model = drawer.get_by_label("筛选标准模型")
    dataset = drawer.get_by_label("筛选标准数据集")
    rows = drawer.locator("tbody tr")
    expect(version).to_have_value("latest")
    expect(version.locator("option:checked")).to_contain_text("alpha5")
    expect(model).to_have_value("DeepSeek-V4.1-Flash-1017")
    expect(dataset).to_have_value("DeepSWE")
    expect(rows).to_have_count(1)
    expect(rows.first).to_contain_text("DeepSWE")
    rows.first.get_by_role("button", name="查看输入详情").click()
    page.get_by_role("button", name="补全启动参数与模型映射").click()
    editor = page.get_by_role("dialog", name="补全启动参数与模型映射", exact=True)
    mapped_model = editor.get_by_label("平台模型", exact=True)
    mapped_service = editor.get_by_label("模型服务", exact=True)
    expect(mapped_model).to_have_value("ma")
    expect(mapped_service).to_have_value("a")
    expect(mapped_service.locator("option:checked")).to_contain_text("推理服务 A")
    editor.get_by_role("button", name="从标准仓读取配置").click()
    expect(editor.get_by_role("region", name="自动补全预览")).to_be_visible()
    assert page.evaluate("window.previewMapping") == ["ma", "a"]
    expect(mapped_service).to_have_value("a")
    mapped_service.select_option("another-a")
    editor.get_by_role("button", name="校验并保存输入快照").click()
    expect(editor.locator("footer")).to_contain_text("输入快照已保存")
    assert page.evaluate("window.savedMapping") == ["ma", "another-a"]
    editor.get_by_role("button", name="关闭补全启动参数与模型映射").click()
    page.get_by_role("button", name="关闭查看输入详情").click()
    model.select_option("")
    expect(rows).to_have_count(2)
    dataset.select_option("")
    expect(rows).to_have_count(6)
    rows.filter(has_text="Kimi-K3").filter(has_text="DeepSWE").get_by_role("button", name="查看输入详情").click()
    page.get_by_role("button", name="补全启动参数与模型映射").click()
    expect(mapped_model).to_have_value("mb")
    expect(mapped_service).to_have_value("b")
    editor.get_by_role("button", name="关闭补全启动参数与模型映射").click()
    page.get_by_role("button", name="关闭查看输入详情").click()
    drawer.get_by_role("button", name="关闭配置标准").click()
    service.click()
    page.get_by_text("推理服务 B", exact=True).click()
    page.get_by_label("启用 GPQA", exact=True).check()
    open_filters.click()
    expect(model).to_have_value("Kimi-K3")
    expect(dataset.locator("option:checked")).to_contain_text("DeepSWE、GPQA_Diamond")
    expect(rows).to_have_count(2)
    expect(rows.nth(0)).to_contain_text("DeepSWE")
    expect(rows.nth(1)).to_contain_text("GPQA_Diamond")


@pytest.mark.parametrize("unified", [False, True], ids=["legacy", "unified"])
@pytest.mark.parametrize(("width", "theme"), [(1366, "紫色"), (390, "金黄色")], ids=["desktop", "mobile"])
def test_standard_preview_import_mapping_and_compilation_drawers(browser_page, width, theme, unified):
    page, url, _ = browser_page
    source = json.loads(
        (Path(__file__).parents[1] / "fixtures/standard_inputs/upstream.json").read_text(
            encoding="utf-8"
        )
    )
    fixture_data = f"window.unified={json.dumps(unified)};window.standardBundle={json.dumps(source)};"
    page.add_init_script(fixture_data + """(() => {
      window.inputImported = false; window.compiledInput = null; window.snapshots = []; window.forbiddenCalls = [];
      const row = {id:'input-fixture',source_model:'fixture model',benchmark:'GPQA_Diamond',
        revision:window.standardBundle.revision,sha256:'a'.repeat(64),startup_missing:false,
        mapping:{dataset:'GPQA',variant:'diamond'},locked_fields:{'params.max_out_len':262144},
        files:{'standard_config.json':{path:'fixture/GPQA_Diamond/standard_config.json',raw:'{}',sha256:'b'.repeat(64)}},
        changed_files:['standard_config.json'],field_changes:[{field:'params.max_out_len',before:64,after:262144,change:'modified'}]};
      window.fetch=async (input, init={})=>{
        const p=String(input); let data=[];
        if(p.includes('/runs') && init.method==='POST') {window.forbiddenCalls.push(p); throw Error('forbidden');}
        if(p.includes('/standard-inputs/sync-preview') || p.includes('/standard-inputs/preview'))
          data={bundle:window.standardBundle,sha256:'c'.repeat(64),entries:[row]};
        else if(p.includes('/standard-inputs/import')) {window.inputImported=true;data=[row];}
        else if(p.includes('/standard-inputs/input-fixture/autocomplete')) {
          data={candidate:{model_id:'model-1',target_id:'target-1',template_version:'auto.v1.fixture',template:{tool:'ais_bench',subcommand:'llm_accuracy',params:{max_out_len:262144}}},preview:{input_ready:false,blocking_reasons:['tool_root_missing'],field_sources:{'params.max_out_len':'standard-lock'},overrides:[]},template_source:'platform-standard-template.v1:fixture',notes:['预览不保存、不批准、不执行']};
        } else if(p.includes('/standard-inputs/input-fixture/compile')) {
          window.compiledInput=JSON.parse(init.body);
          const ready=!!window.compiledInput.target_id;
          data={id:ready?'ready':'incomplete',dataset:'GPQA',target_id:window.compiledInput.target_id,
            model_id:window.compiledInput.model_id,template_version:"auto.v1.fixture",
            input_ready:ready,blocking_reasons:ready?[]:['target_missing'],sha256:(ready?'d':'e').repeat(64),config:{tool:'ais_bench',subcommand:'llm_accuracy',params:{max_out_len:262144,execution:'docker'}},locked_fields:row.locked_fields,field_sources:{},overrides:[]};
          window.snapshots.unshift(data);
        } else if(p.includes('/standard-inputs/input-fixture')) data={...row,compilations:window.snapshots};
        else if(p.includes('/standard-inputs/filters')) data={revisions:[],models:[],datasets:[]};
        else if(p.includes('/planning/standard-configs')) data=[{input_id:'input-fixture',revision:window.standardBundle.revision,version_name:'fixture',source_model:'fixture model',benchmark:'GPQA_Diamond',dataset:'GPQA',has_standard_config:true,created_at:'2026-11-01T00:00:00Z'}];
        else if(p.includes('/planning/options')) data={compilations:window.snapshots,manifests:[],curves:[]};
        else if(p.includes('/ssh-resources')) data=window.unified ? [{id:'node', binding_key:'fixture', shared_image:{version:'v1',tool_root:'/opt/aisbench',adaptor_revision:'955089ab32ef696c231d628f5ad0d9da28f430c4'}, datasets:{GPQA:{mounts:[{source:'/host/gpqa',target:'/data'}]}}}] : ['fixture-a','fixture-a-old','fixture-b'].map(id=>({id,binding_key:id,host:(id==='fixture-a-old'?'fixture-a':id)+'.test',username:'runner',port:22}));
        else if(p.includes('/standard-inputs')) data=window.inputImported?[{...row,latest_compilation:window.snapshots[0]}]:[];
        else if(p.includes('/auth/me')) data={id:'user-1',login:'fixture',display_name:'Fixture admin',role:'admin',provider:'local'};
        else if(p.includes('/system/capabilities')) data={evaluation_enabled:false,data_workbench_enabled:true};
        else if(p.includes('/models')) data=[{id:'model-1',model_id:'test/model',name:'Fixture'}];
        else if(p.includes('/target-bindings')) data=[{id:'target-1',model_id:'model-1',remote_model:'fixture',base_url:'https://example.com/v1'}];
        return new Response(JSON.stringify({data,next_offset:null}),{status:200,headers:{'Content-Type':'application/json'}});
      };
    })()""")
    from_console = width == 1366 and not unified
    page.goto(url + ("/#console" if from_console else "/#data-workbench"))
    page.get_by_role("button", name="外观设置", exact=True).click()
    page.get_by_role("button", name=theme, exact=True).click()
    page.get_by_role("button", name="关闭外观设置").click()
    if from_console:
        page.get_by_label("规划模型服务", exact=True).click()
        page.get_by_text("fixture", exact=True).click()
        page.get_by_text("管理配置与清单 · 缺少配置时在此维护").click()
        page.get_by_role("button", name="配置标准", exact=True).click()
    else:
        page.get_by_role("button", name="标准仓输入", exact=True).click()
    expect(page.get_by_text("暂无标准仓输入版本", exact=True)).to_be_visible()
    page.get_by_role("button", name="同步预览", exact=True).click()
    expect(page.get_by_role("heading", name="导入预览")).to_be_visible()
    page.get_by_text("查看标准参数差异与原文", exact=True).click()
    expect(page.locator("pre.snapshot")).to_contain_text('"before": 64')
    page.get_by_role("button", name="确认登记输入版本").click()
    expect(page.get_by_text("标准输入已登记。", exact=True)).to_be_visible()
    page.get_by_role("button", name="查看输入详情", exact=True).click()
    expect(page.get_by_role("dialog", name="查看输入详情", exact=True)).to_contain_text("标准参数 · 只读")
    page.get_by_role("button", name="补全启动参数与模型映射").click()
    dialog = page.get_by_role("dialog", name="补全启动参数与模型映射", exact=True)
    page.set_viewport_size({"width": width, "height": 740})
    dialog.get_by_role("button", name="从标准仓读取配置", exact=True).click()
    expect(dialog.get_by_role("region", name="自动补全预览")).to_contain_text("AISBench 源码目录")
    dialog.get_by_text("高级参数调整", exact=True).click()
    assert page.evaluate("window.compiledInput === null")
    dialog.get_by_label("平台模型", exact=True).select_option("model-1")
    dialog.get_by_label("模型服务", exact=True).select_option("target-1")
    dialog.get_by_label("允许调整的参数 JSON", exact=True).fill('{"params":{"max_num_workers":1}}')
    save = dialog.get_by_role("button", name="校验并保存输入快照")
    adaptor = dialog.get_by_label("适配器版本")
    if unified:
        expect(adaptor).to_be_disabled()
        expect(adaptor).to_have_value("955089ab32ef696c231d628f5ad0d9da28f430c4")
        expect(dialog.get_by_role("button", name="规划执行资源")).to_have_count(0)
        expect(dialog.get_by_label("AISBench 源码目录")).to_have_value("/opt/aisbench")
        expect(dialog.get_by_label("数据集目录", exact=True)).to_have_value("/data")
        assert not dialog.get_by_label("AISBench 源码目录").is_editable()
    else:
        dialog.get_by_role("button", name="规划执行资源").click()
        first_host = "runner@fixture-a.test:22"
        for resource in [first_host, "fixture-b"]:
            dialog.get_by_role("checkbox", name=resource).check()
        dialog.get_by_role("button", name="完成选择").click()
        adaptor.select_option("db6bf10c61d28d37da32b1b122ba2c216bc8c3b7")
        expect(dialog.get_by_label("fixture-b", exact=True)).to_have_value("/benchmark")
        expect(dialog.locator(".ssh-directory-row")).to_have_count(2)
        dialog.get_by_label(first_host, exact=True).fill("/other")
        expect(save).to_be_disabled()
        dialog.get_by_label(first_host, exact=True).fill("/benchmark")
        expect(save).to_be_enabled()
    body = dialog.locator(".input-editor-body")
    body.evaluate("el => el.scrollTop = el.scrollHeight")
    expect(save).to_be_in_viewport()
    expect(dialog.get_by_role("heading", name="补全启动参数与模型映射")).to_be_in_viewport()
    assert body.evaluate("el => el.scrollWidth <= el.clientWidth")
    dialog.get_by_label("数据集目录", exact=True).fill("/data")
    dialog.get_by_label("模型服务", exact=True).select_option("")
    save.click()
    expect(dialog.locator("footer")).to_contain_text("输入快照已保存。请补全")
    expect(dialog.get_by_role("listitem")).to_have_text("模型服务绑定")
    dialog.get_by_label("模型服务", exact=True).select_option("target-1")
    save.click()
    expect(dialog.locator("footer")).to_contain_text("输入快照已保存。请在控制台")
    expect(dialog.get_by_role("heading", name="输入字段校验通过")).to_be_visible()
    expect(dialog.get_by_role("heading", name="输入字段校验通过")).to_be_in_viewport()
    dialog.get_by_label("允许调整的参数 JSON", exact=True).fill('{"params":{}}')
    expect(dialog.get_by_role("heading", name="输入字段校验通过")).to_have_count(0)
    assert page.evaluate("window.compiledInput.model_id") == "model-1"
    assert page.evaluate("window.compiledInput.adaptor_revision") == adaptor.input_value()
    if not unified:
        assert page.evaluate("window.compiledInput.resource_ids") == ["fixture-a", "fixture-a-old", "fixture-b"]
    assert page.evaluate("window.compiledInput.adjustments.params.max_num_workers") == 1
    assert page.evaluate("window.forbiddenCalls.length") == 0
    assert "api_key" not in page.evaluate("JSON.stringify(window.compiledInput)")
    dialog.get_by_role("button", name="关闭补全启动参数与模型映射").click()
    page.get_by_text("历史编译快照（最近 20 条）", exact=True).click()
    expect(page.get_by_text("auto.v1.fixture · 待补全 · model-1", exact=True)).to_be_visible()
    expect(page.get_by_text("auto.v1.fixture · 输入齐备 · model-1", exact=True)).to_be_visible()
    page.get_by_role("button", name="关闭查看输入详情").click()
    expect(page.get_by_text("最近快照：输入齐备", exact=True)).to_be_visible()
    if from_console:
        page.get_by_role("button", name="关闭配置标准").click()
        page.get_by_label("启用 GPQA").check()
        expect(page.get_by_label("GPQA 执行配置")).to_have_value("input-fixture")
