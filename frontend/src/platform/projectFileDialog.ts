import { openFileDialog, openSaveFileDialog } from "@/api/system";
import { suggestProjectFileName } from "@/api/preferences";
import type { ProjectNamingRule } from "@/types/preferences";

const INVALID_FILENAME_CHARS = /[\\/:*?"<>|\x00-\x1f]/g;
const UUID_LIKE_STEM =
  /^(?:[0-9a-f]{32}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$/i;

export function isUuidLikeProjectStem(stem: string): boolean {
  return UUID_LIKE_STEM.test(stem.trim());
}

export function extractDirectoryFromPath(rawPath?: string | null): string | undefined {
  if (!rawPath) {
    return undefined;
  }
  const trimmed = rawPath.trim();
  if (!trimmed) {
    return undefined;
  }
  const lastSlash = Math.max(trimmed.lastIndexOf("/"), trimmed.lastIndexOf("\\"));
  if (lastSlash < 0) {
    return undefined;
  }
  if (lastSlash === 0) {
    return trimmed.startsWith("/") ? "/" : undefined;
  }
  const dir = trimmed.slice(0, lastSlash);
  return dir.endsWith(":") ? `${dir}\\` : dir;
}

export function extractProjectDisplayName(rawPath?: string | null): string | null {
  if (!rawPath) {
    return null;
  }
  const trimmed = rawPath.trim();
  if (!trimmed) {
    return null;
  }
  const segments = trimmed.split(/[/\\]/);
  const fileName = segments[segments.length - 1] ?? "";
  if (!fileName) {
    return null;
  }
  const stem = fileName.toLowerCase().endsWith(".neo")
    ? fileName.slice(0, -4)
    : fileName;
  return stem.trim() ? stem.trim() : null;
}

export function buildSuggestedProjectFilename(options: {
  targetPath?: string | null;
  text?: string | null;
  isSaveAs?: boolean;
}): string {
  const existingName = extractProjectDisplayName(options.targetPath);
  if (existingName && !isUuidLikeProjectStem(existingName)) {
    return options.isSaveAs ? `${existingName}-副本.neo` : `${existingName}.neo`;
  }

  const firstLine = (options.text ?? "")
    .split(/\r?\n/)
    .map((line) => line.trim())
    .find((line) => line.length > 0);
  if (firstLine) {
    const cleaned = firstLine
      .replace(INVALID_FILENAME_CHARS, "")
      .replace(/\s+/g, " ")
      .replace(/^[.\s]+|[.\s]+$/g, "");
    const truncated = Array.from(cleaned).slice(0, 16).join("").trim();
    if (truncated) {
      return `${truncated}.neo`;
    }
  }

  return "未命名工程.neo";
}

export async function buildSuggestedProjectFilenameAsync(options: {
  targetPath?: string | null;
  targetDir?: string | null;
  text?: string | null;
  isSaveAs?: boolean;
  rule?: ProjectNamingRule | null;
}): Promise<string> {
  const rule = options.rule;
  if (rule?.mode === "fixed_counter" && rule.fixed_name.trim()) {
    const existingName = extractProjectDisplayName(options.targetPath);
    try {
      const response = await suggestProjectFileName({
        target_dir: options.targetDir ?? extractDirectoryFromPath(options.targetPath) ?? "",
        source_text: options.text ?? "",
        rule,
        existing_name: existingName,
        is_save_as: Boolean(options.isSaveAs),
      });
      if (response.suggested_name) return response.suggested_name;
    } catch {
      // Settings service may be temporarily unavailable; fall back to the
      // existing deterministic source-text rule rather than blocking save.
    }
  }
  return buildSuggestedProjectFilename(options);
}

function normalizeSelectedNeoSavePath(rawPath: string): string {
  const trimmed = rawPath.trim();
  return trimmed.toLowerCase().endsWith(".neo") ? trimmed : `${trimmed}.neo`;
}

export async function chooseNeoProjectFile(initialDir?: string): Promise<string | null> {
  const native = typeof window !== "undefined" ? window.neoTTS?.openProjectFileDialog : undefined;
  if (typeof native === "function") {
    return native(initialDir);
  }
  return openFileDialog(".neo", initialDir);
}

export async function chooseNeoProjectSavePath(
  initialDir?: string,
  suggestedName = "未命名工程.neo",
): Promise<string | null> {
  const native = typeof window !== "undefined" ? window.neoTTS?.saveProjectFileDialog : undefined;
  if (typeof native === "function") {
    const selected = await native(initialDir, suggestedName);
    if (selected === null) {
      return null;
    }
    if (typeof selected !== "string" || !selected.trim()) {
      throw new Error("系统保存对话框未返回有效路径，请重试");
    }
    return normalizeSelectedNeoSavePath(selected);
  }
  const selected = await openSaveFileDialog({
    initialDir,
    suggestedName,
    accept: ".neo",
  });
  if (!selected || !selected.trim()) {
    return null;
  }
  return normalizeSelectedNeoSavePath(selected);
}

export async function chooseLegacySessionFile(initialDir?: string): Promise<string | null> {
  return openFileDialog(".db", initialDir);
}
