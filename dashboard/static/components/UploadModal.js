import { computed, ref, watch } from '../vendor/vue.esm-browser.prod.js';
import { CHANNELS } from '../uploader.js';
import { copyToClipboard, fmtSize } from '../utils.js';

export const UploadModal = {
  name: 'UploadModal',
  props: {
    channel: { type: String, default: null }, // 'inbox' | 'pi_delivery' | 'general' | null
    uploader: { type: Object, required: true },
    evalConfig: { type: Object, default: null },
    showToast: { type: Function, required: true }
  },
  emits: ['close', 'goto-ready-upload', 'open-detail'],
  setup(props, { emit }) {
    const dragover = ref(false);
    const fileInputRef = ref(null);
    const autoStartInbox = ref(false);
    const generalFiles = ref([]);
    const generalTargetDir = ref('');
    const generalLoading = ref(false);
    const generalError = ref('');

    const cfg = computed(() => (props.channel ? CHANNELS[props.channel] : null));
    const items = computed(() => (props.channel ? props.uploader.itemsByChannel[props.channel] : []));
    const savedBreakpoints = computed(() => {
      // Subscribe to savedRefreshTick so banner stays reactive
      void props.uploader.savedRefreshTick.v;
      if (!props.channel) return [];
      const activeIds = new Set(items.value.map(i => i.uploadId).filter(Boolean));
      return props.uploader
        .getSavedSessionsForChannel(props.channel)
        .filter(s => !activeIds.has(s.uploadId));
    });

    async function loadGeneralFiles() {
      if (props.channel !== 'general') return;
      generalLoading.value = true;
      generalError.value = '';
      try {
        const res = await fetch('/api/files/list', { cache: 'no-store' });
        if (res.status === 401) { location.reload(); return; }
        const data = await res.json();
        if (!res.ok) throw new Error(data.error || '加载失败');
        generalFiles.value = data.files || [];
        generalTargetDir.value = data.target_dir || '';
      } catch (err) {
        generalError.value = err.message;
      } finally {
        generalLoading.value = false;
      }
    }

    watch(() => props.channel, (ch) => {
      dragover.value = false;
      if (ch === 'general') loadGeneralFiles();
    });

    // Reload general file list whenever an item finishes in general channel
    watch(
      () => items.value.filter(i => i.status === 'done').length,
      () => { if (props.channel === 'general') loadGeneralFiles(); }
    );

    function triggerPick() {
      fileInputRef.value?.click();
    }

    function buildInboxCompleteBody() {
      if (props.channel !== 'inbox' || !autoStartInbox.value) return null;
      const models = props.evalConfig?.models || [];
      const rounds = Number(props.evalConfig?.rounds || 2);
      return {
        auto_start: true,
        models: models.length ? models : undefined,
        rounds
      };
    }

    function onFileChange(e) {
      const files = Array.from(e.target.files || []);
      e.target.value = '';
      if (files.length && props.channel) {
        props.uploader.enqueueFiles(props.channel, files, buildInboxCompleteBody());
      }
    }

    function onDrop(e) {
      dragover.value = false;
      const files = Array.from(e.dataTransfer?.files || []);
      if (files.length && props.channel) {
        props.uploader.enqueueFiles(props.channel, files, buildInboxCompleteBody());
      }
    }

    async function trashGeneral(file) {
      if (!file || !file.name) return;
      if (!confirm(`确认将普通文件「${file.name}」移入服务器回收站（.trash/）并从列表隐藏？`)) return;
      try {
        const res = await fetch(`/api/files/trash/${encodeURIComponent(file.name)}`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ reason: '前端普通文件列表移入回收站' })
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.error || ('HTTP ' + res.status));
        props.showToast(`🗑️ 已移入回收站：${file.name}`);
        loadGeneralFiles();
      } catch (err) {
        props.showToast(`❌ 移入回收站失败：${err.message}`);
      }
    }

    return {
      cfg,
      items,
      savedBreakpoints,
      dragover,
      fileInputRef,
      autoStartInbox,
      generalFiles,
      generalTargetDir,
      generalLoading,
      generalError,
      fmtSize,
      copyToClipboard,
      loadGeneralFiles,
      triggerPick,
      onFileChange,
      onDrop,
      trashGeneral,
      emit
    };
  },
  template: `
    <div v-if="channel && cfg" class="backdrop" @click.self="emit('close')">
      <div class="modal">
        <div class="modal-head">
          <h2>{{ cfg.title }}</h2>
          <button class="btn sm" @click="emit('close')">关闭</button>
        </div>

        <div v-if="channel === 'inbox'" style="margin:0 0 12px;font-size:13px;color:var(--muted)">
          <p style="margin:0 0 8px">
            支持一次拖入多个 <code>.zip</code> 文件（<strong>4MB 分片 · 4 路并行 · POST 代理穿透 · 断点续传 · 失败自动重试</strong>）。上传完成后落入 <code>VideoQA_Validation_Workflow/inbox/</code>。
          </p>
          <div v-if="evalConfig" style="background:#f8fafc;border:1px solid #cbd5e1;border-radius:10px;padding:8px 12px;color:#334155">
            <label style="display:flex;align-items:center;gap:6px;font-weight:600;cursor:pointer">
              <input type="checkbox" v-model="autoStartInbox">
              上传完成后按当前评测参数立即入队（默认不勾选：仅落盘收件箱，解耦不自动跑）
            </label>
            <div style="font-size:12px;color:var(--muted);margin-top:4px">
              当前激活模型：<code>{{ (evalConfig.models || []).join(', ') || '-' }}</code> · 轮次：<strong>{{ evalConfig.rounds || 2 }} 轮</strong>
              <template v-if="(evalConfig.skipped_models || []).length">
                · 跳过：<code>{{ evalConfig.skipped_models.join(', ') }}</code>
              </template>
            </div>
          </div>
        </div>

        <div v-else-if="channel === 'pi_delivery'" style="margin:0 0 12px;font-size:13px;color:#334155;background:#fffbeb;border:1px solid #fde68a;border-radius:10px;padding:10px 12px;line-height:1.6">
          <strong>强制格式门禁（缺少任一项将直接打回）：</strong><br>
          1. 内层题包 <code>*_VideoQA.zip</code>（含非空 <code>video.mp4</code> + <code>questions.json</code>）<br>
          2. <code>rollout/&lt;archive_key&gt;/questions.json</code>（需与内层题卡一致）<br>
          3. <code>rollout/&lt;archive_key&gt;/scores.xlsx</code>（含有效逐题评分行）<br>
          4. <code>rollout/&lt;archive_key&gt;/&lt;model&gt;/&lt;round&gt;/&lt;qid&gt;.request.json</code> 与 <code>.response.json</code> 成对轨迹 JSON<br>
          <span style="color:#92400e">校验通过后落盘至 <code>deliveries/</code>，前 4 步自动标记完成并处于「待上传云盘」状态。</span>
        </div>

        <p v-else style="margin:0 0 12px;font-size:13px;color:var(--muted)">
          支持任意格式普通文件（不限 <code>.zip</code>，<strong>4MB 分片 · 4 路并行 · POST 代理穿透 · 断点续传</strong>）。文件保存到独立目录 <code>general_uploads/</code>，<strong>不会进入质检流水线</strong>。
        </p>

        <div v-if="savedBreakpoints.length" class="resume-hint">
          <div>
            <strong>⚡ 发现 {{ savedBreakpoints.length }} 个未完成上传断点：</strong>
            {{ savedBreakpoints.slice(0, 2).map(s => s.filename).join('、') }}{{ savedBreakpoints.length > 2 ? ' 等' : '' }}
            <span style="opacity:.85">（重新选择同一文件将自动跳过已传分片续传）</span>
          </div>
          <button class="btn xs" @click="uploader.clearChannelSavedSessions(channel)">清除断点记录</button>
        </div>

        <div
          class="dropzone"
          :class="{ dragover }"
          @click="triggerPick"
          @dragover.prevent="dragover = true"
          @dragleave="dragover = false"
          @drop.prevent="onDrop"
        >
          <div class="icon">{{ channel === 'pi_delivery' ? '✅' : (channel === 'general' ? '📁' : '📦') }}</div>
          <div>
            <strong>点击选择文件</strong>，或将 {{ cfg.zipOnly ? '.zip 文件' : '任意文件' }} 拖拽到这里
          </div>
          <p>4MB 稳定分片 · 4 路并行 · 支持暂停 / 断网后断点续传</p>
          <input ref="fileInputRef" type="file" :accept="cfg.accept" multiple style="display:none" @change="onFileChange">
        </div>

        <div v-if="items.length" class="upload-list">
          <div v-for="it in items" :key="it.id" class="u-item">
            <div class="u-row">
              <strong style="word-break:break-all">{{ it.name }}</strong>
              <span
                class="u-st"
                :style="{
                  color: it.status === 'done' ? 'var(--green)'
                    : (it.status === 'error' ? 'var(--red)'
                    : (it.status === 'paused' ? 'var(--amber)' : 'var(--blue)'))
                }"
              >{{ it.message }}</span>
            </div>

            <div class="bar-bg">
              <div
                class="bar-fill"
                :class="{ done: it.status === 'done', err: it.status === 'error', paused: it.status === 'paused' }"
                :style="{ width: it.pct + '%' }"
              ></div>
            </div>

            <div v-if="it.status === 'uploading' || it.status === 'paused' || (it.status === 'error' && it.uploadId)" class="u-ctrl">
              <button v-if="it.status === 'uploading'" class="btn xs" @click="uploader.pauseItem(it)">⏸️ 暂停</button>
              <button v-if="it.status === 'paused' || (it.status === 'error' && it.uploadId)" class="btn xs primary" @click="uploader.resumeItem(it)">▶️ 继续续传</button>
              <button class="btn xs" @click="uploader.cancelItem(it)">🗑️ 取消并清理</button>
            </div>

            <div v-if="it.validationErrors && it.validationErrors.length" style="margin-top:8px;color:var(--red);background:#fef2f2;border:1px solid #fecaca;border-radius:8px;padding:8px 10px;font-size:12px">
              <strong>打回原因：</strong>
              <div v-for="(err, idx) in it.validationErrors" :key="idx">• {{ err }}</div>
            </div>

            <div
              v-if="channel === 'pi_delivery' && it.status === 'done' && it.result"
              style="margin-top:8px;display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:8px;background:#f0fdf4;border:1px solid #bbf7d0;border-radius:8px;padding:8px 10px;color:#166534;font-size:12px"
            >
              <span>
                视频 <strong>#{{ it.result.video_id }}</strong> · 成对轨迹 {{ it.result.paired_calls || 0 }} 条 ·
                评分表 {{ (it.result.compliance?.pending_count || 0) > 0 ? '⚠️ ' + it.result.compliance.pending_count + ' 条待审核' : '✅ 全部合规' }}
              </span>
              <span style="display:flex;gap:6px">
                <button class="btn xs primary" @click="emit('close'); emit('goto-ready-upload')">查看待上传列表</button>
                <button class="btn xs success" @click="emit('close'); emit('open-detail', it.result.video_id)">打开详情并传云盘</button>
              </span>
            </div>
          </div>
        </div>

        <div v-if="channel === 'general'" style="margin-top:16px;border-top:1px solid var(--border);padding-top:12px">
          <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:8px">
            <strong style="font-size:13px">已上传的普通文件（{{ generalFiles.length }}）</strong>
            <button class="btn sm" @click="loadGeneralFiles">🔄 刷新列表</button>
          </div>
          <div style="max-height:240px;overflow:auto;display:flex;flex-direction:column;gap:8px;font-size:12px;color:var(--muted)">
            <div v-if="generalLoading" style="padding:10px;text-align:center">正在加载...</div>
            <div v-else-if="generalError" style="color:var(--red)">加载失败：{{ generalError }}</div>
            <div v-else-if="!generalFiles.length" style="padding:10px;text-align:center">
              目录暂无普通文件（{{ generalTargetDir }}）
            </div>
            <div
              v-for="f in generalFiles"
              :key="f.name"
              style="display:flex;align-items:center;justify-content:space-between;gap:10px;padding:8px 10px;background:#f8fafc;border:1px solid var(--border);border-radius:8px;color:var(--text)"
            >
              <div style="min-width:0;flex:1">
                <div style="font-weight:600;word-break:break-all">{{ f.name }}</div>
                <div style="font-size:11px;color:var(--muted)">{{ fmtSize(f.size) }} · {{ f.mtime }}</div>
              </div>
              <div style="display:flex;gap:6px;flex-shrink:0">
                <button class="btn sm" @click="copyToClipboard(f.path, showToast)">复制路径</button>
                <a class="btn sm" :href="f.download_url">下载</a>
                <button class="btn sm danger-ghost" title="移入服务器回收站" @click="trashGeneral(f)">🗑️</button>
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>
  `
};
