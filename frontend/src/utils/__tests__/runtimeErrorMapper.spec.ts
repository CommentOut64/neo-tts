import { describe, expect, it } from "vitest";
import { toApiRequestError } from "@/api/requestSupport";
import { formatRuntimeError } from "@/utils/runtimeErrorMapper";
import type { RuntimeErrorPayload } from "@/types/editSession";

describe("runtimeErrorMapper & ApiRequestError", () => {
  it("将完整 RuntimeErrorPayload 映射为包含中文标题、阶段、段定位、建议与追踪号的结构", () => {
    const payload: RuntimeErrorPayload = {
      code: "CUDA_OOM",
      phase: "semantic",
      checkpoint: "semantic.decode",
      message: "There is not enough GPU memory for inference.",
      retryable: true,
      action: "retry_cpu",
      request_id: "req-9988",
      job_id: "job-1234",
      segment_id: "seg-03",
      edge_id: null,
    };

    const formatted = formatRuntimeError(payload);
    expect(formatted.code).toBe("CUDA_OOM");
    expect(formatted.title).toContain("显存不足");
    expect(formatted.stageLabel).toBe("GPT 语义生成 / semantic.decode");
    expect(formatted.locationLabel).toBe("分段 seg-03");
    expect(formatted.suggestion).toContain("显存");
    expect(formatted.traceId).toBe("req-9988");
    expect(formatted.summary).toContain("semantic.decode");
    expect(formatted.summary).toContain("seg-03");
    expect(formatted.summary).toContain("req-9988");
    expect(formatted.retryable).toBe(true);
  });

  it("toApiRequestError 完整保留 runtimeError 字段并与 projectError 区分", () => {
    const err = toApiRequestError({
      response: {
        status: 422,
        data: {
          error: {
            code: "MIXED_LANGUAGE_REQUIRES_AUTO",
            phase: "text_frontend",
            checkpoint: "language.resolve",
            message: "English mode cannot process mixed-language text.",
            retryable: false,
            action: "use_auto",
            request_id: "req-42",
            job_id: "job-7",
            segment_id: "seg-2",
            edge_id: "edge-1",
          },
        },
      },
    });

    expect(err.statusCode).toBe(422);
    expect(err.projectError).toBeUndefined();
    expect(err.runtimeError).toMatchObject({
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
      edge_id: "edge-1",
      http_status: 422,
    });

    const formatted = formatRuntimeError(err);
    expect(formatted.suggestion).toContain("auto");
    expect(formatted.locationLabel).toBe("分段 seg-2 · 边界 edge-1");
  });

  it("对缺少 runtimeError 的旧错误和网络错误平滑兜底", () => {
    const formatted = formatRuntimeError(new Error("网络错误，请检查连接"));
    expect(formatted.code).toBe("UNKNOWN_ERROR");
    expect(formatted.summary).toBe("网络错误，请检查连接");
  });
});
