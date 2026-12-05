import type { ProjectListItem } from "@/types/projects";

export type ProjectListFilterTab = "all" | "recent" | "discovered";

function normalizePathKey(rawPath: string): string {
  return rawPath.trim().replace(/\\/g, "/").toLowerCase();
}

function getSortTimestamp(item: ProjectListItem): string {
  return item.last_opened_at ?? item.file_modified_at ?? "";
}

export function mergeProjectListItems(
  recentItems: ProjectListItem[],
  discoveredItems: ProjectListItem[],
): ProjectListItem[] {
  const byPath = new Map<string, ProjectListItem>();

  for (const recent of recentItems) {
    byPath.set(normalizePathKey(recent.path), { ...recent });
  }

  for (const discovered of discoveredItems) {
    const key = normalizePathKey(discovered.path);
    const existing = byPath.get(key);
    if (!existing) {
      byPath.set(key, { ...discovered });
      continue;
    }

    byPath.set(key, {
      ...discovered,
      project_id: discovered.project_id ?? existing.project_id,
      save_revision: discovered.save_revision ?? existing.save_revision,
      segment_count: discovered.segment_count ?? existing.segment_count,
      text_preview: discovered.text_preview ?? existing.text_preview,
      search_text: discovered.search_text ?? existing.search_text ?? null,
      model_id: discovered.model_id ?? existing.model_id,
      preset_id: discovered.preset_id ?? existing.preset_id,
      last_opened_at: existing.last_opened_at ?? discovered.last_opened_at,
      last_action: existing.last_action ?? discovered.last_action,
      pinned: existing.pinned || discovered.pinned,
      is_active: existing.is_active || discovered.is_active,
      source: "both",
    });
  }

  return Array.from(byPath.values()).sort((left, right) => {
    if (left.is_active !== right.is_active) {
      return left.is_active ? -1 : 1;
    }
    if (left.pinned !== right.pinned) {
      return left.pinned ? -1 : 1;
    }
    return getSortTimestamp(right).localeCompare(getSortTimestamp(left));
  });
}

export function filterProjectListItems(
  items: ProjectListItem[],
  tab: ProjectListFilterTab,
  query: string,
): ProjectListItem[] {
  const tabFiltered = items.filter((item) => {
    if (tab === "recent") {
      return item.source === "recent" || item.source === "both";
    }
    if (tab === "discovered") {
      return item.source === "discovered" || item.source === "both";
    }
    return true;
  });

  const normalizedQuery = query.trim().toLowerCase();
  if (!normalizedQuery) {
    return tabFiltered;
  }

  return tabFiltered.filter((item) => {
    const haystack = [
      item.name,
      item.file_name,
      item.text_preview ?? "",
      item.search_text ?? "",
      item.path,
      item.model_id ?? "",
    ]
      .join(" ")
      .toLowerCase();
    return haystack.includes(normalizedQuery);
  });
}

export function formatProjectFileSize(bytes: number | null | undefined): string {
  if (bytes == null || !Number.isFinite(bytes) || bytes < 0) {
    return "";
  }
  if (bytes < 1024) {
    return `${Math.round(bytes)} B`;
  }
  if (bytes < 1024 * 1024) {
    return `${(bytes / 1024).toFixed(1)} KB`;
  }
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

function padTwo(value: number): string {
  return String(value).padStart(2, "0");
}

export function formatRelativeProjectTime(
  iso: string | null | undefined,
  nowMs = Date.now(),
): string {
  if (!iso) {
    return "";
  }
  const targetMs = Date.parse(iso);
  if (!Number.isFinite(targetMs)) {
    return "";
  }

  const diffMs = nowMs - targetMs;
  if (diffMs < 60_000) {
    return "刚刚";
  }

  const nowDate = new Date(nowMs);
  const targetDate = new Date(targetMs);
  const startOfToday = new Date(
    nowDate.getFullYear(),
    nowDate.getMonth(),
    nowDate.getDate(),
  ).getTime();
  const startOfYesterday = startOfToday - 24 * 3_600_000;

  if (targetMs >= startOfToday) {
    if (diffMs < 3_600_000) {
      return `${Math.max(1, Math.floor(diffMs / 60_000))} 分钟前`;
    }
    return `${Math.floor(diffMs / 3_600_000)} 小时前`;
  }

  const hm = `${padTwo(targetDate.getHours())}:${padTwo(targetDate.getMinutes())}`;
  if (targetMs >= startOfYesterday) {
    return `昨天 ${hm}`;
  }

  if (targetDate.getFullYear() === nowDate.getFullYear()) {
    return `${padTwo(targetDate.getMonth() + 1)}-${padTwo(targetDate.getDate())} ${hm}`;
  }

  return `${targetDate.getFullYear()}-${padTwo(targetDate.getMonth() + 1)}-${padTwo(targetDate.getDate())}`;
}

export function extractReadableErrorMessage(error: unknown): string {
  if (error instanceof Error && error.message.trim().length > 0) {
    return error.message;
  }
  if (error && typeof error === "object") {
    const candidate = error as {
      message?: unknown;
      response?: { data?: { error?: { message?: unknown }; detail?: unknown } };
    };
    const envelopeMsg = candidate.response?.data?.error?.message;
    if (typeof envelopeMsg === "string" && envelopeMsg.trim().length > 0) {
      return envelopeMsg;
    }
    const detail = candidate.response?.data?.detail;
    if (typeof detail === "string" && detail.trim().length > 0) {
      return detail;
    }
    if (typeof candidate.message === "string" && candidate.message.trim().length > 0) {
      return candidate.message;
    }
  }
  return String(error);
}
