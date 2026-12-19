<script setup lang="ts">
import { computed, onActivated, onMounted, ref, watch } from "vue";
import { useRouter } from "vue-router";
import { ElMessage, ElMessageBox } from "element-plus";
import { Icon } from "@iconify/vue";

import {
  clearMissingRecentProjects,
  deleteProjectFile,
  discoverProjects,
  getRecentProjects,
  pinRecentProject,
  removeRecentProject,
} from "@/api/projects";
import {
  filterProjectListItems,
  formatProjectFileSize,
  formatRelativeProjectTime,
  mergeProjectListItems,
  type ProjectListFilterTab,
} from "@/components/project/projectLibraryViewModel";
import { useAppSettings } from "@/composables/useAppSettings";
import { useProjectController } from "@/composables/useProjectController";
import { useSettingsDialog } from "@/composables/useSettingsDialog";
import { useErrorPresenter } from "@/composables/useErrorPresenter";
import {
  resolveAbsolutePathForFile,
  supportsNativeFilePathBridge,
} from "@/platform/fileSelection";
import type { ProjectListItem } from "@/types/projects";

type RowCommand = "open" | "pin" | "copy-path" | "remove-recent" | "delete-file";

const router = useRouter();
const appSettings = useAppSettings();
const controller = useProjectController();
const { presentError } = useErrorPresenter();
const { openSettings } = useSettingsDialog();

const recentItems = ref<ProjectListItem[]>([]);
const discoveredItems = ref<ProjectListItem[]>([]);
const missingCount = ref(0);
const discoverTruncated = ref(false);
const activeTab = ref<ProjectListFilterTab>("all");
const searchQuery = ref("");
const isLoading = ref(false);
const isRefreshing = ref(false);
const isUpdatingPref = ref(false);
const isDraggingNeoFile = ref(false);
const supportsFileDrop = computed(() => supportsNativeFilePathBridge());

const mergedItems = computed(() =>
  mergeProjectListItems(recentItems.value, discoveredItems.value),
);

const tabCounts = computed(() => ({
  all: mergedItems.value.length,
  recent: mergedItems.value.filter(
    (item) => item.source === "recent" || item.source === "both",
  ).length,
  discovered: mergedItems.value.filter(
    (item) => item.source === "discovered" || item.source === "both",
  ).length,
}));

const filteredItems = computed(() =>
  filterProjectListItems(mergedItems.value, activeTab.value, searchQuery.value),
);

const welcomeChecked = computed({
  get: () => controller.showWelcomeOnCleanStart.value,
  set: (value: boolean) => {
    void updateWelcomePreference(value);
  },
});

async function loadProjects(showSpinner = true) {
  if (showSpinner) {
    isLoading.value = true;
  } else {
    isRefreshing.value = true;
  }
  try {
    const [recentResult, discoverResult] = await Promise.all([
      getRecentProjects({ limit: 30, include_missing: true }),
      discoverProjects(),
    ]);
    recentItems.value = recentResult.items;
    missingCount.value = recentResult.missing_count;
    discoveredItems.value = discoverResult.items;
    discoverTruncated.value = discoverResult.truncated;
  } catch (error) {
    presentError(error, { operation: "加载工程列表", surface: "toast" });
  } finally {
    isLoading.value = false;
    isRefreshing.value = false;
  }
}

let skipFirstActivated = true;
onMounted(() => {
  void controller.loadLibraryConfig();
  void loadProjects(true);
});
onActivated(() => {
  if (skipFirstActivated) {
    skipFirstActivated = false;
    return;
  }
  // 切回 KeepAlive 缓存的启动台时静默刷新列表，避免整页闪烁。
  void controller.loadLibraryConfig();
  void loadProjects(false);
});
watch(controller.projectListRevision, () => void loadProjects(false));
watch(
  () => appSettings.libraryConfig.value,
  (next, prev) => {
    if (!next || !prev) return;
    if (
      next.default_projects_dir === prev.default_projects_dir &&
      next.scan_depth === prev.scan_depth &&
      next.scan_dirs.length === prev.scan_dirs.length &&
      next.scan_dirs.every((dir, idx) => dir === prev.scan_dirs[idx])
    ) {
      return;
    }
    void controller.loadLibraryConfig();
    void loadProjects(false);
  },
);

function canOpenItem(item: ProjectListItem): boolean {
  return (
    item.exists &&
    item.health !== "missing" &&
    item.health !== "corrupt" &&
    item.health !== "unsupported_version" &&
    item.health !== "invalid"
  );
}

async function handleRowClick(item: ProjectListItem) {
  if (!canOpenItem(item) || controller.busy.value || controller.renderJobActive.value) {
    if (controller.renderJobActive.value) {
      ElMessage.warning("后台渲染任务进行中，请先暂停或取消后再打开工程");
    }
    return;
  }
  await controller.openProjectByPath(item.path, { router });
}

async function handleTogglePin(item: ProjectListItem) {
  try {
    await pinRecentProject(item.path, !item.pinned);
    await loadProjects(false);
    void controller.refreshRecentProjects();
  } catch (error) {
    presentError(error, { operation: "工程列表操作", surface: "toast" });
  }
}

async function handleRemoveRecent(item: ProjectListItem) {
  try {
    await removeRecentProject(item.path);
    ElMessage.success("已从最近列表移除（本地 .neo 文件未删除）");
    await loadProjects(false);
    void controller.refreshRecentProjects();
  } catch (error) {
    presentError(error, { operation: "工程列表操作", surface: "toast" });
  }
}

function normalizePathForCompare(rawPath: string): string {
  return rawPath.trim().replace(/\\/g, "/").toLowerCase();
}

function canShowRemoveRecent(item: ProjectListItem): boolean {
  if (item.health === "missing") {
    return true;
  }
  if (item.source === "recent") {
    return true;
  }
  // 位于扫描目录中的工程在「全部」视图下只隐藏历史记录仍会被磁盘扫描带回，仅在「最近打开」Tab 展示移除历史
  return item.source === "both" && activeTab.value === "recent";
}

async function handleDeleteProject(item: ProjectListItem) {
  if (controller.busy.value || controller.renderJobActive.value) {
    if (controller.renderJobActive.value) {
      ElMessage.warning("后台渲染任务进行中，请先暂停或取消后再删除工程");
    }
    return;
  }
  try {
    await ElMessageBox.confirm(
      `确定将工程「${item.name}」对应的本地 .neo 文件移入回收站并从列表中移除吗？\n${item.path}`,
      "删除工程",
      {
        type: "warning",
        confirmButtonText: "移入回收站",
        cancelButtonText: "取消",
        closeOnClickModal: false,
        closeOnPressEscape: false,
        lockScroll: false,
      },
    );
  } catch {
    return;
  }

  try {
    const result = await deleteProjectFile(item.path);
    const targetKey = normalizePathForCompare(item.path);
    recentItems.value = recentItems.value.filter(
      (entry) => normalizePathForCompare(entry.path) !== targetKey,
    );
    discoveredItems.value = discoveredItems.value.filter(
      (entry) => normalizePathForCompare(entry.path) !== targetKey,
    );
    ElMessage.success(result.recycled ? "已将工程移入回收站" : "已删除工程文件");
    await loadProjects(false);
    void controller.refreshRecentProjects();
  } catch (error) {
    presentError(error, { operation: "删除工程", surface: "toast" });
  }
}

async function handleClearMissing() {
  try {
    const result = await clearMissingRecentProjects();
    ElMessage.success(`已清理 ${result.removed_count} 条失效记录（未删除本地文件）`);
    await loadProjects(false);
    void controller.refreshRecentProjects();
  } catch (error) {
    presentError(error, { operation: "工程列表操作", surface: "toast" });
  }
}

async function handleCopyPath(item: ProjectListItem) {
  try {
    if (typeof navigator !== "undefined" && navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(item.path);
      ElMessage.success("已复制工程路径");
      return;
    }
    ElMessage.info(item.path);
  } catch {
    ElMessage.info(item.path);
  }
}

function handleRowCommand(command: RowCommand, item: ProjectListItem) {
  switch (command) {
    case "open":
      void handleRowClick(item);
      return;
    case "pin":
      void handleTogglePin(item);
      return;
    case "copy-path":
      void handleCopyPath(item);
      return;
    case "remove-recent":
      void handleRemoveRecent(item);
      return;
    case "delete-file":
      void handleDeleteProject(item);
      return;
  }
}

async function updateWelcomePreference(nextValue: boolean) {
  if (isUpdatingPref.value) return;
  isUpdatingPref.value = true;
  try {
    await controller.saveLibraryConfig({ show_welcome_on_clean_start: nextValue });
  } catch (error) {
    presentError(error, { operation: "工程列表操作", surface: "toast" });
  } finally {
    isUpdatingPref.value = false;
  }
}

function handleDragOver(event: DragEvent) {
  if (!supportsFileDrop.value) return;
  event.preventDefault();
  isDraggingNeoFile.value = true;
}

function handleDragLeave() {
  isDraggingNeoFile.value = false;
}

async function handleDrop(event: DragEvent) {
  isDraggingNeoFile.value = false;
  if (!supportsFileDrop.value) return;
  const files = event.dataTransfer?.files;
  if (!files || files.length === 0) return;
  const dropped = Array.from(files).find((file) =>
    file.name.toLowerCase().endsWith(".neo"),
  );
  if (!dropped) {
    ElMessage.warning("请拖入有效的 .neo 工程文件");
    return;
  }
  const absPath = resolveAbsolutePathForFile(dropped);
  if (!absPath) {
    ElMessage.warning("无法解析拖入文件的本地路径，请使用“打开本地 .neo 工程”");
    return;
  }
  await controller.openProjectByPath(absPath, { router });
}

function formatMetaSummary(item: ProjectListItem): string {
  const parts: string[] = [];
  if (item.segment_count != null) {
    parts.push(`${item.segment_count} 段`);
  }
  if (item.model_id) {
    parts.push(item.model_id);
  }
  const sizeLabel = formatProjectFileSize(item.file_size_bytes);
  if (sizeLabel) {
    parts.push(sizeLabel);
  }
  return parts.join(" · ");
}

function formatTimeSummary(item: ProjectListItem): string {
  return formatRelativeProjectTime(item.last_opened_at ?? item.file_modified_at);
}
</script>

<template>
  <div
    class="max-w-[1200px] mx-auto px-4 lg:px-8 py-6 min-h-[calc(100vh-3.5rem)] flex flex-col gap-5 transition-all"
    :class="{ 'ring-2 ring-cta/40 ring-inset rounded-card': isDraggingNeoFile }"
    @dragover="handleDragOver"
    @dragleave="handleDragLeave"
    @drop="handleDrop"
  >
    <!-- 顶部标题与检索 -->
    <header class="flex flex-wrap items-center justify-between gap-4">
      <div>
        <h1 class="text-xl font-bold tracking-tight text-foreground">项目</h1>
        <p class="mt-0.5 text-xs text-muted-fg">
          选择已有工程继续配音，或直接新建文稿开始合成
        </p>
      </div>

      <div class="flex flex-wrap items-center gap-2.5">
        <el-input
          v-model="searchQuery"
          placeholder="搜索工程名、正文内容或路径..."
          clearable
          size="small"
          class="!w-60 sm:!w-72"
        >
          <template #prefix>
            <Icon icon="uil:search" width="14" height="14" class="text-muted-fg" />
          </template>
        </el-input>

        <el-button size="small" @click="openSettings('storage')">
          <Icon icon="uil:folder" width="14" height="14" class="mr-1.5" />
          工程目录设置
        </el-button>
      </div>
    </header>

    <!-- 快捷动作入口 -->
    <section class="space-y-2">
      <div class="grid grid-cols-1 gap-4 md:grid-cols-2">
        <button
          type="button"
          class="group flex items-center justify-between gap-4 rounded-card border border-border bg-card p-4 text-left shadow-card transition-all duration-150 hover:border-cta/50 hover:shadow-card-hover focus-visible:outline-none animate-fall disabled:opacity-50 disabled:cursor-not-allowed"
          :disabled="controller.busy.value || controller.renderJobActive.value"
          :title="controller.renderJobActive.value ? '渲染任务进行中，请先暂停或取消' : undefined"
          @click="controller.handleNewProject(router)"
        >
          <div class="flex items-center gap-3.5 min-w-0">
            <div class="flex h-10 w-10 shrink-0 items-center justify-center rounded-btn bg-cta/10 text-cta">
              <Icon icon="uil:plus" width="22" height="22" />
            </div>
            <div class="min-w-0">
              <div class="text-sm font-semibold text-foreground group-hover:text-cta transition-colors">
                新建配音文稿
              </div>
              <p class="mt-0.5 truncate text-xs text-muted-fg">
                直接进入文本输入页，随时可保存为 .neo 工程
              </p>
            </div>
          </div>
          <Icon
            icon="uil:arrow-right"
            width="18"
            height="18"
            class="shrink-0 text-muted-fg transition-transform group-hover:translate-x-0.5 group-hover:text-cta"
          />
        </button>

        <button
          type="button"
          class="group flex items-center justify-between gap-4 rounded-card border border-border bg-card p-4 text-left shadow-card transition-all duration-150 hover:border-foreground/25 hover:shadow-card-hover focus-visible:outline-none animate-fall disabled:opacity-50 disabled:cursor-not-allowed"
          :disabled="controller.busy.value || controller.renderJobActive.value"
          :title="controller.renderJobActive.value ? '渲染任务进行中，请先暂停或取消' : undefined"
          @click="controller.handleOpenProject(router)"
        >
          <div class="flex items-center gap-3.5 min-w-0">
            <div class="flex h-10 w-10 shrink-0 items-center justify-center rounded-btn bg-secondary text-foreground">
              <Icon icon="uil:folder-open" width="20" height="20" />
            </div>
            <div class="min-w-0">
              <div class="flex items-center gap-2">
                <span class="text-sm font-semibold text-foreground">打开本地 .neo 工程...</span>
                <kbd class="hidden sm:inline rounded border border-border bg-secondary/70 px-1.5 py-0.5 font-sans text-[10px] font-normal text-muted-fg">
                  Ctrl+O
                </kbd>
              </div>
              <p class="mt-0.5 truncate text-xs text-muted-fg">
                从任意文件夹浏览选择 .neo 文件{{ supportsFileDrop ? "，或直接拖拽到此处" : "" }}
              </p>
            </div>
          </div>
          <Icon
            icon="uil:angle-right"
            width="18"
            height="18"
            class="shrink-0 text-muted-fg transition-transform group-hover:translate-x-0.5"
          />
        </button>
      </div>

      <div class="flex justify-end">
        <button
          type="button"
          class="inline-flex items-center gap-1 text-xs text-muted-fg transition-colors hover:text-foreground disabled:opacity-50"
          :disabled="controller.busy.value || controller.renderJobActive.value"
          :title="controller.renderJobActive.value ? '渲染任务进行中，请先暂停或取消' : undefined"
          @click="controller.handleImportLegacy(router)"
        >
          <Icon icon="uil:import" width="13" height="13" />
          <span>导入旧版 session.db 工程...</span>
        </button>
      </div>
    </section>

    <!-- 紧凑结构化工程列表 -->
    <section class="flex-1 min-h-[300px] flex flex-col overflow-hidden rounded-card border border-border bg-card shadow-card animate-fall">
      <div class="flex flex-wrap items-center justify-between gap-3 border-b border-border/70 px-4 py-2.5">
        <div class="flex items-center gap-1">
          <button
            v-for="tab in ([
              { key: 'all', label: '全部', count: tabCounts.all },
              { key: 'recent', label: '最近打开', count: tabCounts.recent },
              { key: 'discovered', label: '工程目录', count: tabCounts.discovered },
            ] as const)"
            :key="tab.key"
            type="button"
            class="rounded-btn px-2.5 py-1 text-xs font-medium transition-colors"
            :class="
              activeTab === tab.key
                ? 'bg-secondary text-foreground'
                : 'text-muted-fg hover:bg-secondary/50 hover:text-foreground'
            "
            @click="activeTab = tab.key"
          >
            {{ tab.label }}
            <span class="ml-1 tabular-nums text-[11px] opacity-75">({{ tab.count }})</span>
          </button>
        </div>

        <div class="flex items-center gap-2">
          <button
            v-if="missingCount > 0"
            type="button"
            class="inline-flex items-center gap-1 rounded-btn border border-border px-2.5 py-1 text-xs text-muted-fg transition-colors hover:border-destructive/40 hover:text-destructive"
            @click="handleClearMissing"
          >
            <Icon icon="uil:trash-alt" width="13" height="13" />
            <span>清理失效记录 ({{ missingCount }})</span>
          </button>

          <button
            type="button"
            class="inline-flex items-center gap-1.5 rounded-btn border border-border px-2.5 py-1 text-xs text-muted-fg transition-colors hover:bg-secondary/60 hover:text-foreground"
            :disabled="isLoading || isRefreshing"
            @click="loadProjects(false)"
          >
            <Icon
              icon="uil:refresh"
              width="13"
              height="13"
              :class="{ 'animate-spin': isRefreshing }"
            />
            <span>刷新列表</span>
          </button>
        </div>
      </div>

      <div
        v-if="discoverTruncated"
        class="border-b border-warning/20 bg-warning/10 px-4 py-1.5 text-xs text-warning"
      >
        工程目录下文件数量超过单次扫描上限，仅展示前 500 个项目，可使用上方搜索缩小范围。
      </div>

      <!-- 列表主体 -->
      <div v-if="isLoading" class="divide-y divide-border/50 p-4 space-y-3">
        <div
          v-for="n in 4"
          :key="n"
          class="flex items-center justify-between gap-4 pt-3 first:pt-0 animate-pulse"
        >
          <div class="flex-1 space-y-2">
            <div class="h-4 w-48 rounded bg-secondary" />
            <div class="h-3 w-80 rounded bg-secondary/70" />
          </div>
          <div class="h-4 w-24 rounded bg-secondary/70" />
        </div>
      </div>

      <div
        v-else-if="filteredItems.length === 0"
        class="flex flex-1 flex-col items-center justify-center px-6 py-12 text-center"
      >
        <Icon icon="uil:folder-open" width="32" height="32" class="text-muted-fg/50" />
        <p class="mt-3 text-sm font-medium text-foreground">
          {{ searchQuery.trim() ? "没有匹配的工程" : "暂无 .neo 工程" }}
        </p>
        <p class="mt-1 max-w-md text-xs text-muted-fg">
          {{
            searchQuery.trim()
              ? "试试更换关键词，或清空搜索条件查看全部工程。"
              : "点击上方「新建配音文稿」开始合成，或在「工程目录设置」中添加存放已有 .neo 的目录。"
          }}
        </p>
      </div>

      <ul v-else class="flex-1 divide-y divide-border/50 overflow-y-auto scrollbar-thin">
        <li
          v-for="item in filteredItems"
          :key="item.path"
          class="group flex items-center justify-between gap-4 px-4 py-3 transition-colors"
          :class="[
            canOpenItem(item)
              ? 'cursor-pointer hover:bg-secondary/50'
              : 'opacity-70 bg-muted/20',
          ]"
          @click="handleRowClick(item)"
        >
          <div class="flex min-w-0 flex-1 items-start gap-3">
            <button
              type="button"
              class="mt-0.5 shrink-0 rounded p-1 transition-colors hover:bg-secondary"
              :class="item.pinned ? 'text-warning' : 'text-muted-fg/50 hover:text-warning'"
              :title="item.pinned ? '取消置顶' : '置顶工程'"
              :disabled="item.health === 'missing' && item.source === 'discovered'"
              @click.stop="handleTogglePin(item)"
            >
              <Icon
                :icon="item.pinned ? 'uis:star' : 'uil:star'"
                width="15"
                height="15"
              />
            </button>

            <div class="min-w-0 flex-1">
              <div class="flex flex-wrap items-center gap-2">
                <span class="truncate text-sm font-medium text-foreground">
                  {{ item.name }}
                </span>

                <span
                  v-if="item.is_active"
                  class="rounded border border-success/30 bg-success/10 px-1.5 py-0.5 text-[10px] font-medium leading-none text-success"
                >
                  当前打开
                </span>
                <span
                  v-if="item.health === 'missing'"
                  class="rounded border border-destructive/30 bg-destructive/10 px-1.5 py-0.5 text-[10px] font-medium leading-none text-destructive"
                >
                  文件已移动或缺失
                </span>
                <span
                  v-else-if="item.health === 'corrupt'"
                  class="rounded border border-destructive/30 bg-destructive/10 px-1.5 py-0.5 text-[10px] font-medium leading-none text-destructive"
                >
                  文件损坏
                </span>
                <span
                  v-else-if="item.health === 'unsupported_version'"
                  class="rounded border border-warning/30 bg-warning/10 px-1.5 py-0.5 text-[10px] font-medium leading-none text-warning"
                >
                  版本不支持
                </span>
                <span
                  v-else-if="item.health === 'locked'"
                  class="rounded border border-warning/30 bg-warning/10 px-1.5 py-0.5 text-[10px] font-medium leading-none text-warning"
                >
                  正被占用
                </span>
                <span
                  v-else-if="item.model_resolution_status === 'read_only_degraded'"
                  class="rounded border border-warning/30 bg-warning/10 px-1.5 py-0.5 text-[10px] font-medium leading-none text-warning"
                >
                  只读
                </span>
              </div>

              <p
                v-if="item.health === 'missing'"
                class="mt-1 truncate text-xs text-muted-fg"
                :title="item.path"
              >
                原路径不存在：{{ item.path }}
              </p>
              <p
                v-else-if="item.health !== 'ok' && item.health_message"
                class="mt-1 truncate text-xs text-muted-fg"
                :title="item.path"
              >
                {{ item.health_message }} · {{ item.path }}
              </p>
              <p
                v-else-if="item.text_preview"
                class="mt-1 truncate text-xs text-foreground/80"
              >
                “{{ item.text_preview }}”
              </p>
              <p
                v-else
                class="mt-1 truncate text-xs text-muted-fg"
                :title="item.path"
              >
                {{ item.path }}
              </p>

              <p
                v-if="item.health === 'ok' && item.text_preview"
                class="mt-0.5 truncate font-mono text-[11px] text-muted-fg/80"
                :title="item.path"
              >
                {{ item.path }}
              </p>
            </div>
          </div>

          <div class="flex shrink-0 items-center gap-3">
            <div class="hidden sm:flex flex-col items-end gap-0.5 text-[11px] text-muted-fg tabular-nums">
              <span v-if="formatMetaSummary(item)">{{ formatMetaSummary(item) }}</span>
              <span v-if="formatTimeSummary(item)">{{ formatTimeSummary(item) }}</span>
            </div>

            <button
              v-if="item.health === 'missing'"
              type="button"
              class="rounded border border-border px-2 py-1 text-xs text-muted-fg transition-colors hover:border-destructive/40 hover:text-destructive"
              @click.stop="handleRemoveRecent(item)"
            >
              移除记录
            </button>

            <el-dropdown
              trigger="click"
              placement="bottom-end"
              @command="(cmd: RowCommand) => handleRowCommand(cmd, item)"
            >
              <button
                type="button"
                class="flex h-7 w-7 items-center justify-center rounded-btn text-muted-fg transition-colors hover:bg-secondary hover:text-foreground"
                aria-label="更多工程操作"
                @click.stop
              >
                <Icon icon="uil:ellipsis-h" width="16" height="16" />
              </button>

              <template #dropdown>
                <el-dropdown-menu>
                  <el-dropdown-item
                    command="open"
                    :disabled="!canOpenItem(item) || controller.renderJobActive.value"
                  >
                    打开工程
                  </el-dropdown-item>
                  <el-dropdown-item
                    command="pin"
                    :disabled="item.health === 'missing' && item.source === 'discovered'"
                  >
                    {{ item.pinned ? "取消置顶" : "置顶" }}
                  </el-dropdown-item>
                  <el-dropdown-item command="copy-path">
                    复制路径
                  </el-dropdown-item>
                  <el-dropdown-item
                    v-if="canShowRemoveRecent(item)"
                    divided
                    command="remove-recent"
                  >
                    <span class="text-muted-fg">从最近列表移除</span>
                  </el-dropdown-item>
                  <el-dropdown-item
                    v-if="item.exists && item.health !== 'missing'"
                    :divided="!canShowRemoveRecent(item)"
                    command="delete-file"
                    :disabled="controller.busy.value || controller.renderJobActive.value"
                  >
                    <span class="text-destructive/85">删除工程（移入回收站）</span>
                  </el-dropdown-item>
                </el-dropdown-menu>
              </template>
            </el-dropdown>
          </div>
        </li>
      </ul>
    </section>

    <!-- 底部启动偏好栏 -->
    <footer class="flex flex-wrap items-center justify-between gap-3 px-1 text-xs text-muted-fg">
      <label class="inline-flex cursor-pointer items-center gap-2 select-none">
        <el-checkbox
          v-model="welcomeChecked"
          :disabled="isUpdatingPref"
          size="small"
        />
        <span>没有未结束工作区时，启动应用默认显示此项目启动台</span>
      </label>

      <button
        type="button"
        class="inline-flex max-w-full items-center gap-1.5 truncate transition-colors hover:text-foreground"
        :title="controller.defaultProjectsDir.value || undefined"
        @click="openSettings('storage')"
      >
        <span>默认保存目录：</span>
        <span class="max-w-[320px] truncate font-mono text-[11px]">
          {{ controller.defaultProjectsDir.value || "加载中..." }}
        </span>
      </button>
    </footer>
  </div>
</template>
