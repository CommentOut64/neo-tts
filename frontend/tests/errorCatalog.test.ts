import { describe, expect, it, vi } from "vitest";

vi.mock("element-plus", () => ({
  ElMessage: vi.fn(),
}));

import { toApiRequestError } from "../src/api/requestSupport";
import { toAppError, formatAppError } from "../src/utils/appError";
import {
  BACKEND_ERROR_CODES,
  ERROR_COPY,
  resolveErrorCopy,
} from "../src/utils/errorCatalog";
import {
  _resetErrorPresenterForTest,
  useErrorPresenter,
} from "../src/composables/useErrorPresenter";

describe("unified error catalog", () => {
  it("covers every backend-generated error code", () => {
    expect(BACKEND_ERROR_CODES.length).toBeGreaterThan(0);
    for (const entry of BACKEND_ERROR_CODES) {
      const copy = resolveErrorCopy({ domain: entry.domain, code: entry.code });
      expect(copy.title.length).toBeGreaterThan(0);
      expect(copy.summary.length).toBeGreaterThan(0);
      expect(copy.suggestion.length).toBeGreaterThan(0);
      expect(copy.actions.length).toBeGreaterThan(0);
    }
    expect(ERROR_COPY["runtime:CUDA_OOM"].title).toContain("显存不足");
  });

  it("falls back by domain for unknown dynamic codes but keeps the code visible", () => {
    const copy = resolveErrorCopy({ domain: "http", code: "HTTP_418" });
    expect(copy.title).toContain("服务请求失败");
    const error = toAppError({
      code: "HTTP_418",
      domain: "http",
      message: "teapot",
      http_status: 418,
    });
    expect(error.code).toBe("HTTP_418");
    expect(error.http_status).toBe(418);
  });
});

describe("toAppError", () => {
  it("normalizes a runtime envelope and preserves correlation fields", () => {
    const error = toAppError({
      error: {
        schema_version: 1,
        code: "CUDA_OOM",
        domain: "runtime",
        phase: "semantic",
        checkpoint: "semantic.decode",
        severity: "error",
        retryable: true,
        action: "retry_cpu",
        message: "There is not enough GPU memory for inference.",
        request_id: "req-1",
        job_id: "job-1",
        segment_id: "seg-3",
        edge_id: null,
        http_status: 503,
        details: { device: "cuda" },
      },
    });
    expect(error.domain).toBe("runtime");
    expect(error.code).toBe("CUDA_OOM");
    expect(error.request_id).toBe("req-1");
    expect(error.job_id).toBe("job-1");
    expect(error.http_status).toBe(503);

    const formatted = formatAppError(error);
    expect(formatted.title).toContain("显存不足");
    expect(formatted.suggestion).toContain("显存");
    expect(formatted.locationLabel).toContain("seg-3");
  });

  it("infers project domain for legacy project errors", () => {
    const error = toAppError({
      code: "NEO_WRITE_BUSY",
      phase: "storage",
      retryable: true,
      action: "retry",
      request_id: "req-2",
      message: "工程文件正在被使用",
    });
    expect(error.domain).toBe("project");
    expect(error.code).toBe("NEO_WRITE_BUSY");
    expect(error.retryable).toBe(true);
  });

  it("keeps a plain Error as a client fallback", () => {
    const error = toAppError(new Error("意外错误"));
    expect(error.domain).toBe("client");
    expect(error.code).toBe("CLIENT_UNEXPECTED_ERROR");
    expect(error.message).toBe("意外错误");
  });

  it("normalizes incomplete envelopes with domain instead of returning them raw", () => {
    const error = toAppError({
      code: "CUDA_OOM",
      domain: "runtime",
      message: "oom",
    });
    expect(error.schema_version).toBe(1);
    expect(error.severity).toBe("error");
    expect(error.retryable).toBe(false);
    expect(error.action).toBe("view_logs");
    expect(error.details).toEqual({});
  });

  it("prefers nested envelope over outer string code and message", () => {
    const error = toAppError({
      code: "ERR_BAD_REQUEST",
      message: "Request failed with status code 422",
      response: {
        status: 422,
        data: {
          error: {
            code: "MIXED_LANGUAGE_REQUIRES_AUTO",
            domain: "runtime",
            message: "English mode cannot process mixed-language text.",
          },
        },
      },
    });
    expect(error.code).toBe("MIXED_LANGUAGE_REQUIRES_AUTO");
    expect(error.domain).toBe("runtime");
    expect(error.http_status).toBe(422);
  });
});

describe("ApiRequestError", () => {
  it("keeps the whole app envelope and runtime compatibility alias", () => {
    const error = toApiRequestError({
      response: {
        status: 422,
        data: {
          error: {
            code: "MIXED_LANGUAGE_REQUIRES_AUTO",
            domain: "runtime",
            phase: "text_frontend",
            checkpoint: "language.resolve",
            message: "English mode cannot process mixed-language text.",
            retryable: false,
            action: "use_auto",
            request_id: "req-42",
            job_id: "job-7",
            segment_id: "seg-2",
            edge_id: null,
          },
        },
      },
    });
    expect(error.statusCode).toBe(422);
    expect(error.appError?.domain).toBe("runtime");
    expect(error.runtimeError?.code).toBe("MIXED_LANGUAGE_REQUIRES_AUTO");
    expect(formatAppError(error).suggestion).toContain("auto");
  });
});

describe("useErrorPresenter", () => {
  it("records recent errors, dedupes visible prompts, and exposes dialog state", () => {
    _resetErrorPresenterForTest();
    const presenter = useErrorPresenter();
    const payload = {
      code: "CUDA_OOM",
      domain: "runtime",
      phase: "semantic",
      checkpoint: "semantic.decode",
      message: "CUDA out of memory",
      retryable: true,
      action: "retry_cpu",
      request_id: "req-dup",
    };
    presenter.presentError(payload, { operation: "推理" });
    presenter.presentError(payload, { operation: "推理" });
    expect(presenter.recentErrors.value.length).toBe(2);
    expect(presenter.recentErrors.value[0].context.operation).toBe("推理");
    expect(presenter.activeDialogContext.value.operation).toBe("推理");
    expect(presenter.activeDialogError.value?.code).toBe("CUDA_OOM");
    presenter.dismissActiveError();
    expect(presenter.activeDialogError.value).toBeNull();
  });
});
