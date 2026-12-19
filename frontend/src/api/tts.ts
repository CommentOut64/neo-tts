import axios from './http'
import type { InferenceParamsCacheResponse } from '@/types/tts'

export async function getInferenceParamsCache(): Promise<InferenceParamsCacheResponse> {
  const { data } = await axios.get<InferenceParamsCacheResponse>('/v1/audio/inference/params-cache')
  return data
}

export async function putInferenceParamsCache(
  payload: Record<string, unknown>,
): Promise<InferenceParamsCacheResponse> {
  const { data } = await axios.put<InferenceParamsCacheResponse>('/v1/audio/inference/params-cache', { payload })
  return data
}
