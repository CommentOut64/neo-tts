import { ref, computed } from "vue";

export interface SimpleSegmentTextDraft {
  segmentId: string;
  text: string;
}

const draftTextBySegmentId = ref<Map<string, SimpleSegmentTextDraft>>(new Map());
const dirtySegmentIds = ref<Set<string>>(new Set());

export function useWorkspaceLightEdit() {
  const replaceAllDrafts = (
    drafts: Record<string, SimpleSegmentTextDraft> | Map<string, SimpleSegmentTextDraft>,
  ) => {
    const nextDrafts = drafts instanceof Map ? new Map(drafts) : new Map(Object.entries(drafts));
    draftTextBySegmentId.value = nextDrafts;
    dirtySegmentIds.value = new Set(nextDrafts.keys());
  };

  const setDraft = (segId: string, draft: SimpleSegmentTextDraft) => {
    const nextDrafts = new Map(draftTextBySegmentId.value);
    nextDrafts.set(segId, draft);
    replaceAllDrafts(nextDrafts);
  };

  const clearDraft = (segId: string) => {
    const nextDrafts = new Map(draftTextBySegmentId.value);
    nextDrafts.delete(segId);
    replaceAllDrafts(nextDrafts);
  };

  const clearAll = () => {
    replaceAllDrafts({});
  };

  const getDraft = (segId: string): SimpleSegmentTextDraft | undefined => {
    return draftTextBySegmentId.value.get(segId);
  };

  const isDirty = (segId: string): boolean => {
    return dirtySegmentIds.value.has(segId);
  };

  const exportSegmentTextDrafts = (): Record<string, SimpleSegmentTextDraft> => {
    return Object.fromEntries(
      Array.from(draftTextBySegmentId.value.entries()).map(([segId, draft]) => [segId, { ...draft }]),
    );
  };

  const restoreSegmentTextDrafts = (
    drafts: Record<string, SimpleSegmentTextDraft> | Map<string, SimpleSegmentTextDraft> | null | undefined,
  ): void => {
    if (!drafts) {
      replaceAllDrafts({});
      return;
    }
    replaceAllDrafts(drafts);
  };

  return {
    draftTextBySegmentId: computed(() => new Map(draftTextBySegmentId.value)),
    dirtySegmentIds: computed(() => new Set(dirtySegmentIds.value)),
    rerenderSegmentIds: computed(
      () =>
        new Set(
          Array.from(draftTextBySegmentId.value.entries())
            .filter(([, draft]) => draft.text.trim().length > 0)
            .map(([segmentId]) => segmentId),
        ),
    ),
    dirtyCount: computed(() => dirtySegmentIds.value.size),
    setDraft,
    clearDraft,
    clearAll,
    replaceAllDrafts,
    exportSegmentTextDrafts,
    restoreSegmentTextDrafts,
    getDraft,
    isDirty,
  };
}
