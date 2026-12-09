<script setup lang="ts">
import { computed, ref } from "vue";
import { useRouter } from "vue-router";
import { Icon } from "@iconify/vue";
import { ElMessage, ElMessageBox } from "element-plus";
import { useProjectController } from "@/composables/useProjectController";

type PillMenuCommand =
  | { type: "new" }
  | { type: "open" }
  | { type: "open-recent"; path: string }
  | { type: "go-projects" }
  | { type: "save" }
  | { type: "save-as" }
  | { type: "rename" }
  | { type: "reimport-text" }
  | { type: "import-legacy" }
  | { type: "close" };

const router = useRouter();
const controller = useProjectController();
const dropdownOpen = ref(false);

const recentItems = computed(() => controller.recentProjects.value.slice(0, 5));

const isSyncing = computed(
  () =>
    controller.lifecycleState.value === "saving" ||
    controller.lifecycleState.value === "opening",
);

const switchBlockedByRender = computed(() => controller.renderJobActive.value);

const canCloseProject = computed(
  () =>
    !controller.busy.value &&
    !switchBlockedByRender.value &&
    (controller.hasBoundFile.value ||
      Boolean(controller.projectId.value) ||
      controller.dirty.value),
);

const tooltipText = computed(() => {
  const pathText = controller.targetPath.value || "尚未保存为 .neo 工程文件";
  const revText = `rev ${controller.saveRevision.value}`;
  if (controller.lifecycleState.value === "saving") {
    return `${pathText} (${revText} · 正在保存)`;
  }
  if (controller.lifecycleState.value === "opening") {
    return `${pathText} (${revText} · 正在打开)`;
  }
  if (controller.readOnly.value) {
    return `${pathText} (${revText} · 只读降级，仅支持播放/导出/另存为)`;
  }
  if (controller.dirty.value) {
    const staleHint = controller.lastSaveStale.value ? " · 捕获后有新变更" : "";
    return `${pathText} (${revText} · 有未保存修改${staleHint})`;
  }
  if (controller.hasBoundFile.value) {
    return `${pathText} (${revText} · 已保存)`;
  }
  return pathText;
});

function onVisibleChange(visible: boolean) {
  dropdownOpen.value = visible;
  if (visible) {
    void controller.refreshRecentProjects(5);
  }
}

async function handleReimportText() {
  if (controller.renderJobActive.value) {
    ElMessage.warning("渲染任务进行中，请先暂停或取消后再重新导入全文");
    return;
  }
  try {
    await ElMessageBox.confirm(
      "重新导入全文会用新的正文重建当前项目的工作区内容，已有的分段、参数与音频将被替换。是否继续？",
      "重新导入全文",
      {
        type: "warning",
        confirmButtonText: "继续导入",
        cancelButtonText: "取消",
      },
    );
  } catch {
    return;
  }
  void router.push("/text-input");
}

function handleCommand(command: PillMenuCommand) {
  switch (command.type) {
    case "reimport-text":
      void handleReimportText();
      return;
    case "rename":
      void controller.handleRenameProject();
      return;
    case "new":
      void controller.handleNewProject();
      return;
    case "open":
      void controller.handleOpenProject(router);
      return;
    case "open-recent":
      void controller.openProjectByPath(command.path, { router });
      return;
    case "go-projects":
      void router.push("/projects");
      return;
    case "save":
      void controller.handleSaveProject();
      return;
    case "save-as":
      void controller.handleSaveProjectAs();
      return;
    case "import-legacy":
      void controller.handleImportLegacy(router);
      return;
    case "close":
      void controller.handleCloseProject();
      return;
  }
}
</script>

<template>
  <el-dropdown
    trigger="click"
    placement="bottom"
    :disabled="controller.busy.value"
    @visible-change="onVisibleChange"
    @command="handleCommand"
  >
    <div class="inline-flex max-w-full items-center">
      <el-tooltip
        :content="tooltipText"
        placement="bottom"
        :disabled="dropdownOpen"
        :show-after="350"
      >
        <button
          type="button"
          class="group inline-flex h-8 max-w-[160px] md:max-w-[220px] lg:max-w-[280px] items-center gap-2 rounded-md px-3 text-xs font-medium transition-colors duration-150 bg-transparent text-foreground border border-border/70 hover:bg-secondary hover:border-border focus-visible:outline-none"
          :class="{
            'bg-secondary border-border': dropdownOpen && !controller.readOnly.value,
            'border-amber-400/40 bg-amber-500/10 hover:bg-amber-500/15 hover:border-amber-400/60': controller.readOnly.value,
          }"
          :disabled="controller.busy.value"
        >
          <Icon
            v-if="isSyncing"
            icon="uil:spinner-alt"
            width="14"
            height="14"
            class="shrink-0 animate-spin text-cta"
            aria-hidden="true"
          />
          <Icon
            v-else-if="controller.readOnly.value"
            icon="uil:lock"
            width="13"
            height="13"
            class="shrink-0 text-destructive"
            aria-hidden="true"
          />
          <span
            v-else-if="controller.dirty.value"
            class="h-1.5 w-1.5 shrink-0 rounded-full bg-warning"
            aria-hidden="true"
          />
          <span
            v-else-if="controller.hasBoundFile.value"
            class="h-1.5 w-1.5 shrink-0 rounded-full bg-success"
            aria-hidden="true"
          />
          <span
            v-else
            class="h-1.5 w-1.5 shrink-0 rounded-full border border-muted-fg/70"
            aria-hidden="true"
          />

          <span class="truncate">{{ controller.displayName.value }}</span>

          <span
            v-if="controller.readOnly.value"
            class="shrink-0 rounded bg-destructive/15 px-1 py-0.5 text-[10px] font-medium leading-none text-destructive"
          >
            只读
          </span>
          <span
            v-else-if="controller.lastSaveStale.value"
            class="hidden lg:inline-flex shrink-0 rounded bg-warning/15 px-1 py-0.5 text-[10px] font-medium leading-none text-warning"
          >
            有新变更
          </span>

          <Icon
            icon="uil:angle-down"
            width="14"
            height="14"
            class="shrink-0 text-muted-fg transition-transform duration-150"
            :class="{ 'rotate-180': dropdownOpen }"
            aria-hidden="true"
          />
        </button>
      </el-tooltip>
    </div>

    <template #dropdown>
      <el-dropdown-menu class="min-w-[260px] max-w-[320px]">
        <div class="border-b border-border/60 px-3 py-2">
          <div class="flex items-center justify-between gap-3">
            <span class="truncate text-xs font-semibold text-foreground">
              {{ controller.displayName.value }}
            </span>
            <span class="shrink-0 font-mono text-[11px] tabular-nums text-muted-fg">
              rev {{ controller.saveRevision.value }}
            </span>
          </div>
          <p class="mt-0.5 truncate text-[11px] text-muted-fg" :title="controller.targetPath.value || undefined">
            {{ controller.targetPath.value || "尚未保存为 .neo 工程文件" }}
          </p>
          <p v-if="switchBlockedByRender" class="mt-1 text-[11px] text-warning">
            渲染任务进行中，请先暂停或取消后再新建、打开或关闭工程
          </p>
        </div>

        <el-dropdown-item
          :command="{ type: 'new' }"
          :disabled="controller.busy.value || switchBlockedByRender"
          :title="switchBlockedByRender ? '渲染任务进行中，请先暂停或取消' : undefined"
        >
          <div class="flex w-full items-center gap-2">
            <Icon icon="uil:file-plus-alt" width="15" height="15" class="text-muted-fg" />
            <span>新建工程</span>
          </div>
        </el-dropdown-item>

        <el-dropdown-item
          :command="{ type: 'open' }"
          :disabled="controller.busy.value || switchBlockedByRender"
          :title="switchBlockedByRender ? '渲染任务进行中，请先暂停或取消' : undefined"
        >
          <div class="flex w-full items-center justify-between gap-4">
            <span class="flex items-center gap-2">
              <Icon icon="uil:folder-open" width="15" height="15" class="text-muted-fg" />
              <span>打开 .neo 工程...</span>
            </span>
            <kbd class="font-sans text-[11px] text-muted-fg">Ctrl+O</kbd>
          </div>
        </el-dropdown-item>

        <template v-if="recentItems.length > 0">
          <div class="mt-1 border-t border-border/50 px-3 pt-1.5 pb-0.5 text-[11px] font-medium text-muted-fg">
            最近打开
          </div>
          <el-dropdown-item
            v-for="item in recentItems"
            :key="item.path"
            :command="{ type: 'open-recent', path: item.path }"
            :disabled="controller.busy.value || switchBlockedByRender"
            :title="switchBlockedByRender ? '渲染任务进行中，请先暂停或取消' : item.path"
          >
            <div class="flex w-full items-center justify-between gap-3 min-w-0">
              <span class="flex items-center gap-2 min-w-0">
                <span
                  class="h-1.5 w-1.5 shrink-0 rounded-full"
                  :class="item.is_active ? 'bg-success' : 'bg-muted-fg/40'"
                />
                <span class="truncate text-xs">{{ item.name }}</span>
              </span>
              <span v-if="item.is_active" class="shrink-0 text-[10px] text-success">当前</span>
            </div>
          </el-dropdown-item>
        </template>

        <el-dropdown-item :command="{ type: 'go-projects' }" :disabled="controller.busy.value">
          <div class="flex w-full items-center gap-2 text-cta">
            <Icon icon="uil:apps" width="15" height="15" />
            <span>查看全部项目...</span>
          </div>
        </el-dropdown-item>

        <el-dropdown-item
          divided
          :command="{ type: 'save' }"
          :disabled="controller.busy.value || controller.readOnly.value"
        >
          <div class="flex w-full items-center justify-between gap-4">
            <span class="flex items-center gap-2">
              <Icon icon="uil:save" width="15" height="15" class="text-muted-fg" />
              <span>{{ controller.readOnly.value ? "保存（只读不可覆盖）" : "保存" }}</span>
            </span>
            <kbd class="font-sans text-[11px] text-muted-fg">Ctrl+S</kbd>
          </div>
        </el-dropdown-item>

        <el-dropdown-item :command="{ type: 'rename' }" :disabled="controller.renameBlocked.value" :title="!controller.hasBoundFile.value ? '请先保存工程' : undefined">
          <div class="flex w-full items-center justify-between gap-4">
            <span class="flex items-center gap-2">
              <Icon icon="uil:edit" width="15" height="15" class="text-muted-fg" />
              <span>重命名...</span>
            </span>
            <kbd class="font-sans text-[11px] text-muted-fg">F2</kbd>
          </div>
        </el-dropdown-item>
        <el-dropdown-item :command="{ type: 'save-as' }" :disabled="controller.busy.value">
          <div class="flex w-full items-center justify-between gap-4">
            <span class="flex items-center gap-2">
              <Icon icon="uil:file-copy-alt" width="15" height="15" class="text-muted-fg" />
              <span>另存为...</span>
            </span>
            <kbd class="font-sans text-[11px] text-muted-fg">Ctrl+Shift+S</kbd>
          </div>
        </el-dropdown-item>

        <el-dropdown-item
          divided
          :command="{ type: 'reimport-text' }"
          :disabled="controller.busy.value || switchBlockedByRender"
          :title="switchBlockedByRender ? '渲染任务进行中，请先暂停或取消' : undefined"
        >
          <div class="flex w-full items-center gap-2">
            <Icon icon="uil:edit-alt" width="15" height="15" class="text-muted-fg" />
            <span>重新导入全文...</span>
          </div>
        </el-dropdown-item>

        <el-dropdown-item
          divided
          :command="{ type: 'import-legacy' }"
          :disabled="controller.busy.value || switchBlockedByRender"
          :title="switchBlockedByRender ? '渲染任务进行中，请先暂停或取消' : undefined"
        >
          <div class="flex w-full items-center gap-2">
            <Icon icon="uil:import" width="15" height="15" class="text-muted-fg" />
            <span>导入旧版工程 (.db)...</span>
          </div>
        </el-dropdown-item>

        <el-dropdown-item
          :command="{ type: 'close' }"
          :disabled="!canCloseProject"
          :title="switchBlockedByRender ? '渲染任务进行中，请先暂停或取消' : undefined"
        >
          <div class="flex w-full items-center gap-2 text-destructive/85">
            <Icon icon="uil:times-circle" width="15" height="15" />
            <span>关闭当前工程</span>
          </div>
        </el-dropdown-item>
      </el-dropdown-menu>
    </template>
  </el-dropdown>
</template>
