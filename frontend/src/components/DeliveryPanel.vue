<template>
  <section class="delivery-panel" data-testid="delivery-panel">
    <header class="delivery-head">
      <div>
        <h3>路线坐标交付表</h3>
        <p class="delivery-desc">
          按设备号、点号和正规坐标核对两版交付凭据，在原路线草稿上确认采用哪一份。
          坐标保留负数符号与小数位；备注中的表格公式仍按文本处理。
        </p>
      </div>
      <button class="btn" data-testid="delivery-refresh" type="button" @click="reloadAll">
        刷新交付资料
      </button>
    </header>

    <p v-if="errorMessage" class="error-text" data-testid="delivery-error">{{ errorMessage }}</p>
    <p v-if="notice" class="delivery-notice" data-testid="delivery-notice">{{ notice }}</p>

    <div class="delivery-layout">
      <aside class="delivery-list">
        <h4>已受理批次</h4>
        <button
          v-for="item in batches"
          :key="item.batch_id"
          type="button"
          class="delivery-item"
          :class="{ active: item.batch_id === selectedId }"
          :data-testid="`delivery-batch-${item.batch_id}`"
          @click="selectBatch(item.batch_id)"
        >
          <strong>{{ item.route_code }}</strong>
          <span>{{ item.acceptance_no }}</span>
          <span>{{ item.status }} · {{ item.point_count }} 点</span>
          <span class="delivery-draft-state" :data-testid="`delivery-draft-state-${item.batch_id}`">
            草稿{{ item.draft.uses_adopted_version ? '已采用最新交付' : '仍引用旧交付' }}
          </span>
        </button>
        <p v-if="!batches.length" class="empty-state">还没有受理任何坐标交付表</p>
      </aside>

      <div class="delivery-detail">
        <form class="delivery-create" data-testid="delivery-create-form" @submit.prevent="accept">
          <h4>受理原格式交付表并建立路线草稿</h4>
          <div class="delivery-fields">
            <label>
              <span>路线编号</span>
              <input v-model="createForm.route_code" data-testid="delivery-route-code" required />
            </label>
            <label>
              <span>追踪个体</span>
              <input v-model="createForm.individual" data-testid="delivery-individual" />
            </label>
            <label>
              <span>记录人</span>
              <input v-model="createForm.recorder" data-testid="delivery-recorder" />
            </label>
            <label class="delivery-file-field">
              <span>交付表文件</span>
              <input data-testid="delivery-original-file" type="file" accept=".csv,text/csv" @change="pickOriginal" />
            </label>
          </div>
          <button class="btn primary" data-testid="delivery-accept" type="submit" :disabled="busy">
            受理并建立草稿
          </button>
        </form>

        <template v-if="detail">
          <section class="delivery-summary">
            <div class="delivery-card">
              <span>首次受理号</span>
              <strong data-testid="delivery-acceptance-no">{{ detail.first_acceptance_no }}</strong>
            </div>
            <div class="delivery-card">
              <span>当前状态</span>
              <strong data-testid="delivery-status">{{ detail.status }}</strong>
            </div>
            <div class="delivery-card">
              <span>本组样点数</span>
              <strong data-testid="delivery-point-count">{{ detail.point_count }}</strong>
            </div>
            <div class="delivery-card">
              <span>替换结果</span>
              <strong
                :class="detail.replacement.succeeded ? 'ok-text' : 'warn-text'"
                data-testid="delivery-replacement-result"
              >
                {{ detail.replacement.succeeded ? '已替换成功' : '尚未确认替换' }}
              </strong>
            </div>
          </section>

          <p
            v-if="detail.recovery"
            class="delivery-recovery"
            data-testid="delivery-recovery"
          >
            检测到上次操作中断：文件已保存，尚未确认替换回执。
            当前草稿
            <strong>{{ detail.draft.uses_pending_version ? '已改用新表' : '仍引用旧表' }}</strong>；
            可从「{{ recoveryStepLabel(detail.recovery.completed_step) }}」之后继续。
            <button class="btn" data-testid="delivery-resume" type="button" :disabled="busy" @click="resume">
              从已完成步骤恢复
            </button>
          </p>

          <section class="delivery-draft" data-testid="delivery-draft">
            <h4>当前路线草稿</h4>
            <p>
              草稿 #{{ detail.draft.id }} · {{ detail.draft.status || '—' }} ·
              引用版本
              <strong data-testid="delivery-draft-version">
                {{ detail.draft.delivery_version_label || '—' }}
              </strong>
              （{{ detail.draft.uses_adopted_version ? '已改用新表' : '未采用新表' }}）·
              样点 {{ detail.draft.delivery_point_count ?? '—' }}
            </p>
            <button
              v-if="detail.draft.delivery_download_url"
              class="link"
              data-testid="delivery-draft-download"
              type="button"
              @click="download(detail.draft.delivery_download_url, 'draft-delivery.csv')"
            >
              下载草稿引用的文件
            </button>
          </section>

          <section class="delivery-files">
            <h4>归档原始文件</h4>
            <ul>
              <li v-for="version in detail.versions" :key="version.version_id">
                <span class="delivery-kind">{{ kindLabel(version.kind) }}</span>
                <span>{{ version.label }}</span>
                <span class="delivery-meta">{{ version.filename }} · {{ version.point_count }} 点</span>
                <span v-if="version.legacy_quoted" class="delivery-legacy" :data-testid="`delivery-legacy-${version.version_id}`">
                  旧格式负数坐标
                </span>
                <span v-if="version.correction_no" class="delivery-meta">
                  更正凭据 {{ version.correction_no }}
                </span>
                <span class="delivery-meta">{{ stageLabel(version.stage) }}</span>
                <span v-if="version.error" class="error-text">{{ version.error }}</span>
                <button
                  class="link"
                  :data-testid="`delivery-download-${version.version_id}`"
                  type="button"
                  @click="download(version.download_url, version.filename)"
                >
                  下载原样文件
                </button>
              </li>
            </ul>
          </section>

          <section class="delivery-compare">
            <header class="delivery-compare-head">
              <h4>两版核对</h4>
              <select v-model.number="leftVersion" data-testid="delivery-compare-left" @change="loadComparison">
                <option v-for="version in detail.versions" :key="version.version_id" :value="version.version_id">
                  左：{{ version.label }}
                </option>
              </select>
              <select v-model.number="rightVersion" data-testid="delivery-compare-right" @change="loadComparison">
                <option v-for="version in detail.versions" :key="version.version_id" :value="version.version_id">
                  右：{{ version.label }}
                </option>
              </select>
            </header>
            <p v-if="compareMessage" class="delivery-notice" data-testid="delivery-compare-message">
              {{ compareMessage }}
            </p>
            <table v-if="comparison" class="data-table" data-testid="delivery-compare-table">
              <thead>
                <tr>
                  <th>设备号</th>
                  <th>点号</th>
                  <th>采样范围</th>
                  <th>左版坐标</th>
                  <th>右版坐标</th>
                  <th>结论</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="row in compareRows" :key="`${row.device_no}-${row.point_no}`">
                  <td>{{ row.device_no }}</td>
                  <td>{{ row.point_no }}</td>
                  <td>{{ row.sample_range }}</td>
                  <td>{{ row.left }}</td>
                  <td>{{ row.right }}</td>
                  <td :class="row.verdict === '一致' ? 'ok-text' : 'warn-text'">{{ row.verdict }}</td>
                </tr>
              </tbody>
            </table>
          </section>

          <section class="delivery-actions">
            <label class="delivery-file-field">
              <span>修复版 / 等值替换文件</span>
              <input data-testid="delivery-replacement-file" type="file" accept=".csv,text/csv" @change="pickReplacement" />
            </label>
            <button class="btn primary" data-testid="delivery-upload" type="button" :disabled="busy" @click="uploadReplacement">
              上传并校验
            </button>
            <button class="btn" data-testid="delivery-confirm" type="button" :disabled="busy" @click="confirmReplacement">
              确认替换回执
            </button>
            <label class="delivery-file-field">
              <span>坐标更正文件（有效坐标确实改变时）</span>
              <input data-testid="delivery-correction-file" type="file" accept=".csv,text/csv" @change="pickCorrection" />
            </label>
            <button class="btn" data-testid="delivery-correction" type="button" :disabled="busy" @click="sendCorrection">
              提交更正
            </button>
          </section>
        </template>
      </div>
    </div>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'

import {
  compareDelivery,
  confirmDelivery,
  createDelivery,
  downloadDeliveryFile,
  listDeliveries,
  loadDelivery,
  resumeDelivery,
  uploadCorrection,
  uploadDeliveryVersion,
} from '@/api/backend-service'
import type {
  DeliveryBatch,
  DeliveryComparison,
  DeliveryVersion,
} from '@/data/delivery'

const batches = ref<DeliveryBatch[]>([])
const selectedId = ref<number | null>(null)
const detail = ref<DeliveryBatch | null>(null)
const comparison = ref<DeliveryComparison | null>(null)
const leftVersion = ref<number | null>(null)
const rightVersion = ref<number | null>(null)
const compareMessage = ref('')
const errorMessage = ref('')
const notice = ref('')
const busy = ref(false)
const createForm = ref({ route_code: '', individual: '', recorder: '' })
const originalFile = ref<File | null>(null)
const replacementFile = ref<File | null>(null)
const correctionFile = ref<File | null>(null)

const compareRows = computed(() => {
  const result = comparison.value
  if (!result) return []
  const rows: {
    device_no: string
    point_no: string
    sample_range: string
    left: string
    right: string
    verdict: string
  }[] = []
  for (const item of result.changed) {
    rows.push({
      device_no: item.device_no,
      point_no: item.point_no,
      sample_range: item.sample_range,
      left: `${item.old_longitude}, ${item.old_latitude}`,
      right: `${item.new_longitude}, ${item.new_latitude}`,
      verdict: '坐标变化',
    })
  }
  for (const item of result.missing) {
    rows.push({
      device_no: item.device_no,
      point_no: item.point_no,
      sample_range: item.sample_range,
      left: `${item.point_no} 存在`,
      right: item.foreign_device_same_point
        ? `缺行；仅 ${item.foreign_candidates.join('、')} 的同名点`
        : '缺行',
      verdict: '缺少本设备本点',
    })
  }
  for (const item of result.extra) {
    rows.push({
      device_no: item.device_no,
      point_no: item.point_no,
      sample_range: '—',
      left: '无',
      right: `${item.longitude}, ${item.latitude}`,
      verdict: '多出点位',
    })
  }
  for (const item of result.range_changed) {
    rows.push({
      device_no: item.device_no,
      point_no: item.point_no,
      sample_range: `${item.old_sample_range} → ${item.new_sample_range}`,
      left: '—',
      right: '—',
      verdict: '采样范围变化',
    })
  }
  if (!rows.length) {
    rows.push({
      device_no: '—',
      point_no: '—',
      sample_range: `${result.old_count} → ${result.new_count}`,
      left: '等值',
      right: '等值',
      verdict: '一致',
    })
  }
  return rows
})

function kindLabel(kind: string): string {
  return kind === 'original' ? '原表' : kind === 'correction' ? '更正表' : '替换版'
}

function stageLabel(stage: string): string {
  const labels: Record<string, string> = {
    saved: '文件已保存',
    parsed: '已解析',
    validated: '校验通过',
    adopted: '已采用',
    superseded: '已被替代',
    rejected: '校验未通过',
    needs_correction: '需另行更正',
    correction: '已登记更正',
    duplicate: '等值重复',
  }
  return labels[stage] ?? stage
}

function recoveryStepLabel(step: string): string {
  const labels: Record<string, string> = {
    file_saved: '文件保存',
    parsed: '解析交付表',
    validated: '核对设备号、点号和坐标',
  }
  return labels[step] ?? step
}

function setError(error: unknown, fallback: string) {
  errorMessage.value = error instanceof Error ? error.message : fallback
}

async function reloadAll() {
  try {
    const result = await listDeliveries()
    batches.value = result.items
    if (selectedId.value && !result.items.some((item) => item.batch_id === selectedId.value)) {
      selectedId.value = null
      detail.value = null
    }
  } catch (error) {
    setError(error, '交付批次读取失败')
  }
}

async function selectBatch(batchId: number) {
  selectedId.value = batchId
  try {
    detail.value = await loadDelivery(batchId)
    await loadComparison()
  } catch (error) {
    setError(error, '交付归档详情读取失败')
  }
}

async function refreshDetail() {
  if (selectedId.value == null) return
  detail.value = await loadDelivery(selectedId.value)
  await loadComparison()
  await reloadAll()
}

async function loadComparison() {
  compareMessage.value = ''
  comparison.value = null
  const current = detail.value
  if (!current || current.versions.length < 2) {
    if (current) compareMessage.value = '当前只有一份交付版本，无需两版核对'
    return
  }
  leftVersion.value = leftVersion.value ?? current.adopted?.version_id ?? current.versions[0].version_id
  rightVersion.value =
    rightVersion.value ?? current.pending?.version_id ?? current.versions[current.versions.length - 1].version_id
  if (leftVersion.value === rightVersion.value) {
    compareMessage.value = '请选择两份不同的版本进行核对'
    return
  }
  try {
    comparison.value = await compareDelivery(current.batch_id, leftVersion.value, rightVersion.value)
  } catch (error) {
    setError(error, '两版核对失败')
  }
}

function pickOriginal(event: Event) {
  originalFile.value = (event.target as HTMLInputElement).files?.[0] ?? null
}

function pickReplacement(event: Event) {
  replacementFile.value = (event.target as HTMLInputElement).files?.[0] ?? null
}

function pickCorrection(event: Event) {
  correctionFile.value = (event.target as HTMLInputElement).files?.[0] ?? null
}

async function accept() {
  errorMessage.value = ''
  notice.value = ''
  if (!originalFile.value) {
    errorMessage.value = '请选择原格式交付表文件'
    return
  }
  busy.value = true
  try {
    const result = await createDelivery(createForm.value, originalFile.value)
    notice.value = result.message ?? '已受理交付表'
    selectedId.value = result.batch_id
    await refreshDetail()
  } catch (error) {
    setError(error, '受理交付表失败')
  } finally {
    busy.value = false
  }
}

async function uploadReplacement() {
  errorMessage.value = ''
  notice.value = ''
  if (selectedId.value == null || !replacementFile.value) {
    errorMessage.value = '请先选择要替换的交付批次和修复版文件'
    return
  }
  busy.value = true
  try {
    const result = await uploadDeliveryVersion(
      selectedId.value,
      replacementFile.value,
      `修复版 ${new Date().toLocaleTimeString('zh-CN')}`,
    )
    notice.value = result.message
    await refreshDetail()
  } catch (error) {
    setError(error, '修复版上传失败')
  } finally {
    busy.value = false
  }
}

async function confirmReplacement() {
  errorMessage.value = ''
  notice.value = ''
  if (selectedId.value == null) return
  busy.value = true
  try {
    const result = await confirmDelivery(selectedId.value, rightVersion.value ?? undefined)
    notice.value = result.message
    await refreshDetail()
  } catch (error) {
    setError(error, '确认替换回执失败')
  } finally {
    busy.value = false
  }
}

async function resume() {
  errorMessage.value = ''
  notice.value = ''
  if (selectedId.value == null) return
  busy.value = true
  try {
    const result = await resumeDelivery(selectedId.value)
    notice.value = result.message
    await refreshDetail()
  } catch (error) {
    setError(error, '恢复中断步骤失败')
  } finally {
    busy.value = false
  }
}

async function sendCorrection() {
  errorMessage.value = ''
  notice.value = ''
  if (selectedId.value == null || !correctionFile.value) {
    errorMessage.value = '请先选择要更正的交付批次和更正文件'
    return
  }
  busy.value = true
  try {
    const result = await uploadCorrection(
      selectedId.value,
      correctionFile.value,
      `更正 ${new Date().toLocaleTimeString('zh-CN')}`,
    )
    notice.value = result.ok
      ? result.message
      : result.message
    await refreshDetail()
  } catch (error) {
    setError(error, '提交更正失败')
  } finally {
    busy.value = false
  }
}

async function download(url: string, filename: string) {
  try {
    await downloadDeliveryFile(url, filename)
  } catch (error) {
    setError(error, '交付文件下载失败')
  }
}

onMounted(async () => {
  await reloadAll()
  const first = batches.value[0]
  if (first) await selectBatch(first.batch_id)
})
</script>

<style scoped>
.delivery-panel {
  background: #fff;
  border: 1px solid var(--border);
  border-radius: 10px;
  padding: 16px;
  margin: 0 0 18px;
}
.delivery-head {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: 12px;
}
.delivery-head h3 {
  margin: 0;
}
.delivery-desc {
  color: var(--muted);
  font-size: 12px;
  margin: 4px 0 12px;
  max-width: 72ch;
}
.delivery-layout {
  display: grid;
  grid-template-columns: 230px minmax(0, 1fr);
  gap: 14px;
}
.delivery-list h4,
.delivery-create h4,
.delivery-files h4,
.delivery-draft h4,
.delivery-compare h4 {
  margin: 0 0 8px;
  font-size: 13px;
}
.delivery-item {
  display: flex;
  flex-direction: column;
  gap: 2px;
  width: 100%;
  text-align: left;
  border: 1px solid var(--border);
  border-radius: 8px;
  background: #f8faf8;
  padding: 8px 10px;
  margin-bottom: 6px;
  font-size: 12px;
  cursor: pointer;
}
.delivery-item.active {
  border-color: var(--brand);
  box-shadow: 0 0 0 1px var(--brand) inset;
}
.delivery-draft-state {
  color: var(--muted);
}
.delivery-detail {
  min-width: 0;
}
.delivery-create {
  border: 1px dashed var(--border);
  border-radius: 8px;
  padding: 12px;
  margin-bottom: 14px;
}
.delivery-fields {
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
  margin-bottom: 10px;
}
.delivery-fields label {
  display: flex;
  flex-direction: column;
  gap: 4px;
  font-size: 12px;
  color: var(--muted);
}
.delivery-file-field {
  display: flex;
  flex-direction: column;
  gap: 4px;
  font-size: 12px;
  color: var(--muted);
}
.delivery-summary {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(130px, 1fr));
  gap: 10px;
  margin-bottom: 12px;
}
.delivery-card {
  border: 1px solid var(--border);
  border-radius: 8px;
  padding: 8px 10px;
  display: flex;
  flex-direction: column;
  gap: 2px;
  font-size: 12px;
  color: var(--muted);
}
.delivery-card strong {
  font-size: 14px;
  color: #1f2937;
}
.delivery-recovery {
  background: #fff7e6;
  border: 1px solid #f0c36b;
  border-radius: 8px;
  padding: 10px;
  font-size: 13px;
  margin: 0 0 12px;
}
.delivery-recovery .btn {
  margin-left: 8px;
}
.delivery-draft,
.delivery-files,
.delivery-compare,
.delivery-actions {
  border-top: 1px solid var(--border);
  padding-top: 10px;
  margin-top: 10px;
}
.delivery-files ul {
  list-style: none;
  margin: 0;
  padding: 0;
  font-size: 13px;
}
.delivery-files li {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  padding: 4px 0;
}
.delivery-kind {
  border: 1px solid var(--border);
  border-radius: 4px;
  padding: 0 6px;
  font-size: 11px;
}
.delivery-meta {
  color: var(--muted);
  font-size: 12px;
}
.delivery-legacy {
  color: #9a5b00;
  font-size: 12px;
}
.delivery-notice {
  color: #1d6f42;
  font-size: 13px;
  margin: 6px 0;
}
.ok-text {
  color: #1d6f42;
}
.warn-text {
  color: #9a5b00;
}
.delivery-compare-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  margin-bottom: 8px;
}
.delivery-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: flex-end;
  gap: 10px;
}
@media (max-width: 860px) {
  .delivery-layout {
    grid-template-columns: 1fr;
  }
}
</style>
