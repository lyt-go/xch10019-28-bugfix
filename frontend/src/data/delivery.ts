/** 路线坐标交付：版本、文件与核对结果。 */

export type DeliveryVersion = {
  version_id: number
  label: string
  kind: 'original' | 'replacement' | 'correction'
  filename: string
  stage: string
  error: string | null
  sha256: string
  size: number
  point_count: number
  legacy_quoted: boolean
  correction_no: string | null
  created_at: string
  adopted_at: string | null
  download_url: string
  points_url: string
}

export type DeliveryPoint = {
  device_no: string
  point_no: string
  longitude: string
  latitude: string
  sample_range: string
  remark: string
  raw_longitude: string
  raw_latitude: string
  legacy_quoted: boolean
}

export type DeliveryComparison = {
  batch_id?: number
  left_version_id: number | null
  right_version_id: number | null
  left_label?: string
  right_label?: string
  same_keys: boolean
  equivalent: boolean
  missing: {
    device_no: string
    point_no: string
    sample_range: string
    foreign_device_same_point: boolean
    foreign_candidates: string[]
  }[]
  extra: { device_no: string; point_no: string; longitude: string; latitude: string }[]
  changed: {
    device_no: string
    point_no: string
    sample_range: string
    old_longitude: string
    old_latitude: string
    new_longitude: string
    new_latitude: string
    old_legacy_quoted: boolean
    new_legacy_quoted: boolean
  }[]
  range_changed: {
    device_no: string
    point_no: string
    old_sample_range: string
    new_sample_range: string
  }[]
  old_count: number
  new_count: number
  compared_count: number
  device_nos?: string[]
  message?: string
}

export type DeliveryDraft = {
  id: number | null
  status: string | null
  delivery_version_id: number | null
  delivery_version_label: string | null
  delivery_acceptance_no: string | null
  delivery_file: string | null
  delivery_file_sha256: string | null
  delivery_point_count: number | null
  delivery_correction_no: string | null
  delivery_download_url: string | null
  uses_adopted_version: boolean
  uses_pending_version: boolean
}

export type DeliveryBatch = {
  batch_id: number
  acceptance_no: string
  first_acceptance_no: string
  route_code: string
  individual: string
  status: string
  draft_id: number | null
  point_count: number
  adopted_point_count: number
  first_version: DeliveryVersion | null
  original: DeliveryVersion | null
  adopted: DeliveryVersion | null
  pending: DeliveryVersion | null
  correction: DeliveryVersion | null
  versions: DeliveryVersion[]
  files: {
    role: string
    version_id: number
    label: string
    filename: string
    sha256: string
    download_url: string
  }[]
  events: { step: string; detail: string | null; version_id: number | null; created_at: string }[]
  recovery: {
    required: boolean
    completed_step: string
    next_step: string
    can_resume: boolean
    message: string
  } | null
  replacement: {
    succeeded: boolean
    adopted_version_id: number | null
    pending_version_id: number | null
  }
  draft: DeliveryDraft
  duplicate?: boolean
  message?: string
}

export type DeliveryList = {
  items: DeliveryBatch[]
  total: number
}

export type DeliveryCommandResult = {
  ok: boolean
  duplicate?: boolean
  needs_correction?: boolean
  registered?: string
  resumed?: boolean
  correction_no?: string
  message: string
  download_url?: string
  comparison?: DeliveryComparison
  batch_id?: number
  version?: DeliveryVersion
  detail?: DeliveryBatch
  errors?: string[]
}
