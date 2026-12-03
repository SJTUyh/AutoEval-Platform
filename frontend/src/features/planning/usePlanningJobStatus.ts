import { useRef, useState } from "react";
import { apiGet } from "../../shared/api";
import { usePolling } from "../../shared/hooks/usePolling";

export type JobRead = { id: string; failed: boolean; lastSuccess?: number };

export function usePlanningJobStatus<T extends { id: string; state: string }>(
  job: T | null, apply: (value: T) => void, includeUnresolved = false,
) {
  const [read, setRead] = useState<JobRead>();
  const active = job && (["pending", "running"].includes(job.state) || (includeUnresolved && job.state === "unresolved"));
  const activeId = useRef<string | undefined>(undefined);
  activeId.current = active ? job.id : undefined;
  usePolling(async () => {
    const id = activeId.current;
    if (!id) return;
    try {
      const row = await apiGet<T>(`/planning/probes/${id}`);
      if (id !== activeId.current || row.id !== id) return;
      apply(row);
      setRead({ id, failed: false, lastSuccess: Date.now() });
    } catch {
      if (id === activeId.current) {
        setRead(previous => ({ id, failed: true, lastSuccess: previous?.id === id ? previous.lastSuccess : undefined }));
      }
    }
  }, { enabled: Boolean(active), intervalMs: 2000 });
  return read?.id === job?.id ? read : undefined;
}
