import { request } from './client'
import { moduleMeta } from '@/data/modules'
import type { ActionResult, EntryRow, OverviewResult, PageResult } from '@/data/types'

export { moduleMeta }

export async function listEntries(
  key: string,
  filters: Record<string, string> = {},
): Promise<PageResult> {
  const query = new URLSearchParams(filters)
  query.set('size', '200')
  const items: EntryRow[] = []
  for (let page = 1; ; page++) {
    query.set('page', String(page))
    const response = await request(`/api/${key}?${query}`)
    if (!response.ok) throw new Error('业务数据读取失败')
    const result: PageResult = await response.json()
    items.push(...result.items)
    if (!result.items.length || items.length >= result.total) {
      return { ...result, items, total: items.length }
    }
  }
}

export async function createEntry(
  key: string,
  values: Record<string, string>,
): Promise<ActionResult> {
  const response = await request(`/api/${key}`, {
    method: 'POST',
    body: JSON.stringify({ values }),
  })
  return await response.json()
}

export async function runAction(
  key: string,
  id: number,
  action: string,
): Promise<ActionResult> {
  const response = await request(`/api/${key}/${id}/actions`, {
    method: 'POST',
    body: JSON.stringify({ action }),
  })
  return await response.json()
}

export async function downloadEntries(
  key: string,
  filters: Record<string, string> = {},
): Promise<void> {
  const query = new URLSearchParams(filters).toString()
  const response = await request(`/api/${key}/export?${query}`)
  if (!response.ok) throw new Error('业务数据导出失败')
  const url = URL.createObjectURL(await response.blob())
  const anchor = document.createElement('a')
  anchor.href = url
  anchor.download = `${key}.csv`
  document.body.appendChild(anchor)
  anchor.click()
  document.body.removeChild(anchor)
  URL.revokeObjectURL(url)
}

export async function loadOverview(): Promise<OverviewResult> {
  const response = await request('/api/overview')
  if (!response.ok) throw new Error('运营概览读取失败')
  return await response.json()
}

// ---------------------------------------------------------------------------
// 路线坐标交付
// ---------------------------------------------------------------------------
import type {
  DeliveryBatch,
  DeliveryCommandResult,
  DeliveryComparison,
  DeliveryList,
  DeliveryPoint,
} from '@/data/delivery'

export async function listDeliveries(draftId?: number): Promise<DeliveryList> {
  const suffix = draftId ? `?draft_id=${draftId}` : ''
  const response = await request(`/api/route-deliveries${suffix}`)
  if (!response.ok) throw new Error('路线坐标交付读取失败')
  return (await response.json()) as DeliveryList
}

export async function loadDelivery(batchId: number): Promise<DeliveryBatch> {
  const response = await request(`/api/route-deliveries/${batchId}`)
  if (!response.ok) throw new Error('交付归档详情读取失败')
  return (await response.json()) as DeliveryBatch
}

export async function loadDeliveryByDraft(draftId: number): Promise<DeliveryBatch | null> {
  const response = await request(`/api/route-deliveries/by-draft/${draftId}`)
  if (response.status === 404) return null
  if (!response.ok) throw new Error('路线草稿的交付资料读取失败')
  return (await response.json()) as DeliveryBatch
}

export async function createDelivery(
  form: { route_code: string; individual?: string; recorder?: string; remark?: string },
  file: File,
): Promise<DeliveryCommandResult & DeliveryBatch> {
  const body = new FormData()
  Object.entries(form).forEach(([key, value]) => body.append(key, value ?? ''))
  body.append('file', file)
  const response = await request('/api/route-deliveries', { method: 'POST', body })
  return (await response.json()) as DeliveryCommandResult & DeliveryBatch
}

export async function uploadDeliveryVersion(
  batchId: number,
  file: File,
  label: string,
): Promise<DeliveryCommandResult> {
  const body = new FormData()
  body.append('label', label)
  body.append('file', file)
  const response = await request(`/api/route-deliveries/${batchId}/versions`, {
    method: 'POST',
    body,
  })
  return (await response.json()) as DeliveryCommandResult
}

export async function uploadCorrection(
  batchId: number,
  file: File,
  label: string,
): Promise<DeliveryCommandResult> {
  const body = new FormData()
  body.append('label', label)
  body.append('file', file)
  const response = await request(`/api/route-deliveries/${batchId}/corrections`, {
    method: 'POST',
    body,
  })
  return (await response.json()) as DeliveryCommandResult
}

export async function confirmDelivery(
  batchId: number,
  versionId?: number,
): Promise<DeliveryCommandResult> {
  const suffix = versionId ? `?version_id=${versionId}` : ''
  const response = await request(`/api/route-deliveries/${batchId}/confirm${suffix}`, {
    method: 'POST',
  })
  return (await response.json()) as DeliveryCommandResult
}

export async function resumeDelivery(batchId: number): Promise<DeliveryCommandResult> {
  const response = await request(`/api/route-deliveries/${batchId}/resume`, {
    method: 'POST',
  })
  return (await response.json()) as DeliveryCommandResult
}

export async function compareDelivery(
  batchId: number,
  left?: number,
  right?: number,
): Promise<DeliveryComparison> {
  const query = new URLSearchParams()
  if (left) query.set('left', String(left))
  if (right) query.set('right', String(right))
  const response = await request(`/api/route-deliveries/${batchId}/compare?${query}`)
  if (!response.ok) throw new Error('两版核对结果读取失败')
  return (await response.json()) as DeliveryComparison
}

export async function loadDeliveryPoints(
  batchId: number,
  versionId: number,
): Promise<{ points: DeliveryPoint[]; legacy_quoted_points: number }> {
  const response = await request(
    `/api/route-deliveries/${batchId}/versions/${versionId}/points`,
  )
  if (!response.ok) throw new Error('交付采样点读取失败')
  return await response.json()
}

export async function downloadDeliveryFile(url: string, filename: string): Promise<void> {
  const response = await request(url)
  if (!response.ok) throw new Error('交付文件读取失败')
  const blobUrl = URL.createObjectURL(await response.blob())
  const anchor = document.createElement('a')
  anchor.href = blobUrl
  anchor.download = filename
  document.body.appendChild(anchor)
  anchor.click()
  document.body.removeChild(anchor)
  URL.revokeObjectURL(blobUrl)
}
