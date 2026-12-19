import { readFileSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { beforeEach, describe, expect, it, vi } from "vitest";

const elementPlusMock = vi.hoisted(() => ({
  messageBox: vi.fn(),
}));

vi.mock("element-plus", () => ({
  ElMessageBox: elementPlusMock.messageBox,
  ElCheckbox: { name: "ElCheckbox" },
}));

const segmentDeletionSource = readFileSync(
  resolve(
    dirname(fileURLToPath(import.meta.url)),
    "../src/components/workspace/segmentDeletion.ts",
  ),
  "utf8",
);

function createStorage() {
  const store = new Map<string, string>();
  return {
    getItem(key: string) {
      return store.has(key) ? store.get(key)! : null;
    },
    setItem(key: string, value: string) {
      store.set(key, value);
    },
    removeItem(key: string) {
      store.delete(key);
    },
    clear() {
      store.clear();
    },
  };
}

describe("segmentDeletion", () => {
  const localStorageMock = createStorage();

  beforeEach(() => {
    localStorageMock.clear();
    elementPlusMock.messageBox.mockReset();
    vi.stubGlobal("localStorage", localStorageMock);
  });

  it("确认删段弹窗关闭 body 滚动条补偿并支持免打扰偏好", async () => {
    const { confirmSegmentDeletion, isAutoDeleteSuppressed, setAutoDeleteSuppressed } =
      await import("../src/components/workspace/segmentDeletion");

    expect(segmentDeletionSource).toContain("lockScroll: false");
    expect(isAutoDeleteSuppressed()).toBe(false);

    elementPlusMock.messageBox.mockResolvedValue("confirm");
    expect(await confirmSegmentDeletion(2)).toBe(true);
    expect(elementPlusMock.messageBox).toHaveBeenCalledTimes(1);

    elementPlusMock.messageBox.mockRejectedValue("cancel");
    expect(await confirmSegmentDeletion(1)).toBe(false);

    setAutoDeleteSuppressed(true);
    expect(isAutoDeleteSuppressed()).toBe(true);
    expect(await confirmSegmentDeletion(1)).toBe(true);
    expect(elementPlusMock.messageBox).toHaveBeenCalledTimes(2);
  });
});
