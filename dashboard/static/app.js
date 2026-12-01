import { computed, createApp, onMounted, onUnmounted, ref, watch } from './vendor/vue.esm-browser.prod.js';
import { STAGE_NAMES, copyToClipboard, fmtSec, fmtSize, formatModelLabel } from './utils.js';
import { createUploadManager } from './uploader.js';
import { UploadModal } from './components/UploadModal.js';
import { DetailDrawer } from './components/DetailDrawer.js';
import { EvalConfigBar } from './components/EvalConfigBar.js';

const App = {
  name: 'VQADashboardApp',
  components: { UploadModal, DetailDrawer, EvalConfigBar },
  setup() {
    const state = ref(null);
    const loadErr = ref('');
    const activeTab = ref('pipeline'); // 'pipeline' | 'drive'
    const filterBucket = ref('all');
    const searchQuery = ref('');
    const autoRefresh = ref(true);
    const refreshingDrive = ref(false);

    const activeUploadChannel = ref(null); // 'inbox' | 'pi_delivery' | 'general' | null
    const detailVid = ref(null);
    const detailPendingOnly = ref(false);
    const deletingVid = ref(null);
    const retryingVid = ref(null);
    const lightbox = ref({ open: false, url: '', cap: '' });
    const toastMsg = ref('');
    let toastTimer = null;
    let pollTimer = null;
    let overviewInFlight = false;

    function showToast(msg) {
      toastMsg.value = msg;
      clearTimeout(toastTimer);
      toastTimer = setTimeout(() => { toastMsg.value = ''; }, 3400);
    }

    function scheduleNextPoll() {
      clearTimeout(pollTimer);
      pollTimer = null;
      if (!autoRefresh.value || document.hidden) return;
      pollTimer = setTimeout(() => {
        loadOverview({ fromPoll: true });
      }, 15000);
    }

    async function loadOverview(opts = {}) {
      if (overviewInFlight) {
        if (opts.fromPoll) scheduleNextPoll();
        return;
      }
      overviewInFlight = true;
      try {
        const res = await fetch('/api/overview', { cache: 'no-store' });
        if (res.status === 401) { location.reload(); return; }
        if (!res.ok) throw new Error('HTTP ' + res.status);
        state.value = await res.json();
        loadErr.value = '';
      } catch (err) {
        loadErr.value = err.message;
      } finally {
        overviewInFlight = false;
        scheduleNextPoll();
      }
    }

    const uploader = createUploadManager({
      onChannelComplete: (channel) => {
        if (channel === 'inbox' || channel === 'pi_delivery') {
          loadOverview();
        }
      },
      showToast
    });

    const activeUploadsCount = computed(() =>
      ['inbox', 'pi_delivery', 'general'].reduce(
        (sum, ch) => sum + uploader.itemsByChannel[ch].filter(i => i.status === 'uploading' || i.status === 'paused').length,
        0
      )
    );

    const pulseInfo = computed(() => {
      if (loadErr.value) return { dot: 'gray', text: `刷新失败：${loadErr.value}` };
      if (!state.value) return { dot: 'gray', text: '连接中...' };
      const p = state.value.processes || {};
      const qc = state.value.queue_counts || {};
      const activeModels = (state.value.eval_config?.models || []).map(formatModelLabel).join(' + ') || '未配置';
      const dot = p.workflow_count > 0 ? 'blue' : (p.worker_running ? 'green' : 'gray');
      const feishuTxt = p.feishu_bridge_alive ? '飞书在线' : '飞书离线';
      const pauseTxt = qc.paused ? ` · 暂停 ${qc.paused}` : '';
      const queueTxt = qc.queued ? ` · 排队 ${qc.queued}` : '';
      return {
        dot,
        text: `运行中 ${p.workflow_count || 0}${queueTxt}${pauseTxt} · 模型: ${activeModels} · ${feishuTxt}`
      };
    });

    const driveInfo = computed(() => state.value?.drive || {});
    const driveFiles = computed(() => driveInfo.value.files || []);
    const driveFolderLink = computed(() => driveInfo.value.folder_link || '#');
    const driveMetaText = computed(() => {
      const d = driveInfo.value;
      if (d.status === 'error') return `⚠️ 同步出错：${d.error}`;
      if (d.updated_at) return `远端：${d.remote} · 共 ${driveFiles.value.length} 个交付文件 · 最近同步：${d.updated_at}`;
      return '正在首次读取 Google 云盘目录，请稍候几秒...';
    });

    const kpiCards = computed(() => {
      const k = state.value?.kpi || {};
      const activeLabels = (state.value?.eval_config?.models || []).map(formatModelLabel).join(' + ') || '多模型';
      const rounds = state.value?.eval_config?.rounds || 2;
      const cards = [
        { key: 'all', label: '📦 全部视频', num: k.total || 0, cls: '', sub: '点击查看全部' },
        { key: 'queued', label: '🕒 排队等待', num: k.queued || 0, cls: '', sub: '等待调度执行' },
        { key: 'gemini_running', label: '⚡ 模型测试中', num: k.gemini_running || 0, cls: 'blue', sub: `${activeLabels} · ${rounds} 轮` },
        { key: 'pi_group', label: '🔍 待/正在 pi 质检', num: (k.gemini_passed || 0) + (k.pi_running || 0), cls: 'blue', sub: `待质检 ${k.gemini_passed || 0} · 质检中 ${k.pi_running || 0}` },
        { key: 'needs_fix', label: '🛠️ 发现问题待修复', num: k.needs_fix || 0, cls: 'amber', sub: '需修复后重测打包' },
        { key: 'ready_upload', label: '📤 已装包待传云盘', num: k.ready_upload || 0, cls: 'amber', sub: '前 4 步已完成，待上传' },
        { key: 'delivered', label: '☁️ 已传云盘交付', num: k.delivered || 0, cls: 'green', sub: '已存入 VQA交付' }
      ];
      if ((k.paused || 0) > 0) {
        cards.splice(2, 0, {
          key: 'paused',
          label: '⏸️ 已暂停待启动',
          num: k.paused || 0,
          cls: 'amber',
          sub: '确认模型参数后可一键恢复'
        });
      }
      if ((k.pending_review_videos || 0) > 0) {
        cards.splice(cards.length - 1, 0, {
          key: 'pending_review',
          label: '⚠️ 交付包待审核',
          num: k.pending_review_videos || 0,
          cls: 'red',
          sub: `共 ${k.pending_review_items || 0} 条待审项（禁传云盘）`
        });
      }
      return cards;
    });

    const statusPills = computed(() => {
      const k = state.value?.kpi || {};
      const pills = [
        { key: 'all', label: '全部', num: k.total || 0, tone: '' },
        { key: 'queued', label: '排队中', num: k.queued || 0, tone: '' },
        { key: 'gemini_running', label: '测试中', num: k.gemini_running || 0, tone: 'tone-blue' },
        { key: 'pi_group', label: 'pi 质检', num: (k.gemini_passed || 0) + (k.pi_running || 0), tone: 'tone-blue' },
        { key: 'needs_fix', label: '待修复', num: k.needs_fix || 0, tone: 'tone-amber' },
        { key: 'ready_upload', label: '待上传云盘', num: k.ready_upload || 0, tone: 'tone-amber' },
        { key: 'delivered', label: '已传云盘', num: k.delivered || 0, tone: 'tone-green' }
      ];
      if ((k.paused || 0) > 0) {
        pills.splice(2, 0, { key: 'paused', label: '已暂停', num: k.paused || 0, tone: 'tone-amber' });
      }
      if ((k.gemini_failed || 0) > 0) {
        pills.splice(pills.findIndex(p => p.key === 'pi_group'), 0, { key: 'gemini_failed', label: '测试未过', num: k.gemini_failed || 0, tone: 'tone-red' });
      }
      if ((k.retryable_videos || 0) > 0) {
        pills.splice(pills.findIndex(p => p.key === 'pi_group'), 0, { key: 'retryable', label: '🔄 可补跑', num: k.retryable_videos || 0, tone: 'tone-red' });
      }
      if ((k.pending_review_videos || 0) > 0) {
        pills.splice(pills.length - 1, 0, { key: 'pending_review', label: '待人工审核', num: k.pending_review_videos || 0, tone: 'tone-red' });
      }
      return pills;
    });

    const retryableVideosList = computed(() =>
      (state.value?.videos || []).filter(v => Boolean(v.retry_info?.can_retry))
    );

    const filteredVideos = computed(() => {
      const kw = searchQuery.value.trim().toLowerCase();
      return (state.value?.videos || []).filter(v => {
        if (filterBucket.value === 'pi_group') {
          if (!['gemini_passed', 'pi_running'].includes(v.overall)) return false;
        } else if (filterBucket.value === 'pending_review') {
          if (!v.delivery_audit || !(v.delivery_audit.pending_count > 0)) return false;
        } else if (filterBucket.value === 'retryable') {
          if (!v.retry_info?.can_retry) return false;
        } else if (filterBucket.value !== 'all' && v.overall !== filterBucket.value) {
          return false;
        }
        if (kw) {
          const hay = [
            v.video_id,
            v.title,
            v.category,
            v.inbox?.filename,
            v.local_delivery?.output_name,
            v.delivery_audit?.zip_name,
            v.drive_file?.name,
            v.task_info?.saved_filename,
            v.task_info?.batch_tag,
            v.gemini_job?.input_filename,
            v.overall_label
          ].filter(Boolean).join(' ').toLowerCase();
          if (!hay.includes(kw)) return false;
        }
        return true;
      });
    });

    const filteredDriveFiles = computed(() => {
      const kw = searchQuery.value.trim().toLowerCase();
      if (!kw) return driveFiles.value;
      return driveFiles.value.filter(f => {
        const hay = `${f.name || ''} ${f.video_id || ''}`.toLowerCase();
        return hay.includes(kw);
      });
    });

    function setFilter(key) {
      filterBucket.value = key;
      activeTab.value = 'pipeline';
    }

    function openDetail(vid, opts = {}) {
      detailPendingOnly.value = Boolean(opts.pendingOnly);
      detailVid.value = String(vid);
    }

    async function retryVideo(v) {
      if (!v || !v.video_id || retryingVid.value) return;
      const ri = v.retry_info || {};
      if (ri.already_active) {
        showToast(`ℹ️ #${v.video_id} 已在运行或排队中`);
        return;
      }
      const modeDesc = ri.mode === 'resume_retry'
        ? '只补跑失败/未完成题目（严格保留已成功的题目与日志，不重复扣费）'
        : (ri.mode === 'reprepare_resume'
          ? '无损归档残缺预处理目录后，按当前全局模型/帧率配置重新排队评测'
          : '按当前全局配置重新加入评测队列');
      const msg = [
        `确认将 #${v.video_id}（${v.title || v.video_id}）加入队列补跑？`,
        '',
        `• 异常原因：${ri.reason || '存在报错或未完成轮次'}`,
        `• 执行策略：${modeDesc}`,
        '• 调度方式：进入后台队列按并发上限排队，不影响当前运行中的任务。'
      ].join('\n');
      if (!confirm(msg)) return;
      retryingVid.value = v.video_id;
      try {
        const res = await fetch(`/api/video/${encodeURIComponent(v.video_id)}/retry`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: '{}'
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.error || ('HTTP ' + res.status));
        showToast(`🔄 ${data.message || ('#' + v.video_id + ' 已加入补跑队列')}`);
        await loadOverview();
      } catch (err) {
        showToast(`❌ 补跑入队失败：${err.message}`);
      } finally {
        retryingVid.value = null;
      }
    }

    async function trashVideo(v) {
      if (!v || !v.video_id || deletingVid.value) return;
      if (v.is_running) {
        showToast(`⚠️ #${v.video_id} 正在运行中，请先等待结束或停止任务后再移入回收站`);
        return;
      }
      const msg = [
        `确认删除测试包 #${v.video_id}（${v.title || v.video_id}）？`,
        '',
        '• 该测试包的本地文件（收件包 / 评测任务 / 结果包 / pi 目录 / 交付包）将被完整移入服务器回收站（.trash/），不会永久删除；',
        '• 移入回收站后将从前端列表与统计中隐藏；',
        '• 已上传至 Google 云盘的文件不受影响。'
      ].join('\n');
      if (!confirm(msg)) return;

      deletingVid.value = v.video_id;
      try {
        const res = await fetch(`/api/video/${encodeURIComponent(v.video_id)}/trash`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ reason: '看板前端人工删除移入回收站' })
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.error || ('HTTP ' + res.status));
        if (detailVid.value === String(v.video_id)) detailVid.value = null;
        showToast(`🗑️ 已将 #${v.video_id} 移入回收站（移入 ${data.moved_count || 0} 项本地文件）`);
        await loadOverview();
      } catch (err) {
        showToast(`❌ 删除失败：${err.message}`);
      } finally {
        deletingVid.value = null;
      }
    }

    function summarizeModelParts(job) {
      if (!job || !job.models) return [];
      const out = [];
      for (const [m, rounds] of Object.entries(job.models)) {
        const text = rounds.map(r => {
          if (r.done === 0 && r.running === 0 && r.error === 0) return `R${r.round}:待跑`;
          let s = `R${r.round}:对${r.correct}/错${r.incorrect}`;
          if (r.running > 0) s += `(跑${r.running})`;
          if (r.error > 0) s += `(误${r.error})`;
          return s;
        }).join(' · ');
        out.push({ label: formatModelLabel(m), text });
      }
      return out;
    }

    function piQuickStats(pi) {
      if (!pi) return null;
      const counts = pi.decision_counts || {};
      const ok = counts.correct || 0;
      const bad = Object.entries(counts).filter(([k]) => k !== 'correct').reduce((a, [, b]) => a + b, 0);
      return { reviewed: pi.reviewed_items, total: pi.total_items, ok, bad };
    }

    async function refreshDriveNow() {
      if (refreshingDrive.value) return;
      refreshingDrive.value = true;
      try {
        const res = await fetch('/api/drive/refresh', { method: 'POST' });
        if (!res.ok) throw new Error('HTTP ' + res.status);
        const snap = await res.json();
        if (state.value) state.value.drive = snap;
        showToast('Google 云盘目录已同步');
        loadOverview();
      } catch (e) {
        showToast('同步云盘失败：' + e.message);
      } finally {
        refreshingDrive.value = false;
      }
    }

    function setupTimer() {
      clearTimeout(pollTimer);
      pollTimer = null;
      if (autoRefresh.value && !document.hidden) {
        scheduleNextPoll();
      }
    }

    function onVisibilityChange() {
      if (document.hidden) {
        clearTimeout(pollTimer);
        pollTimer = null;
      } else if (autoRefresh.value) {
        loadOverview();
      }
    }

    watch(autoRefresh, setupTimer);
    onMounted(() => {
      document.addEventListener('visibilitychange', onVisibilityChange);
      loadOverview();
    });
    onUnmounted(() => {
      document.removeEventListener('visibilitychange', onVisibilityChange);
      clearTimeout(pollTimer);
      clearTimeout(toastTimer);
    });

    return {
      STAGE_NAMES,
      state,
      activeTab,
      filterBucket,
      searchQuery,
      autoRefresh,
      refreshingDrive,
      activeUploadChannel,
      activeUploadsCount,
      detailVid,
      detailPendingOnly,
      deletingVid,
      retryingVid,
      lightbox,
      toastMsg,
      uploader,
      pulseInfo,
      driveFiles,
      filteredDriveFiles,
      driveFolderLink,
      driveMetaText,
      kpiCards,
      statusPills,
      retryableVideosList,
      filteredVideos,
      showToast,
      loadOverview,
      setFilter,
      openDetail,
      retryVideo,
      trashVideo,
      summarizeModelParts,
      piQuickStats,
      refreshDriveNow,
      fmtSize,
      fmtSec,
      copyToClipboard
    };
  },
  template: `
    <div>
      <header class="topbar">
        <div class="brand">
          <h1>🎬 VQA 视频质检与交付看板</h1>
          <p>实时查看每条视频的测试、pi 1.6.12 逐题核验与 Google 云盘交付状态</p>
        </div>
        <div class="top-actions">
          <span class="pill-status"><span class="dot" :class="pulseInfo.dot"></span>{{ pulseInfo.text }}</span>
          <span class="pill-status">更新时间：{{ state?.generated_at || '-' }}</span>
          <button class="btn primary" @click="activeUploadChannel = 'inbox'">📤 上传返修 ZIP</button>
          <button class="btn amber" @click="activeUploadChannel = 'pi_delivery'">📦 上传已审 pi 交付包</button>
          <button class="btn" @click="activeUploadChannel = 'general'">
            📁 上传普通文件<template v-if="activeUploadsCount > 0"> ({{ activeUploadsCount }})</template>
          </button>
          <a class="btn success" :href="driveFolderLink" target="_blank" rel="noopener">☁️ 打开 Google 云盘（VQA交付）</a>
          <label class="toggle-wrap"><input type="checkbox" v-model="autoRefresh">每15秒自动刷新</label>
          <button class="btn" @click="loadOverview">🔄 立即刷新</button>
        </div>
      </header>

      <main class="container">
        <EvalConfigBar
          :eval-config="state?.eval_config"
          :queue-counts="state?.queue_counts"
          :worker="state?.worker"
          :retryable-videos="retryableVideosList"
          :show-toast="showToast"
          @updated="loadOverview"
          @filter-bucket="setFilter($event)"
        />

        <div class="guide-bar">
          <div class="guide-steps">
            <strong>流程一眼懂：</strong>
            <span class="chip">① 上传返修 ZIP</span> →
            <span class="chip">② 多模型测难度（可勾选/跳过）</span> →
            <span class="chip">③ Gemini 逐题质检（pi 1.6.12）</span> →
            <span class="chip">④ 自动修复并装包</span> →
            <span class="chip">⑤ 上传 Google 云盘 + 飞书通知</span>
          </div>
          <span style="font-size:12px;color:#475569">点击任意视频右侧「查看详情」，可审改题卡/评分表并查看各模型明细与执行命令</span>
        </div>

        <section class="kpi-grid">
          <div
            v-for="c in kpiCards"
            :key="c.key"
            class="kpi"
            :class="{ active: filterBucket === c.key }"
            @click="setFilter(c.key)"
          >
            <div class="label">{{ c.label }}</div>
            <div class="num" :class="c.cls">{{ c.num }}</div>
            <div class="sub">{{ c.sub }}</div>
          </div>
        </section>

        <div class="tabs">
          <div class="tabs-left">
            <div class="tab-btns">
              <button class="tab-btn" :class="{ active: activeTab === 'pipeline' }" @click="activeTab = 'pipeline'">
                📋 视频流水线进度
              </button>
              <div v-if="activeTab === 'pipeline'" class="status-pills" id="statusFilterBar">
                <button
                  v-for="p in statusPills"
                  :key="p.key"
                  class="status-pill"
                  :class="[p.tone, { active: filterBucket === p.key }]"
                  @click="setFilter(p.key)"
                >
                  {{ p.label }} <span class="cnt">{{ p.num }}</span>
                </button>
              </div>
              <button class="tab-btn" :class="{ active: activeTab === 'drive' }" @click="activeTab = 'drive'">
                ☁️ Google 云盘已交付（{{ driveFiles.length }}）
              </button>
            </div>
          </div>
          <input class="search-box" v-model="searchQuery" placeholder="搜索视频编号、标题、文件名或分类...">
        </div>

        <!-- Pipeline Tab -->
        <section v-if="activeTab === 'pipeline'">
          <div class="video-list">
            <div v-if="!state" class="empty-state">正在加载实时数据...</div>
            <div v-else-if="!filteredVideos.length" class="empty-state">当前筛选条件下暂无视频</div>
            <div v-for="v in filteredVideos" :key="v.video_id" class="vcard">
              <div>
                <div class="v-head">
                  <span class="vid-badge">#{{ v.video_id }}</span>
                  <div>
                    <div class="v-title">{{ v.title }}</div>
                    <div class="v-meta">
                      <span v-if="v.category" class="tag">{{ v.category }}</span>
                      <span v-if="v.overall === 'paused' || v.task_info?.status === 'paused'" class="tag amber">
                        ⏸️ 已暂停（待确认启动）
                      </span>
                      <span v-if="v.task_info?.batch_tag" class="tag blue">{{ v.task_info.batch_tag }}</span>
                      <span v-if="v.local_delivery?.output_name" class="tag" :title="v.local_delivery.output_name">📦 {{ v.local_delivery.output_name }}</span>
                      <span v-if="v.delivery_audit && v.delivery_audit.pending_count > 0" class="tag red">
                        ⚠️ 交付表待审核 {{ v.delivery_audit.pending_count }} 条
                      </span>
                      <span v-else-if="v.delivery_audit" class="tag green">
                        ✅ 交付表合规（{{ v.delivery_audit.total_rows }}行）
                      </span>
                      <span
                        v-if="v.drive_sync && (v.drive_sync.state === 'version_mismatch' || v.drive_sync.state === 'pending_local')"
                        class="tag amber"
                        :title="v.drive_sync.message"
                      >
                        ⚠️ 与云盘版本不同
                      </span>
                      <span v-if="v.inbox">{{ fmtSize(v.inbox.size) }}</span>
                      <span v-if="v.pi_latest && v.pi_latest.duration_sec">时长 {{ fmtSec(v.pi_latest.duration_sec) }}</span>
                    </div>
                  </div>
                </div>
              </div>

              <div class="pipeline">
                <div v-for="(st, idx) in (v.stages || [])" :key="idx" class="step" :class="st.status">
                  <div class="s-name">{{ STAGE_NAMES[idx] }}</div>
                  <div class="s-val">{{ st.text }}</div>
                </div>
              </div>

              <div class="v-actions">
                <button class="btn sm primary" @click="openDetail(v.video_id)">查看详情</button>
                <button
                  v-if="v.retry_info && v.retry_info.can_retry"
                  class="btn sm amber"
                  :disabled="retryingVid === v.video_id"
                  :title="v.retry_info.reason || '排队补跑失败/未完成题目'"
                  @click="retryVideo(v)"
                >
                  {{ retryingVid === v.video_id ? '入队中...' : '🔄 补跑失败题' }}
                </button>
                <button
                  v-if="v.delivery_audit && v.delivery_audit.pending_count > 0"
                  class="btn sm danger"
                  @click="openDetail(v.video_id, { pendingOnly: true })"
                >
                  ⚠️ 审改 {{ v.delivery_audit.pending_count }} 条待审
                </button>
                <button
                  v-else-if="v.delivery_audit && !(v.drive_sync && v.drive_sync.synced)"
                  class="btn sm amber"
                  @click="openDetail(v.video_id)"
                >
                  📦 核验并传云盘
                </button>
                <a
                  v-if="v.drive_file && v.drive_file.link"
                  class="btn sm"
                  :class="v.drive_sync && !v.drive_sync.synced ? '' : 'success'"
                  :title="v.drive_sync && !v.drive_sync.synced ? v.drive_sync.message : ('打开云盘文件：' + v.drive_file.name)"
                  :href="v.drive_file.link"
                  target="_blank"
                  rel="noopener"
                >
                  {{ v.drive_sync && !v.drive_sync.synced ? '☁️ 查看云盘异版' : '☁️ 打开云盘包' }}
                </a>
                <button
                  class="btn sm danger-ghost"
                  :disabled="deletingVid === v.video_id || v.is_running"
                  :title="v.is_running ? '运行中不可删除，请先等待任务结束' : '移入服务器回收站（可恢复），并从前端隐藏'"
                  @click="trashVideo(v)"
                >
                  {{ deletingVid === v.video_id ? '移入中...' : '🗑️ 删除' }}
                </button>
              </div>

              <div v-if="(v.model_matrix || []).length || piQuickStats(v.pi_latest)" class="mini-scores">
                <template v-for="mm in (v.model_matrix || [])" :key="mm.model">
                  <span
                    class="model-chip"
                    :class="'mc-' + mm.state"
                    :title="mm.label + '：' + mm.state_label"
                  >
                    <strong>{{ mm.short }}</strong>
                    <template v-if="mm.invoked && (mm.rounds || []).length">
                      <span>
                        {{ mm.rounds.map(r => 'R' + r.round + ':' + r.correct + '/' + r.total + (r.accuracy_pct !== null && r.accuracy_pct !== undefined ? '(' + r.accuracy_pct + '%)' : '')).join(' · ') }}
                      </span>
                      <span class="mc-badge">
                        {{ mm.source === 'delivery_zip' ? '📦' : '' }}{{ mm.state === 'passed' ? '✅达标' : (mm.state === 'failed' ? '❌全对' : (mm.state === 'running' ? '⚡跑中' : (mm.state === 'error' ? '⚠️错' : '…'))) }}
                      </span>
                    </template>
                    <template v-else-if="mm.invoked">
                      <span>{{ mm.state === 'paused' ? '⏸️暂停' : (mm.state === 'running' ? '⚡准备中' : '🕒待跑') }}</span>
                    </template>
                    <template v-else>
                      <span>{{ mm.source === 'delivery_zip' ? '包内未含' : '跳过' }}</span>
                    </template>
                  </span>
                </template>
                <span v-if="piQuickStats(v.pi_latest)" class="model-chip mc-pi">
                  <strong>pi 逐题</strong>
                  <span>已审 {{ piQuickStats(v.pi_latest).reviewed }}/{{ piQuickStats(v.pi_latest).total }}（✅{{ piQuickStats(v.pi_latest).ok }}<template v-if="piQuickStats(v.pi_latest).bad > 0"> / 🟠{{ piQuickStats(v.pi_latest).bad }}</template>）</span>
                </span>
              </div>
            </div>
          </div>
        </section>

        <!-- Google Drive Tab -->
        <section v-else>
          <div class="panel-card">
            <div class="drive-header">
              <div>
                <h2 style="margin:0;font-size:17px">☁️ Google 云盘目录：VQA交付</h2>
                <div style="font-size:12px;color:var(--muted);margin-top:4px">{{ driveMetaText }}</div>
              </div>
              <div style="display:flex;gap:8px;flex-wrap:wrap">
                <button class="btn sm" :disabled="refreshingDrive" @click="refreshDriveNow">
                  {{ refreshingDrive ? '同步中...' : '🔄 立即同步云盘' }}
                </button>
                <a class="btn sm success" :href="driveFolderLink" target="_blank" rel="noopener">📂 打开云盘文件夹</a>
              </div>
            </div>

            <div v-if="!driveFiles.length" class="empty-state">
              「VQA交付」目录目前还是空的。<br>等视频完成 pi 质检并装包上传后，这里会自动出现可直接点击下载的 Google 云盘链接。
            </div>
            <div v-else-if="!filteredDriveFiles.length" class="empty-state">
              当前搜索条件下暂无匹配的云盘文件
            </div>
            <table v-else class="drive-table">
              <thead>
                <tr>
                  <th>交付包文件名</th>
                  <th>视频编号</th>
                  <th>大小</th>
                  <th>上传时间</th>
                  <th>操作</th>
                </tr>
              </thead>
              <tbody>
                <tr v-for="f in filteredDriveFiles" :key="f.id || f.name">
                  <td><strong>{{ f.name }}</strong></td>
                  <td><span v-if="f.video_id" class="tag blue">#{{ f.video_id }}</span><span v-else>-</span></td>
                  <td>{{ fmtSize(f.size) }}</td>
                  <td>{{ (f.mod_time || '').replace('T', ' ').slice(0, 19) }}</td>
                  <td style="display:flex;gap:6px;flex-wrap:wrap">
                    <a v-if="f.link" class="btn sm success" :href="f.link" target="_blank" rel="noopener">打开云盘</a>
                    <button v-if="f.link" class="btn sm" @click="copyToClipboard(f.link, showToast)">复制链接</button>
                  </td>
                </tr>
              </tbody>
            </table>
          </div>
        </section>
      </main>

      <!-- Unified Resumable Parallel Upload Modal -->
      <UploadModal
        :channel="activeUploadChannel"
        :uploader="uploader"
        :eval-config="state?.eval_config"
        :show-toast="showToast"
        @close="activeUploadChannel = null"
        @goto-ready-upload="setFilter('ready_upload')"
        @open-detail="openDetail($event)"
      />

      <!-- Video Detail Drawer + Delivery Review + Nested Question Edit Sidebar -->
      <DetailDrawer
        :vid="detailVid"
        :pending-only="detailPendingOnly"
        :show-toast="showToast"
        @close="detailVid = null"
        @refresh-overview="loadOverview"
        @open-lightbox="lightbox = { open: true, url: $event.url, cap: $event.cap }"
      />

      <!-- Lightbox -->
      <div v-if="lightbox.open" class="lightbox" @click="lightbox.open = false">
        <img :src="lightbox.url" alt="证据截图">
        <div class="lb-cap">{{ lightbox.cap }}</div>
      </div>

      <!-- Toast -->
      <div v-if="toastMsg" class="toast">{{ toastMsg }}</div>
    </div>
  `
};

createApp(App).mount('#app');
