import axios from "./http";
import type {
  DeleteProjectFileResponse,
  DiscoverProjectsResponse,
  PinRecentResponse,
  ProjectActionResponse,
  ProjectCaptureToken,
  ProjectLibraryConfigResponse,
  ProjectLibraryConfigUpdateBody,
  ProjectPayload,
  ProjectRenameRequest,
  RecentProjectsResponse,
  RemoveRecentResponse,
} from "@/types/projects";

export interface FencedProjectOperationMeta {
  clientRequestId: string;
  expectedStateRevision: number;
  expectedProjectId?: string | null;
  expectedWorkspaceId?: string | null;
}

function buildProjectFencedHeaders(meta?: FencedProjectOperationMeta): Record<string, string> | undefined {
  if (!meta) {
    return undefined;
  }
  return {
    "X-Client-Request-Id": meta.clientRequestId,
    "X-Expected-State-Revision": String(meta.expectedStateRevision),
  };
}

function buildExpectedIdentityBody(meta?: FencedProjectOperationMeta): Record<string, string | null> {
  if (!meta) {
    return {};
  }
  const result: Record<string, string | null> = {};
  if (meta.expectedProjectId !== undefined) {
    result.expected_project_id = meta.expectedProjectId;
  }
  if (meta.expectedWorkspaceId !== undefined) {
    result.expected_workspace_id = meta.expectedWorkspaceId;
  }
  return result;
}

export async function createProject(
  input: {
    project_id?: string;
    workspace_id?: string;
  } = {},
  meta?: FencedProjectOperationMeta,
): Promise<ProjectActionResponse> {
  const headers = buildProjectFencedHeaders(meta);
  const body = { ...input, ...buildExpectedIdentityBody(meta) };
  const { data } = await axios.post<ProjectActionResponse>(
    "/v1/projects/new",
    body,
    headers ? { headers } : undefined,
  );
  return data;
}

export async function openProject(
  path: string,
  meta?: FencedProjectOperationMeta,
): Promise<ProjectActionResponse> {
  const headers = buildProjectFencedHeaders(meta);
  const body = { path, ...buildExpectedIdentityBody(meta) };
  const { data } = await axios.post<ProjectActionResponse>(
    "/v1/projects/open",
    body,
    headers ? { headers } : undefined,
  );
  return data;
}

export async function renameProject(name: string, expectedTargetPath: string): Promise<ProjectActionResponse> {
  const body: ProjectRenameRequest = {
    name, expected_target_path: expectedTargetPath,
  };
  const { data } = await axios.post<ProjectActionResponse>("/v1/projects/rename", body);
  return data;
}

export async function saveProject(
  payload: ProjectPayload,
  token?: ProjectCaptureToken,
  target?: string,
): Promise<ProjectActionResponse> {
  const { data } = await axios.post<ProjectActionResponse>("/v1/projects/save", {
    payload,
    ...(token ? { token } : {}),
    ...(target ? { target } : {}),
  });
  return data;
}

export async function closeProject(
  meta?: FencedProjectOperationMeta,
): Promise<ProjectActionResponse> {
  const headers = buildProjectFencedHeaders(meta);
  const body = buildExpectedIdentityBody(meta);
  const { data } = await axios.post<ProjectActionResponse>(
    "/v1/projects/close",
    body,
    headers ? { headers } : undefined,
  );
  return data;
}

export async function saveProjectAs(
  payload: ProjectPayload,
  target: string,
  token?: ProjectCaptureToken,
  options?: { bindTarget?: boolean },
): Promise<ProjectActionResponse> {
  const { data } = await axios.post<ProjectActionResponse>("/v1/projects/save-as", {
    payload,
    target,
    ...(token ? { token } : {}),
    bind_target: options?.bindTarget ?? true,
  });
  return data;
}

export async function importLegacyProject(
  path: string,
  projectId?: string,
  meta?: FencedProjectOperationMeta,
): Promise<ProjectActionResponse> {
  const headers = buildProjectFencedHeaders(meta);
  const { data } = await axios.post<ProjectActionResponse>(
    "/v1/projects/import-legacy",
    {
      path,
      ...(projectId ? { project_id: projectId } : {}),
      ...buildExpectedIdentityBody(meta),
    },
    headers ? { headers } : undefined,
  );
  return data;
}

export async function getProjectState(): Promise<ProjectActionResponse> {
  const { data } = await axios.get<ProjectActionResponse>("/v1/projects/state");
  return data;
}

export async function getRecentProjects(options?: {
  limit?: number;
  include_missing?: boolean;
}): Promise<RecentProjectsResponse> {
  const { data } = await axios.get<RecentProjectsResponse>("/v1/projects/recent", {
    params: options,
  });
  return data;
}

export async function removeRecentProject(path: string): Promise<RemoveRecentResponse> {
  const { data } = await axios.delete<RemoveRecentResponse>("/v1/projects/recent", {
    data: { path },
  });
  return data;
}

export async function deleteProjectFile(path: string): Promise<DeleteProjectFileResponse> {
  const { data } = await axios.delete<DeleteProjectFileResponse>("/v1/projects/file", {
    data: { path },
  });
  return data;
}

export async function clearMissingRecentProjects(): Promise<RemoveRecentResponse> {
  const { data } = await axios.delete<RemoveRecentResponse>("/v1/projects/recent", {
    data: { remove_missing: true },
  });
  return data;
}

export async function clearRecentProjects(): Promise<{ ok: boolean; removed_count: number }> {
  const { data } = await axios.delete<{ ok: boolean; removed_count: number }>(
    "/v1/projects/recent/all",
  );
  return data;
}

export async function pinRecentProject(
  path: string,
  pinned: boolean,
): Promise<PinRecentResponse> {
  const { data } = await axios.patch<PinRecentResponse>("/v1/projects/recent/pin", {
    path,
    pinned,
  });
  return data;
}

export async function discoverProjects(options?: {
  directory?: string;
  depth?: number;
  query?: string;
}): Promise<DiscoverProjectsResponse> {
  const { data } = await axios.get<DiscoverProjectsResponse>("/v1/projects/discover", {
    params: options,
  });
  return data;
}

export async function getProjectLibraryConfig(): Promise<ProjectLibraryConfigResponse> {
  const { data } = await axios.get<ProjectLibraryConfigResponse>("/v1/projects/library-config");
  return data;
}

export async function updateProjectLibraryConfig(
  body: ProjectLibraryConfigUpdateBody,
): Promise<ProjectLibraryConfigResponse> {
  const { data } = await axios.put<ProjectLibraryConfigResponse>(
    "/v1/projects/library-config",
    body,
  );
  return data;
}
