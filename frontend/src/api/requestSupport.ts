import type { RuntimeErrorPayload } from '@/types/editSession'

export class ApiRequestError extends Error {
  readonly statusCode: number | null
  readonly runtimeError?: RuntimeErrorPayload
  readonly projectError?: {
    code?: unknown
    phase?: unknown
    retryable?: unknown
    action?: unknown
    request_id?: unknown
    message?: unknown
  }

  constructor(message: string, statusCode: number | null = null) {
    super(message)
    this.name = 'ApiRequestError'
    this.statusCode = statusCode
  }
}

interface ApiErrorLike {
  response?: {
    status?: number
    data?: {
      detail?: unknown
      error?: unknown
    }
  }
  code?: string
}

function isRuntimeEnvelope(envelope: Record<string, unknown>): boolean {
  if (typeof envelope.checkpoint === 'string' && envelope.checkpoint.length > 0) {
    return true
  }
  const code = typeof envelope.code === 'string' ? envelope.code : ''
  if (code.startsWith('NEO_') || code === 'MODEL_MISSING') {
    return false
  }
  return typeof envelope.phase === 'string' && envelope.phase !== 'storage' && code.length > 0
}

export function toApiRequestError(error: ApiErrorLike): ApiRequestError {
  if (typeof error.response?.status === 'number') {
    const detail = error.response.data?.detail
    const envelope = error.response.data?.error
    const message = extractErrorMessage(envelope) ?? extractErrorMessage(detail) ?? `HTTP ${error.response.status}`
    const apiError = new ApiRequestError(message, error.response.status)
    if (envelope && typeof envelope === 'object') {
      const record = envelope as Record<string, unknown>
      if (isRuntimeEnvelope(record)) {
        Object.assign(apiError, {
          runtimeError: {
            code: String(record.code ?? 'UNEXPECTED_RUNTIME_ERROR'),
            phase: String(record.phase ?? 'lifecycle'),
            checkpoint: String(record.checkpoint ?? ''),
            message: String(record.message ?? message),
            retryable: Boolean(record.retryable),
            action: String(record.action ?? 'inspect_logs'),
            request_id: typeof record.request_id === 'string' ? record.request_id : null,
            job_id: typeof record.job_id === 'string' ? record.job_id : null,
            segment_id: typeof record.segment_id === 'string' ? record.segment_id : null,
            edge_id: typeof record.edge_id === 'string' ? record.edge_id : null,
          } satisfies RuntimeErrorPayload,
        })
      } else {
        Object.assign(apiError, { projectError: envelope })
      }
    }
    return apiError
  }

  if (error.code === 'ECONNABORTED') {
    return new ApiRequestError('请求超时，请检查后端是否正常运行')
  }

  return new ApiRequestError('网络错误，请检查连接')
}

function extractErrorMessage(value: unknown): string | null {
  if (typeof value === "string" && value.trim().length > 0) {
    return value
  }
  if (value && typeof value === "object") {
    const message = (value as { message?: unknown }).message
    if (typeof message === "string" && message.trim().length > 0) {
      return message
    }
  }
  return null
}

export function extractStatusCode(error: unknown): number | null {
  return error instanceof ApiRequestError ? error.statusCode : null
}

export function resolveApiUrl(path: string, baseUrl: string): string {
  const normalizedBase = String(baseUrl || '').trim().replace(/\/$/, '')
  return normalizedBase ? `${normalizedBase}${path}` : path
}
