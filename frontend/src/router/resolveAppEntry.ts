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
  showWelcomeOnCleanStart = false,
): AppEntryPath {
  if (shouldEnterWorkspace(status)) {
    return '/workspace'
  }
  return showWelcomeOnCleanStart ? '/projects' : '/text-input'
}

export async function resolveAppEntryPath(
  loadSnapshot: typeof getSnapshot = getSnapshot,
  loadProjectState: typeof getProjectState = getProjectState,
): Promise<AppEntryPath> {
  const [snapshotResult, stateResult] = await Promise.allSettled([
    loadSnapshot(),
    loadProjectState(),
  ])

  const showWelcome =
    stateResult.status === 'fulfilled'
      ? stateResult.value.show_welcome_on_clean_start === true
      : false

  if (snapshotResult.status === 'fulfilled') {
    return resolveAppEntryFromStatus(snapshotResult.value.session_status, showWelcome)
  }

  const error = snapshotResult.reason
  if (extractStatusCode(error) === 404) {
    return showWelcome ? '/projects' : '/text-input'
  }

  console.warn('[router] failed to resolve app entry, fallback to text input', error)
  return '/text-input'
}
