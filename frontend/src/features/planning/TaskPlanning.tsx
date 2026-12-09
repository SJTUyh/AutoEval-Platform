import "./ConfigList.css";
import { duration, ElapsedTime, PlanEstimate, type Report } from "./PlanEstimate";
import { TableWrap } from "../../shared/ui/TableWrap";
import { PlanningSelect } from "./PlanningSelect";
import { ServiceBindings } from "../resources/ServiceBindings";
import { groupSshHosts } from "./sshHosts";
import { PreflightNodes, type PreflightEvidence, type PreflightProgress } from "./PreflightNodes";
import { ResourceMultiSelect } from "./ResourceMultiSelect";
import { serviceLabel } from "../resources/serviceKind";
import { ModelServices } from "../resources/ModelServices";
import { ProbeProgress } from "../evaluation/ProbeProgress";
import { Clock3, LoaderCircle } from "lucide-react";
import { useEffect, useMemo, useRef, useState } from "react";
import { ApiError, apiGet, apiGetPage, apiPost } from "../../shared/api";
import type { Resource, Target } from "../evaluation/types";
import type { components } from "../../shared/types/api";
import { useOptions } from "../evaluation/hooks";
import { usePlanningJobStatus } from "./usePlanningJobStatus";
import { PreflightStatus, type PreflightStatusFields } from "./PreflightStatus";
import { ManagementDrawer } from "../../shared/ui/ManagementDrawer";
import { StandardInputs, missingLabel, useRepositoryTags } from "../catalog/StandardInputs";
import { ExecutionBindings } from "../catalog/ExecutionBindings";
import { DatasetManifests } from "../catalog/DatasetManifests";

type Options = {
  compilations: { standard_revision?: string | null; standard_version_name?: string | null; tool_revisions?: string[]; display_name?: string | null; adaptor_revision?: string; runtime_config?: Record<string, unknown>; id: string; label?: string; sha256: string; target_id: string; dataset: string; input_ready: boolean; config: { subcommand: string; params: Record<string, unknown> } }[];
  manifests: { id: string; dataset: string; scope: string; sample_count: number; sha256?: string }[];
  curves: { id: string; target_id: string; resource_id: string; resource_kind: string; measured_at: string }[];
};
type StandardConfig = {
  input_id: string; revision: string; version_name: string; source_model: string;
  benchmark: string; dataset: string | null; has_standard_config: boolean; created_at: string;
};
type BlockingDetail = { code?: string; title?: string; detail?: string; action?: string };
type DatasetEnvironmentPreview = components["schemas"]["DatasetEnvironmentPreview"];
type DatasetCheck = { online_badcase_supported?: boolean; execution_mode?: string; image_id?: string; readonly_mounts?: (string | { source: string; target: string })[]; preflight_evidence?: PreflightEvidence; task_id: string; assigned_resource_id?: string; dataset: string; data_path: string | null; tool_revision: string | null; expected_tool_revision: string; blocking_reasons: string[]; warnings?: string[]; blocking_details?: BlockingDetail[] };
const preflightReasons: Record<string, string> = {
  dataset_mount_content_mismatch: "AISBench 配置所需的数据文件缺失、为空或位于登记挂载以外",
  dataset_resource_mismatch: "执行配置未绑定所选节点",
  dataset_mount_missing: "所选节点尚未登记此数据集的挂载",
  dataset_execution_config_mismatch: "数据目录、源码目录或工具版本与节点登记不匹配",
  shared_image_unavailable: "节点缺少固定版本的执行镜像",
  output_root_missing: "测评机缺少 /data/autoeval/outputs 目录",
  output_directory_ownership_conflict: "测评机输出目录归属或权限与作业不匹配",
  output_directory_unavailable: "测评机输出目录缺失、不可写或归属不符",
  output_mount_mismatch: "容器输出挂载与作业目录不匹配",
  output_directory_not_writable: "执行账号无法读写测评机输出目录",
  dataset_mount_unavailable: "节点无法访问已登记的宿主机数据目录",
  harbor_revision_mismatch: "镜像内 Harbor 版本与登记不一致",
  dataset_not_validated: "该资源尚未完成此数据集的小样本验收",
  dataset_path_unavailable: "执行容器无法访问数据目录",
  dataset_path_missing: "配置缺少数据目录",
  harbor_network_unavailable: "Harbor 网络容量不可用",
  harbor_private_daemon_unavailable: "Harbor 私有 Docker 无法启动",
  harbor_private_daemon_image_import_failed: "Harbor 私有 Docker 无法导入试运行镜像",
  ssh_execution_template_changed: "SSH 执行模板已变更，请重新检查环境",
  tool_identity_mismatch: "AISBench 版本或评分文件校验不匹配",
  tool_environment_preflight_failed: "测评工具无法加载所选清单",
  no_supported_datasets: "至少一个执行资源没有通过检查的数据集",
};
const describePreflight = (reasons: string[]) =>
  reasons.map(reason => preflightReasons[reason] ?? reason).join("；");
type Job = PreflightStatusFields & { result?: { preflight_valid_until?: string; preflight_progress?: PreflightProgress; progress?: { stage: string; current_concurrency?: number | null; completed_levels: number; total_levels: number; observed_at?: string } | null; report?: Report; throughput_profile_id?: string; reason?: string; dispatch_blocked?: boolean; remote_check?: { state: string; checked_at: string }; execution_ready?: boolean; supported_datasets?: string[]; blocking_reasons?: string[]; dataset_checks?: DatasetCheck[]; tool_versions?: Record<string, { expected: string; actual: string | null }> } };
function DatasetSelect({ label, value, disabled, placeholder, options, onChange }: {
  label: string;
  value: string;
  disabled: boolean;
  placeholder: string;
  options: { id: string; label: string }[];
  onChange: (value: string) => void;
}) {
  const selected = options.find(option => option.id === value)?.label ?? placeholder;
  return <select aria-label={label} value={value} disabled={disabled}
    onChange={event => onChange(event.target.value)}>
    <button type="button">{selected}</button>
    <option value="">{placeholder}</option>
    {options.map(option => <option key={option.id} value={option.id}>{option.label}</option>)}
  </select>;
}

const datasets = ["GPQA", "MMMU-Pro", "DeepSWE", "AutomationBench"];
function StrategyChoice({ label, parallel, disabled = false, onChange }: { label: string; parallel: boolean; disabled?: boolean; onChange: (parallel: boolean) => void }) {
  return <div className="strategy-choices" role="group" aria-label={label}>
    <button type="button" aria-pressed={!parallel} onClick={() => onChange(false)}>串行执行</button>
    <button type="button" aria-pressed={parallel} disabled={disabled} onClick={() => onChange(true)}>并行执行</button>
  </div>;
}

type ListedConfig = Options["compilations"][number] & { name: string };

function ConfigActions({ config: c, model, manifests, refresh }: {
  config: ListedConfig; model: string; manifests: Options["manifests"]; refresh: () => Promise<void>;
}) {
  const agent = c.config.subcommand === "harbor_agent";
  const values = { ...c.config.params, ...c.runtime_config };
  const defaults = () => ({
    name: `${c.name} · 副本`, execution: String(values.execution || "local"),
    tool_root: String(values.ais_bench_root || ""), directory: String((agent ? values.path : values.datasets_dir) || ""),
    concurrency: String(values[agent ? "n_concurrent_trials" : "batch_size"] ?? 1),
  });
  const [draft, setDraft] = useState(defaults);
  const [open, setOpen] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const set = (key: keyof typeof draft, value: string) => setDraft(old => ({ ...old, [key]: value }));
  const bindings = c.runtime_config?.manifest_ids;
  const available = manifests.filter(m => m.dataset === c.dataset && (!Array.isArray(bindings) || bindings.includes(m.id)));
  return <>
    <ManagementDrawer title="查看详情"><dl className="stack">
      {Object.entries({配置名称: c.name, 数据集: c.dataset, 模型服务: model,
        执行环境: values.execution === "docker" ? "Docker" : values.execution === "local" ? "执行服务器本机" : "未记录",
        "AISBench 源码目录": values.ais_bench_root, [agent ? "任务目录" : "数据集目录"]: agent ? values.path : values.datasets_dir,
        默认并发: values[agent ? "n_concurrent_trials" : "batch_size"] ?? 1,
        工具版本: c.tool_revisions?.join("、"), 适配器版本: c.adaptor_revision, 配置指纹: c.sha256,
        [Array.isArray(bindings) ? "绑定样本清单" : "可选样本清单"]: available.map(m => `${m.scope === "full" ? "全量" : "Lite"} · ${m.sample_count} 个样本 · ${m.id.slice(0, 8)}`).join("、") || "暂无",
      }).map(([label, value]) => <div key={label}><dt>{label}</dt><dd style={{overflowWrap:"anywhere"}}>{String(value ?? "未记录")}</dd></div>)}
    </dl></ManagementDrawer>
    <ManagementDrawer title="复制并修改" open={open} onOpenChange={next => {
      if (!busy) { setDraft(defaults()); setError(""); setOpen(next); }
    }}>
      <form className="stack" onSubmit={async e => {
        e.preventDefault(); if (busy) return;
        setBusy(true); setError("");
        try {
          await apiPost(`/planning/compilations/${c.id}/copy`, {...draft, name: draft.name.trim(), concurrency: Number(draft.concurrency)});
          await refresh(); setOpen(false);
        } catch (err) { setError(err instanceof Error ? err.message : "保存失败"); }
        finally { setBusy(false); }
      }}>
        <label>新配置名称<input required maxLength={128} value={draft.name} onChange={e => set("name", e.target.value)} /></label>
        <label>执行环境<select value={draft.execution} onChange={e => set("execution", e.target.value)}><option value="local">执行服务器本机</option><option value="docker">Docker</option></select></label>
        <label>AISBench 源码目录<input required value={draft.tool_root} onChange={e => set("tool_root", e.target.value)} /></label>
        <label>{agent ? "任务目录" : "数据集目录"}<input required={!agent} value={draft.directory} onChange={e => set("directory", e.target.value)} /></label>
        <label>默认并发<input required type="number" min={1} max={256} value={draft.concurrency} onChange={e => set("concurrency", e.target.value)} /></label>
        {error && <p role="alert">{error}</p>}
        <button className="primary" disabled={busy || !draft.name.trim()}>保存为新配置</button>
      </form>
    </ManagementDrawer>
  </>;
}

function ConfigNameEditor({ id, current, onSaved }: { id: string; current: string; onSaved: (name: string) => void }) {
  const [open, setOpen] = useState(false);
  const [name, setName] = useState(current);
  const [error, setError] = useState("");
  const [saving, setSaving] = useState(false);
  return <ManagementDrawer title="重命名" open={open} onOpenChange={next => {
    if (saving) return;
    setOpen(next); setName(current); setError("");
  }}>
    <form className="stack" onSubmit={async event => {
      event.preventDefault();
      if (saving || !name.trim()) return;
      setSaving(true);
      try {
        const result = await apiPost<{display_name: string}>(`/planning/compilations/${id}/rename`, {name: name.trim()});
        onSaved(result.display_name); setOpen(false);
      } catch { setError("保存失败，请重试"); }
      finally { setSaving(false); }
    }}>
      <label>执行配置名称<input autoFocus required maxLength={128} value={name} onChange={e => setName(e.target.value)} /></label>
      {error && <p role="alert">{error}</p>}
      <button className="primary" disabled={saving || !name.trim()}>保存名称</button>
    </form>
  </ManagementDrawer>;
}

export function TaskPlanning({ poolRevision, onManagePool, initialTarget = "" }: { initialTarget?: string; poolRevision: number; onManagePool: (add?: boolean) => void }) {
  const targets = useOptions<Target>("/target-bindings");
  const ssh = useOptions<Resource>("/ssh-resources?nodes=true");
  const retryResources = useRef(ssh.retry);
  useEffect(() => { if (poolRevision) retryResources.current(); }, [poolRevision]);
  const [target, setTarget] = useState(initialTarget);
  const [managingServices, setManagingServices] = useState(false);
  function useService(id: string) {
    setTarget(id);
    setSelection({});
    setAddingService(false);
    setManagingServices(false);
    targets.retry();
  }
  const [addingService, setAddingService] = useState(false);
  const resourceKind = "customer_ssh";
  const [resource, setResource] = useState("");
  const manualNodeSelection = useRef(false);
  const [resourceIds, setResourceIds] = useState<string[]>([]);
  const [loadedOptions, setOptions] = useState<Options>({ compilations: [], manifests: [], curves: [] });
  const options = useMemo(() => {
    const aliases = new Map(ssh.rows.flatMap(row => (row.legacy_ids || []).map(id => [id, row.id] as const)));
    if (!aliases.size) return loadedOptions;
    return { ...loadedOptions, compilations: loadedOptions.compilations.map(config => {
      const ids = config.runtime_config?.resource_ids;
      if (!Array.isArray(ids)) return config;
      return { ...config, runtime_config: { ...config.runtime_config,
        resource_ids: [...new Set(ids.map(id => aliases.get(id) || id))] } };
    }) };
  }, [loadedOptions, ssh.rows]);
  const [selection, setSelection] = useState<Record<string, { standard: string; compilation: string; manifest: string }>>({});
  const [standardCatalog, setStandardCatalog] = useState<{ target: string; rows: StandardConfig[] }>({ target: "", rows: [] });
  // Pair the catalog with its target so a stale list cannot leak across target switches.
  const standardConfigs = standardCatalog.target === target ? standardCatalog.rows : [];
  const [standardError, setStandardError] = useState("");
  const standardGeneration = useRef(0);
  // Backend already sorts by creation time; keep a local sort so "latest" stays stable offline.
  const latestStandard = (dataset: string) => standardConfigs
    .filter(config => config.dataset === dataset)
    .sort((a, b) => (b.created_at || "").localeCompare(a.created_at || ""))[0];
  useEffect(() => {
    setSelection({});
    setStandardCatalog({ target, rows: [] });
    setStandardError("");
    const generation = ++standardGeneration.current;
    if (!target) return;
    void apiGet<StandardConfig[]>(`/planning/standard-configs?target_id=${encodeURIComponent(target)}`)
      .then(rows => { if (generation === standardGeneration.current) setStandardCatalog({ target, rows: Array.isArray(rows) ? rows : [] }); })
      .catch(error => {
        if (generation !== standardGeneration.current) return;
        setStandardCatalog({ target, rows: [] });
        setStandardError(error instanceof Error ? error.message : "标准配置目录加载失败，请重试。");
      });
    return () => { standardGeneration.current += 1; };
  }, [target]);
  const [enabled, setEnabled] = useState<string[]>([]);
  const [curve, setCurve] = useState("");
  const [onlineBadcase, setOnlineBadcase] = useState(false);
  const [requestedParallel, setParallel] = useState(2);
  const [job, setJob] = useState<Job | null>(null);
  const [adviceJob, setAdviceJob] = useState<Job | null>(null);
  const [probeLookup, setProbeLookup] = useState(false);
  const [probeLookupFailed, setProbeLookupFailed] = useState(false);
  const [probe, setProbe] = useState<Job | null>(null);
  const checkDetails = useRef<HTMLDetailsElement>(null);
  const firstBlocker = useRef<HTMLDetailsElement>(null);
  const [preflight, setPreflight] = useState<Job | null>(null);
  const [checkError, setCheckError] = useState("");
  const [checkRequest, setCheckRequest] = useState(0);
  const [checkExpired, setCheckExpired] = useState(false);
  const [concurrency, setConcurrency] = useState<Record<string, number>>({});
  const [staleEstimate, setStaleEstimate] = useState(false);
  const [busy, setBusy] = useState(false);
  const [message, setMessage] = useState("");
  const [probeReview, setProbeReview] = useState(false);
  const [closeReason, setCloseReason] = useState("");
  const [closeAcknowledged, setCloseAcknowledged] = useState(false);
  const probeDialog = useRef<HTMLDialogElement>(null);
  const [curveText, setCurveText] = useState("");
  const [levels, setLevels] = useState("1,2,4,8");
  const [promptTokens, setPromptTokens] = useState(512);
  const [maxTokens, setMaxTokens] = useState(512);
  const generation = useRef(0);
  const [estimating, setEstimating] = useState(false);
  const probeIntent = useRef<{ body: string; key: string } | null>(null);
  const pending = useRef<{ body: string; key: string } | null>(null);
  const resources = ssh;
  const hosts = groupSshHosts(resources.rows);
  const hostNames = new Map(hosts.flatMap(host => host.resources.map(row => [row.id, host.label] as const)));
  const selectedHostCount = hosts.filter(host => host.resources.some(row => resourceIds.includes(row.id))).length;
  const readGeneration = useRef(0);
  const refresh = async () => {
    const generation = ++readGeneration.current;
    const collected: Options = { compilations: [], manifests: [], curves: [] };
    let offset: number | null = 0;
    while (offset != null) {
      const page: { data: Options; next_offset: number | null } = await apiGetPage<Options>(`/planning/options?offset=${offset}&limit=100`);
      collected.compilations.push(...page.data.compilations);
      collected.manifests.push(...page.data.manifests);
      collected.curves.push(...page.data.curves);
      if (page.next_offset != null && page.next_offset <= offset) throw new Error("测评选项分页异常");
      offset = page.next_offset;
    }
    const stable = (value: unknown): string => {
      if (Array.isArray(value)) return `[${value.map(stable).join(",")}]`;
      if (value && typeof value === "object") return `{${Object.entries(value).sort(([a], [b]) => a.localeCompare(b)).map(([k, v]) => `${JSON.stringify(k)}:${stable(v)}`).join(",")}}`;
      return JSON.stringify(value);
    };
    const seen = new Set<string>();
    collected.compilations = collected.compilations.filter(c => {
      const params = Object.fromEntries(Object.entries(c.config.params).filter(([key]) => !["work_dir", "container_name"].includes(key)));
      const key = stable({ named: c.display_name || c.standard_revision ? c.id : undefined, target: c.target_id, dataset: c.dataset, subcommand: c.config.subcommand, adaptor: c.adaptor_revision, runtime: c.runtime_config, params });
      if (seen.has(key)) return false;
      seen.add(key); return true;
    });
    const manifests = new Set<string>();
    collected.manifests = collected.manifests.filter(m => {
      const key = stable({ dataset: m.dataset, scope: m.scope, hash: m.sha256 || m.id });
      if (manifests.has(key)) return false;
      manifests.add(key); return true;
    });
    if (generation === readGeneration.current) setOptions(collected);
  };
  useEffect(() => { void refresh().catch(() => setMessage("测评选项加载失败，请重试。")); }, []);
  const maxParallel = Math.max(1, Math.min(enabled.length, 4));
  const parallel = Math.min(requestedParallel, maxParallel);
  const allParallel = parallel > 1 && parallel === enabled.length;
  const accuracyDatasets: string[] = enabled.filter(d => d === "GPQA" || d === "MMMU-Pro");
  const badcaseAvailable = accuracyDatasets.length > 0 && preflight?.state === "completed"
    && preflight.result?.execution_ready === true && accuracyDatasets.every(dataset =>
      preflight.result?.dataset_checks?.some(check => check.dataset === dataset && check.online_badcase_supported === true));
  const payload = { target_id: target, resource_id: resource, resource_kind: resourceKind,
    resource_ids: resourceIds,
    throughput_profile_id: curve || null, dataset_concurrency: parallel, recommend: false,
    tasks: enabled.filter(d => datasets.includes(d) && selection[d]?.compilation && selection[d]?.manifest).map(d => ({
      task_id: d.replaceAll("-", "_"), dataset: d, concurrency: concurrency[d] ?? null, compilation_id: selection[d].compilation, manifest_id: selection[d].manifest,
      // The switch is per task: only precision datasets may carry it.
      online_badcase: onlineBadcase && badcaseAvailable && accuracyDatasets.includes(d),
    })) };
  const fingerprint = JSON.stringify(payload);
  const requestedCheck = useRef("");
  const preflightFingerprint = JSON.stringify({
    target_id: target, resource_id: resource, resource_kind: resourceKind, resource_ids: resourceIds,
    tasks: payload.tasks.map(({ task_id, dataset, compilation_id, manifest_id }) => ({
      task_id, dataset, compilation_id, manifest_id,
    })).sort((a, b) => a.task_id.localeCompare(b.task_id)),
  });
  useEffect(() => { setOnlineBadcase(false); }, [preflightFingerprint]);
  useEffect(() => {
    if (preflight?.state === "completed" && !badcaseAvailable) setOnlineBadcase(false);
  }, [preflight?.state, badcaseAvailable]);
  useEffect(() => {
    generation.current++; if (job) setStaleEstimate(true); setJob(null); setAdviceJob(null);
  }, [fingerprint]);
  useEffect(() => { setProbeReview(false); setCurve(""); }, [target, resource, resourceKind]);
  const validUntil = preflight?.result?.preflight_valid_until;
  useEffect(() => {
    if (!validUntil) return;
    const timer = setTimeout(() => {
      setCheckExpired(true);
      setPreflight(null);
    }, Math.max(0, Date.parse(validUntil) - Date.now()));
    return () => clearTimeout(timer);
  }, [validUntil]);
  useEffect(() => {
    setSelection(current => {
      const next = { ...current }; let changed = false;
      for (const [dataset, selected] of Object.entries(current)) {
        const config = options.compilations.find(c => c.id === selected.compilation);
        const ids = config?.runtime_config?.resource_ids;
        if (Array.isArray(ids) && !resourceIds.some(id => ids.includes(id))) { next[dataset] = { ...selected, compilation: "", manifest: "" }; changed = true; }
      }
      return changed ? next : current;
    });
  }, [resource, resourceIds, options.compilations]);
  const jobRead = usePlanningJobStatus(job, setJob);
  const adviceRead = usePlanningJobStatus(adviceJob, setAdviceJob);
  const preflightRead = usePlanningJobStatus(preflight, setPreflight);
  const probeRead = usePlanningJobStatus(probe, row => {
    setProbe(row);
    if (row.result?.throughput_profile_id) {
      void refresh().catch(() => setMessage("吞吐曲线刷新失败，请重试。"));
      setCurve(row.result.throughput_profile_id);
    }
  }, true);
  useEffect(() => {
    if (!target || !resource) return;
    let stopped = false;
    setProbe(null); setProbeLookup(true); setProbeLookupFailed(false);
    void apiGet<Job | null>(`/planning/active-probe?target_id=${encodeURIComponent(target)}&resource_id=${encodeURIComponent(resource)}&resource_kind=${resourceKind}`).then(row => { if (!stopped) setProbe(row); })
      .catch(() => { if (!stopped) { setProbeLookupFailed(true); setMessage("原探测状态查询失败，暂不能启动新探测，请刷新查证。"); } })
      .finally(() => { if (!stopped) setProbeLookup(false); });
    return () => { stopped = true; };
  }, [target, resource, resourceKind]);
  useEffect(() => { const dialog = probeDialog.current; if (probeReview && dialog && !dialog.open) dialog.showModal(); if (!probeReview && dialog?.open) dialog.close(); }, [probeReview]);
  const action = async (operation: () => Promise<void>) => {
    setBusy(true); setMessage("");
    try { await operation(); } catch (error) { setMessage(error instanceof Error ? error.message : "操作失败"); }
    finally { setBusy(false); }
  };
  const probeLevels = levels.split(",").map(Number);
  const validLevels = probeLevels.length > 0 && probeLevels.every((n, i) => Number.isInteger(n) && n >= 1 && n <= 64 && (i === 0 || n > probeLevels[i - 1]));
  const requestBudget = 2 * probeLevels.reduce((sum, n) => sum + Math.max(2, n), 0);
  const incomplete = enabled.some(d => !selection[d]?.compilation || !selection[d]?.manifest);
  const ready = !!target && !!resource && payload.tasks.length > 0 && !incomplete;
  const report = job?.state === "completed" ? job.result?.report : undefined;
  const advice = adviceJob?.state === "completed" ? adviceJob.result?.report : undefined;
  const adviceQueued = adviceJob?.state === "pending";
  const adviceRunning = adviceJob?.state === "running";
  const adviceActive = adviceQueued || adviceRunning;
  const adviceNotice = adviceJob && !adviceActive && !advice
    ? ({
        failed: "优化建议生成失败",
        cancelled: "优化建议已取消",
        completed: "未返回可用的优化建议",
      } as Record<string, string>)[adviceJob.state] ?? "优化建议状态待确认"
    : null;
  const probeBlocked = !!probe && ["pending", "running", "unresolved"].includes(probe.state);
  const unifiedSelection = resources.rows.some(row => row.shared_image && resourceIds.includes(row.id));
  const [preview, setPreview] = useState<DatasetEnvironmentPreview[]>([]);
  const [previewError, setPreviewError] = useState("");
  useEffect(() => {
    setPreview([]); setPreviewError("");
    if (!ready || !unifiedSelection) return;
    let active = true;
    const timer = setTimeout(() => {
      apiPost<DatasetEnvironmentPreview[]>("/planning/resources/preview", JSON.parse(preflightFingerprint))
        .then(rows => { if (active) setPreview(rows); })
        .catch(error => { if (active) setPreviewError(error instanceof Error ? error.message : "节点匹配失败"); });
    }, 250);
    return () => { active = false; clearTimeout(timer); };
  }, [ready, unifiedSelection, preflightFingerprint]);
  const checking = !!preflight && ["pending", "running"].includes(preflight.state);
  const preflightLabel = !preflight ? (checkError ? "请求失败" : checkExpired ? "已过期" : "未检查") : ({ pending: "排队中", running: "检查中", completed: preflight.result?.execution_ready ? "检查通过" : "存在阻塞", failed: "检查失败", cancelled: "已取消" } as Record<string, string>)[preflight.state] || "状态待确认";
  const preflightTone = checking ? "checking" : preflight?.result?.execution_ready ? "passed" : "blocked";
  const autoFillDataset = (dataset: string, active: boolean) => {
    setEnabled(rows => active ? [...new Set([...rows, dataset])] : rows.filter(row => row !== dataset));
    if (!active) { setSelection(rows => ({ ...rows, [dataset]: { standard: "", compilation: "", manifest: "" } })); return; }
    // Selecting a dataset only seeds the newest standard revision; compilation stays explicit.
    const full = options.manifests.filter(m => m.dataset === dataset && m.scope === "full");
    setSelection(rows => ({ ...rows, [dataset]: {
      standard: latestStandard(dataset)?.input_id || "",
      compilation: "",
      manifest: full[0]?.id || "",
    } }));
  };
  const [configuring, setConfiguring] = useState(false);
  const [configFeedback, setConfigFeedback] = useState<Record<string, string>>({});
  const [configError, setConfigError] = useState("");
  const configGeneration = useRef(0);
  const autoCompiled = useRef(new Set<string>());
  const configContext = JSON.stringify([target, enabled, manualNodeSelection.current ? resourceIds : []]);
  useEffect(() => {
    setConfiguring(false); setConfigFeedback({}); setConfigError("");
    return () => { configGeneration.current += 1; };
  }, [configContext]);
  const compileSelection = async (datasetsToConfigure: string[], inputIds?: Record<string, string>) => {
    if (!target || !datasetsToConfigure.length) return;
    const generation = ++configGeneration.current;
    for (const dataset of datasetsToConfigure) {
      const standard = inputIds?.[dataset] ?? latestStandard(dataset)?.input_id ?? "";
      if (standard) autoCompiled.current.add(`${target}|${resource}|${dataset}|${standard}`);
    }
    setConfiguring(true); setConfigError(""); setConfigFeedback({});
    try {
      const body: { target_id: string; datasets: string[]; resource_ids: string[]; input_ids?: Record<string, string> } = {
        target_id: target, datasets: datasetsToConfigure, resource_ids: resource ? [resource] : resourceIds,
      };
      // One-click deliberately omits input_ids/revision so the backend picks the newest standard.
      if (inputIds) body.input_ids = inputIds;
      const rows = await apiPost<components["schemas"]["ConfiguredDataset"][]>("/planning/batch-configure", body);
      if (generation !== configGeneration.current) return;
      await refresh();
      if (generation !== configGeneration.current) return;
      setSelection(current => {
        const next = { ...current };
        for (const row of rows) {
          const previous = current[row.dataset] ?? { standard: "", compilation: "", manifest: "" };
          next[row.dataset] = {
            standard: inputIds?.[row.dataset] ?? latestStandard(row.dataset)?.input_id ?? "",
            compilation: row.compilation_id || previous.compilation,
            manifest: previous.manifest,
          };
        }
        return next;
      });
      setConfigFeedback(Object.fromEntries(rows.map(row => [row.dataset,
        row.compilation_id ? `已选用 ${row.display_name}` : (row.blocking_reasons || []).map(missingLabel).join("、")])));
    } catch (error) {
      if (generation === configGeneration.current) setConfigError(error instanceof Error ? error.message : "配置失败，请重试。");
    } finally {
      if (generation === configGeneration.current) setConfiguring(false);
    }
  };
  const configureDatasets = () => compileSelection(enabled);
  useEffect(() => {
    if (!target || !resource || configuring) return;
    const pending = enabled.filter(dataset => {
      const standard = selection[dataset]?.standard;
      if (!standard) return false;
      const compilation = options.compilations.find(c => c.id === selection[dataset]?.compilation);
      const bound = compilation?.runtime_config?.resource_ids;
      const needsCompile = !compilation || compilation.runtime_config?.execution !== "docker" || !Array.isArray(bound) || !bound.includes(resource);
      return needsCompile && !autoCompiled.current.has(`${target}|${resource}|${dataset}|${standard}`);
    });
    if (!pending.length) return;
    for (const dataset of pending) {
      autoCompiled.current.add(`${target}|${resource}|${dataset}|${selection[dataset].standard}`);
    }
    void compileSelection(pending, Object.fromEntries(pending.map(dataset => [dataset, selection[dataset].standard])));
  }, [target, resource, enabled, selection, options.compilations, configuring]);
  const allDatasetsEnabled = datasets.every(dataset => enabled.includes(dataset));
  const toggleAllDatasets = () => {
    for (const dataset of datasets) {
      if (enabled.includes(dataset) === allDatasetsEnabled) {
        autoFillDataset(dataset, !allDatasetsEnabled);
      }
    }
  };
  const selectAllButton = <button type="button" className="link dataset-select-all" onClick={toggleAllDatasets}>
    {allDatasetsEnabled ? "取消全选" : "全选"}
  </button>;
  useEffect(() => {
    if (!target || !enabled.length) return;
    let changed = false;
    const next = { ...selection };
    const boundIds = new Set(resourceIds);
    for (const dataset of enabled) {
      // A chosen standard version owns this row. Compilation is generated automatically once
      // target, dataset and server are known; this effect only reuses an existing compatible snapshot.
      if (selection[dataset]?.standard) continue;
      const standard = latestStandard(dataset)?.input_id || "";
      const candidates = options.compilations.filter(c => c.target_id === target && c.input_ready && c.dataset === dataset && c.runtime_config?.execution === "docker" && (!Array.isArray(c.runtime_config?.resource_ids) || (c.runtime_config.resource_ids as string[]).some(id => resources.rows.some(r => r.id === id))));
      const current = candidates.find(c => c.id === selection[dataset]?.compilation);
      const chosen = current ?? candidates[0];
      if (!chosen) {
        if (!selection[dataset] || selection[dataset].standard !== standard) {
          next[dataset] = { standard, compilation: selection[dataset]?.compilation || "", manifest: selection[dataset]?.manifest || "" };
          changed = true;
        }
        continue;
      }
      const allowed = chosen.runtime_config?.manifest_ids;
      const manifests = options.manifests.filter(m => m.dataset === dataset && (!Array.isArray(allowed) || allowed.includes(m.id)));
      const full = manifests.filter(m => m.scope === "full");
      const manifest = manifests.some(m => m.id === selection[dataset]?.manifest) ? selection[dataset].manifest : full[0]?.id || "";
      if (selection[dataset]?.compilation !== chosen.id || selection[dataset]?.manifest !== manifest || selection[dataset]?.standard !== standard) { next[dataset] = { standard, compilation: chosen.id, manifest }; changed = true; }
      const ids = chosen.runtime_config?.resource_ids;
      if (!manualNodeSelection.current && Array.isArray(ids)) for (const id of ids) if (typeof id === "string" && resources.rows.some(r => r.id === id)) boundIds.add(id);
    }
    if (changed) setSelection(next);
    const ids = [...boundIds];
    if (ids.length !== resourceIds.length) setResourceIds(ids);
    if (!manualNodeSelection.current && !ids.length && resources.rows.length === 1) {
      setResourceIds([resources.rows[0].id]);
      setResource(resources.rows[0].id);
    } else if (!resource && ids.length) {
      setResource(ids[0]);
    }
  }, [target, enabled, options, resources.rows, selection, resourceIds, resource, standardConfigs]);
  const result = preflight?.result;
  const checks = result?.dataset_checks ?? [];
  const failedCheck = checks.find(check => check.blocking_reasons.length || !!check.blocking_details?.length);
  const passedCount = checks.filter(check => !check.blocking_reasons.length).length;
  const terminal = !!preflight && !checking;
  const blocked = terminal && !result?.execution_ready;
  const overallReasons = (result?.blocking_reasons ?? []).filter(reason =>
    !checks.some(check => check.blocking_reasons.includes(reason)));
  const failureReason = failedCheck ? `${failedCheck.dataset} · ${describePreflight(failedCheck.blocking_reasons)}`
    : describePreflight(overallReasons) || result?.reason || (preflight?.state === "cancelled"
      ? "环境检查已取消，请重新检查。" : "请检查节点连接和后台任务状态后重新检查。");
  const configMessage = Object.values(configFeedback).filter(Boolean).join("；");
  const missingInput = !target ? "请选择模型服务" : !enabled.length ? "请启用至少一个数据集"
    : !resource ? "请选择 SSH 节点"
    : incomplete ? (configMessage || `请补全 ${enabled.filter(d => !selection[d]?.compilation || !selection[d]?.manifest).join("、")} 的配置或样本范围`)
    : "";
  const blocker = missingInput || checkError || (checkExpired ? "环境检查已过期，请重新检查。" : blocked ? failureReason : "");
  function revealBlocker() {
    const details = checkDetails.current;
    if (!details) return;
    details.open = true;
    const target = firstBlocker.current ?? details;
    target.open = true;
    target.querySelector("summary")?.focus();
    target.scrollIntoView({ block: "center" });
  }
  useEffect(() => {
    if (!curve || !ready || !preflight?.result?.execution_ready) return;
    let stopped = false;
    const timer = setTimeout(() => {
      const revision = generation.current;
      setEstimating(true);
      void apiPost<Job>("/planning/plans", { ...payload, recommend: false }).then(next => {
        if (!stopped && revision === generation.current) { setStaleEstimate(false); setJob(next); }
      }).catch(error => { if (!stopped) setMessage(`自动估算失败：${error instanceof Error ? error.message : "请重试"}`); })
        .finally(() => { if (!stopped) setEstimating(false); });
    }, 500);
    return () => { stopped = true; clearTimeout(timer); setEstimating(false); };
  }, [fingerprint, ready, preflight?.result?.execution_ready]);
  const currentConcurrency = (d: string) => {
    const params = options.compilations.find(c => c.id === selection[d]?.compilation)?.config.params;
    return concurrency[d] ?? Number(params?.batch_size ?? params?.n_concurrent_trials ?? 1);
  };
  const sampleCount = payload.tasks.reduce((sum, t) => sum + (options.manifests.find(m => m.id === t.manifest_id)?.sample_count || 0), 0);
  useEffect(() => {
    setPreflight(null);
    setCheckExpired(false);
    setCheckError("");
    setMessage("");
    if (!ready || !requestedCheck.current || requestedCheck.current !== preflightFingerprint) return;
    let stopped = false;
    const timer = setTimeout(() => { requestedCheck.current = ""; void apiPost<Job>("/planning/resources/preflight", JSON.parse(preflightFingerprint))
      .then(result => { if (!stopped) setPreflight(result); })
      .catch(error => {
        if (!stopped) setCheckError(error instanceof ApiError
          ? `环境检查请求失败（${error.status}）：${error.message}`
          : "无法获取环境检查结果，请检查网络或服务连接。");
      }); }, 350);
    return () => { stopped = true; clearTimeout(timer); };
  // Resource checks follow execution selection, independently of optional estimation inputs.
  }, [preflightFingerprint, ready, checkRequest]);
  const historicalTags = useRepositoryTags(options.compilations.some(c => !!c.standard_revision && !c.standard_version_name && !c.display_name));
  const standardNames = new Map<string, string>();
  for (const tag of historicalTags.tags) {
    const previous = standardNames.get(tag.revision);
    if (!previous || tag.name < previous) standardNames.set(tag.revision, tag.name);
  }
  const groups = datasets.map(d => {
    const rows = options.compilations.filter(c => c.target_id === target && c.input_ready && c.dataset === d && (!Array.isArray(c.runtime_config?.resource_ids) || resources.rows.some(r => (c.runtime_config!.resource_ids as string[]).includes(r.id))));
    return {dataset: d, configs: rows.map((c, index) => ({
      ...c, name: c.display_name || c.standard_version_name || (c.standard_revision && (standardNames.get(c.standard_revision) || c.standard_revision.slice(0, 12))) || `${d} · ${c.config.subcommand === "llm_accuracy" ? "精度测评" : "Agent 测评"}${rows.length > 1 ? ` · 方案 ${index + 1}` : ""}`,
    }))};
  });
  const listedConfigs = groups.flatMap(group => group.configs);
  const standardInputs = <StandardInputs target={targets.rows.find(row => row.id === target)} datasets={enabled} />;
  return <div className="planning-layout"><section className="card stack planning-card" aria-label="发起测评">
    <h2>1. 模型服务</h2>
    <p className="planning-intro">支持 GPQA、MMMU-Pro、DeepSWE、AutomationBench 的全量或已绑定 Lite 清单。Agent 工作流通过 AISBench Harbor 执行，需绑定配置与清单并通过环境检查。</p>
    <div className="planning-fields">
      <div className="planning-service-field"><div className="planning-service-heading"><label htmlFor="planning-service">模型服务</label><ManagementDrawer title="管理服务" open={managingServices} onOpenChange={setManagingServices} onDismiss={targets.retry}><ModelServices onUse={useService} /></ManagementDrawer></div><PlanningSelect id="planning-service" label="规划模型服务" value={target} options={targets.rows.map(t => ({ id: t.id, label: t.service_name || t.remote_model, detail: `${serviceLabel(t.service_kind)} · ${t.remote_model} · ${t.base_url} · ${t.id.slice(0, 8)}` }))} onChange={id => { setTarget(id); setSelection({}); }} onAdd={() => setAddingService(true)} /><ManagementDrawer title="新增模型服务" hideTrigger open={addingService} onOpenChange={setAddingService} onDismiss={targets.retry}><ServiceBindings onUse={useService} /></ManagementDrawer></div>
    </div>
    {targets.error && <p role="alert">{targets.error}</p>}
    <div className="console-section-heading planning-dataset-heading">
      <h2 className="console-step-title">2. 数据集与样本范围</h2>
      <div className="inline" role="group" aria-label="数据集配置操作">
        <button type="button" className="primary" disabled={!target || !enabled.length || configuring} title="按最新标准重新生成所有已启用数据集的执行配置" onClick={() => void configureDatasets()}>{configuring ? "正在配置…" : "重新生成全部"}</button>
        <ManagementDrawer title="执行配置列表">
          <section className="config-list"><div className="config-list-toolbar"><ManagementDrawer title="新增执行配置" onDismiss={() => void action(refresh)}>{standardInputs}</ManagementDrawer></div>
          {listedConfigs.length ? <div className="table-wrap"><table>
            <thead><tr><th>配置名称</th><th>数据集</th><th>操作</th></tr></thead>
            <tbody>{listedConfigs.map(c => <tr key={c.id}>
              <td><strong>{c.name}</strong><small title={c.id}>配置标识 · {c.id.slice(0, 8)}</small></td><td className="config-list-dataset">{c.dataset}</td>
              <td><div className="config-list-actions"><ConfigActions config={c} model={targets.rows.find(t => t.id === c.target_id)?.remote_model || c.target_id} manifests={options.manifests} refresh={refresh} /><ConfigNameEditor id={c.id} current={c.name} onSaved={name =>
                setOptions(previous => ({ ...previous, compilations: previous.compilations.map(row =>
                  row.id === c.id ? { ...row, display_name: name } : row) }))} /></div></td>
            </tr>)}</tbody>
          </table></div> : <p>{target ? "当前模型服务暂无可用执行配置。" : "请先在控制台选择模型服务。"}</p>}</section>
        </ManagementDrawer>
      </div>
    </div>
    <p className="muted">勾选数据集并选择服务器后，平台会自动按最新标准生成执行配置；需要全部切换到最新标准时可使用「重新生成全部」。</p>
    {configError && <p role="alert">{configError}</p>}
    {standardError && <p role="alert">{standardError}</p>}
    <div className="dataset-select-all-mobile">{selectAllButton}</div>
    <TableWrap><table className="planning-table"><thead><tr><th scope="col">{selectAllButton}</th><th>数据集</th><th>执行配置</th><th>样本范围</th><th>状态</th></tr></thead><tbody>{datasets.map(d => {
      const active = enabled.includes(d);
      const chosenConfig = options.compilations.find(c => c.id === selection[d]?.compilation);
      const allowedManifests = chosenConfig?.runtime_config?.manifest_ids;
      const availableManifests = options.manifests.filter(manifest =>
        manifest.dataset === d && (!Array.isArray(allowedManifests) || allowedManifests.includes(manifest.id)));
      const check = preflight?.result?.dataset_checks?.find(row => row.dataset === d);
      const planned = preview.find(row => row.dataset === d);
      const assigned = resources.rows.find(r => r.id === (check || planned)?.assigned_resource_id);
      const standards = standardConfigs.filter(config => config.dataset === d);
      const versionCounts = new Map<string, number>();
      for (const config of standards) versionCounts.set(config.version_name, (versionCounts.get(config.version_name) || 0) + 1);
      return <tr key={d}>
        <td><input type="checkbox" aria-label={`启用 ${d}`} checked={active}
          onChange={event => autoFillDataset(d, event.target.checked)} /></td>
        <td>{d}</td>
        <td data-label="执行配置">
          <DatasetSelect label={`${d} 执行配置`} disabled={!active || !target}
            value={selection[d]?.standard || ""}
            placeholder={!target ? "先选择模型服务" : !standards.length ? "该模型在标准仓没有此数据集配置" : "请选择执行配置"}
            options={standards.map(config => ({ id: config.input_id, label: `${config.version_name} · ${config.source_model}${(versionCounts.get(config.version_name) || 0) > 1 ? ` · ${config.revision.slice(0, 8)}` : ""}` }))}
            onChange={standard => {
              setSelection(rows => ({ ...rows, [d]: { standard, compilation: "", manifest: standard ? rows[d]?.manifest || "" : "" } }));
            }} />
          {active && configFeedback[d] && <small role="status">{configFeedback[d]}</small>}
          {active && planned && <small>{hostNames.get(planned.assigned_resource_id)} · {planned.execution_mode}
            {planned.blocking_reasons.length ? " · " + describePreflight(planned.blocking_reasons)
              : planned.readonly_mounts?.map(m => <span key={typeof m === "string" ? m : m.target}> · {typeof m === "string" ? m : m.target}</span>)}</small>}
          {active && chosenConfig && assigned && check?.tool_revision && <small className="muted">AISBench {check.tool_revision.slice(0, 12)}</small>}
        </td>
        <td data-label="样本范围">
          <DatasetSelect label={`${d} 样本范围`} disabled={!active || availableManifests.length === 0}
            value={selection[d]?.manifest || ""} placeholder={availableManifests.length ? "请选择已绑定清单" : "暂无可用清单，请先导入"}
            options={availableManifests.map(m => ({ id: m.id, label: `${m.scope === "full" ? "全量" : "Lite"} · ${m.sample_count} 个样本 · ${m.id.slice(0, 8)}` }))}
            onChange={manifest => setSelection(rows => ({ ...rows, [d]: { ...rows[d], manifest } }))} />
        </td>
        <td><span className="planning-row-state">{!active ? "未启用" : configuring ? "生成中" : selection[d]?.compilation && selection[d]?.manifest ? "已配置" : !resource ? "待选服务器" : "需处理"}</span></td>
      </tr>;
    })}</tbody></table></TableWrap>
    {previewError && <p role="status">{previewError}</p>}
    {enabled.map(dataset => {
      const bound = options.compilations.filter(c => c.target_id === target && c.input_ready && c.dataset === dataset);
      if (!bound.length || bound.some(c => !Array.isArray(c.runtime_config?.resource_ids) || resourceIds.some(id => (c.runtime_config!.resource_ids as string[]).includes(id)))) return null;
      const names = [...new Set(bound.flatMap(c => (c.runtime_config?.resource_ids as string[]).map(id => hostNames.get(id) || id)))];
      return <p className="notice" key={dataset}>{dataset} 配置需使用执行资源：{names.join("、")}。请切换资源后选择配置。</p>;
    })}
    <details className="planning-management"><summary>管理配置与清单 · 缺少配置时在此维护</summary>
    <div className="inline"><ManagementDrawer title="配置标准" onDismiss={() => void action(refresh)}>{standardInputs}</ManagementDrawer><ManagementDrawer title="管理样本清单"><DatasetManifests /></ManagementDrawer><ManagementDrawer title="登记执行规则"><ExecutionBindings /></ManagementDrawer><button onClick={() => void action(refresh)}>刷新配置与清单</button></div>
    </details>
    <p className="muted">执行配置来自标准输入编译；并发仅为默认值，请在下方执行策略中自定义调整。样本清单须绑定已登记的工具与评分规则。</p>
    {incomplete && <p role="alert">请为已启用的数据集补全执行配置和样本范围。</p>}
    <div className="spread"><h2>3. 测评执行资源</h2><button type="button" onClick={() => onManagePool()}>管理 SSH 资源池</button></div>
    {resources.loading ? <p role="status">正在加载 SSH 节点…</p> : resources.error ? <div className="inline"><p role="alert">{resources.error}</p><button onClick={resources.retry}>重新加载</button></div> : !resources.rows.length ? <div className="notice"><p>资源池暂无可用的 SSH 节点。</p><button type="button" onClick={() => onManagePool(true)}>添加 SSH 节点</button></div> : <ResourceMultiSelect hosts={hosts} showChips={!preflight || (checking && !result?.preflight_progress && !checks.length)} value={resourceIds} onChange={ids => { manualNodeSelection.current = true; setResourceIds(ids); setResource(ids[0] || ""); }} />}
    <div className="planning-actions">
      <button disabled={busy || !ready || checking} onClick={() => { requestedCheck.current = preflightFingerprint; setCheckRequest(n => n + 1); }}>{checking ? "正在检查…" : preflight || checkExpired || checkError ? "重新检查" : "环境检查"}</button>
      <p className="muted">{!ready ? (Object.values(configFeedback).filter(Boolean).join("；") || blocker || "请先完成数据集配置和服务器选择。") : "仅检查环境，不发起测评。"}</p>
    </div>
    {preflight && <PreflightNodes hosts={hosts} selectedIds={resourceIds} datasets={enabled} job={preflight} />}
    {terminal && <details key={preflight.id} ref={checkDetails} className="planning-management preflight-details" open={blocked}>
      <summary>查看环境检查详情</summary>
      {overallReasons.length > 0 && <p>{describePreflight(overallReasons)}</p>}
      {blocked && !failedCheck && !overallReasons.length && <p>{failureReason}</p>}
      {checks.map(check => <details key={check.task_id} ref={check === failedCheck ? firstBlocker : undefined} open={!!check.blocking_details?.length || !!check.blocking_reasons.length}>
        <summary>{check.dataset}{(!!check.blocking_details?.length || check.blocking_reasons.length > 0) && " · 存在阻塞"}</summary>
        {check.blocking_details?.length
          ? check.blocking_details.map((item, index) => <p key={item.code || index}>
            <strong>{item.title || item.code || "阻塞原因"}</strong>
            {item.detail && <small>{item.detail}</small>}
            {item.action && <small> · 建议：{item.action}</small>}
          </p>)
          : !!check.blocking_reasons.length && <p>{describePreflight(check.blocking_reasons)}</p>}
        <dl>
          <dt>匹配节点</dt><dd>{hostNames.get(check.assigned_resource_id || "") || "待匹配"}</dd>
          {check.execution_mode && <><dt>运行模式</dt><dd>{check.execution_mode}</dd><dt>执行镜像</dt><dd><code>{check.image_id}</code></dd>
            <dt>只读挂载</dt><dd>{check.readonly_mounts?.map(m => <div key={typeof m === "string" ? m : m.target}>{typeof m === "string" ? m : `${m.source} → ${m.target}`}</div>)}</dd></>}
          {check.preflight_evidence && <><dt>预检容器 ID</dt><dd><code>{check.preflight_evidence.container_id}</code></dd><dt>原始预检时间</dt><dd>{new Date(check.preflight_evidence.checked_at).toLocaleString("zh-CN")}</dd><dt>来源预检任务</dt><dd>{check.preflight_evidence.source_job_id}</dd></>}
          <dt>数据路径</dt><dd>{check.data_path || "未配置"}</dd>
          <dt>工具版本</dt><dd>{check.tool_revision?.slice(0, 12) || `校验未通过（要求 ${check.expected_tool_revision?.slice(0, 12) || "未知"}）`}</dd>
        </dl>
      </details>)}
      {result?.tool_versions && <p className="muted">Planner {result.tool_versions.planner?.actual?.slice(0, 12) || "版本未知"} · Adaptor {result.tool_versions.adaptor?.actual?.slice(0, 12) || "版本未知"}</p>}
    </details>}
    {terminal && checks.filter(check => check.warnings?.includes("dataset_not_validated")).map(check =>
      <small className="muted" key={check.task_id}>{check.dataset} 尚无小样本验收记录，首次试跑由你决定。</small>
    )}
    <h2>4. 执行策略</h2>
    <div className="execution-strategy">
      <section className="strategy-card strategy-datasets" aria-label="数据集执行设置">
        <div className="strategy-card-heading"><h3>数据集之间</h3><span>已选 {enabled.length} 个数据集</span></div>
        <div className="strategy-controls">
          <div><span className="strategy-field-label">执行方式</span><StrategyChoice label="数据集执行策略" parallel={parallel > 1} disabled={enabled.length < 2} onChange={value => setParallel(value ? maxParallel : 1)} /></div>
          <label>同时运行的数据集上限
            <select aria-label="数据集同时运行数" value={parallel} disabled={parallel === 1} onChange={e => setParallel(Number(e.target.value))}>
              {parallel === 1 ? <option value={1}>1 个</option> : Array.from({ length: maxParallel - 1 }, (_, index) => index + 2).map(count =>
                <option key={count} value={count}>{count} 个</option>
              )}
            </select>
          </label>
        </div>
        <p className="strategy-help">{enabled.length === 0 ? "请先选择数据集。" : enabled.length === 1 ? "当前选择了一个数据集，可单独设置样本并行。" : parallel > 1 ? "实际同时运行数量取决于可用资源。" : "按下方顺序逐个执行。"}</p>
        {enabled.length > 1 && <div className="strategy-order">
          <span className="strategy-field-label">{allParallel ? "并行运行计划" : parallel > 1 ? "启动优先级" : "执行顺序"}</span>
          {allParallel ? <ul aria-label="并行数据集">{enabled.map(dataset => <li key={dataset}>{dataset}</li>)}</ul> :
            <ol>{enabled.map((dataset, index) => <li key={dataset}>
              <span><small>{index + 1}</small>{dataset}</span>
              <button type="button" className="link" disabled={index === 0} aria-label={`${dataset} 前移`} onClick={() => setEnabled(order => {
                const next = [...order];
                [next[index - 1], next[index]] = [next[index], next[index - 1]];
                return next;
              })}>前移</button>
            </li>)}</ol>}
        </div>}
      </section>
      {enabled.map(dataset => <section className={`strategy-card${enabled.length === 1 ? " strategy-sample-single" : ""}`} key={dataset} aria-label={`${dataset} 样本执行设置`}>
        <div className="strategy-card-heading"><h3>{dataset} 样本</h3><span>数据集内部</span></div>
        <div className="strategy-controls">
          <div><span className="strategy-field-label">执行方式</span><StrategyChoice label={`${dataset} 样本执行策略`} parallel={currentConcurrency(dataset) > 1} onChange={value => setConcurrency(v => ({ ...v, [dataset]: value ? 2 : 1 }))} /></div>
          <label>同时执行的样本数<input aria-label={`${dataset} case 并发`} type="number" min={1} max={256} disabled={currentConcurrency(dataset) <= 1} value={currentConcurrency(dataset)} onChange={e => setConcurrency(v => ({ ...v, [dataset]: Number(e.target.value) }))} /></label>
        </div><p className="strategy-help">{currentConcurrency(dataset) > 1 ? "并行处理多个样本；以此处设置覆盖配置默认并发，仍受资源能力限制。" : "每次处理一个样本，完成后再执行下一个。"}</p>
      </section>)}
      <section className="strategy-card" aria-label="在线 badcase 检测">
        <div className="strategy-card-heading"><h3>在线 badcase 检测</h3><span>可选 · 默认关闭</span></div>
        <label className="inline"><input type="checkbox" aria-label="启用在线 badcase 检测" checked={onlineBadcase && badcaseAvailable} disabled={busy || !badcaseAvailable} onChange={e => setOnlineBadcase(e.target.checked)} />启用在线 badcase 检测</label>
        <p className="strategy-help">{badcaseAvailable ? "为所选精度任务标记循环或复读，命中样本可在任务监控中查看。" : !accuracyDatasets.length ? "仅 GPQA 和 MMMU-Pro 精度任务可使用此选项。" : preflight?.result?.execution_ready ? "所选精度任务的工具版本或模型配置尚未验证支持检测，可继续普通测评。" : "请先完成所选精度任务的环境检查。"}</p>
      </section>
    </div>
    <details className="planning-throughput"><summary>吞吐曲线与主动探测<span>高级设置 · 可使用已有曲线或发起真实探测</span></summary><div className="probe-content"><h3>主动探测</h3><div className="probe-fields">
      <label>并发档位<input value={levels} onChange={e => { setLevels(e.target.value); setProbeReview(false); }} /></label>
      <label>输入 token<input type="number" min={1} max={4096} value={promptTokens} onChange={e => { setPromptTokens(Number(e.target.value)); setProbeReview(false); }} /></label>
      <label>最大输出 token<input type="number" min={1} max={4096} value={maxTokens} onChange={e => { setMaxTokens(Number(e.target.value)); setProbeReview(false); }} /></label>
      </div><p className="probe-budget">包含非流式回退在内最多 {validLevels ? requestBudget : "—"} 次请求，最多 {validLevels ? requestBudget * maxTokens : "—"} 个输出 token；可能产生模型调用费用。</p>
      <div className="probe-actions"><button disabled={busy || !target || !resource || !validLevels || probeBlocked || probeLookup || probeLookupFailed} onClick={() => setProbeReview(true)}>启动吞吐探测</button></div>
      {probe && <ProbeProgress job={probe} />}
      {probeBlocked && <div className="inline"><button disabled={busy} onClick={() => void action(async () => { setCloseAcknowledged(false); setProbe(await apiPost<Job>(`/planning/probes/${probe!.id}/reconcile`, {})); })}>查询探测状态</button><button disabled={busy} onClick={() => void action(async () => { await apiPost(`/planning/probes/${probe!.id}/cancel`, {}); setProbe(await apiGet<Job>(`/planning/probes/${probe!.id}`)); })}>取消探测</button></div>}
      {probe?.state === "unresolved" && probe.result?.remote_check?.state === "unknown" && <details className="probe-import"><summary>历史异常记录处理</summary><p>仅结束平台记录，不停止远程进程，不认定原探测成功或未产生费用；原始异常与查证记录会保留。新探测需另行确认预算。</p><label>处理原因<textarea aria-label="历史探测处理原因" value={closeReason} onChange={e => setCloseReason(e.target.value)} /></label><label><input type="checkbox" checked={closeAcknowledged} onChange={e => setCloseAcknowledged(e.target.checked)} />确认原执行结果及用量仍未知，保留历史后结束此记录</label><button disabled={busy || !closeAcknowledged || closeReason.trim().length < 5} onClick={() => void action(async () => { setProbe(await apiPost<Job>(`/planning/probes/${probe.id}/close`, { reason: closeReason.trim(), acknowledge_unknown: true })); setCloseAcknowledged(false); setCloseReason(""); const next = await apiGet<Job | null>(`/planning/active-probe?target_id=${encodeURIComponent(target)}&resource_id=${encodeURIComponent(resource)}&resource_kind=${resourceKind}`); setProbe(next); })}>结束历史记录</button></details>}
      <dialog ref={probeDialog} className="probe-budget-dialog" aria-labelledby="probe-budget-heading" onCancel={() => setProbeReview(false)}>
        <h3 id="probe-budget-heading">确认吞吐探测</h3><p>这会额外调用模型，不会启动测评任务。</p><dl><dt>并发档位</dt><dd>{levels}</dd><dt>最多模型请求</dt><dd>{requestBudget} 次（含非流式回退）</dd><dt>每次最大输出</dt><dd>{maxTokens} tokens</dd><dt>最多总输出</dt><dd>{requestBudget * maxTokens} tokens</dd></dl><p className="notice">可能产生模型调用费用。原任务状态未查清时不能重复启动。</p>
        <div className="inline"><button disabled={busy} onClick={() => setProbeReview(false)}>返回修改</button><button className="primary" disabled={busy || probeBlocked || probeLookup || probeLookupFailed} onClick={() => void action(async () => {
          const body = { target_id: target, resource_id: resource, resource_kind: resourceKind, concurrency: probeLevels, prompt_tokens: promptTokens, max_tokens: maxTokens }; const serialized = JSON.stringify(body);
          if (probeIntent.current?.body !== serialized || (probe && ["completed", "failed", "cancelled"].includes(probe.state))) probeIntent.current = { body: serialized, key: crypto.randomUUID() };
          try { setProbe(await apiPost<Job>("/planning/probes", body, probeIntent.current.key)); setProbeReview(false); }
          catch (error) {
            try { const active = await apiGet<Job | null>(`/planning/active-probe?target_id=${encodeURIComponent(target)}&resource_id=${encodeURIComponent(resource)}&resource_kind=${resourceKind}`); if (active) { setProbe(active); setProbeReview(false); } }
            catch { setProbeLookupFailed(true); }
            throw error;
          }
        })}>启动探测</button></div>
      </dialog>
      <details className="probe-import"><summary>导入已有吞吐曲线</summary><div className="probe-import-content"><label>曲线 JSON<textarea aria-label="曲线 JSON" rows={5} placeholder="在此粘贴吞吐曲线 JSON" spellCheck={false} value={curveText} onChange={e => setCurveText(e.target.value)} /></label>
      <button disabled={busy || !target || !resource || !curveText} onClick={() => void action(async () => { const saved = await apiPost<{ id: string }>("/planning/throughput-profiles", { target_id: target, resource_id: resource, resource_kind: resourceKind, curve: JSON.parse(curveText) }); await refresh(); setCurve(saved.id); })}>导入吞吐曲线</button></div></details>
    </div></details>
    <label>吞吐来源<select aria-label="吞吐来源" value={curve} onChange={e => setCurve(e.target.value)}><option value="">请选择或探测</option>{options.curves.filter(c => c.target_id === target && c.resource_id === resource && c.resource_kind === resourceKind).map(c => <option key={c.id} value={c.id}>{new Date(c.measured_at).toLocaleString()} / {c.id.slice(0, 8)}</option>)}</select></label>
    </section><aside className="card stack planning-summary" aria-label="任务摘要">
    <h2>任务摘要</h2>
    <dl className="planning-checklist">
      <div><dt>模型服务</dt><dd>{targets.rows.find(t => t.id === target)?.remote_model || "待选择"}</dd></div>
      <div><dt>测评范围</dt><dd>{enabled.length} 个数据集 · {sampleCount.toLocaleString("zh-CN")} 个样本</dd></div>
      <div><dt>候选主机</dt><dd>{selectedHostCount ? `已选 ${selectedHostCount} 台` : "待选择"}</dd></div>
      {result?.execution_ready && <div><dt>执行容器</dt><dd>计划启动 {enabled.length} 个独立容器</dd></div>}
      <div><dt>数据集并行</dt><dd>{enabled.length ? `最多 ${parallel} 个` : "待选择"}</dd></div>
      {payload.tasks.length > 0 && <div><dt>样本并行</dt><dd>{payload.tasks.map(({ dataset }) => `${dataset} ${currentConcurrency(dataset)}`).join(" · ")}</dd></div>}
      <div><dt>环境检查</dt><dd className="preflight-summary">
        <span role="status" className={`preflight-status ${checkError ? "blocked" : preflight ? preflightTone : "idle"}`}>
          {preflight?.state === "completed" && result?.execution_ready && checks.length ? `${passedCount}/${enabled.length} 通过` : preflightLabel}
        </span>
        {preflight && <PreflightStatus job={preflight} read={preflightRead} />}
      </dd></div>
    </dl>
    <div className="planning-duration" role="status"><span>预计总耗时</span><div className="estimate-status-line"><strong>{job?.state === "pending" ? "估算排队中" : estimating || job?.state === "running" ? "正在估算…" : report ? duration(report.estimate.total_duration_sec) : "暂无可靠估算"}</strong>{(estimating || (job && ["pending", "running"].includes(job.state))) && <ElapsedTime label="估算已耗时" />}</div><small>{report ? "不含排队及报告分析耗时" : !curve ? "未提供吞吐曲线；可直接按当前配置发起测评" : "按当前参数估算"}</small></div>
    {job?.state === "failed" && <p role="alert">当前参数估算失败：{job.result?.reason || "请重试"}</p>}
    <div className="estimate-actions"><button disabled={busy || estimating || !ready || !curve || (job != null && ["pending", "running"].includes(job.state))} onClick={() => void action(async () => { const revision = generation.current; setEstimating(true); setJob(null); try { const next = await apiPost<Job>("/planning/plans", { ...payload, recommend: false }); if (revision === generation.current) { setStaleEstimate(false); setJob(next); } } finally { setEstimating(false); } })}>重新估算</button>
    <button className={adviceActive ? "advice-in-progress" : undefined} disabled={busy || !ready || !curve || adviceActive} onClick={() => void action(async () => { const revision = generation.current; const next = await apiPost<Job>("/planning/plans", { ...payload, recommend: true }); if (revision === generation.current) setAdviceJob(next); })}>
      {adviceQueued && <Clock3 size={16} aria-hidden="true" />}
      {adviceRunning && <LoaderCircle size={16} aria-hidden="true" />}
      <span aria-live="polite">{adviceQueued ? "优化建议排队中" : adviceRunning ? "正在生成建议" : "获取优化建议"}</span>
    </button></div>
    {report && <details className="estimate-disclosure"><summary>查看当前参数耗时依据</summary><PlanEstimate report={report} /></details>}
    {adviceNotice && <p role="status">{adviceNotice}{adviceJob?.result?.reason && ` · ${adviceJob.result.reason}`}</p>}
    {advice && <section className="stack"><h3>优化建议（尚未采纳）</h3><details className="estimate-disclosure"><summary>查看优化建议与参数差异</summary><PlanEstimate report={advice} /><p>同时运行数据集 {parallel} → {advice.plan.dataset_concurrency}</p>{advice.tasks.map(t => <p key={t.task_id}>{t.task_id}：case 并发 {currentConcurrency(datasets.find(d => d.replaceAll("-", "_") === t.task_id) || t.task_id)} → {advice.plan.case_concurrency[t.task_id]}</p>)}</details><button disabled={busy || advice.conditional} onClick={() => {
      const proposed: Record<string, number> = {};
      for (const d of datasets) { const id = d.replaceAll("-", "_"); if (advice.plan.case_concurrency[id] != null) proposed[d] = advice.plan.case_concurrency[id]; }
      setConcurrency(proposed); setParallel(advice.plan.dataset_concurrency); setEnabled(advice.plan.dataset_order.map(id => datasets.find(d => d.replaceAll("-", "_") === id) || id));
    }}>采纳参数建议</button></section>}
    {staleEstimate && !report && <p role="status">输入已变化，旧估算及建议已失效，请重新估算。</p>}
    {blocker && <div className="planning-blocker">
      <span role="status">{blocker}</span>
      {blocked && !missingInput && <button className="link" type="button" onClick={revealBlocker}>查看阻塞项</button>}
    </div>}
    <div className="planning-execution-note">
      <p>提交将调用模型，可能产生费用；平台不设预算上限。</p>
      <details><summary>执行说明</summary>
        <p>测评按所选数据集和样本范围执行。本次测评及其智能分析不受平台预算金额和范围限制，标准参数校验、资源预检和任务超时仍然生效。</p>
      </details>
    </div>
    <button className="primary" disabled={busy || !ready || !preflight?.result?.execution_ready} onClick={() => void action(async () => {
      const submission = { target_id: target, resource_id: resource, resource_kind: resourceKind, resource_ids: resourceIds, tasks: payload.tasks, dataset_concurrency: parallel, ignore_budget: true };
      const body = JSON.stringify(submission);
      if (pending.current?.body !== body) pending.current = { body, key: crypto.randomUUID() };
      const saved = await apiPost<{ run_id: string }>("/evaluation-tasks", submission, pending.current.key);
      pending.current = null; location.hash = `#run/${saved.run_id}`;
    })}>提交测评</button>
    {(jobRead?.failed || adviceRead?.failed || probeRead?.failed) && <p role="alert">规划作业状态暂不可读，正在重试。</p>}
    {message && <p role="alert">{message}</p>}
  </aside></div>;
}
