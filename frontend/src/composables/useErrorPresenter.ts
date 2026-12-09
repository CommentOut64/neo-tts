import { computed, ref } from "vue";
import { ElMessage } from "element-plus";
import type { AppError, ErrorAction, ErrorPresentation } from "@/types/errors";
import {
  buildDiagnosticText,
  formatAppError,
  type ErrorContext,
  toAppError,
} from "@/utils/appError";
import { resolveErrorCopy } from "@/utils/errorCatalog";

export interface PresentedError {
  error: AppError;
  title: string;
  summary: string;
  suggestion: string;
  traceId: string | null;
  time: string;
  operation: string | null;
  context: ErrorContext;
}

export interface PresentErrorOptions {
  surface?: ErrorPresentation;
  operation?: string;
  context?: ErrorContext;
  retry?: () => void;
  handlers?: Partial<Record<ErrorAction, () => void>>;
  /** Use for background probes that should only enter diagnostics, not flash UI. */
  silent?: boolean;
}

const recentErrors = ref<PresentedError[]>([]);
const activeDialogError = ref<AppError | null>(null);
const activeDialogContext = ref<ErrorContext>({});
let activeRetry: (() => void) | null = null;
let activeHandlers: Partial<Record<ErrorAction, () => void>> = {};
let lastSignature = "";
let lastPresentedAt = 0;

function signature(error: AppError): string {
  return `${error.domain}:${error.code}:${error.request_id ?? ""}:${error.job_id ?? ""}`;
}

function messageFor(error: AppError): string {
  if ((error.domain === "client" || error.domain === "network") && error.message) {
    return error.message;
  }
  const formatted = formatAppError(error);
  return `${formatted.title}：${formatted.suggestion}`;
}

async function copyText(text: string): Promise<boolean> {
  try {
    if (typeof navigator !== "undefined" && navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    return false;
  }
  return false;
}

export function useErrorPresenter() {
  function presentError(input: unknown, options: PresentErrorOptions = {}): AppError {
    const operation = options.operation ?? options.context?.operation;
    const context: ErrorContext = {
      ...(options.context ?? {}),
      ...(operation !== undefined ? { operation } : {}),
    };
    const error = toAppError(input, context);
    const formatted = formatAppError(error, context);
    const copy = resolveErrorCopy(error);
    const now = Date.now();
    const sig = signature(error);

    // Multiple watchers/callers often see the same SSE/network error. Keep only
    // one visible prompt per error identity, while still recording the event.
    const duplicate = sig === lastSignature && now - lastPresentedAt < 1000;
    lastSignature = sig;
    lastPresentedAt = now;

    recentErrors.value = [
      {
        error,
        title: formatted.title,
        summary: formatted.summary,
        suggestion: formatted.suggestion,
        traceId: formatted.traceId,
        time: new Date(now).toISOString(),
        operation: operation ?? null,
        context,
      },
      ...recentErrors.value,
    ].slice(0, 20);

    if (duplicate || options.silent) {
      return error;
    }

    const surface = options.surface ?? copy.presentation;
    if (surface === "toast") {
      const notify =
        error.severity === "info"
          ? ElMessage.info
          : error.severity === "warning"
            ? ElMessage.warning ?? ElMessage.error
            : ElMessage.error;
      notify({
        message: messageFor(error),
        showClose: true,
        duration: 8000,
      });
      return error;
    }

    if (surface === "inline" || surface === "progress") {
      // Caller owns the inline surface. Returning the normalized error keeps
      // every call site on the same object and lets it render ErrorDetailsPanel.
      return error;
    }

    // page/dialog both fall back to the global dialog when the owning page does
    // not present a dedicated page state.
    activeDialogError.value = error;
    activeDialogContext.value = context;
    activeRetry = options.retry ?? null;
    activeHandlers = options.handlers ?? {};
    return error;
  }

  function dismissActiveError(): void {
    activeDialogError.value = null;
    activeDialogContext.value = {};
    activeRetry = null;
    activeHandlers = {};
  }

  async function copyActiveDiagnostics(): Promise<void> {
    if (!activeDialogError.value) return;
    const text = buildDiagnosticText(activeDialogError.value, activeDialogContext.value);
    const ok = await copyText(text);
    ElMessage({
      type: ok ? "success" : "warning",
      message: ok ? "诊断信息已复制" : "复制失败，请手动选择详情文本",
      duration: 2500,
    });
  }

  async function runActiveAction(action: ErrorAction): Promise<void> {
    if (!activeDialogError.value) return;
    const handler = activeHandlers[action];
    if (handler) {
      handler();
      dismissActiveError();
      return;
    }
    if (action === "copy_diagnostics") {
      await copyActiveDiagnostics();
      return;
    }
    if (action === "open_logs" || action === "view_logs") {
      await copyActiveDiagnostics();
      ElMessage.info("请使用复制的 request_id 在应用日志目录中定位详细异常。");
      return;
    }
    if (action === "retry") {
      if (activeRetry) {
        const retry = activeRetry;
        dismissActiveError();
        retry();
        return;
      }
      dismissActiveError();
      ElMessage.info("请重新执行刚才的操作。");
      return;
    }
    if (action === "dismiss") {
      dismissActiveError();
      return;
    }
    dismissActiveError();
  }

  function clearRecentErrors(): void {
    recentErrors.value = [];
  }

  return {
    recentErrors: computed(() => recentErrors.value),
    activeDialogError: computed(() => activeDialogError.value),
    activeDialogContext: computed(() => activeDialogContext.value),
    presentError,
    dismissActiveError,
    runActiveAction,
    copyActiveDiagnostics,
    clearRecentErrors,
  };
}

export function _resetErrorPresenterForTest(): void {
  recentErrors.value = [];
  activeDialogError.value = null;
  activeDialogContext.value = {};
  activeRetry = null;
  activeHandlers = {};
  lastSignature = "";
  lastPresentedAt = 0;
}
