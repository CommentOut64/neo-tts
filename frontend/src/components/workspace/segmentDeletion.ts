import { h, ref } from "vue";
import { ElMessageBox, ElCheckbox } from "element-plus";

const STORAGE_KEY = "workspace.autoDeleteEmptySegments";

function isMessageBoxCancel(error: unknown): boolean {
  return error === "cancel" || error === "close";
}

export function isAutoDeleteSuppressed(): boolean {
  return localStorage.getItem(STORAGE_KEY) === "1";
}

export function setAutoDeleteSuppressed(value: boolean): void {
  if (value) {
    localStorage.setItem(STORAGE_KEY, "1");
  } else {
    localStorage.removeItem(STORAGE_KEY);
  }
}

export async function confirmSegmentDeletion(
  candidateCount: number,
): Promise<boolean> {
  if (isAutoDeleteSuppressed()) {
    return true;
  }

  const checked = ref(false);
  const message = h("div", [
    h(
      "p",
      `检测到 ${candidateCount} 个段的内容将被移除，是否确认删除？`,
    ),
    h(
      "label",
      {
        style:
          "display: flex; align-items: center; gap: 6px; margin-top: 12px; cursor: pointer;",
      },
      [
        h(ElCheckbox, {
          modelValue: checked.value,
          "onUpdate:modelValue": (val: string | number | boolean) => {
            checked.value = Boolean(val);
          },
        }),
        h("span", { style: "font-size: 13px;" }, "以后默认删除，不再提醒"),
      ],
    ),
  ]);

  try {
    await ElMessageBox({
      title: "确认删除段落",
      message,
      confirmButtonText: "删除",
      cancelButtonText: "取消",
      type: "warning",
      closeOnClickModal: false,
      closeOnPressEscape: false,
      lockScroll: false,
    });

    if (checked.value) {
      setAutoDeleteSuppressed(true);
    }
    return true;
  } catch (error) {
    if (isMessageBoxCancel(error)) {
      return false;
    }
    throw error;
  }
}
