import { useEffect, useRef, useState } from "react";
import { ArrowUp, FileCode2, Folder, RefreshCw, X } from "lucide-react";
import { useJobRead } from "./useJobRead";
import { RunLog } from "./RunMonitor";

import type { components } from "../../shared/types/api";

type Schema = components["schemas"];
type Attempt = Schema["JobAttempt"];
type Result = Schema["ExecutorDirectory"] | Schema["OutputPreview"] | Schema["ExecutorFileStatus"];

const messages: Record<string, string> = {
  partial: "已核实历史输出目录，缺少原作业的脱敏信息，无法预览剩余文件。",
  pending: "尚未生成文件", removed: "作业现场已清理", missing_file: "文件已移动或删除，请刷新目录",
  unverified: "没有可核验的作业现场", unavailable: "执行器暂时不可连接",
  wrong_storage: "当前挂载与任务记录不一致", binary: "二进制文件，仅展示元信息",
  protected: "无法安全预览此文件",
};

type FileEntry = Schema["ExecutorEntry"];

const sizeUnits = ["B", "KB", "MB", "GB", "TB", "PB"];

function fileSize(bytes: number) {
  let value = bytes;
  let unit = 0;
  while (value >= 1000 && unit < sizeUnits.length - 1) {
    value /= 1000;
    unit++;
  }
  return `${Number(value.toFixed(1))} ${sizeUnits[unit]}`;
}

function groupFiles(entries: FileEntry[], outputs: boolean) {
  const groups = new Map<string, FileEntry[]>();
  for (const entry of entries) {
    const slash = outputs ? entry.name.indexOf("/") : -1;
    const folder = slash < 0 ? "" : entry.name.slice(0, slash);
    const files = groups.get(folder);
    if (files) files.push(entry);
    else groups.set(folder, [entry]);
  }
  return groups;
}

function ReadStatus({ read }: { read?: { error?: string; updated?: number } }) {
  if (!read?.error) return null;
  return <p role="status">{read.error}{read.updated && " 上次更新 " + new Date(read.updated).toLocaleTimeString()}</p>;
}

function PreviewContent({ url, downloadUrl, path, revision, interval }: { url: string; downloadUrl: string; path: string; revision: number; interval: number }) {
  const read = useJobRead<Result>(url, interval, revision);
  const result = read?.data;
  const preview = useRef<HTMLPreElement>(null);
  const follow = useRef(true);
  useEffect(() => {
    if (follow.current && preview.current && path.toLowerCase().endsWith(".log")) {
      preview.current.scrollTop = preview.current.scrollHeight;
    }
  }, [path, result]);
  if (!result) return read?.error ? <ReadStatus read={read} /> : <p role="status">正在读取文件…</p>;
  if (result.state !== "text") return <p role="status">{messages[result.state] || "无法读取文件"}</p>;
  return <>
    <ReadStatus read={read} />
    {(!result.archived || result.download_available) && <a className="link" href={downloadUrl}>下载完整文件</a>}
    {result.archived && result.download_available === false && <small>历史归档仅保存了预览片段。</small>}
    <pre ref={preview} onScroll={e => { const el = e.currentTarget; follow.current = el.scrollHeight - el.clientHeight - el.scrollTop < 8; }} tabIndex={0} aria-label="文件内容" className="snapshot executor-file-preview">{result.content}</pre>
    <p className="executor-preview-range">{result.archived ? "归档预览" : "现场预览"}{result.format === "hex" && " · 十六进制"} · 字节范围 [{result.start}, {result.end})，共 <span title={`${result.size} B`}>{fileSize(result.size)}</span>{(result.start !== 0 || result.end !== result.size) && " · 已截断"}</p>
  </>;
}

function Browser({ base, debugBase, interval }: { base: string; debugBase?: string; interval: number }) {
  const [outputs, setOutputs] = useState(true);
  const [directory, setDirectory] = useState("");
  const [archiveDirectory, setArchiveDirectory] = useState(false);
  const [offset, setOffset] = useState(0);
  const [revision, refresh] = useState(0);
  const [previewRevision, refreshPreview] = useState(0);
  const [selected, select] = useState<(FileEntry & { archived: boolean })>();
  const dialog = useRef<HTMLDialogElement>(null);
  const workspace = useRef<HTMLDivElement>(null);
  const list = useRef<HTMLDivElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const previewOpen = Boolean(selected);
  const selectedPath = selected && [directory, selected.name].filter(Boolean).join("/");
  const query = new URLSearchParams({ path: directory, offset: String(offset), view: outputs ? "outputs" : archiveDirectory ? "archive-directory" : "directory" });
  const listing = useJobRead<Result>(outputs ? base + "/outputs?offset=" + offset : debugBase + "?" + query, interval, revision);
  const result = listing?.data;
  const metadata = result?.state === "directory" ? result.entries.find(entry => entry.name === selected?.name) : undefined;

  const archived = metadata && result?.state === "directory" ? Boolean(result.archived) : Boolean(selected?.archived);
  const previewParams = new URLSearchParams({ path: selectedPath || "" });
  if (outputs) previewParams.set("archived", String(archived));
  else previewParams.set("view", archived ? "archive" : "directory");
  const previewUrl = (outputs ? base + "/preview" : debugBase) + "?" + previewParams;
  const downloadParams = new URLSearchParams({ path: selectedPath || "", archived: String(archived) });
  if (!outputs) downloadParams.set("directory", "true");
  const downloadUrl = "/api/autoeval/v1" + base + "/download?" + downloadParams;

  useEffect(() => {
    const panel = dialog.current;
    const container = workspace.current;
    if (!panel || !container || !previewOpen) return;
    function placePanel() {
      if (!panel || !container) return;
      const useDrawer = container.clientWidth < 700;
      if (panel.open && panel.matches(":modal") === useDrawer) return;
      if (panel.open) panel.close();
      if (useDrawer) panel.showModal();
      else panel.show();
    }
    placePanel();
    const resize = new ResizeObserver(placePanel);
    resize.observe(container);
    return () => resize.disconnect();
  }, [previewOpen]);

  function closePreview() {
    dialog.current?.close();
    select(undefined);
    trigger.current?.focus({ preventScroll: true });
  }

  function navigate(next: string, page = 0, archived = result?.state === "directory" && result.archived === true) {
    select(undefined);
    setDirectory(next);
    setArchiveDirectory(archived);
    setOffset(page);
    if (list.current) list.current.scrollTop = 0;
  }

  return <>
    <div className="executor-file-controls">
      {debugBase && <div role="group" aria-label="文件列表视图" className="executor-file-modes">
        <button aria-pressed={outputs} onClick={() => { if (!outputs) { setOutputs(true); navigate("", 0, false); } }}>全部原始输出文件</button>
        <button aria-pressed={!outputs} onClick={() => { if (outputs) { setOutputs(false); navigate("", 0, false); } }}>作业目录</button>
      </div>}
      <button className="executor-icon-button" aria-label="刷新文件" title="刷新文件" onClick={() => refresh(v => v + 1)}><RefreshCw size={16} /></button>
    </div>
    <ReadStatus read={listing} />
    {result?.state === "directory" && result.partial && <p role="status">{result.archived ? "仅找到部分归档文件，完整作业目录尚未核实。" : "历史现场缺少脱敏记录，仅显示可核验的文件数量、大小及修改时间。"}</p>}
    <div ref={workspace} className={`executor-file-workspace${previewOpen ? " with-preview" : ""}`}>
      <div className="executor-list-pane">
        {!outputs && <div className="executor-directory-path">
          {directory && <button className="executor-icon-button" aria-label="上一级" title="上一级" onClick={() => navigate(directory.split("/").slice(0, -1).join("/"))}><ArrowUp size={16} /></button>}
          <code>{directory || "/"}</code>
        </div>}
        <div className="executor-file-list" ref={list}>
          {!result ? !listing?.error && <p role="status">正在读取执行器…</p> : result.state !== "directory" ? <p role="status">{messages[result.state] || "无法读取目录"}</p>
            : !result.entries.length ? <p>尚未生成文件</p> : <table>
              <caption>{result.archived ? "已归档的测评输出" : "执行器现场文件"}</caption>
              <thead><tr><th scope="col">文件名称</th><th scope="col" className="executor-size">大小</th><th scope="col">{result.archived ? "归档时间" : "修改时间"}</th></tr></thead>
              {Array.from(groupFiles(result.entries, outputs), ([folder, entries]) => <tbody key={folder}>
                {folder && <tr className="executor-folder"><th scope="rowgroup" colSpan={3}><Folder size={15} aria-hidden="true" />{folder}</th></tr>}
                {entries.map(entry => {
                  const label = folder ? entry.name.slice(folder.length + 1) : entry.name;
                  return <tr key={entry.name} className={selected?.name === entry.name ? "selected-file" : undefined}>
                    <td>{entry.metadata_only ? <span title={entry.name}>{label} · 仅元信息</span>
                      : <button className="link" title={entry.name} aria-label={entry.name + (entry.directory ? "/" : "")}
                        aria-pressed={entry.directory ? undefined : selected?.name === entry.name}
                        onClick={event => {
                          if (entry.directory) navigate([directory, entry.name].filter(Boolean).join("/"));
                          else { trigger.current = event.currentTarget; select({ ...entry, archived: Boolean(result.archived) }); }
                        }}>
                        {label}{entry.directory && "/"}
                      </button>}</td>
                    <td className="executor-size" title={entry.directory ? undefined : `${entry.size} B`}>{entry.directory ? "—" : fileSize(entry.size)}</td>
                    <td>{new Date(entry.mtime * 1000).toLocaleString()}</td>
                  </tr>;
                })}
              </tbody>)}
            </table>}
        </div>
        {result?.state === "directory" && (offset > 0 || result.more) && <div className="executor-pagination">
          <button disabled={offset === 0} onClick={() => navigate(directory, offset - 100)}>上一页</button>
          <span>第 {offset / 100 + 1} 页</span>
          <button disabled={!result.more} onClick={() => navigate(directory, offset + 100)}>下一页</button>
        </div>}
      </div>
      {selected && selectedPath ? <dialog ref={dialog} aria-label="文件预览" className="executor-preview-pane"
        onCancel={event => { event.preventDefault(); closePreview(); }} onKeyDown={event => {
          if (event.key === "Escape") { event.preventDefault(); closePreview(); }
        }}>
        <header className="executor-preview-header">
          <FileCode2 size={18} aria-hidden="true" />
          <div className="executor-preview-title">
            <h4 title={selectedPath}>{selectedPath}</h4>
            {metadata && <small><span title={`${metadata.size} B`}>{fileSize(metadata.size)}</span> · {archived ? "归档于" : "修改于"} {new Date(metadata.mtime * 1000).toLocaleString()}</small>}
          </div>
          <button className="executor-icon-button" title="刷新预览" aria-label="刷新预览" onClick={() => refreshPreview(v => v + 1)}><RefreshCw size={16} /></button>
          <button className="executor-icon-button" title="关闭预览" aria-label="关闭预览" onClick={closePreview}><X size={18} /></button>
        </header>
        <PreviewContent key={selectedPath} url={previewUrl} downloadUrl={downloadUrl} path={selectedPath} interval={interval} revision={revision + previewRevision} />
      </dialog> : null}
    </div>
  </>;
}

function LiveLog({ base, active }: { base: string; active: boolean }) {
  const read = useJobRead<Schema["JobLogPreview"] | Schema["ExecutorFileStatus"]>(base + "/log", active ? 2000 : 0);
  const result = read?.data;
  const pane = useRef<HTMLPreElement>(null);
  const following = useRef(true);
  useEffect(() => {
    if (following.current && pane.current) pane.current.scrollTop = pane.current.scrollHeight;
  }, [result]);
  const log = result?.state === "text" ? result : undefined;
  return <div className="stack run-archive-log">
    <ReadStatus read={read} />
    {log && <p className="muted">{log.source === "archive" ? "归档日志 · 已核验 SHA-256 " + log.sha256?.slice(0, 12)
      : "执行器现场日志 · " + log.source}{log.archived_at && ` · 归档于 ${new Date(log.archived_at).toLocaleString()}`} · 字节范围 [{log.start}, {log.end}) / {log.size}
      {(log.start > 0 || log.truncated) && " · 已截断"}</p>}
    {log?.content ? <pre className="snapshot monitor-log" data-testid="monitor-log" tabIndex={0} ref={pane}
      onScroll={e => { const el = e.currentTarget; following.current = el.scrollHeight - el.clientHeight - el.scrollTop < 8; }}>{log.content}</pre>
      : !read?.error && <p role="status">{!read ? "正在读取日志…" : result && !["text", "pending", "missing_file"].includes(result.state)
        ? messages[result.state] : active ? "等待作业输出日志…" : "本次作业暂无可读日志。"}</p>}
  </div>;
}

type OutputProps = {
  runId: string; currentRound?: number; active: boolean; logs: boolean; debug: boolean;
  onRetry?: (jobId: string) => void;
  selection: string; select: (id: string) => void; datasets: string[]; legacy: boolean;
};

export function ExecutorFiles({ runId, currentRound, active, logs, debug, onRetry, selection, select, datasets, legacy }: OutputProps) {
  const base = "/evaluation-tasks/" + encodeURIComponent(runId);
  const [revision, refresh] = useState(0);
  const read = useJobRead<Attempt[]>(base + "/jobs", active ? 5000 : 0, revision + ":" + currentRound);
  const attempts = read?.data;
  const latest = currentRound ?? Math.max(...(attempts || []).map(row => row.round));
  const current = attempts?.filter(row => row.round === latest);
  const selected = attempts?.find(row => row.id === selection) || current?.find(row => row.state === "running") || current?.[0];
  const title = logs ? "执行日志" : "测评产物";
  return <section className="stack executor-files" aria-label={title}>
    <div className="executor-files-toolbar">
      {!!attempts?.length && <label>执行作业 <select aria-label="执行作业" value={selected?.id || ""} onChange={e => select(e.target.value)}>
        {!selected && <option value="">第 {latest} 轮 · 暂无执行作业</option>}
        {attempts.map(row => <option key={row.id} value={row.id}>第 {row.round} 轮 · {row.dataset} · {row.id.slice(0, 8)}</option>)}
      </select></label>}
      {!logs && onRetry && selected && <button type="button" onClick={() => onRetry(selected.id)}>按此作业重试</button>}
      <button className="executor-icon-button" aria-label="刷新作业列表" title="刷新作业列表" onClick={() => refresh(v => v + 1)}><RefreshCw size={16} /></button>
    </div>
    <ReadStatus read={read} />
    {selected ? logs ? <LiveLog key={selected.id} base={base + "/jobs/" + selected.id} active={active} />
      : <Browser key={selected.id} base={base + "/jobs/" + selected.id} debugBase={debug ? base + "/executor-files/" + selected.id : undefined} interval={active ? 5000 : 0} />
      : attempts && !attempts.length && logs && legacy && (currentRound ?? 1) === 1 ? <RunLog runId={runId} datasets={datasets} />
      : !read?.error && <p role="status">{!attempts ? "正在读取执行作业…" : active ? "等待执行作业…" : "暂无可查看的执行作业"}</p>}
  </section>;
}
