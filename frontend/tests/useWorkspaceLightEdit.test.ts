import { beforeEach, describe, expect, it } from "vitest";
import { nextTick } from "vue";

import {
  useWorkspaceLightEdit,
  type SimpleSegmentTextDraft,
} from "../src/composables/useWorkspaceLightEdit";

function createDraft(
  overrides: Partial<SimpleSegmentTextDraft> = {},
): SimpleSegmentTextDraft {
  return {
    segmentId: "seg-1",
    text: "新的文本。",
    ...overrides,
  };
}

describe("useWorkspaceLightEdit", () => {
  const lightEdit = useWorkspaceLightEdit();

  beforeEach(async () => {
    lightEdit.clearAll();
    await nextTick();
  });

  it("clearAll 会同步清空脏段计数和草稿映射", async () => {
    lightEdit.setDraft("seg-1", createDraft({ segmentId: "seg-1" }));
    lightEdit.setDraft("seg-2", createDraft({ segmentId: "seg-2", text: "另一个文本？" }));
    await nextTick();

    expect(lightEdit.dirtyCount.value).toBe(2);
    expect(lightEdit.getDraft("seg-1")).toEqual(createDraft({ segmentId: "seg-1" }));

    lightEdit.clearAll();
    await nextTick();

    expect(lightEdit.dirtyCount.value).toBe(0);
    expect(Array.from(lightEdit.dirtySegmentIds.value)).toEqual([]);
    expect(lightEdit.getDraft("seg-1")).toBeUndefined();
    expect(lightEdit.getDraft("seg-2")).toBeUndefined();
  });

  it("replaceAllDrafts 会整组替换草稿并重建脏段集合", async () => {
    lightEdit.setDraft("seg-1", createDraft({ segmentId: "seg-1", text: "旧文本" }));
    await nextTick();

    lightEdit.replaceAllDrafts({
      "seg-2": createDraft({ segmentId: "seg-2", text: "新的第二段" }),
      "seg-3": createDraft({ segmentId: "seg-3", text: "新的第三段" }),
    });
    await nextTick();

    expect(lightEdit.dirtyCount.value).toBe(2);
    expect(Array.from(lightEdit.dirtySegmentIds.value)).toEqual(["seg-2", "seg-3"]);
    expect(lightEdit.getDraft("seg-1")).toBeUndefined();
    expect(lightEdit.getDraft("seg-2")).toEqual(
      createDraft({ segmentId: "seg-2", text: "新的第二段" }),
    );
  });

  it("删空段仍保留为 dirty draft，但不应计入待重推理集合", async () => {
    lightEdit.replaceAllDrafts({
      "seg-1": createDraft({ segmentId: "seg-1", text: "  " }),
      "seg-2": createDraft({ segmentId: "seg-2", text: "仍需重推理的正文改动" }),
    });
    await nextTick();

    expect(Array.from(lightEdit.dirtySegmentIds.value)).toEqual(["seg-1", "seg-2"]);
    expect(Array.from(lightEdit.rerenderSegmentIds.value)).toEqual(["seg-2"]);
  });
});
