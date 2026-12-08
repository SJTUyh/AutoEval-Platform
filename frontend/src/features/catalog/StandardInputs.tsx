import { Archive, Download, FolderOpen, GitBranch, PackageOpen, RefreshCw, Upload } from "lucide-react";
import { ResourceMultiSelect } from "../planning/ResourceMultiSelect";
import { groupSshHosts } from "../planning/sshHosts";
import type { Resource, Target as PlanningTarget } from "../evaluation/types";
import { displayModelName } from "./modelIdentities";
import "./StandardInputDrawers.css";
import { AdapterFields } from "./AdapterFields";
import { useEffect, useRef, useState } from "react";
import { apiGet, apiGetOptions, apiGetPage, apiPost, apiPostZip } from "../../shared/api";
import { ManagementDrawer } from "../../shared/ui/ManagementDrawer";
import { OffsetPagination } from "../../shared/ui/OffsetPagination";

type TagCatalog = { status: string; tags: { name: string; revision: string }[] };
export function useRepositoryTags(enabled = true) {
  const [catalog, setCatalog] = useState<TagCatalog>({ status: "loading", tags: [] });
  useEffect(() => {
    if (!enabled) return;
    const controller = new AbortController();
    apiGet<TagCatalog>("/standard-inputs/tags", controller.signal).then((value) => {
      if (!controller.signal.aborted) setCatalog(value && Array.isArray(value.tags) ? value : { status: "unavailable", tags: [] });
    }).catch(() => { if (!controller.signal.aborted) setCatalog({ status: "unavailable", tags: [] }); });
    return () => controller.abort();
  }, [enabled]);
  return catalog;
}
function tagLabel(catalog: TagCatalog, revision: string) {
  const matched = catalog.tags.filter((tag) => tag.revision === revision).map((tag) => tag.name);
  return matched.length ? matched.join("、") : catalog.status === "available" ? "无对应 Tag" : catalog.status === "loading" ? "Tag 查询中…" : "Tag 信息暂不可用";
}


export const missingLabel = (reason: string) => ({
  model_mapping_missing: "模型映射", target_missing: "模型服务绑定",
  tool_root_missing: "AISBench 源码目录", datasets_dir_missing: "数据集目录",
  task_path_missing: "任务目录或数据集版本", agent_missing: "Agent 参数",
  startup_template_required: "需要与基准匹配的启动模板",
}[reason] || reason.replace("required_parameter_missing:", "缺少标准参数 · ").replace("environment_conflicts_with_standard:", "运行环境与标准锁定值冲突 · ").replace("standard_lock_conflict:", "标准锁定值冲突 · "));

type StandardBundleView = { repository: string; revision: string; files: Record<string, string> };
type InputVersion = {
  id: string; source_model: string; benchmark: string; revision: string; sha256: string;
  standard_config_status?: string; service_status?: string; environment_status?: string;
  startup_missing: boolean; locked_fields: Record<string, unknown>;
  field_changes?: { field: string; before: unknown; after: unknown; change: string }[];
  mapping?: { dataset?: string; variant?: string }; changed_files?: string[]; removed_files?: string[];
  files: Record<string, { path: string; raw: string; sha256: string }>;
  latest_compilation?: { input_ready: boolean; template_version: string; blocking_reasons?: string[] } | null;
  compilations?: Compilation[];
};
type Preview = { bundle: StandardBundleView; sha256: string; entries: InputVersion[] };
type Compilation = { input_ready: boolean; blocking_reasons: string[]; sha256: string; config: unknown; locked_fields: Record<string, unknown>; field_sources: Record<string, string>; overrides: unknown[]; template_version: string; model_id: string | null };
type Model = { id: string; model_id: string; name: string };
type Target = { id: string; model_id: string; service_name?: string; remote_model: string; base_url: string };

function uniqueService(modelId: string, targets: Target[]) {
  const matches = targets.filter(target => target.model_id === modelId);
  return matches.length === 1 ? matches[0].id : "";
}

type SavedEnvironment = {
  input_ready: boolean;
  config: { subcommand: string; params: Record<string, unknown> };
  runtime_config?: Record<string, unknown>;
};

const adaptorRevisions = {
  standard: "955089ab32ef696c231d628f5ad0d9da28f430c4",
  native: "db6bf10c61d28d37da32b1b122ba2c216bc8c3b7",
};

function CompileForm({ entry, preferredTargetId, onSaved }: { entry: InputVersion; preferredTargetId?: string; onSaved: () => void }) {
  const agentDataset = ["DeepSWE", "AutomationBench"].includes(entry.benchmark);
  const [models, setModels] = useState<Model[]>([]);
  const [targets, setTargets] = useState<Target[]>([]);
  const [modelId, setModelId] = useState("");
  const [targetId, setTargetId] = useState("");
  const [mappingLoading, setMappingLoading] = useState(true);
  const [adjustments, setAdjustments] = useState(JSON.stringify({ tool: "ais_bench", subcommand: agentDataset ? "harbor_agent" : "llm_accuracy", params: {} }, null, 2));
  function standardPath(key: string) {
    const value = entry.locked_fields?.[`params.${key}`];
    return typeof value === "string" && value.startsWith("/") ? value : "";
  }
  const [execution, setExecution] = useState(entry.locked_fields?.["params.execution"] === "local" ? "local" : "docker");
  const [editedDatasetsDir, setDatasetsDir] = useState<string | null>(null);
  const [editedTaskPath, setTaskPath] = useState<string | null>(null);
  const [toolRoot, setToolRoot] = useState<string | null>(null);
  const [resources, setResources] = useState<Resource[]>([]);
  const [adaptorOverride, setAdaptorOverride] = useState("");
  const [resourceIds, setResourceIds] = useState<string[]>([]);
  const [saved, setSaved] = useState<SavedEnvironment[]>([]);
  const [resourceError, setResourceError] = useState("");
  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    apiGetOptions<Resource[]>("/ssh-resources?nodes=true", signal).then(page => {
      if (!signal.aborted) setResources(page.data);
    }).catch(() => { if (!signal.aborted) setResourceError("SSH 资源列表读取失败"); });
    async function loadPaths() {
      const rows: SavedEnvironment[] = [];
      let offset: number | null = 0;
      while (offset !== null) {
        const page: { data: { compilations: SavedEnvironment[] }; next_offset: number | null } = await apiGetPage<{ compilations: SavedEnvironment[] }>(`/planning/options?offset=${offset}&limit=100`, signal);
        rows.push(...page.data.compilations);
        offset = page.next_offset ?? null;
      }
      if (!signal.aborted) setSaved(rows);
    }
    loadPaths().catch(() => { if (!signal.aborted) setResourceError("已保存的资源路径读取失败，请核对后填写"); });
    return () => controller.abort();
  }, []);
  const [editedPaths, setEditedPaths] = useState<Record<string, string>>({});
  const lockedRoot = standardPath("ais_bench_root");
  const dataset = entry.mapping?.dataset || (entry.benchmark === "GPQA_Diamond" ? "GPQA" : entry.benchmark);
  const candidates = resourceIds.length ? resources.filter(row => resourceIds.includes(row.id)) : resources;
  const sharedImage = execution === "docker"
    ? candidates.find(row => row.shared_image && row.datasets?.[dataset])?.shared_image
    : undefined;
  const chooseResources = !sharedImage || resources.some(row => !row.shared_image);
  const adaptorRevision = sharedImage?.adaptor_revision || adaptorOverride;
  const mountTargets = new Set(candidates.flatMap(row =>
    row.shared_image && sharedImage ? (row.datasets?.[dataset]?.mounts || []).map(mount => mount.target) : []));
  const registeredTarget = mountTargets.size === 1 ? [...mountTargets][0] : "";
  const datasetsDir = (sharedImage && standardPath("datasets_dir")) ||
    (editedDatasetsDir ?? (standardPath("datasets_dir") || (agentDataset ? "" : registeredTarget)));
  const taskPath = (sharedImage && standardPath("path")) ||
    (editedTaskPath ?? (standardPath("path") || (agentDataset ? registeredTarget : "")));
  const boundIds = resourceIds;
  const hosts = groupSshHosts(resources);
  const directories = hosts.filter(host => !sharedImage && host.resources.some(row => boundIds.includes(row.id))).map(host => {
    const selectedIds = host.resources.map(row => row.id).filter(id => boundIds.includes(id));
    const roots = new Map(selectedIds.map(id => [id, new Set<string>()]));
    for (const row of saved) {
      const runtime = row.runtime_config;
      if (!row.input_ready || row.config.subcommand !== (agentDataset ? "harbor_agent" : "llm_accuracy")
          || !Array.isArray(runtime?.resource_ids)) continue;
      const params = { ...row.config.params, ...runtime };
      if (params.execution === execution && typeof params.ais_bench_root === "string" && params.ais_bench_root.startsWith("/")) {
        for (const id of runtime.resource_ids) roots.get(id)?.add(params.ais_bench_root);
      }
    }
    // The platform R13 AISBench and Harbor images both ship the checkout at /benchmark.
    const histories = [...roots.values()];
    const useImageDefault = execution === "docker" && histories.every(paths => !paths.size);
    const candidates = [...new Set(histories.flatMap(paths =>
      paths.size ? [...paths] : execution === "docker" ? ["/benchmark"] : []))].sort();
    const allHavePath = execution === "docker" || histories.every(paths => paths.size);
    const inferred = allHavePath && candidates.length === 1 ? candidates[0] : "";
    const key = execution + "/" + selectedIds.slice().sort().join(",");
    const value = lockedRoot || (editedPaths[key] ?? inferred);
    const status = lockedRoot ? "标准锁定" : !value ? (candidates.length > 1 ? "待确认" : "待填写")
      : editedPaths[key] !== undefined ? "手动填写" : useImageDefault ? "R13 镜像默认" : "历史配置";
    return { id: selectedIds[0], key, name: host.label, value, candidates, status };
  });
  const firstRoot = directories[0]?.value.trim() || "";
  const samePath = directories.every(row => row.value.trim() === firstRoot);
  const effectiveRoot = directories.length ? (samePath ? firstRoot : "") : lockedRoot || sharedImage?.tool_root || toolRoot || "";
  const missingPath = directories.some(row => !row.value.trim());
  const pathIssue = sharedImage && lockedRoot && lockedRoot !== sharedImage.tool_root
    ? "标准锁定源码目录与统一镜像不一致，请核对配置。" : boundIds.length < 2 ? "" : missingPath ? "请确认所选执行配置共用的源码目录。"
    : !samePath ? "当前快照仅支持一个源码目录，请将不同目录的资源分别保存为执行配置。" : "";
  const [result, setResult] = useState<Compilation | null>(null);
  const [suggestion, setSuggestion] = useState<{ preview: Compilation; template_source: string; notes: string[]; changes: unknown } | null>(null);
  const [message, setMessage] = useState("");
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    const controller = new AbortController();
    setMappingLoading(true);
    Promise.all([apiGetOptions<Model[]>("/models", controller.signal), apiGetOptions<Target[]>("/target-bindings", controller.signal)])
      .then(([m, t]) => {
        if (controller.signal.aborted) return;
        setModels(m.data); setTargets(t.data);
        const preferred = t.data.find(service => service.id === preferredTargetId);
        if (preferred && m.data.some(model => model.id === preferred.model_id)) {
          setModelId(preferred.model_id);
          setTargetId(preferred.id);
          return;
        }
        const source = entry.source_model.toLowerCase();
        const matches = m.data.filter(model =>
          model.model_id.toLowerCase() === source || model.name?.toLowerCase() === source);
        if (matches.length === 1) {
          setModelId(matches[0].id);
          setTargetId(uniqueService(matches[0].id, t.data));
        }
      })
      .catch(() => { if (!controller.signal.aborted) setMessage("模型与服务选项加载失败，请关闭后重试。"); })
      .finally(() => { if (!controller.signal.aborted) setMappingLoading(false); });
    return () => controller.abort();
  }, [entry.id, entry.source_model, preferredTargetId]);
  const changed = () => { setResult(null); setSuggestion(null); setMessage(""); };
  const feedback = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (message || result) feedback.current?.scrollIntoView({ block: "nearest" });
  }, [message, result]);
  const autocomplete = async () => {
    setBusy(true); setMessage(""); setResult(null); setSuggestion(null);
    try {
      const response = await apiPost<{ candidate: { model_id: string | null; target_id: string | null; template: unknown; template_version: string }; preview: Compilation; template_source: string; notes: string[] }>(`/standard-inputs/${entry.id}/autocomplete`, {
        model_id: modelId || null, target_id: targetId || null, execution,
        adjustments: JSON.parse(adjustments), datasets_dir: datasetsDir || null,
        task_path: taskPath || null, tool_root: effectiveRoot || null, resource_ids: boundIds,
        adaptor_revision: adaptorRevision || undefined,
      });
      setSuggestion({ ...response, changes: { version: response.candidate.template_version, template: response.candidate.template } });
      setModelId(response.candidate.model_id || ""); setTargetId(targets.find(t => t.id === response.candidate.target_id)?.id || "");
    } catch (error) { setMessage(error instanceof Error ? error.message : "自动补全失败"); }
    finally { setBusy(false); }
  };
  const compile = async () => {
    setBusy(true); setMessage(""); setResult(null);
    try {
      const snapshot = await apiPost<Compilation>(`/standard-inputs/${entry.id}/compile`, {
        input_policy: "repository", model_id: modelId || null, target_id: targetId || null,
        adjustments: JSON.parse(adjustments), execution,
        datasets_dir: datasetsDir || null, task_path: taskPath || null, tool_root: effectiveRoot || null, resource_ids: boundIds,
        adaptor_revision: adaptorRevision || undefined,
      });
      setResult(snapshot);
      onSaved();
    } catch (error) { setMessage(error instanceof Error ? error.message : "输入编译失败"); }
    finally { setBusy(false); }
  };
  return <div className="input-editor">
    <div className="input-editor-body">
      <header className="input-context"><div><strong>{entry.source_model}</strong><small>{entry.benchmark}</small></div>
        <button disabled={busy || mappingLoading} onClick={() => void autocomplete()}>从标准仓读取配置</button></header>
      {suggestion && <section className="notice stack" aria-label="自动补全预览"><h3>标准仓配置预览，待确认保存</h3><p>来源：{suggestion.template_source}</p>{suggestion.notes.filter(note => !/审批|批准/.test(note)).map(note => <small key={note}>{note}</small>)}<p>{suggestion.preview.input_ready ? "输入字段齐备" : "仍需补全：" + suggestion.preview.blocking_reasons.map(missingLabel).join("、")}</p><details><summary>补全差异与字段来源</summary><pre className="snapshot">{JSON.stringify({ changes: suggestion.changes, field_sources: suggestion.preview.field_sources, overrides: suggestion.preview.overrides }, null, 2)}</pre></details></section>}
      <section className="input-fields"><h3>模型映射</h3><label>平台模型<select aria-label="平台模型" value={modelId} disabled={busy || mappingLoading} onChange={(e) => { setModelId(e.target.value); setTargetId(uniqueService(e.target.value, targets)); changed(); }}><option value="">请选择模型映射</option>{models.map((m) => <option key={m.id} value={m.id}>{m.model_id} · {m.name}</option>)}</select></label>
      <label>模型服务<select aria-label="模型服务" value={targetId} disabled={busy || mappingLoading} onChange={e => {
        const service = targets.find(t => t.id === e.target.value);
        setTargetId(service?.id || "");
        if (service) setModelId(service.model_id);
        changed();
      }}>
        <option value="">{modelId && !targets.some(t => t.model_id === modelId)
          ? "当前模型暂无已登记服务" : targets.length ? "请选择已登记服务" : "暂无可选服务"}</option>
        {[true, false].map(matching => {
          const group = targets.filter(t => (t.model_id === modelId) === matching);
          return group.length > 0 && <optgroup key={String(matching)}
            label={matching ? "当前平台模型" : modelId ? "其他平台模型（选择后切换模型）" : "已登记服务"}>
            {group.map(t => <option key={t.id} value={t.id}>
              {t.service_name && t.service_name !== t.remote_model && `${t.service_name} · `}{t.remote_model} · {models.find(m => m.id === t.model_id)?.model_id || t.model_id} · {t.base_url}
            </option>)}
          </optgroup>;
        })}
      </select></label>
      </section>
      <section className="input-fields"><h3>执行环境</h3>
        {chooseResources && <div className="input-resource-picker">
        <ResourceMultiSelect hosts={hosts} value={resourceIds} showChips allowBindingSelection onChange={ids => {
          setResourceIds(ids); setToolRoot(null); setAdaptorOverride(""); changed();
        }} />
        {resourceError && <small role="status">{resourceError}</small>}
      </div>}<label>运行方式<select value={execution} onChange={(e) => { setExecution(e.target.value); setToolRoot(null); setAdaptorOverride(""); changed(); }}><option value="docker">Docker</option><option value="local">执行服务器本机</option></select></label>
      <label>适配器版本<select value={adaptorRevision} disabled={!!sharedImage?.adaptor_revision}
        onChange={e => { setAdaptorOverride(e.target.value); changed(); }}>
        <option value="">基准默认（{entry.benchmark === "DeepSWE" ? "原生 db6bf10c" : "标准 955089ab"}）</option>
        <option value={adaptorRevisions.standard}>标准适配器 · 955089ab</option>
        <option value={adaptorRevisions.native}>原生适配器 · db6bf10c</option>
      </select></label>
      {!directories.length && <label>AISBench 源码目录<input aria-label="AISBench 源码目录" value={effectiveRoot} readOnly={!!lockedRoot || !!sharedImage} onChange={(e) => { setToolRoot(e.target.value); changed(); }} placeholder="执行环境中的绝对路径" /></label>}
      {!agentDataset ? <label>数据集目录<input aria-label="数据集目录" readOnly={!!sharedImage && !!standardPath("datasets_dir")} value={datasetsDir} onChange={(e) => { setDatasetsDir(e.target.value); changed(); }} /></label> : <label>任务目录<input readOnly={!!sharedImage && !!standardPath("path")} value={taskPath} onChange={(e) => { setTaskPath(e.target.value); changed(); }} placeholder="需与标准锁定路径一致" /></label>}
      {pathIssue && sharedImage && <small role="alert">{pathIssue}</small>}
      {directories.length > 0 && <section className="ssh-directories" aria-label="所选资源的 AISBench 源码目录">
        <header><h4>AISBench 源码目录</h4><span>{directories.length} 台主机</span></header>
        {directories.map(row => <div className="ssh-directory-row" key={row.id}>
          <div className="ssh-directory-label"><label htmlFor={`ssh-path-${row.id}`}>{row.name}</label>
            <small className={!row.value ? "needs-path" : undefined}>{row.status}</small></div>
          <input id={`ssh-path-${row.id}`} value={row.value} readOnly={!!lockedRoot}
            list={row.candidates.length > 1 ? `paths-${row.id}` : undefined}
            placeholder={row.candidates.length > 1 ? "选择已有目录或填写绝对路径" : "填写该资源的绝对路径"}
            onChange={event => { setEditedPaths(previous => ({...previous, [row.key]: event.target.value})); changed(); }} />
          {row.candidates.length > 1 && <datalist id={`paths-${row.id}`}>{row.candidates.map(path => <option key={path} value={path} />)}</datalist>}
        </div>)}
        {directories.some(row => row.status === "R13 镜像默认") && <small>默认目录来自平台 R13 镜像。自定义镜像可逐行修改，实际可用性以环境预检为准。</small>}
        {pathIssue && <p role="status">{pathIssue}</p>}
      </section>}
      </section>
      {entry.startup_missing && <p className="notice">该标准仅提供锁定参数，平台会自动选择与此基准匹配的启动模板。</p>}
      <details className="input-advanced">
        <summary>高级参数调整</summary>
        <div className="input-advanced-fields">
          <label>允许调整的参数 JSON<textarea aria-label="允许调整的参数 JSON" spellCheck={false} rows={6} value={adjustments} onChange={e => { setAdjustments(e.target.value); changed(); }} /></label>
          <small>按需调整未锁定的工具参数。模型服务与执行环境由上方选项提供。</small>
        </div>
      </details>
      <div ref={feedback} className="input-feedback" aria-live="polite">
      {message && <p role="alert">{message}</p>}
      {result && <section className="stack" aria-label="输入校验结果"><h3>{result.input_ready ? "输入字段校验通过" : "输入待补全"}</h3>{result.blocking_reasons.length > 0 && <ul>{result.blocking_reasons.map((reason) => <li key={reason}>{missingLabel(reason)}</li>)}</ul>}<small>配置 SHA-256：{result.sha256}</small><details open><summary>脱敏启动配置</summary><pre className="snapshot">{JSON.stringify(result.config, null, 2)}</pre></details><details><summary>锁定字段、来源及覆盖差异</summary><pre className="snapshot">{JSON.stringify({ locked_fields: result.locked_fields, field_sources: result.field_sources, overrides: result.overrides }, null, 2)}</pre></details></section>}
      </div>
    </div>
    <footer><small role="status">{result
      ? result.input_ready ? "输入快照已保存。请在控制台选择对应的模型服务和数据集。" : "输入快照已保存。请补全上方缺失项后再次保存，才能在控制台选择。"
      : pathIssue || "输入齐备的快照可在控制台选择。"}</small><button className="primary" disabled={busy || mappingLoading || !!pathIssue} onClick={() => void compile()}>{busy ? "校验中…" : "校验并保存输入快照"}</button></footer>
  </div>;
}

function InputDetail({ entry, revision, preferredTargetId, onSaved }: { entry: InputVersion; revision: number; preferredTargetId?: string; onSaved: () => void }) {
  const tags = useRepositoryTags();
  const [detail, setDetail] = useState(entry);
  const [message, setMessage] = useState("");
  useEffect(() => {
    const controller = new AbortController();
    setMessage("");
    apiGet<InputVersion>(`/standard-inputs/${entry.id}`, controller.signal).then((row) => { if (!controller.signal.aborted) setDetail(row); }).catch(() => { if (!controller.signal.aborted) setMessage("历史编译记录加载失败"); });
    return () => controller.abort();
  }, [entry.id, revision]);
  const config = detail.files?.["standard_config.json"] ? JSON.parse(detail.files?.["standard_config.json"].raw) : {};
  return <div className="stack standard-detail input-detail">
    <header className="input-context"><div><strong>{detail.source_model}</strong><small>版本 · {tagLabel(tags, detail.revision)}</small></div>
    <ManagementDrawer title="补全启动参数与模型映射"><CompileForm entry={detail} preferredTargetId={preferredTargetId} onSaved={onSaved} /></ManagementDrawer></header>
    <section className="input-parameters"><div className="spread"><h3>{detail.benchmark}</h3><small>标准参数 · 只读</small></div><AdapterFields value={config} readonly /></section>
    <details><summary>来源与校验信息</summary><p>提交：{detail.revision}</p><p>内容 SHA-256：{detail.sha256}</p><p>平台映射：{detail.mapping?.dataset || "未提供映射"} / {detail.mapping?.variant || "—"}</p></details>
    {Object.entries(detail.files || {}).map(([name, file]) => <details key={name}><summary>{name}{name === "baseline.json" ? "（来源附件，未设为正式基线）" : ""}</summary><a href={`https://github.com/SJTUyh/AutoEval-Standard/blob/${detail.revision}/${file.path}`} target="_blank" rel="noreferrer">查看来源文件</a><small>SHA-256：{file.sha256}</small><pre className="snapshot">{file.raw}</pre></details>)}

    {message && <p role="alert">{message}</p>}
    <details><summary>历史编译快照（最近 20 条）</summary>{detail.compilations?.length ? detail.compilations.map((item) => <div key={item.sha256}><p>{item.template_version} · {item.input_ready ? "输入齐备" : "待补全"} · {item.model_id || "未映射模型"}</p><pre className="snapshot">{JSON.stringify(item, (key, value) => key === "approval_status" || key === "approved_by" ? undefined : value, 2)}</pre></div>) : <p>暂无编译记录。</p>}</details>
  </div>;
}

function PreviewRow({ entry }: { entry: InputVersion }) {
  const [expanded, setExpanded] = useState(false);
  return <>
    <tr>
      <td>{entry.source_model}</td>
      <td>{entry.benchmark}</td>
      <td>{entry.startup_missing ? "使用平台启动模板" : "包含启动配置"}</td>
      <td>{entry.changed_files?.join("、") || "无"}</td>
      <td>{entry.removed_files?.join("、") || "无"}</td>
      <td><button type="button" className="link" aria-expanded={expanded}
        onClick={() => setExpanded(!expanded)}>
        {expanded ? "收起详情" : "查看标准参数差异与原文"}
      </button></td>
    </tr>
    {expanded && <tr><td colSpan={6}>
      <pre className="snapshot">{JSON.stringify({
        field_changes: entry.field_changes, locked_fields: entry.locked_fields, files: entry.files,
      }, null, 2)}</pre>
    </td></tr>}
  </>;
}

function standardModelFilter(target: PlanningTarget | undefined, models: string[]) {
  if (!target) return "";
  const names = [target.model_key, target.model_name, target.remote_model].filter((name): name is string => Boolean(name));
  for (const name of names) {
    const canonical = displayModelName(name);
    for (const candidate of [canonical, canonical.split("/").pop()!, name]) {
      const match = models.find(model => model.toLowerCase() === candidate.toLowerCase());
      if (match) return match;
    }
  }
  return displayModelName(names[0] || "").split("/").pop() || "";
}

const selectedDatasets = ":selected";

export function StandardInputs({ target, datasets = [] }: { target?: PlanningTarget; datasets?: string[] }) {
  const tags = useRepositoryTags();
  const [rows, setRows] = useState<InputVersion[]>([]);
  const [revision, setRevision] = useState(0);
  const [versionFilter, setVersionFilter] = useState("latest");
  const [modelChoice, setModelChoice] = useState<string | null>(null);
  const [benchmarks] = useState(() => datasets.map(d => d === "GPQA" ? "GPQA_Diamond" : d));
  const [datasetFilter, setDatasetFilter] = useState(benchmarks.length > 1 ? selectedDatasets : benchmarks[0] || "");
  const [options, setOptions] = useState<{ latest_revision?: string; revisions: string[]; models: string[]; datasets: string[] }>({ revisions: [], models: [], datasets: [] });
  const consoleModel = standardModelFilter(target, options.models);
  const modelFilter = modelChoice ?? consoleModel;
  const modelOptions = [...new Set([...options.models, ...(modelFilter ? [modelFilter] : [])])];
  const datasetOptions = [...new Set([...options.datasets, ...benchmarks])];
  const latestRevision = options.latest_revision;
  const latestLabel = latestRevision && (tags.tags.find(tag => tag.revision === latestRevision)?.name || latestRevision.slice(0, 12));
  useEffect(() => {
    const controller = new AbortController();
    apiGet<typeof options>("/standard-inputs/filters", controller.signal).then(setOptions).catch(() => {});
    return () => controller.abort();
  }, [revision]);

  const [selection, setSelection] = useState<{ files: File[]; folder: boolean } | null>(null);
  const [commit, setCommit] = useState("");
  const sourceName = selection?.folder ? selection.files[0]?.webkitRelativePath.split("/")[0] : selection?.files[0]?.name;
  const [preview, setPreview] = useState<Preview | null>(null);
  const [ref, setRef] = useState("main");
  const [message, setMessage] = useState("");
  const [busy, setBusy] = useState(false);
  const [offset, setOffset] = useState(0);
  const [next, setNext] = useState<number | null>(null);

  useEffect(() => {
    const controller = new AbortController();
    const params = new URLSearchParams({ offset: String(offset), limit: "20", revision: versionFilter, source_model: modelFilter });
    const selected = datasetFilter === selectedDatasets ? benchmarks : [datasetFilter];
    selected.filter(Boolean).forEach(dataset => params.append("dataset", dataset));
    apiGetPage<InputVersion[]>(`/standard-inputs?${params}`, controller.signal).then((page) => { if (!controller.signal.aborted) { setRows(page.data); setNext(page.next_offset); } }).catch(() => { if (!controller.signal.aborted) setMessage("标准输入读取失败，请检查数据库迁移后刷新。"); });
    return () => controller.abort();
  }, [offset, revision, versionFilter, modelFilter, datasetFilter, benchmarks]);
  const perform = async (fn: () => Promise<void>) => { if (busy) return; setBusy(true); setMessage(""); try { await fn(); } catch (error) { setMessage(error instanceof Error ? error.message : "请求失败"); } finally { setBusy(false); } };
  const previewFiles = (files: File[], folder: boolean) => {
    if (!files.length) return;
    setSelection({ files, folder });
    setPreview(null);
    void perform(async () => {
      const file = files[0];
      if (!folder && /\.json$/i.test(file.name)) {
        if (file.size > 3_000_000) throw Error("输入包不能超过 3 MB");
        setPreview(await apiPost<Preview>("/standard-inputs/preview", JSON.parse(await file.text())));
        return;
      }
      if ((commit || folder) && !/^[0-9a-f]{40}$/.test(commit)) throw Error("请填写标准仓的 40 位 Git 提交号，再点击预览所选来源");
      if (!folder) {
        if (!/\.zip$/i.test(file.name)) throw Error("请选择 JSON 或 ZIP 文件");
        if (file.size > 8_000_000) throw Error("ZIP 不能超过 8 MB");
        const result = await apiPostZip<Preview>("/standard-inputs/archive-preview" + (commit ? "?revision=" + commit : ""), file);
        setPreview(result);
        return;
      }
      const raw: Record<string, string> = {};
      let total = 0;
      for (const item of files) {
        const parts = item.webkitRelativePath.split("/").slice(1);
        if (parts.length !== 3 || parts[0].startsWith(".") ||
          !["AutomationBench", "DeepSWE", "MMMU-Pro", "GPQA_Diamond"].includes(parts[1]) ||
          !["standard_config.json", "benchmark_config.json", "baseline.json"].includes(parts[2])) continue;
        const path = parts.join("/");
        if (path in raw) throw Error("重复路径：" + path);
        total += item.size;
        if (total > 2_000_000 || Object.keys(raw).length >= 300) throw Error("标准文件超过 300 个或总计超过 2 MB：" + path);
        try { raw[path] = new TextDecoder("utf-8", { fatal: true, ignoreBOM: true }).decode(await item.arrayBuffer()); }
        catch { throw Error("无法读取 UTF-8 文件：" + path); }
      }
      if (!Object.keys(raw).length) throw Error("未找到标准输入，请选择包含模型目录的仓库根目录");
      setPreview(await apiPost<Preview>("/standard-inputs/preview", { revision: commit, files: raw }));
    });
  };
  const needsCommit = selection && (selection.folder || /\.zip$/i.test(sourceName || ""));
  return <section className="configuration-management stack standard-library">
    <header className="library-heading"><h3>标准仓输入</h3><p>选择来源并预览差异，确认后登记为可追溯的输入版本。</p></header>
    <div className="library-sources">
      <section className="library-source">
        <h4><GitBranch aria-hidden="true" size={18} />远程同步</h4>
        <label>分支、Tag 或提交
          <span className="library-ref"><input aria-label="标准仓分支或提交" disabled={busy} value={ref} onChange={e => { setRef(e.target.value); setPreview(null); }} />
            <button disabled={busy || !ref.trim()} onClick={() => void perform(async () => { setSelection(null); setPreview(null); setPreview(await apiPost<Preview>("/standard-inputs/sync-preview", { ref })); })}>同步预览</button>
          </span>
        </label>
      </section>
      <section className="library-source">
        <div className="library-source-title"><h4><PackageOpen aria-hidden="true" size={18} />离线导入</h4>
          <a href="/autoeval-standard-inputs.example.json" download="autoeval-standard-inputs.example.json"><Download size={15} aria-hidden="true" />下载 JSON 模板</a>
        </div>
        <p>选择 JSON 输入包、标准仓 ZIP 或本地仓库根目录。</p>
        <div className="library-pickers">
          <label><Upload size={16} aria-hidden="true" />选择 JSON / ZIP<input aria-label="选择离线输入包" type="file" accept=".json,.zip" disabled={busy} onChange={e => { previewFiles(Array.from(e.target.files || []), false); e.target.value = ""; }} /></label>
          <label><FolderOpen size={16} aria-hidden="true" />选择仓库文件夹<input aria-label="选择仓库文件夹" type="file" ref={el => el?.setAttribute("webkitdirectory", "")} disabled={busy} onChange={e => { previewFiles(Array.from(e.target.files || []), true); e.target.value = ""; }} /></label>
        </div>
        {sourceName && <small>所选来源：{sourceName}</small>}
        {needsCommit && <label>离线仓库提交号<span className="library-ref"><input value={commit} disabled={busy} placeholder="40 位 Git 提交号" onChange={e => { setCommit(e.target.value.trim()); setPreview(null); setMessage(""); }} />
          <button disabled={busy} onClick={() => previewFiles(selection.files, selection.folder)}>预览所选来源</button></span></label>}
      </section>
    </div>
    {message && <p className="library-status" role="status">{message}</p>}
    {preview && <section className="standard-import-preview" aria-label="导入预览">
      <header>
        <h3>导入预览</h3>
        <p>模型 {new Set(preview.entries.map(row => row.source_model)).size} · 基准 {new Set(preview.entries.map(row => row.benchmark)).size} · 配置组 {preview.entries.length} · 文件 {Object.keys(preview.bundle.files).length}</p>
        <div className="preview-revision">
          <span>版本 Tag：{tagLabel(tags, preview.bundle.revision)}</span>
          <span>提交：<code>{preview.bundle.revision}</code></span>
        </div>
      </header>
      <div className="table-wrap" tabIndex={0} role="region" aria-label="导入预览明细">
        <table aria-label="待导入的标准输入">
          <thead><tr>
            {["来源模型", "数据集", "启动配置", "变更文件", "移除文件", "详情"].map(label =>
              <th key={label} scope="col">{label}</th>)}
          </tr></thead>
          <tbody>{preview.entries.map(entry =>
            <PreviewRow key={`${entry.source_model}/${entry.benchmark}`} entry={entry} />)}
            {!preview.entries.length && <tr><td colSpan={6}>暂无预览条目</td></tr>}
          </tbody>
        </table>
      </div>
      <footer><button type="button" disabled={busy} className="primary" onClick={() => void perform(async () => {
        await apiPost("/standard-inputs/import", { bundle: preview.bundle, expected_sha256: preview.sha256 });
        setPreview(null);
        setRevision(v => v + 1);
        setMessage("标准输入已登记。");
      })}>确认登记输入版本</button></footer>
    </section>}
    <div className="library-list-title"><h3>已登记版本</h3><button disabled={busy} onClick={() => setRevision(v => v + 1)}><RefreshCw size={15} aria-hidden="true" />刷新输入版本</button></div>
    <div className="library-filters" aria-label="标准输入筛选">
      <label>版本<select aria-label="筛选标准版本" value={versionFilter} onChange={e => { setVersionFilter(e.target.value); setOffset(0); }}><option value="latest">最新导入版本{latestLabel && ` · ${latestLabel}`}</option><option value="all">全部版本</option>{options.revisions.filter(r => tags.tags.some(tag => tag.revision === r)).map(r => <option key={r} value={r}>{tagLabel(tags, r)} · {r.slice(0, 12)}</option>)}</select></label>
      <label>模型<select aria-label="筛选标准模型" value={modelFilter} onChange={e => { setModelChoice(e.target.value); setOffset(0); }}><option value="">全部模型</option>{modelOptions.map(m => <option key={m} value={m}>{m}</option>)}</select></label>
      <label>数据集<select aria-label="筛选标准数据集" value={datasetFilter} onChange={e => { setDatasetFilter(e.target.value); setOffset(0); }}><option value="">全部数据集</option>{benchmarks.length > 1 && <option value={selectedDatasets}>已选数据集 · {benchmarks.join("、")}</option>}{datasetOptions.map(d => <option key={d} value={d}>{d}</option>)}</select></label>
    </div>
    <div className="table-wrap"><table><thead><tr><th>来源模型</th><th>基准 / 变体</th><th>版本 / 提交</th><th>状态</th><th>操作</th></tr></thead><tbody>{rows.map((row) => <tr key={row.id}><td>{row.source_model}</td><td>{row.benchmark}<small>平台内部映射：{row.mapping?.dataset || "未提供映射"} / {row.mapping?.variant || "—"}</small></td><td title={row.revision}>{tagLabel(tags, row.revision)}<small>{row.revision.slice(0, 12)}</small></td><td>{row.standard_config_status === "complete" ? "标准配置齐备" : row.startup_missing ? "使用平台启动模板" : "待核对标准配置"}<small>服务：{row.service_status === "bound" ? "已绑定" : "未绑定"}</small><small>{row.latest_compilation ? row.latest_compilation.input_ready ? "最近快照：输入齐备" : "最近快照：待补全" : "尚未保存快照"}</small></td><td><ManagementDrawer title="查看输入详情"><InputDetail entry={row} revision={revision} preferredTargetId={row.source_model === consoleModel ? target?.id : undefined} onSaved={() => setRevision(v => v + 1)} /></ManagementDrawer></td></tr>)}</tbody></table></div>{!rows.length && <div className="library-empty"><Archive size={24} aria-hidden="true" /><span>暂无标准仓输入版本</span></div>}<OffsetPagination label="标准输入" offset={offset} nextOffset={next} onChange={setOffset} disabled={busy} />
  </section>;
}
