import { useEffect, useState } from "react";
import { apiGet } from "../../shared/api";
import { executionStatus } from "../../shared/status";
import type { Run } from "./types";

type Round = {
  outcome?: Run["outcome"];
  number: number;
  operation: string;
  state: string | null;
  cancel_requested_at?: string | null;
  cancelled_at?: string | null;
  report_id: string | null;
  target?: { job_id?: string; dataset_key?: string; sample_id?: string; cases?: {dataset_key: string; sample_id: string}[] };
  shards?: { id: string; dataset: string; state: string; summary?: { cleanup_pending?: boolean } }[];
};

const operations: Record<string, string> = {
  job_retry: "按作业重试", initial: "首次执行", resume: "续跑测评", case_retry: "单 Case 重试",
};
const states: Record<string, string> = {
  queued: "排队中", running: "执行中", completed: "已完成", cancelled: "已取消",
  cancelling: "取消确认中", failed: "执行失败", pending: "待执行", succeeded: "已执行",
  unresolved: "待核对", submitting: "提交中", aggregating: "汇总与清理",
};

export function ExecutionRounds({ runId, state, selectJob }: { runId: string; state: string; selectJob: (id: string) => void }) {
  const [rounds, setRounds] = useState<Round[] | null>(null);
  const [error, setError] = useState(false);
  useEffect(() => {
    const controller = new AbortController();
    setError(false);
    setRounds(null);
    apiGet<{ rounds: Round[] }>(`/evaluation-tasks/${encodeURIComponent(runId)}/rounds`, controller.signal)
      .then(result => setRounds(result.rounds))
      .catch(() => { if (!controller.signal.aborted) setError(true); });
    return () => controller.abort();
  }, [runId, state]);

  return <section className="run-section" aria-label="执行轮次">
    <h3>执行轮次</h3>
    {error && <p role="alert">无法读取执行轮次。</p>}
    {!error && !rounds && <p role="status">正在读取执行轮次…</p>}
    {rounds?.length === 0 && <p>暂无执行轮次。</p>}
    <ol>{rounds?.map(round => <li key={round.number}>
      <strong>第 {round.number} 轮 · {round.target?.cases ? "批量重试" : operations[round.operation] ?? round.operation}</strong>
      {round.state && <span className={round.outcome?.case_error_count ? "run-status warning" : undefined}> · {executionStatus({ label: states[round.state] ?? round.state, tone: "neutral" }, round.outcome).label}</span>}
      {round.target?.cases && <details><summary>重试 {round.target.cases.length} 个样本</summary>
        <ul className="retry-case-list">{round.target.cases.map(row => <li key={JSON.stringify([row.dataset_key, row.sample_id])}>{row.dataset_key} · {row.sample_id}</li>)}</ul>
      </details>}
      {round.target?.job_id && <p>来源作业 {round.target.job_id}</p>}
      {round.target?.sample_id && <p>{round.target.dataset_key} · {round.target.sample_id}</p>}
      {round.cancel_requested_at && <p>请求取消于 {new Date(round.cancel_requested_at).toLocaleString()}</p>}
      {round.cancelled_at && <p>确认取消于 {new Date(round.cancelled_at).toLocaleString()}</p>}
      {!!round.shards?.length && <ul>{round.shards.map(shard => <li key={shard.id}>
        {shard.dataset} · {states[shard.state] ?? shard.state}
        {shard.summary?.cleanup_pending && " · 等待远端确认资源清理"}
        <button type="button" onClick={() => selectJob(shard.id)}>查看分片日志</button>
      </li>)}</ul>}
      {round.report_id && <a className="link round-report-link" href={`#report/${round.report_id}`}>查看本轮报告</a>}
    </li>)}</ol>
  </section>;
}
