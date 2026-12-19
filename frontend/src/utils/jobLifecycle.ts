import type {
  RenderJobCurrentStage,
  RenderJobResponse,
  RenderJobStageState,
  RenderJobStatus,
} from "@/types/editSession";

export type JobDisplayMode =
  | "idle"
  | "model"
  | "reference"
  | "language"
  | "inference"
  | "compose"
  | "commit"
  | "completed"
  | "paused"
  | "failed";

export interface JobProgressView {
  mode: JobDisplayMode;
  message: string;
  showProgressBar: boolean;
  percent: number;
  completed: number;
  total: number;
  currentStage: RenderJobCurrentStage | null;
}

type JobLike = Pick<
  RenderJobResponse,
  | "status"
  | "phase"
  | "current_stage"
  | "stages"
  | "progress"
  | "message"
  | "completed_segments"
  | "total_segments"
  | "current_segment_order_key"
> & { error_code?: string | null };

const STAGE_LABELS: Record<RenderJobCurrentStage, string> = {
  model: "模型加载中...",
  reference: "参考准备中...",
  text_frontend: "语言处理中...",
  inference: "正在推理...",
  compose: "正在合成音频...",
  commit: "正在提交结果...",
};

function stageOf(
  job: JobLike,
  key: keyof NonNullable<JobLike["stages"]>,
): RenderJobStageState | null {
  return job.stages?.[key] ?? null;
}

function inferPercent(job: JobLike): { percent: number; completed: number; total: number } {
  const inference = stageOf(job, "inference");
  const completed = inference?.completed ?? job.completed_segments ?? 0;
  const total = inference?.total ?? job.total_segments ?? 0;
  const ratio =
    total > 0
      ? completed / total
      : typeof job.progress === "number"
        ? job.progress
        : 0;
  const percent = Math.max(0, Math.min(100, Math.round(ratio * 1000) / 10));
  return { percent, completed, total };
}

export function resolveJobProgressView(job: JobLike | null | undefined): JobProgressView {
  if (!job) {
    return {
      mode: "idle",
      message: "等待生成任务...",
      showProgressBar: false,
      percent: 0,
      completed: 0,
      total: 0,
      currentStage: null,
    };
  }

  const stage = job.current_stage ?? null;
  const inference = inferPercent(job);

  if (job.status === "failed") {
    return {
      mode: "failed",
      message: job.message || `生成失败${job.error_code ? `：${job.error_code}` : ""}`,
      showProgressBar: false,
      percent: inference.percent,
      completed: inference.completed,
      total: inference.total,
      currentStage: stage,
    };
  }

  if (job.status === "paused") {
    if (stage === "inference" || job.phase === "rendering" || job.phase === "rendering_segments") {
      return {
        mode: "inference",
        message: `已暂停，已完成 ${inference.completed}/${inference.total} 段`,
        showProgressBar: true,
        percent: inference.percent,
        completed: inference.completed,
        total: inference.total,
        currentStage: "inference",
      };
    }
    return {
      mode: "paused",
      message: job.message || "已暂停",
      showProgressBar: false,
      percent: inference.percent,
      completed: inference.completed,
      total: inference.total,
      currentStage: stage,
    };
  }

  if (job.status === "completed" || job.phase === "completed") {
    return {
      mode: "completed",
      message: job.message || "生成完成",
      showProgressBar: false,
      percent: 100,
      completed: inference.total,
      total: inference.total,
      currentStage: stage,
    };
  }

  if (stage === "model" || job.phase === "loading_model" || job.phase === "queued") {
    return {
      mode: "model",
      message: job.message || STAGE_LABELS.model,
      showProgressBar: false,
      percent: 0,
      completed: 0,
      total: 0,
      currentStage: "model",
    };
  }

  if (stage === "reference" || job.phase === "preparing_reference") {
    return {
      mode: "reference",
      message: job.message || STAGE_LABELS.reference,
      showProgressBar: false,
      percent: 0,
      completed: 0,
      total: 0,
      currentStage: "reference",
    };
  }

  if (stage === "text_frontend") {
    return {
      mode: "language",
      message: job.message || STAGE_LABELS.text_frontend,
      showProgressBar: false,
      percent: 0,
      completed: 0,
      total: 0,
      currentStage: "text_frontend",
    };
  }

  if (stage === "inference" || job.phase === "rendering" || job.phase === "rendering_segments") {
    return {
      mode: "inference",
      message: job.message || STAGE_LABELS.inference,
      showProgressBar: true,
      percent: inference.percent,
      completed: inference.completed,
      total: inference.total,
      currentStage: "inference",
    };
  }

  if (stage === "compose" || job.phase === "composing_audio") {
    return {
      mode: "compose",
      message: job.message || STAGE_LABELS.compose,
      showProgressBar: false,
      percent: 0,
      completed: 0,
      total: 0,
      currentStage: "compose",
    };
  }

  if (stage === "commit" || job.phase === "committing") {
    return {
      mode: "commit",
      message: job.message || STAGE_LABELS.commit,
      showProgressBar: false,
      percent: 0,
      completed: 0,
      total: 0,
      currentStage: "commit",
    };
  }

  return {
    mode: "idle",
    message: job.message || "等待生成任务...",
    showProgressBar: false,
    percent: 0,
    completed: 0,
    total: 0,
    currentStage: stage,
  };
}

export function isActiveJobStatus(status: RenderJobStatus | undefined): boolean {
  return Boolean(
    status &&
      !["completed", "failed", "cancelled_partial", "paused"].includes(status),
  );
}
