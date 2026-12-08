export function reviewDecision(status: string, validity: string, failedSamples?: number) {
  if (status === "approved") return { decision: "revoke" } as const;
  if (validity !== "partial") return { decision: "approve" } as const;
  const count = failedSamples == null ? "" : `（失败样本 ${failedSamples} 个）`;
  if (!window.confirm(`该报告部分有效${count}。确认将现有结果录入有效历史？`)) return null;
  return { decision: "approve", accept_partial: true } as const;
}
