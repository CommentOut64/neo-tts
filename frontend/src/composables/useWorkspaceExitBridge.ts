export interface WorkspaceExitHandlers {
  hasPendingTextChanges: () => boolean;
  flushDraft: () => void;
  clearDraft: () => void;
  hasDirtyProject?: () => boolean;
  saveProjectBeforeExit?: () => Promise<boolean>;
  discardProjectBeforeExit?: () => Promise<void> | void;
  prepareProjectForUpdate?: () => Promise<boolean>;
}

const NOOP_HANDLERS: WorkspaceExitHandlers = {
  hasPendingTextChanges: () => false,
  flushDraft: () => {},
  clearDraft: () => {},
};

const registeredHandlers: Array<Partial<WorkspaceExitHandlers>> = [];

function findLatestHandler<K extends keyof WorkspaceExitHandlers>(
  key: K,
): WorkspaceExitHandlers[K] | undefined {
  for (let index = registeredHandlers.length - 1; index >= 0; index -= 1) {
    const candidate = registeredHandlers[index]?.[key];
    if (candidate !== undefined) {
      return candidate;
    }
  }
  return undefined;
}

export function registerWorkspaceExitHandlers(
  handlers: Partial<WorkspaceExitHandlers>,
): () => void {
  registeredHandlers.push(handlers);

  return () => {
    const index = registeredHandlers.lastIndexOf(handlers);
    if (index >= 0) {
      registeredHandlers.splice(index, 1);
    }
  };
}

export function useWorkspaceExitBridge(): WorkspaceExitHandlers {
  const hasDirtyProject = findLatestHandler("hasDirtyProject");
  const saveProjectBeforeExit = findLatestHandler("saveProjectBeforeExit");
  const discardProjectBeforeExit = findLatestHandler("discardProjectBeforeExit");
  const prepareProjectForUpdate = findLatestHandler("prepareProjectForUpdate");

  return {
    hasPendingTextChanges: () =>
      (findLatestHandler("hasPendingTextChanges") ?? NOOP_HANDLERS.hasPendingTextChanges)(),
    flushDraft: () => (findLatestHandler("flushDraft") ?? NOOP_HANDLERS.flushDraft)(),
    clearDraft: () => (findLatestHandler("clearDraft") ?? NOOP_HANDLERS.clearDraft)(),
    ...(hasDirtyProject ? { hasDirtyProject } : {}),
    ...(saveProjectBeforeExit ? { saveProjectBeforeExit } : {}),
    ...(discardProjectBeforeExit ? { discardProjectBeforeExit } : {}),
    ...(prepareProjectForUpdate ? { prepareProjectForUpdate } : {}),
  };
}
