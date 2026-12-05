import http from "./http";

export interface CatalogTreeItem {
  model: {
    model_id: string;
    model_revision: string;
    gpt_path_hint: string;
    sovits_path_hint: string;
    version_status: string;
  };
  presets: Array<{
    preset_id: string;
    preset_revision: string;
    model_id: string;
    model_revision: string;
  }>;
}

export async function getModelCatalogTree(): Promise<CatalogTreeItem[]> {
  const { data } = await http.get<CatalogTreeItem[]>("/v1/model-catalog/tree");
  return data;
}
