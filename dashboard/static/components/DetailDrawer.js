import { computed, ref, watch } from '../vendor/vue.esm-browser.prod.js';
import { STATUS_ZH, copyToClipboard, fmtSec, fmtSize, formatModelLabel } from '../utils.js';
import { DeliveryReviewPanel } from './DeliveryReviewPanel.js';
import { QuestionSidebar } from './QuestionSidebar.js';

export const DetailDrawer = {
  name: 'DetailDrawer',
  components: { DeliveryReviewPanel, QuestionSidebar },
  props: {
    vid: { type: String, default: null },
    pendingOnly: { type: Boolean, default: false },
    showToast: { type: Function, required: true }
  },
  emits: ['close', 'refresh-overview', 'open-lightbox'],
  setup(props, { emit }) {
    const loading = ref(false);
    const loadError = ref('');
    const detail = ref(null);
    const delivReloadKey = ref(0);
    const delivPanelRef = ref(null);
    const excelDirty = ref(0);
    const excelCompliance = ref({ hasDelivery: false, pending: 0, notifyFeishu: true });

    const sidebarOpen = ref(false);
    const sidebarFocusQid = ref('');
    const sidebarDirty = ref(false);
    const deleting = ref(false);
    const retrying = ref(false);

    async function loadDetail() {
      if (!props.vid) {
        detail.value = null;
        return;
      }
      loading.value = true;
      loadError.value = '';
      try {
        const res = await fetch(`/api/video/${encodeURIComponent(props.vid)}`, { cache: 'no-store' });
        if (!res.ok) throw new Error('HTTP ' + res.status);
        detail.value = await res.json();
      } catch (err) {
        loadError.value = err.message;
        detail.value = null;
      } finally {
        loading.value = false;
      }
    }

    watch(() => props.vid, (newVid) => {
      sidebarOpen.value = false;
      sidebarFocusQid.value = '';
      sidebarDirty.value = false;
      excelDirty.value = 0;
      if (newVid) loadDetail();
      else detail.value = null;
    });

    const summary = computed(() => detail.value?.summary || null);
    const latestRun = computed(() => (detail.value?.runs || [])[0] || null);
    const driveLink = computed(() => summary.value?.drive_file?.link || '');

    function openSidebar(qid = '') {
      sidebarFocusQid.value = qid || '';
      sidebarOpen.value = true;
    }

    function requestClose() {
      if (excelDirty.value > 0 || sidebarDirty.value) {
        if (!confirm('当前评分表或题卡内容还有未保存的修改，确认直接关闭吗？')) return;
      }
      sidebarOpen.value = false;
      sidebarDirty.value = false;
      emit('close');
    }

    async function handleContentUpdated() {
      emit('refresh-overview');
      await loadDetail();
      delivReloadKey.value++;
    }

    function getExcelUpdates() {
      return delivPanelRef.value ? delivPanelRef.value.collectUpdates() : [];
    }

    async function handleRetryVideo(onlyModels = null) {
      const s = summary.value;
      if (!s || retrying.value) return;
      const ri = s.retry_info || {};
      if (ri.already_active) {
        props.showToast(`ℹ️ #${s.video_id} 已在运行或排队中`);
        return;
      }
      const scopeLabel = Array.isArray(onlyModels) && onlyModels.length
        ? `仅补跑模型：${onlyModels.join(', ')}（其余模型已成功结果保持不变）`
        : (ri.mode === 'resume_retry'
          ? '整包补跑失败/未完成题目（严格保留已成功题目与日志）'
          : '无损归档残缺预处理目录后，按当前全局配置重新排队评测');
      const msg = [
        `确认将 #${s.video_id} 加入后台队列补跑？`,
        '',
        `• 补跑范围：${scopeLabel}`,
        `• 异常说明：${ri.reason || '存在报错或未完成轮次'}`
      ].join('\n');
      if (!confirm(msg)) return;
      retrying.value = true;
      try {
        const payload = Array.isArray(onlyModels) && onlyModels.length ? { models: onlyModels } : {};
        const res = await fetch(`/api/video/${encodeURIComponent(s.video_id)}/retry`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload)
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.error || ('HTTP ' + res.status));
        props.showToast(`🔄 ${data.message || ('#' + s.video_id + ' 已加入补跑队列')}`);
        emit('refresh-overview');
        await loadDetail();
      } catch (err) {
        props.showToast(`❌ 补跑入队失败：${err.message}`);
      } finally {
        retrying.value = false;
      }
    }

    async function handleTrashCurrent() {
      const s = summary.value;
      if (!s || deleting.value) return;
      if (s.is_running) {
        props.showToast(`⚠️ #${s.video_id} 正在运行中，请先等待结束或停止任务后再移入回收站`);
        return;
      }
      const msg = [
        `确认删除测试包 #${s.video_id}（${s.title || s.video_id}）？`,
        '',
        '• 实际本地文件将完整移入服务器回收站（.trash/），不会永久删除；',
        '• 移入回收站后将从前端隐藏。'
      ].join('\n');
      if (!confirm(msg)) return;
      deleting.value = true;
      try {
        const res = await fetch(`/api/video/${encodeURIComponent(s.video_id)}/trash`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ reason: '详情抽屉人工删除移入回收站' })
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.error || ('HTTP ' + res.status));
        props.showToast(`🗑️ 已将 #${s.video_id} 移入回收站（移入 ${data.moved_count || 0} 项）`);
        sidebarOpen.value = false;
        sidebarDirty.value = false;
        excelDirty.value = 0;
        emit('refresh-overview');
        emit('close');
      } catch (err) {
        props.showToast(`❌ 删除失败：${err.message}`);
      } finally {
        deleting.value = false;
      }
    }

    function statusMeta(st) {
      return STATUS_ZH[st] || { label: st, cls: '' };
    }

    return {
      loading,
      loadError,
      detail,
      summary,
      latestRun,
      driveLink,
      delivReloadKey,
      delivPanelRef,
      excelCompliance,
      sidebarOpen,
      sidebarFocusQid,
      sidebarDirty,
      excelDirty,
      deleting,
      retrying,
      fmtSize,
      fmtSec,
      formatModelLabel,
      copyToClipboard,
      statusMeta,
      openSidebar,
      requestClose,
      handleContentUpdated,
      handleRetryVideo,
      handleTrashCurrent,
      getExcelUpdates,
      emit
    };
  },
  template: `
    <div v-if="vid" class="drawer-backdrop" @click.self="requestClose">
      <div class="drawer">
        <div v-if="loading && !summary" class="empty-state">正在加载视频 #{{ vid }} 的详细核验数据...</div>
        <div v-else-if="loadError" class="empty-state" style="color:var(--red)">加载失败：{{ loadError }}</div>
        <template v-else-if="summary">
          <div class="drawer-head">
            <div>
              <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
                <span class="vid-badge">#{{ summary.video_id }}</span>
                <h2 style="margin:0;font-size:18px">{{ summary.title }}</h2>
              </div>
              <div style="font-size:12px;color:var(--muted);margin-top:4px">
                当前状态：<strong>{{ summary.overall_label }}</strong>
                <template v-if="summary.category"> · 分类：{{ summary.category }}</template>
                <template v-if="summary.inbox"> · 原包：{{ summary.inbox.filename }} ({{ fmtSize(summary.inbox.size) }})</template>
              </div>
            </div>
            <div style="display:flex;gap:8px;flex-wrap:wrap">
              <button
                v-if="summary.retry_info && summary.retry_info.can_retry"
                class="btn sm amber"
                :disabled="retrying"
                :title="summary.retry_info.reason"
                @click="handleRetryVideo(null)"
              >
                {{ retrying ? '入队中...' : '🔄 补跑失败题' }}
              </button>
              <button class="btn sm amber" @click="openSidebar('')">✏️ 打开编辑侧边栏</button>
              <a
                v-if="driveLink"
                class="btn sm"
                :class="summary.drive_sync && !summary.drive_sync.synced ? '' : 'success'"
                :title="summary.drive_sync && !summary.drive_sync.synced ? summary.drive_sync.message : ''"
                :href="driveLink"
                target="_blank"
                rel="noopener"
              >
                {{ summary.drive_sync && !summary.drive_sync.synced ? '☁️ 查看云盘异版' : '☁️ 打开云盘包' }}
              </a>
              <button
                class="btn sm danger-ghost"
                :disabled="deleting || summary.is_running"
                :title="summary.is_running ? '运行中不可删除' : '移入服务器回收站并从前端隐藏'"
                @click="handleTrashCurrent"
              >
                {{ deleting ? '移入中...' : '🗑️ 删除' }}
              </button>
              <button class="btn sm" @click="requestClose">关闭</button>
            </div>
          </div>

          <div
            v-if="summary.drive_sync && (summary.drive_sync.state === 'version_mismatch' || summary.drive_sync.state === 'pending_local')"
            class="recheck-banner prepared"
          >
            <strong>⚠️ 本地包与云盘版本不一致：</strong>{{ summary.drive_sync.message }}
            <div style="margin-top:4px;font-size:12px">
              本地文件：<code>{{ summary.drive_sync.local_name }}</code>（{{ fmtSize(summary.drive_sync.local_size) }}） ·
              云盘文件：<code>{{ summary.drive_sync.drive_name }}</code>（{{ fmtSize(summary.drive_sync.drive_size) }}）
            </div>
          </div>

          <div
            v-if="summary.recheck_state"
            class="recheck-banner"
            :class="{ failed: summary.recheck_state.status === 'failed', prepared: summary.recheck_state.status === 'prepared' }"
          >
            <strong>🔁 pi 1.6.12 复检状态（{{ summary.recheck_state.run_id || '-' }}）：</strong>
            {{ summary.recheck_state.stage_text || summary.recheck_state.status }}
            <span style="margin-left:8px;font-size:12px;opacity:.85">
              触发于 {{ summary.recheck_state.triggered_at }}
              <template v-if="summary.recheck_state.updated_at"> · 更新于 {{ summary.recheck_state.updated_at }}</template>
            </span>
            <div v-if="summary.recheck_state.note" style="margin-top:4px;font-size:12px">修改说明：{{ summary.recheck_state.note }}</div>
            <pre v-if="summary.recheck_state.error" class="md-box" style="margin-top:6px;max-height:140px">{{ summary.recheck_state.error }}</pre>
          </div>

          <!-- Section 0: pi Delivery Package Review -->
          <div class="sec-title">📦 pi 打包交付审核（Excel 评分表 · 轨迹核验 · 人工确认传云盘）</div>
          <DeliveryReviewPanel
            ref="delivPanelRef"
            :vid="summary.video_id"
            :initial-pending-only="pendingOnly"
            :reload-key="delivReloadKey"
            :show-toast="showToast"
            @updated="handleContentUpdated"
            @compliance-change="excelCompliance = $event"
            @dirty-change="excelDirty = $event"
          />

          <!-- Section 1: Multi-model 2-round test matrix + execution CLI -->
          <div class="sec-title">⚡ 一、多模型难度测试明细（已调用 / 已跳过模型与执行命令）</div>
          <div v-if="(summary.model_matrix || []).length" class="model-matrix-grid">
            <div
              v-for="mm in summary.model_matrix"
              :key="mm.model"
              class="model-matrix-card"
              :class="'state-' + mm.state"
            >
              <div class="mmc-head">
                <div>
                  <strong>{{ mm.short || formatModelLabel(mm.model) }}</strong>
                  <code style="font-size:11px;color:var(--muted);margin-left:6px">{{ mm.model }}</code>
                </div>
                <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
                  <button
                    v-if="mm.invoked && summary.retry_info && summary.retry_info.mode === 'resume_retry' && !summary.retry_info.already_active && (mm.state === 'error' || mm.state === 'partial' || mm.rounds_done < mm.rounds_target)"
                    class="btn xs amber"
                    :disabled="retrying"
                    :title="'仅把 ' + mm.model + ' 的失败/未完成题加入队列补跑，保留已成功题目'"
                    @click="handleRetryVideo([mm.model])"
                  >
                    {{ retrying ? '...' : '🔄 仅补跑 ' + (mm.short || formatModelLabel(mm.model)) }}
                  </button>
                  <span
                    class="tag"
                    :class="mm.state === 'passed' ? 'green' : (mm.state === 'failed' || mm.state === 'error' ? 'red' : (mm.state === 'running' ? 'blue' : (mm.state === 'paused' ? 'amber' : '')))"
                  >
                    {{ mm.state_label }}
                  </span>
                </div>
              </div>
              <div v-if="mm.invoked && (mm.rounds || []).length" class="mmc-rounds">
                <div v-for="r in mm.rounds" :key="r.round" class="mmc-round-row">
                  <span>第 {{ r.round }} 轮：</span>
                  <span>✅ 对 <b>{{ r.correct }}</b> / ❌ 错 <b>{{ r.incorrect }}</b>（共 {{ r.total }} 题<template v-if="r.accuracy_pct !== null && r.accuracy_pct !== undefined"> · 正确率 {{ r.accuracy_pct }}%</template><template v-if="r.running"> · 运行中 {{ r.running }}</template><template v-if="r.error"> · 报错 {{ r.error }}</template>）</span>
                </div>
                <div v-if="mm.total_scored > 0" class="mmc-summary">
                  累计得分：{{ mm.total_correct }}/{{ mm.total_scored }}（正确率 {{ mm.accuracy_pct }}%）· 已完成 {{ mm.rounds_done }}/{{ mm.rounds_target }} 轮<template v-if="mm.source === 'delivery_zip'"> · 📦 来自交付包（{{ mm.trajectory_pairs || 0 }} 条轨迹）</template>
                </div>
              </div>
              <div v-else-if="mm.invoked" class="mmc-empty">
                计划执行 {{ mm.rounds_target }} 轮，当前尚未产出实测轮次记录。
              </div>
              <div v-else class="mmc-empty" style="color:var(--muted)">
                {{ mm.source === 'delivery_zip' ? '上传的交付压缩包中未包含此模型的评分与轨迹记录。' : '本任务未调用此模型（自动跳过，不发起请求、不报缺失错）。' }}
              </div>
            </div>
          </div>
          <div v-else class="info-box" style="color:var(--muted)">尚未开始或暂无模型实测记录。</div>

          <div v-if="summary.eval_meta || summary.gemini_result" class="info-grid" style="margin-top:10px">
            <div v-if="summary.gemini_result" class="info-box">
              <div class="k">自动难度判定</div>
              <div class="v" :style="{ color: summary.gemini_result.status === 'pass' ? 'var(--green)' : 'var(--red)' }">
                {{ summary.gemini_result.status === 'pass' ? '✅ 通过（连续两轮未全对）' : '❌ ' + summary.gemini_result.status }}
              </div>
              <div style="font-size:11px;color:var(--muted);margin-top:4px">结果归档：{{ summary.gemini_result.mtime }}</div>
            </div>
            <div v-if="summary.eval_meta" class="info-box" style="grid-column: span 2">
              <div class="k" style="display:flex;align-items:center;justify-content:space-between;gap:8px">
                <span>
                  <template v-if="summary.eval_meta.from_delivery_zip">
                    数据来源：已上传交付包（<code>{{ summary.eval_meta.delivery_zip_name }}</code>）原始评分表与轨迹
                  </template>
                  <template v-else>
                    任务执行参数与等价命令
                    <template v-if="summary.task_info?.task_id">（{{ summary.task_info.task_id }} · {{ summary.task_info.status }}）</template>
                    <template v-if="summary.eval_meta.inherited_global"> · 继承全局配置</template>
                  </template>
                </span>
                <button
                  v-if="summary.eval_meta.cli_command"
                  class="btn xs"
                  @click="copyToClipboard(summary.eval_meta.cli_command, showToast)"
                >📋 复制命令</button>
              </div>
              <div style="font-size:12px;margin:4px 0 6px;color:#334155">
                调用模型：<code>{{ (summary.eval_meta.invoked_models || []).join(', ') || '-' }}</code> ·
                跳过模型：<code>{{ (summary.eval_meta.skipped_models || []).join(', ') || '无' }}</code> ·
                目标轮次：<strong>{{ summary.eval_meta.target_rounds || 2 }} 轮</strong>
              </div>
              <pre v-if="summary.eval_meta.cli_command" class="cli-code compact">{{ summary.eval_meta.cli_command }}</pre>
            </div>
          </div>

          <!-- Section 2: pi 1.6.12 visual & format QC -->
          <div class="sec-title">🔍 二、Gemini 逐题与画面英文质检（pi 1.6.12）</div>
          <div v-if="summary.pi_latest" class="info-grid">
            <div class="info-box">
              <div class="k">内包与格式校验</div>
              <div class="v" :style="{ color: summary.pi_latest.format_passed ? 'var(--green)' : 'var(--amber)' }">
                {{ summary.pi_latest.format_passed ? '✅ 格式通过' : '⏳ 检查中' }}
              </div>
              <div style="font-size:11px;color:var(--muted);margin-top:3px">
                视频时长：{{ fmtSec(summary.pi_latest.duration_sec) || '-' }} · 批次：{{ summary.pi_latest.run_id }}
              </div>
            </div>
            <div class="info-box">
              <div class="k">画面英文占比（上限 15% 非英文）</div>
              <div class="v" :style="{ color: summary.pi_latest.language?.passed ? 'var(--green)' : 'var(--blue)' }">
                <template v-if="summary.pi_latest.language">
                  {{ summary.pi_latest.language.in_progress
                    ? '检查中 (' + summary.pi_latest.language.parts_done + '/4 段)'
                    : (summary.pi_latest.language.passed ? '✅ 通过' : '❌ 超标') + ' · 非英文 ' + summary.pi_latest.language.other_pct + '%' }}
                </template>
                <template v-else>等待检查</template>
              </div>
              <div v-if="summary.pi_latest.language && !summary.pi_latest.language.in_progress" style="font-size:11px;color:var(--muted);margin-top:3px">
                已看 {{ summary.pi_latest.language.windows_reviewed }} 个窗口 · 英文 {{ summary.pi_latest.language.english_words }} 词 / 其他 {{ summary.pi_latest.language.other_words }} 词
              </div>
            </div>
            <div class="info-box">
              <div class="k">平台最终结论</div>
              <div class="v">{{ summary.pi_latest.pi_label }}</div>
              <div style="font-size:11px;color:var(--muted);margin-top:3px">
                已审题目：{{ summary.pi_latest.reviewed_items }} / {{ summary.pi_latest.total_items }}
              </div>
            </div>
          </div>
          <div v-else class="info-box" style="color:var(--muted)">待第②步多模型难度测试通过后，由 Gemini 执行 pi 1.6.12 质检。</div>

          <!-- Section 3: Item-by-item audit -->
          <template v-if="latestRun && latestRun.items && latestRun.items.length">
            <div class="sec-title">📝 三、逐题媒体核验明细（{{ latestRun.items.length }} 个作答实例）</div>
            <div
              v-for="item in latestRun.items"
              :key="item.path || (item.question_id + '_' + item.instance_id)"
              class="q-card"
              :class="item.status === 'correct' ? 'good' : (item.status === 'pending' ? '' : 'bad')"
            >
              <div class="q-top">
                <div>
                  <strong>{{ item.question_id }}<template v-if="item.instance_id && item.instance_id !== 'single'"> ({{ item.instance_id }})</template></strong>
                  <span style="font-size:12px;color:var(--muted);margin-left:6px">
                    {{ item.subcategory }}<template v-if="item.query_time_sec !== null && item.query_time_sec !== undefined"> · 截止 {{ fmtSec(item.query_time_sec) }}</template>
                  </span>
                </div>
                <div style="display:flex;align-items:center;gap:6px">
                  <button class="btn sm" @click="openSidebar(item.question_id)">✏️ 编辑本题</button>
                  <span class="tag" :class="statusMeta(item.status).cls">{{ statusMeta(item.status).label }}</span>
                </div>
              </div>
              <div class="q-prompt">{{ item.prompt }}</div>
              <div v-if="item.finding" class="q-finding"><strong>核验结论：</strong>{{ item.finding }}</div>
              <div v-else class="q-finding" style="color:var(--muted)">子代理正在抽帧/听音核验中，稍后自动刷新显示...</div>
              <div v-if="item.rework" class="q-rework"><strong>🛠️ 修复方向：</strong>{{ item.rework }}</div>
              <div v-if="(item.evidence || []).some(e => (e.thumbs || []).length)" class="ev-thumbs">
                <template v-for="(ev, ei) in item.evidence" :key="ei">
                  <div
                    v-for="(url, ui) in (ev.thumbs || [])"
                    :key="ei + '_' + ui"
                    class="ev-thumb"
                    @click="emit('open-lightbox', { url, cap: item.question_id + ' · ' + (ev.observation || '') })"
                  >
                    <img :src="url" loading="lazy" alt="证据帧">
                    <div class="cap">{{ ev.start_sec !== null && ev.start_sec !== undefined ? fmtSec(ev.start_sec) + ' ' : '' }}{{ ev.observation || ev.locator }}</div>
                  </div>
                </template>
              </div>
            </div>
          </template>

          <!-- Section 4: qc-report.md -->
          <details v-if="latestRun && latestRun.qc_report_md" style="margin-top:18px">
            <summary class="sec-title" style="cursor:pointer">📄 四、查看完整 pi 质检报告（qc-report.md）</summary>
            <pre class="md-box">{{ latestRun.qc_report_md }}</pre>
          </details>

          <!-- Section 5: Cloud Drive link -->
          <div class="sec-title">☁️ 五、Google 云盘交付链接</div>
          <div v-if="driveLink" class="info-box">
            <div class="k">已上传至 gdrive:VQA交付</div>
            <div class="v" style="font-size:13px;margin:6px 0">{{ summary.drive_file.name }}（{{ fmtSize(summary.drive_file.size) }}）</div>
            <div style="display:flex;gap:8px;flex-wrap:wrap">
              <a class="btn sm success" :href="driveLink" target="_blank" rel="noopener">直接打开云盘文件</a>
              <button class="btn sm" @click="copyToClipboard(driveLink, showToast)">复制云盘链接</button>
              <a class="btn sm" :href="detail.drive_folder_link" target="_blank" rel="noopener">打开 VQA交付 文件夹</a>
            </div>
          </div>
          <div v-else class="info-box" style="color:var(--muted)">
            该视频尚未上传到 Google 云盘。通过 pi 质检并装包后，请先在本详情页顶部核对 Excel 评分表与轨迹，确认无「待审核」项后一键提交到
            <a :href="detail?.drive_folder_link" target="_blank" rel="noopener">VQA交付</a>。
          </div>
        </template>
      </div>

      <!-- Nested Question Content Edit Sidebar -->
      <QuestionSidebar
        :open="sidebarOpen"
        :vid="summary?.video_id || vid"
        :inbox-filename="summary?.inbox?.filename || ''"
        :focus-qid="sidebarFocusQid"
        :excel-compliance="excelCompliance"
        :get-excel-updates="getExcelUpdates"
        :show-toast="showToast"
        @close="sidebarOpen = false"
        @saved="handleContentUpdated"
        @uploaded-gdrive="handleContentUpdated"
        @dirty-change="sidebarDirty = $event"
      />
    </div>
  `
};
