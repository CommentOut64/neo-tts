import { ElMessageBox } from "element-plus";

export type UnsavedProjectAction = "save" | "discard" | "cancel";

export async function confirmUnsavedProjectChanges(options: {
  dirty: boolean;
  readOnly?: boolean;
  title: string;
  message: string;
}): Promise<UnsavedProjectAction> {
  if (!options.dirty) {
    return "discard";
  }

  if (options.readOnly) {
    try {
      await ElMessageBox.confirm(options.message, options.title, {
        confirmButtonText: "放弃修改并继续",
        cancelButtonText: "取消",
        type: "warning",
        closeOnClickModal: false,
        closeOnPressEscape: false,
        lockScroll: false,
      });
      return "discard";
    } catch {
      return "cancel";
    }
  }

  try {
    await ElMessageBox.confirm(options.message, options.title, {
      confirmButtonText: "保存并继续",
      cancelButtonText: "放弃修改并继续",
      distinguishCancelAndClose: true,
      closeOnClickModal: false,
      closeOnPressEscape: false,
      type: "warning",
      lockScroll: false,
    });
    return "save";
  } catch (action) {
    if (action === "cancel") {
      return "discard";
    }
    if (action === "close") {
      return "cancel";
    }
    throw action;
  }
}
