import { effectScope, nextTick } from "vue";
import { beforeEach, describe, expect, it, vi } from "vitest";
import type { CatalogTreeItem } from "../src/api/modelCatalog";

const mocks = vi.hoisted(() => ({
  getModelCatalogTree: vi.fn(),
  restoreCache: vi.fn(),
  persistCacheWhenIdle: vi.fn(),
}));

vi.mock("@/api/modelCatalog", () => ({
  getModelCatalogTree: mocks.getModelCatalogTree,
}));

vi.mock("@/composables/useInferenceParamsCache", () => ({
  useInferenceParamsCache: () => ({
    restoreCache: mocks.restoreCache,
    persistCacheWhenIdle: mocks.persistCacheWhenIdle,
  }),
}));

function makeTree(presetStatus?: "ready" | "missing" | "invalid"): CatalogTreeItem[] {
  return [
    {
      model: {
        model_id: "model-a",
        model_revision: "rev-a",
        gpt_path_hint: "a.ckpt",
        sovits_path_hint: "a.pth",
        version_status: "supported",
      },
      presets: [
        {
          preset_id: "preset-a",
          preset_revision: "prev-a",
          model_id: "model-a",
          model_revision: "rev-a",
          is_default: true,
          name: "预设 A",
          speaker_reference_text: "参考文本",
          speaker_reference_language: "zh",
          ...(presetStatus !== undefined ? { status: presetStatus } : {}),
        },
      ],
    },
  ];
}

describe("useGlobalInitConfig", () => {
  beforeEach(() => {
    vi.resetModules();
    mocks.getModelCatalogTree.mockReset();
    mocks.restoreCache.mockReset().mockResolvedValue(null);
    mocks.persistCacheWhenIdle.mockReset();
    vi.stubGlobal("window", {
      localStorage: {
        getItem: () => null,
        setItem: () => {},
        removeItem: () => {},
      },
    });
  });

  it("canStartGenerate 排除 missing/invalid 预设，保留 ready 与无 status 的历史预设", async () => {
    const { useGlobalInitConfig, _resetGlobalInitConfigForTest } = await import(
      "../src/composables/useGlobalInitConfig"
    );
    _resetGlobalInitConfigForTest();
    const globalConfig = useGlobalInitConfig();

    mocks.getModelCatalogTree.mockResolvedValueOnce(makeTree("missing"));
    await globalConfig.hydrateCatalogAndConfig({ force: true });
    expect(globalConfig.canStartGenerate.value).toBe(false);

    globalConfig.refreshCatalogTree(makeTree("invalid"));
    expect(globalConfig.canStartGenerate.value).toBe(false);

    globalConfig.refreshCatalogTree(makeTree("ready"));
    expect(globalConfig.canStartGenerate.value).toBe(true);

    // 支持无 status 字段的历史预设
    globalConfig.refreshCatalogTree(makeTree(undefined));
    expect(globalConfig.canStartGenerate.value).toBe(true);
  });

  it("持久化 watcher 运行在独立 effectScope 中，首个调用组件卸载后仍保持活跃", async () => {
    const { useGlobalInitConfig, _resetGlobalInitConfigForTest } = await import(
      "../src/composables/useGlobalInitConfig"
    );
    _resetGlobalInitConfigForTest();

    let firstConfig!: ReturnType<typeof useGlobalInitConfig>;
    const firstCallerScope = effectScope();
    firstCallerScope.run(() => {
      firstConfig = useGlobalInitConfig();
    });

    mocks.getModelCatalogTree.mockResolvedValueOnce(makeTree("ready"));
    await firstConfig.hydrateCatalogAndConfig({ force: true });
    mocks.persistCacheWhenIdle.mockClear();

    // 模拟首个调用组件卸载（如从 /text-input 导航到 /workspace）
    firstCallerScope.stop();

    const secondConfig = useGlobalInitConfig();
    secondConfig.updateParam("speed", 1.35);
    await nextTick();

    expect(mocks.persistCacheWhenIdle).toHaveBeenCalledWith(
      expect.objectContaining({
        speed: 1.35,
      }),
    );
  });
});
