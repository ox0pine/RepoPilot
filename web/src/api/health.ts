import { request } from './client'

export interface HealthResponse {
  status: 'ok'
  worker: {
    status: 'online' | 'offline'
    last_heartbeat: string | null
  }
}

export function getHealth(signal: AbortSignal): Promise<HealthResponse> {
  return request('/api/health', { signal })
}
