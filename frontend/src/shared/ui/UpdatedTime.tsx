type UpdatedTimeProps = {
  updatedAt?: string | null;
  reviewedAt?: string | null;
  createdAt?: string | null;
};

export function UpdatedTime({ updatedAt, reviewedAt, createdAt }: UpdatedTimeProps) {
  const candidates = [
    [updatedAt, "更新时间"],
    [reviewedAt, "使用最近审核时间"],
    [createdAt, "使用创建时间"],
  ] as const;
  for (const [value, label] of candidates) {
    if (!value || !Number.isFinite(Date.parse(value))) continue;
    return <time dateTime={value} title={label}>{new Date(value).toLocaleString("zh-CN")}</time>;
  }
  return <>暂无记录</>;
}
