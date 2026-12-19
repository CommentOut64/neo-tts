import { getSnapshot } from '@/api/editSession'
import { getProjectState } from '@/api/projects'
import { extractStatusCode } from '@/api/requestSupport'
import type { SessionStatus } from '@/composables/useEditSession'

export type AppEntryPath = '/projects' | '/text-input' | '/workspace'

function shouldEnterWorkspace(status: SessionStatus | null | undefined): boolean {
  return status != null && status !== 'empty'
}

export function resolveAppEntryFromStatus(
  status: SessionStatus | null | undefined,
  hasActiveProject = false,
): AppEntryPath {
  if (shouldEnterWorkspace(status)) {
    return '/workspace'
  }
  return hasActiveProject ? '/text-input' : '/projects'
}

export async function resolveAppEntryPath(
  loadSnapshot: typeof getSnapshot = getSnapshot,
  loadProjectState: typeof getProjectState = getProjectState,
): Promise<AppEntryPath> {
  const [snapshotResult, stateResult] = await Promise.allSettled([
    loadSnapshot(),
    loadProjectState(),
  ])

  const hasActiveProject =
    stateResult.status === 'fulfilled'
      ? Boolean(
          stateResult.value.workspace_id ||
          stateResult.value.project_id ||
          stateResult.value.target_path,
        )
      : false

  if (snapshotResult.status === 'fulfilled') {
    return resolveAppEntryFromStatus(snapshotResult.value.session_status, hasActiveProject)
  }

  const error = snapshotResult.reason
  if (extractStatusCode(error) === 404) {
    return hasActiveProject ? '/text-input' : '/projects'
  }

  console.warn('[router] failed to resolve app entry, fallback to projects', error)
  return hasActiveProject ? '/text-input' : '/projects'
}
