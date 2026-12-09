import backendCatalog from "@/generated/backend-error-codes.json";
import type {
  AppError,
  BackendErrorCode,
  ErrorAction,
  ErrorCopy,
  ErrorDomain,
  ErrorPresentation,
} from "@/types/errors";

const DOMAIN_LABELS: Record<ErrorDomain, string> = {
  runtime: "推理",
  project: "工程",
  catalog: "模型与预设",
  edit_session: "编辑任务",
  export: "导出",
  system: "系统",
  validation: "参数校验",
  http: "服务请求",
  network: "网络",
  client: "客户端",
};

const DOMAIN_FALLBACK: Record<ErrorDomain, ErrorCopy> = {
  runtime: {
    title: "推理失败",
    summary: "推理过程中发生错误，当前操作未能完成。",
    suggestion: "请查看诊断信息后重试，或检查模型与计算资源状态。",
    presentation: "dialog",
    actions: ["retry", "open_logs", "copy_diagnostics"],
  },
  project: {
    title: "工程操作失败",
    summary: "工程文件或工作区操作未能完成。",
    suggestion: "请检查工程路径、文件占用和磁盘状态后重试。",
    presentation: "dialog",
    actions: ["retry", "view_logs", "copy_diagnostics"],
  },
  catalog: {
    title: "模型或预设操作失败",
    summary: "模型目录或预设数据未能完成本次操作。",
    suggestion: "请检查模型文件、预设三元组和归属关系后重试。",
    presentation: "inline",
    actions: ["fix_request", "select_model", "copy_diagnostics"],
  },
  edit_session: {
    title: "编辑任务失败",
    summary: "当前编辑会话或作业状态不允许完成该操作。",
    suggestion: "请刷新工程状态后重试；若仍有作业运行，请先等待或取消。",
    presentation: "inline",
    actions: ["refresh_state", "wait_or_cancel_job", "retry"],
  },
  export: {
    title: "导出失败",
    summary: "音频或字幕导出未能完成。",
    suggestion: "请检查待生成段和导出目录后重试。",
    presentation: "inline",
    actions: ["update_audio", "retry", "view_logs"],
  },
  system: {
    title: "系统操作失败",
    summary: "应用服务未能完成本次操作。",
    suggestion: "请稍后重试；若持续失败，请打开日志目录查看详细原因。",
    presentation: "dialog",
    actions: ["retry", "view_logs", "copy_diagnostics"],
  },
  validation: {
    title: "输入参数不合法",
    summary: "请求参数没有通过校验。",
    suggestion: "请按提示修正输入后重试。",
    presentation: "inline",
    actions: ["fix_request", "copy_diagnostics"],
  },
  http: {
    title: "服务请求失败",
    summary: "服务端返回了未分类的 HTTP 错误。",
    suggestion: "请稍后重试；若持续失败，请复制诊断信息并查看日志。",
    presentation: "dialog",
    actions: ["retry", "view_logs", "copy_diagnostics"],
  },
  network: {
    title: "网络连接异常",
    summary: "无法连接到本地服务或连接已中断。",
    suggestion: "请确认后端服务正在运行，然后重试。",
    presentation: "toast",
    actions: ["retry", "copy_diagnostics"],
  },
  client: {
    title: "客户端发生异常",
    summary: "界面执行过程中发生了未预期错误。",
    suggestion: "请重试；若问题重复出现，请复制诊断信息并查看日志。",
    presentation: "dialog",
    actions: ["retry", "view_logs", "copy_diagnostics"],
  },
};

function copy(
  title: string,
  summary: string,
  suggestion: string,
  presentation: ErrorPresentation,
  actions: ErrorAction[],
): ErrorCopy {
  return { title, summary, suggestion, presentation, actions };
}

/**
 * Explicit copy for errors users are likely to see.  Every backend code not
 * listed here still resolves through the generated manifest + domain fallback;
 * that is what guarantees complete coverage without silently swallowing a code.
 */
const SPECIFIC_COPY: Record<string, ErrorCopy> = {
  "runtime:RESOURCE_MISSING": copy("缺少推理必需资源", "模型或文本前端需要的资源文件不完整。", "请安装或修复预训练模型与语言资源后重试。", "dialog", ["install_resource", "open_logs"]),
  "runtime:RESOURCE_INVALID": copy("推理资源文件损坏或格式无效", "资源文件无法读取或格式不符合要求。", "请重新安装或替换对应资源。", "dialog", ["install_resource", "open_logs"]),
  "runtime:RESOURCE_VERSION_UNSUPPORTED": copy("推理资源版本不受支持", "当前资源版本与运行时要求不一致。", "请安装受支持版本的资源。", "dialog", ["install_resource", "open_logs"]),
  "runtime:MODEL_NOT_FOUND": copy("未找到指定的模型文件", "模型权重路径不存在或模型已被移动。", "请重新选择模型或检查模型文件。", "inline", ["select_model", "open_logs"]),
  "runtime:MODEL_INCOMPATIBLE": copy("当前模型架构不受支持", "模型版本或结构与当前推理内核不兼容。", "请选择受支持的 GPT-SoVITS 模型。", "dialog", ["select_model", "open_logs"]),
  "runtime:MODEL_LOAD_FAILED": copy("模型加载失败", "模型权重或运行资源未能装入推理内核。", "请重试；若仍失败，请检查模型与运行资源。", "dialog", ["retry", "select_model", "open_logs"]),
  "runtime:MODEL_HASH_MISMATCH": copy("模型文件校验不一致", "模型文件内容与登记的身份不一致。", "请重新定位或重新导入模型。", "dialog", ["select_model", "open_logs"]),
  "runtime:CHECKPOINT_KEY_MISSING": copy("模型权重缺少必需参数键", "checkpoint 结构与当前模型定义不匹配。", "请选择有效模型文件。", "dialog", ["select_model", "open_logs"]),
  "runtime:CHECKPOINT_SHAPE_MISMATCH": copy("模型权重形状与架构不匹配", "checkpoint 参数形状与当前模型定义不一致。", "请选择与当前架构匹配的模型。", "dialog", ["select_model", "open_logs"]),
  "runtime:CHECKPOINT_CORRUPTED": copy("模型权重文件损坏", "checkpoint 无法反序列化。", "请重新导入或替换模型文件。", "dialog", ["select_model", "open_logs"]),
  "runtime:DEVICE_UNAVAILABLE": copy("所选计算设备不可用", "当前设备无法执行推理。", "请检查 CUDA 环境或计算设备配置后重试。", "dialog", ["retry", "open_logs"]),
  "runtime:DEVICE_TRANSFER_FAILED": copy("模型在设备间迁移失败", "模型加载或迁移到目标设备时出错。", "请重试；若持续失败，请检查显存或设备配置。", "dialog", ["retry", "open_logs"]),
  "runtime:CUDA_OOM": copy("GPU 显存不足", "推理所需显存不足，当前段未能生成。", "请释放显存或降低负载后重试。", "dialog", ["retry", "open_logs", "copy_diagnostics"]),
  "runtime:ORT_PROVIDER_FAILED": copy("推理后端初始化失败", "底层推理提供程序未能初始化。", "请重试或检查推理后端环境；持续失败请查看日志。", "dialog", ["retry", "open_logs"]),
  "runtime:REFERENCE_INVALID": copy("参考音频或参考文本无效", "参考音频、参考文本或语言不完整。", "请重新选择有效的参考音频和参考文本。", "inline", ["select_reference", "fix_request"]),
  "runtime:REFERENCE_DECODE_FAILED": copy("参考音频解码失败", "参考音频文件无法读取或编码不受支持。", "请换用有效的 WAV/MP3/FLAC 文件。", "inline", ["select_reference", "fix_request"]),
  "runtime:REFERENCE_FEATURE_FAILED": copy("参考音频特征提取失败", "参考特征未能完成提取。", "请重试；若持续失败，请重新选择参考音频。", "dialog", ["retry", "select_reference", "open_logs"]),
  "runtime:REFERENCE_STALE": copy("参考音频特征已过期", "模型或处理配置已变化，旧参考特征不能再使用。", "请重新准备参考特征后重试。", "inline", ["refresh_reference", "retry"]),
  "runtime:TEXT_EMPTY": copy("输入文本为空", "当前段没有可推理的文本。", "请补充文本或删除空段后重试。", "inline", ["fix_request"]),
  "runtime:LANGUAGE_RESOURCE_MISSING": copy("缺少多语言或中文注音资源", "G2PW、fast_langdetect 等语言资源未安装或不完整。", "请安装完整语言资源后重试。", "dialog", ["install_resource", "open_logs"]),
  "runtime:MIXED_LANGUAGE_REQUIRES_AUTO": copy("当前为严格英文模式，无法处理混排文本", "文本中包含日文假名或汉字，严格英文模式不能继续。", "将文本语言切换为「自动（auto）」后重试。", "inline", ["use_auto", "fix_request"]),
  "runtime:TEXT_FRONTEND_FAILED": copy("文本标准化或注音前端处理失败", "语言解析、G2P 或 BERT 特征生成失败。", "请检查文本、语言设置与语言资源后重试。", "dialog", ["retry", "use_auto", "open_logs"]),
  "runtime:SEMANTIC_FAILED": copy("语音语义序列生成失败", "GPT 语义生成阶段出错。", "请重试；若持续失败，请查看诊断日志。", "dialog", ["retry", "open_logs"]),
  "runtime:SEMANTIC_INPUT_INVALID": copy("语义生成输入参数无效", "送入语义生成的文本或参数不合法。", "请检查文本和参数后重试。", "inline", ["fix_request"]),
  "runtime:SEMANTIC_OUTPUT_INVALID": copy("语义生成输出异常", "语义生成返回了不可用的结果。", "请重试；持续失败请查看日志。", "dialog", ["retry", "open_logs"]),
  "runtime:ACOUSTIC_FAILED": copy("声学波形解码失败", "SoVITS 声学解码阶段出错。", "请重试；若仍失败，请查看诊断日志。", "dialog", ["retry", "open_logs"]),
  "runtime:ACOUSTIC_OUTPUT_INVALID": copy("声学解码输出异常", "声学解码返回了不可用的音频。", "请重试；持续失败请查看日志。", "dialog", ["retry", "open_logs"]),
  "runtime:NAN_OR_INF_OUTPUT": copy("音频输出包含无效数值", "生成音频包含 NaN/Inf，可能是精度或显卡兼容问题。", "请重试或检查模型精度与显卡兼容设置。", "dialog", ["retry", "open_logs"]),
  "runtime:BOUNDARY_CONTEXT_INCOMPATIBLE": copy("相邻分段无法潜空间拼接", "相邻段模型、采样率或边界能力不兼容。", "请改用兼容模型或切换为交叉淡化边界。", "inline", ["fix_request", "select_model"]),
  "runtime:BOUNDARY_CONTEXT_MISSING": copy("缺少边界过渡上下文", "边界渲染缺少所需的前后段特征。", "请重新生成相邻段后重试。", "inline", ["retry", "refresh_state"]),
  "runtime:BOUNDARY_RENDER_FAILED": copy("分段边界渲染失败", "边界过渡音频生成失败。", "请重试；持续失败请查看日志。", "dialog", ["retry", "open_logs"]),
  "runtime:EMPTY_AUDIO": copy("推理未生成有效音频", "当前段输出为空。", "请检查文本和参考音频后重试。", "dialog", ["retry", "open_logs"]),
  "runtime:INVALID_SAMPLE_RATE": copy("音频采样率无效", "生成或参考音频的采样率不合法。", "请检查模型与参考音频后重试。", "dialog", ["fix_request", "open_logs"]),
  "runtime:CANCELLED": copy("推理已取消", "当前推理任务已按请求取消。", "如需继续，请重新发起生成。", "toast", ["dismiss", "retry"]),
  "runtime:RUNTIME_CLOSED": copy("推理运行时已关闭", "推理服务已关闭或正在重启。", "请等待服务恢复后重试。", "dialog", ["retry", "open_logs"]),
  "runtime:LEASE_EXPIRED": copy("模型租约已失效", "模型句柄已过期。", "请重试以重新获取模型。", "dialog", ["retry", "open_logs"]),
  "runtime:STALE_REQUEST": copy("推理请求已过期", "请求身份与当前运行时状态不一致。", "请刷新页面或重新发起操作。", "inline", ["refresh_state", "retry"]),
  "runtime:UNEXPECTED_RUNTIME_ERROR": copy("推理过程中发生未预期异常", "运行时未能归类的内部错误。", "请复制诊断信息并查看日志；必要时重启应用。", "dialog", ["retry", "open_logs", "copy_diagnostics"]),

  "project:READ_ONLY_DEGRADED": copy("当前工程为只读状态", "模型身份或工程能力不允许覆盖原文件。", "请另存为新工程，或重新指定可用模型。", "page", ["save_as_or_resolve_model", "view_logs"]),
  "project:ACTIVE_JOB_CONFLICT": copy("当前任务尚未结束", "后台仍有渲染或推理任务在运行。", "请等待完成，或先暂停/取消任务。", "inline", ["wait_or_cancel_job", "refresh_state"]),
  "project:NEO_WRITE_BUSY": copy("工程文件正在被使用", "工程文件正在写入或被其他操作占用。", "请等待当前操作完成后重试。", "inline", ["retry", "wait_or_cancel_job"]),
  "project:NEO_TARGET_BUSY": copy("保存目标正在被使用", "目标路径被其他进程占用。", "请稍后重试或选择其他保存位置。", "inline", ["retry", "choose_path"]),
  "project:NEO_NOT_FOUND": copy("工程文件不存在", "所选 .neo 文件已被移动或删除。", "请重新选择有效工程路径。", "dialog", ["choose_path", "refresh_recent"]),
  "project:NEO_CORRUPT": copy("工程文件已损坏", "工程文件无法读取或结构异常。", "请选择有效工程或备份文件。", "dialog", ["repair_project", "choose_path", "view_logs"]),
  "project:NEO_UNSUPPORTED_VERSION": copy("工程版本不受支持", "该 .neo 文件版本高于当前应用支持范围。", "请使用兼容版本打开或升级应用。", "dialog", ["repair_project", "view_logs"]),
  "project:NEO_SCHEMA_INVALID": copy("工程结构不完整", "工程缺少必需的表或字段。", "请选择有效工程或备份。", "dialog", ["repair_project", "view_logs"]),
  "project:NEO_CLOSURE_BROKEN": copy("工程引用材料不完整", "工程依赖的资源或关系闭包缺失。", "请选择有效工程或备份。", "dialog", ["repair_project", "view_logs"]),
  "project:NEO_HASH_MISMATCH": copy("工程材料校验失败", "工程内资源 hash 与记录不一致。", "请选择有效工程或备份。", "dialog", ["repair_project", "view_logs"]),
  "project:NEO_STORAGE_ERROR": copy("工程存储失败", "工程数据库或磁盘访问失败。", "请检查磁盘状态并查看日志。", "dialog", ["retry", "view_logs"]),
  "project:DRAFT_FLUSH_FAILED": copy("局部草稿落盘失败", "当前草稿未能写入本地存储。", "请重试或检查未应用修改。", "inline", ["retry_or_discard_draft", "view_logs"]),
  "project:WORKSPACE_CREATE_FAILED": copy("无法创建工程工作区", "工作区目录创建失败。", "请检查磁盘空间和目录权限后重试。", "dialog", ["retry_or_check_disk", "view_logs"]),
  "project:PROJECT_RENAME_CONFLICT": copy("工程名称已存在", "同目录已有同名工程。", "请使用其他名称；原工程文件名保持不变。", "inline", ["choose_name"]),
  "project:PROJECT_NOT_SAVED": copy("当前工程尚未保存", "重命名前必须先保存工程。", "请先保存 .neo 工程，再修改文件名。", "inline", ["save_first"]),
  "project:PROJECT_TARGET_CHANGED": copy("当前工程路径已变化", "保存/重命名目标已被外部改变。", "请刷新工程状态后重试。", "inline", ["refresh_state", "retry"]),
  "project:PROJECT_INVALID_NAME": copy("工程名称无效", "名称包含保留名、特殊字符或末尾空格/句点。", "请修改名称后重试。", "inline", ["fix_request"]),
  "project:PROJECT_INVALID_REQUEST": copy("工程操作参数无效", "请求字段缺失或格式错误。", "请检查输入后重试。", "inline", ["fix_request"]),
  "project:LIBRARY_DIR_INVALID": copy("工程目录设置无效", "默认目录或扫描目录不是有效的绝对路径。", "请选择存在且可访问的绝对目录后重试。", "inline", ["fix_request", "choose_directory"]),
  "project:LIBRARY_DIR_NOT_FOUND": copy("工程目录不存在", "设置中的默认工程目录已被移动或删除。", "请重新选择有效目录。", "inline", ["choose_directory", "fix_request"]),
  "project:RECENT_ITEM_NOT_FOUND": copy("最近工程记录不存在", "该最近记录已被清理或文件已移动。", "请刷新最近项目列表。", "inline", ["refresh_recent"]),

  "catalog:MODEL_MISSING": copy("模型权重文件不存在", "模型目录登记的权重文件已被移动或删除。", "请到模型库重新定位或导入模型。", "inline", ["install_resource", "select_model"]),
  "catalog:MODEL_DEGRADED": copy("当前模型为只读降级", "模型身份或版本校验未通过，不能渲染。", "请重新选择可用模型。", "inline", ["select_model", "refresh_state"]),
  "catalog:MODEL_REVISION_MISMATCH": copy("模型版本已变化", "请求的 revision 与当前模型目录不一致。", "请刷新模型列表后重新选择。", "inline", ["refresh_state", "select_model"]),
  "catalog:PRESET_NOT_FOUND": copy("未找到指定预设", "当前模型下没有该预设。", "请刷新预设列表或选择其他预设。", "inline", ["select_reference", "refresh_state"]),
  "catalog:PRESET_MODEL_MISMATCH": copy("预设不属于当前模型", "预设归属与模型不匹配。", "请切换到正确模型或选择其所属预设。", "inline", ["fix_request", "select_model"]),
  "catalog:PRESET_AUDIO_MISSING": copy("预设参考音频缺失", "预设关联的参考音频文件不存在。", "请重新选择参考音频或修复预设。", "inline", ["select_reference", "fix_request"]),
  "catalog:PRESET_AUDIO_INVALID": copy("预设参考音频无效", "音频格式、时长、大小或解码结果不符合要求。", "请更换有效音频后重试。", "inline", ["fix_request", "select_reference"]),
  "catalog:PRESET_INVALID_TRIPLET": copy("预设三元组不完整", "名称、参考文本和参考语言必须同时有效。", "请补全并修正预设信息。", "inline", ["fix_request"]),
  "catalog:PRESET_ALREADY_EXISTS": copy("预设已存在", "同一模型下已有同名预设。", "请使用其他预设名称。", "inline", ["choose_name"]),
  "catalog:PRESET_DEFAULT_PROTECTED": copy("默认预设受保护", "不能删除或取消唯一的默认预设。", "请先指定另一默认预设。", "inline", ["fix_request"]),
  "catalog:PRESET_REVISION_MISMATCH": copy("预设版本已变化", "请求的 preset revision 与当前目录不一致。", "请刷新后重新选择预设。", "inline", ["refresh_state", "select_reference"]),

  "edit_session:STATE_REVISION_CONFLICT": copy("编辑状态已变化", "当前工程/会话修订与请求不一致。", "请刷新工程状态后重新提交。", "inline", ["refresh_state", "retry"]),
  "edit_session:DOCUMENT_TARGET_CONFLICT": copy("文档目标已变化", "请求指向的文档或版本不是当前活动文档。", "请刷新后重试。", "inline", ["refresh_state", "retry"]),
  "edit_session:REQUEST_ID_CONFLICT": copy("请求 ID 冲突", "同一请求 ID 被用于不同内容。", "请刷新状态后重新发起操作。", "inline", ["refresh_state", "retry"]),
  "edit_session:CHECKPOINT_CONFLICT": copy("检查点状态已失效", "checkpoint 与当前文档、版本或工作快照不匹配。", "请刷新工程并重新选择恢复方式。", "inline", ["refresh_state", "retry"]),
  "edit_session:ACTIVE_RENDER_JOB_CONFLICT": copy("已有渲染作业运行", "当前会话不允许同时提交新的渲染作业。", "请等待当前作业完成或先取消。", "inline", ["wait_or_cancel_job", "refresh_state"]),
  "edit_session:SESSION_NOT_FOUND": copy("编辑会话不存在", "当前活动会话已结束或被替换。", "请返回项目页重新打开工程。", "page", ["refresh_state", "retry"]),
  "edit_session:JOB_NOT_FOUND": copy("渲染作业不存在", "作业记录已结束或已被清理。", "请刷新任务状态后重试。", "inline", ["refresh_state", "retry"]),
  "edit_session:ASSET_NOT_FOUND": copy("音频资产不存在", "请求的音频资产文件缺失。", "请重新生成对应段或刷新工程。", "inline", ["refresh_state", "retry"]),
  "edit_session:ASSET_EXPIRED": copy("音频资产已过期", "临时资产超过保留时间。", "请重新生成对应音频。", "inline", ["retry", "refresh_state"]),
  "edit_session:INVALID_RANGE": copy("音频范围无效", "请求的采样范围不合法。", "请刷新播放状态后重试。", "toast", ["refresh_state"]),
  "export:EXPORT_BLOCKED_PENDING_RENDER": copy("存在待生成音频", "尚有段没有有效音频，不能导出。", "请先更新音频，再重新导出。", "inline", ["update_audio", "dismiss"]),
  "export:EXPORT_FAILED": copy("导出失败", "音频或字幕文件写入失败。", "请检查导出目录后重试。", "dialog", ["retry", "view_logs"]),

  "system:SETTINGS_INVALID": copy("设置值无效", "设置项未通过校验。", "请修正后重试。", "inline", ["fix_request"]),
  "system:SETTINGS_WRITE_FAILED": copy("设置保存失败", "设置未能写入本地配置。", "请重试并检查磁盘权限。", "inline", ["retry", "view_logs"]),
  "system:RUNTIME_SETTINGS_BUSY": copy("运行时设置暂不可修改", "当前有渲染任务或模型仍在活动。", "请等待任务结束后再修改。", "inline", ["wait_or_cancel_job", "retry"]),
  "system:DIALOG_FAILED": copy("系统文件对话框打开失败", "无法打开系统文件选择窗口。", "请重试或手动输入路径。", "toast", ["retry", "fix_request"]),
  "system:CACHE_CLEAR_BUSY": copy("缓存清理暂不可执行", "当前存在活动作业。", "请等待作业结束后再清理缓存。", "inline", ["wait_or_cancel_job", "retry"]),
  "system:CACHE_CLEAR_FAILED": copy("缓存清理失败", "部分缓存文件无法删除。", "请查看日志并稍后重试。", "dialog", ["retry", "view_logs"]),
  "system:LOG_DIR_UNAVAILABLE": copy("日志目录不可用", "无法访问本地日志目录。", "请检查目录权限或重新启动应用。", "inline", ["view_logs", "retry"]),
  "system:UPDATE_CHECK_FAILED": copy("检查更新失败", "无法获取更新信息。", "请检查网络后重试。", "toast", ["retry"]),
  "system:UPDATE_DOWNLOAD_FAILED": copy("下载更新失败", "更新包下载未完成。", "请检查网络后重试。", "dialog", ["retry"]),
  "system:UPDATE_SWITCH_FAILED": copy("应用更新失败", "更新切换失败，可能已回滚。", "请稍后重试或重启应用。", "dialog", ["restart_app", "retry", "view_logs"]),
  "system:RUNTIME_NOT_INITIALIZED": copy("推理服务尚未就绪", "后端运行时还没有完成初始化。", "请稍后重试。", "toast", ["retry"]),
  "system:MODEL_LOADING_CONFIG_FAILED": copy("启动预加载设置保存失败", "模型预加载偏好未能保存。", "请重新选择模型后重试。", "inline", ["fix_request", "retry"]),
  "system:UNEXPECTED_APP_ERROR": copy("服务内部错误", "后端发生了未分类异常。", "请复制诊断信息并查看日志；必要时重启应用。", "dialog", ["retry", "view_logs", "copy_diagnostics"]),
  "validation:VALIDATION_FAILED": copy("输入参数不合法", "请求参数没有通过服务端校验。", "请按提示修正输入后重试。", "inline", ["fix_request"]),
};

const manifest = backendCatalog as { schema_version: number; errors: BackendErrorCode[] };
export const BACKEND_ERROR_CODES: BackendErrorCode[] = manifest.errors;

function errorKey(domain: string, code: string): string {
  return `${domain}:${code}`;
}

function getDomainFallback(domain: ErrorDomain): ErrorCopy {
  return DOMAIN_FALLBACK[domain] ?? DOMAIN_FALLBACK.system;
}

function syntheticCopy(entry: BackendErrorCode): ErrorCopy {
  const fallback = getDomainFallback(entry.domain);
  return {
    ...fallback,
    title: `${DOMAIN_LABELS[entry.domain]}错误（${entry.code}）`,
    summary: `${fallback.summary} 错误码：${entry.code}。`,
    presentation: entry.severity === "info" ? "toast" : fallback.presentation,
  };
}

const GENERATED_COPY: Record<string, ErrorCopy> = Object.fromEntries(
  manifest.errors.map((entry) => [errorKey(entry.domain, entry.code), syntheticCopy(entry)]),
);

export const ERROR_COPY: Record<string, ErrorCopy> = {
  ...GENERATED_COPY,
  ...SPECIFIC_COPY,
};

export function resolveErrorCopy(error: Pick<AppError, "domain" | "code">): ErrorCopy {
  return (
    ERROR_COPY[errorKey(error.domain, error.code)] ??
    SPECIFIC_COPY[error.code] ??
    getDomainFallback(error.domain)
  );
}

export function getErrorDomainFallback(domain: ErrorDomain): ErrorCopy {
  return getDomainFallback(domain);
}
