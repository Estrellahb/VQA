import { computed, ref, watch } from '../vendor/vue.esm-browser.prod.js';
import { copyToClipboard } from '../utils.js';

const PRESETS = [
  { key: 'neon_opus', label: 'Neon + Opus 5.5（推荐）', models: ['gemini-4-neon', 'claude-opus-5-5'], rounds: 2 },
  { key: 'opus_only', label: '仅 Opus 5.5', models: ['claude-opus-5-5'], rounds: 2 },
  { key: 'argon_opus', label: 'Argon + Opus 5.5', models: ['gemini-4-argon', 'claude-opus-5-5'], rounds: 2 },
  { key: 'three', label: 'Argon + Neon + Opus', models: ['gemini-4-argon', 'gemini-4-neon', 'claude-opus-5-5'], rounds: 2 }
];

const KNOWN_IDS = ['gemini-4-neon', 'gemini-4-argon', 'gemini-4-carbon', 'claude-opus-5-5'];

export const EvalConfigBar = {
  name: 'EvalConfigBar',
  props: {
    evalConfig: { type: Object, default: null },
    queueCounts: { type: Object, default: () => ({}) },
    worker: { type: Object, default: null },
    retryableVideos: { type: Array, default: () => [] },
    showToast: { type: Function, required: true }
  },
  emits: ['updated', 'filter-bucket'],
  setup(props, { emit }) {
    const expanded = ref(true);
    const selectedModels = ref([]);
    const rounds = ref(2);
    const geminiFps = ref('auto');
    const includeSkipFlag = ref(false);
    const saving = ref(false);
    const queueBusy = ref(false);
    const dirty = ref(false);

    function normalizeFpsValue(raw) {
      if (String(raw ?? '').trim().toLowerCase() === 'auto') return 'auto';
      const num = Number(raw);
      return num > 0 && num <= 30 ? num : 0.5;
    }

    function formatGeminiFpsLabel(val) {
      if (String(val).toLowerCase() === 'auto') {
        return 'auto（<10分钟 1fps / ≥10分钟 0.5fps）';
      }
      return `${val} fps`;
    }

    function syncFromProp(cfg) {
      if (!cfg) return;
      if (!dirty.value) {
        selectedModels.value = Array.isArray(cfg.models) ? [...cfg.models] : ['gemini-4-neon', 'claude-opus-5-5'];
        rounds.value = Number(cfg.rounds || 2);
        geminiFps.value = normalizeFpsValue(cfg.gemini_fps ?? 0.5);
      }
    }

    watch(() => props.evalConfig, syncFromProp, { immediate: true });

    const catalog = computed(() => props.evalConfig?.catalog || []);
    const judge = computed(() => props.evalConfig?.judge || null);
    const counts = computed(() => ({
      running: Number(props.queueCounts?.running || 0),
      queued: Number(props.queueCounts?.queued || 0),
      paused: Number(props.queueCounts?.paused || 0),
      completed: Number(props.queueCounts?.completed || 0),
      interrupted: Number(props.queueCounts?.interrupted || 0),
      failed: Number(props.queueCounts?.failed || 0)
    }));

    const skippedModels = computed(() => {
      const sel = new Set(selectedModels.value);
      return KNOWN_IDS.filter(id => !sel.has(id));
    });

    const missingKeySelected = computed(() => {
      const byId = new Map(catalog.value.map(c => [c.id, c]));
      return selectedModels.value.filter(id => byId.has(id) && !byId.get(id).key_present);
    });

    const cliCommand = computed(() => {
      const parts = ['python3', 'VideoQA_Validation_Workflow/workflow.py', 'start', '<zip>'];
      if (selectedModels.value.length) {
        parts.push('--models', selectedModels.value.join(','));
      }
      if (includeSkipFlag.value && skippedModels.value.length) {
        parts.push('--skip-models', skippedModels.value.join(','));
      }
      parts.push('--rounds', String(rounds.value || 2));
      parts.push('--gemini-fps', String(normalizeFpsValue(geminiFps.value)));
      return parts.join(' ');
    });

    function toggleModel(mid) {
      const cur = new Set(selectedModels.value);
      if (cur.has(mid)) {
        if (cur.size <= 1) {
          props.showToast('⚠️ 至少需保留 1 个调用模型');
          return;
        }
        cur.delete(mid);
      } else {
        cur.add(mid);
      }
      // Keep canonical catalog order
      const ordered = KNOWN_IDS.filter(id => cur.has(id));
      for (const id of cur) {
        if (!ordered.includes(id)) ordered.push(id);
      }
      selectedModels.value = ordered;
      dirty.value = true;
    }

    function applyPreset(p) {
      selectedModels.value = [...p.models];
      rounds.value = p.rounds;
      dirty.value = true;
    }

    function onRoundsChange(val) {
      rounds.value = Number(val) || 2;
      dirty.value = true;
    }

    function onGeminiFpsChange(val) {
      if (String(val).trim().toLowerCase() === 'auto') {
        geminiFps.value = 'auto';
        dirty.value = true;
        return;
      }
      const num = Number(val);
      if (num > 0 && num <= 30) {
        geminiFps.value = num;
        dirty.value = true;
      }
    }

    async function saveConfig() {
      if (saving.value) return;
      if (!selectedModels.value.length) {
        props.showToast('⚠️ 请至少勾选 1 个评测模型');
        return;
      }
      saving.value = true;
      try {
        const effFps = normalizeFpsValue(geminiFps.value);
        const res = await fetch('/api/eval-config', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            models: selectedModels.value,
            rounds: Number(rounds.value || 2),
            gemini_fps: effFps
          })
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.error || ('HTTP ' + res.status));
        dirty.value = false;
        props.showToast(`✅ 已保存全局评测配置：${selectedModels.value.join(', ')}（${rounds.value} 轮 · Gemini ${formatGeminiFpsLabel(effFps)}）`);
        emit('updated', data);
      } catch (err) {
        props.showToast('❌ 保存配置失败：' + err.message);
      } finally {
        saving.value = false;
      }
    }

    async function pauseQueueNow() {
      if (queueBusy.value || counts.value.queued <= 0) return;
      if (!confirm(`确认暂停队列中待执行的 ${counts.value.queued} 个任务？（正在运行中的任务不受影响）`)) return;
      queueBusy.value = true;
      try {
        const res = await fetch('/api/queue/pause', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
        const data = await res.json();
        if (!res.ok) throw new Error(data.error || ('HTTP ' + res.status));
        props.showToast(`⏸️ 已暂停 ${data.affected || 0} 个排队任务`);
        emit('updated');
      } catch (err) {
        props.showToast('❌ 暂停失败：' + err.message);
      } finally {
        queueBusy.value = false;
      }
    }

    async function resumePausedNow() {
      if (queueBusy.value || counts.value.paused <= 0) return;
      if (!selectedModels.value.length) {
        props.showToast('⚠️ 请先勾选至少 1 个评测模型');
        return;
      }
      const warnKey = missingKeySelected.value.length
        ? `\n⚠️ 注意：所选模型中 ${missingKeySelected.value.join(', ')} 当前未配置 API Key！`
        : '';
      const msg = [
        `确认恢复启动队列中的 ${counts.value.paused} 个暂停任务？`,
        '',
        `• 本次生效调用模型：${selectedModels.value.join(', ')}`,
        `• 自动跳过模型：${skippedModels.value.length ? skippedModels.value.join(', ') : '（无）'}`,
        `• 评测轮次：${rounds.value} 轮 · Gemini 视频帧率：${formatGeminiFpsLabel(geminiFps.value)}（Opus 抽帧保持 ${props.evalConfig?.opus_frame_fps || 1} fps）`,
        `• 等价执行命令：`,
        `  ${cliCommand.value}`,
        warnKey,
        '',
        '点击「确定」后将把上述配置写入这些任务并立即交由 vqa-worker 调度执行。'
      ].filter(Boolean).join('\n');
      if (!confirm(msg)) return;
      queueBusy.value = true;
      try {
        const res = await fetch('/api/queue/resume', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            models: selectedModels.value,
            rounds: Number(rounds.value || 2),
            gemini_fps: normalizeFpsValue(geminiFps.value),
            apply_current_config: true
          })
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.error || ('HTTP ' + res.status));
        dirty.value = false;
        props.showToast(`▶️ 已按 [${selectedModels.value.join(', ')}] 恢复启动 ${data.affected || 0} 个任务`);
        emit('updated');
      } catch (err) {
        props.showToast('❌ 恢复队列失败：' + err.message);
      } finally {
        queueBusy.value = false;
      }
    }

    async function retryAllFailedNow() {
      const list = props.retryableVideos || [];
      if (queueBusy.value || !list.length) return;
      const preview = list.slice(0, 12).map(v => `#${v.video_id}`).join('、') + (list.length > 12 ? ` 等共 ${list.length} 个` : '');
      const msg = [
        `确认将以下 ${list.length} 个存在报错/未完成的异常包加入队列补跑？`,
        '',
        `• 目标测试包：${preview}`,
        '• 有完整计划的包仅补跑失败/缺题，严格保留已成功题目；预处理失败包将无损归档残缺目录后按当前配置重跑；',
        '• 纯因模型全对（难度未达标）的包已自动排除，且全部按后台并发队列排队执行。'
      ].join('\n');
      if (!confirm(msg)) return;
      queueBusy.value = true;
      try {
        const res = await fetch('/api/queue/retry-failed', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ video_ids: list.map(v => v.video_id) })
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.error || ('HTTP ' + res.status));
        props.showToast(`🔄 已入队补跑 ${data.queued_count || 0} 个异常包` + (data.skipped_count ? `（跳过 ${data.skipped_count} 个）` : ''));
        emit('updated');
      } catch (err) {
        props.showToast('❌ 批量补跑入队失败：' + err.message);
      } finally {
        queueBusy.value = false;
      }
    }

    function shortHost(url) {
      if (!url) return '未配置';
      try {
        return new URL(url).host;
      } catch {
        return String(url).replace(/^https?:\/\//, '').split('/')[0];
      }
    }

    return {
      PRESETS,
      expanded,
      selectedModels,
      rounds,
      geminiFps,
      includeSkipFlag,
      saving,
      queueBusy,
      dirty,
      catalog,
      judge,
      counts,
      skippedModels,
      missingKeySelected,
      cliCommand,
      toggleModel,
      applyPreset,
      onRoundsChange,
      onGeminiFpsChange,
      saveConfig,
      pauseQueueNow,
      resumePausedNow,
      retryAllFailedNow,
      shortHost,
      copyToClipboard
    };
  },
  template: `
    <section class="eval-panel" v-if="evalConfig">
      <!-- Global Test & Queue Status Bar -->
      <div class="eval-top-bar">
        <div class="eval-status-group">
          <span class="eval-worker-badge" :class="worker?.running ? 'online' : 'offline'">
            <span class="dot" :class="worker?.running ? 'green' : 'gray'"></span>
            vqa-worker {{ worker?.running ? '在线' : '离线' }}
            <template v-if="worker?.running">
              <span style="opacity:.75;font-weight:500">(PID {{ worker.pid }} · 并发上限 {{ worker.max_workers }})</span>
            </template>
          </span>

          <div class="queue-pills">
            <span class="q-pill blue" title="正在执行 workflow.py 的任务数">
              ⚡ running <b>{{ counts.running }}</b>
            </span>
            <span class="q-pill cyan" title="已入队等待 worker 拉取的任务数" @click="emit('filter-bucket', 'queued')" style="cursor:pointer">
              🕒 queued <b>{{ counts.queued }}</b>
            </span>
            <span class="q-pill amber" title="已暂停等待人工确认模型参数后启动的任务数" @click="emit('filter-bucket', 'paused')" style="cursor:pointer">
              ⏸️ paused <b>{{ counts.paused }}</b>
            </span>
            <span class="q-pill green" title="已完成评测任务数">
              ✅ completed <b>{{ counts.completed }}</b>
            </span>
            <span v-if="counts.interrupted > 0" class="q-pill red" title="中断可续跑的任务数">
              ⚠️ interrupted <b>{{ counts.interrupted }}</b>
            </span>
            <span v-if="counts.failed > 0" class="q-pill red" title="执行报错的任务数">
              ❌ failed <b>{{ counts.failed }}</b>
            </span>
          </div>
        </div>

        <div class="eval-ctrl-group">
          <button
            v-if="(retryableVideos || []).length > 0"
            class="btn sm amber"
            :disabled="queueBusy"
            @click="retryAllFailedNow"
            title="将所有含报错或未跑满的异常测试包一键加入后台补跑队列（保留已成功题目）"
          >
            {{ queueBusy ? '处理中...' : '🔄 一键补跑异常包 (' + retryableVideos.length + ')' }}
          </button>
          <button
            v-if="counts.paused > 0"
            class="btn sm success"
            :disabled="queueBusy"
            @click="resumePausedNow"
            title="弹窗确认当前所选模型与命令后，恢复启动所有暂停任务"
          >
            {{ queueBusy ? '处理中...' : '▶️ 恢复启动 ' + counts.paused + ' 个暂停任务' }}
          </button>
          <button
            v-if="counts.queued > 0"
            class="btn sm amber"
            :disabled="queueBusy"
            @click="pauseQueueNow"
            title="暂停尚未开始的排队任务（不影响正在运行中的任务）"
          >
            ⏸️ 暂停 {{ counts.queued }} 个排队任务
          </button>
          <button class="btn sm" @click="expanded = !expanded">
            {{ expanded ? '🔼 收起评测参数' : '⚙️ 展开评测调用参数 (' + selectedModels.length + ' 模型 · ' + rounds + ' 轮)' }}
          </button>
        </div>
      </div>

      <!-- Configurable Evaluation Parameters + Live CLI Preview -->
      <div v-if="expanded" class="eval-config-body">
        <div class="eval-cfg-head">
          <div>
            <strong>🎛️ 评测调用参数配置（勾选即调用，未勾选自动跳过不报错）</strong>
            <span v-if="dirty" class="tag amber" style="margin-left:8px">未保存修改</span>
            <span v-else class="tag green" style="margin-left:8px">已同步服务端配置</span>
          </div>
          <div class="eval-presets">
            <span style="font-size:12px;color:var(--muted)">快捷预设：</span>
            <button
              v-for="p in PRESETS"
              :key="p.key"
              class="btn xs"
              @click="applyPreset(p)"
            >{{ p.label }}</button>
            <label class="rounds-select-wrap">
              轮次：
              <select :value="rounds" @change="onRoundsChange($event.target.value)">
                <option value="1">1 轮</option>
                <option value="2">2 轮（标准）</option>
                <option value="3">3 轮</option>
              </select>
            </label>
            <label class="rounds-select-wrap" title="仅控制 Gemini inlineData.videoMetadata.fps；auto 表示 <10分钟 1fps、≥10分钟 0.5fps；Opus 5.5 抽帧率独立保持 1.0 fps">
              Gemini 帧率：
              <select :value="String(geminiFps)" @change="onGeminiFpsChange($event.target.value)">
                <option value="auto">自适应（&lt;10分 1fps / ≥10分 0.5fps，推荐）</option>
                <option value="0.25">0.25 fps（1帧/4秒）</option>
                <option value="0.5">0.5 fps（1帧/2秒）</option>
                <option value="1">1 fps</option>
                <option value="2">2 fps</option>
                <option value="4">4 fps</option>
              </select>
            </label>
            <span class="tag blue" title="Opus 5.5 走 image_frames 抽帧，与 Gemini inline 视频帧率完全解耦">
              Opus 抽帧: {{ evalConfig.opus_frame_fps || 1 }} fps
            </span>
            <button class="btn sm primary" :disabled="saving" @click="saveConfig">
              {{ saving ? '保存中...' : '💾 保存为全局默认' }}
            </button>
          </div>
        </div>

        <div class="model-cfg-grid">
          <label
            v-for="m in catalog"
            :key="m.id"
            class="model-cfg-card"
            :class="{ selected: selectedModels.includes(m.id), nokey: !m.key_present }"
          >
            <div class="mc-top">
              <div style="display:flex;align-items:center;gap:8px">
                <input
                  type="checkbox"
                  :checked="selectedModels.includes(m.id)"
                  @change="toggleModel(m.id)"
                >
                <div>
                  <div class="mc-name">{{ m.label }}</div>
                  <code class="mc-id">{{ m.id }}</code>
                </div>
              </div>
              <span class="tag" :class="selectedModels.includes(m.id) ? 'green' : ''">
                {{ selectedModels.includes(m.id) ? '✅ 调用' : '⏭️ 跳过' }}
              </span>
            </div>
            <div class="mc-meta">
              <span>协议：<b>{{ m.protocol }}</b>（{{ m.video_mode }}）</span>
              <span>网关：<code>{{ shortHost(m.url) }}</code>
                <template v-if="m.backup_ready"> · <span style="color:var(--green)">备选 {{ shortHost(m.backup_url) }}</span></template>
              </span>
              <span :style="{ color: m.key_present ? 'var(--green)' : 'var(--red)' }">
                {{ m.key_present ? '🔑 凭证就绪' : '⚠️ 未配置 API Key（勾选前需先配 .env.local）' }}
              </span>
            </div>
          </label>
        </div>

        <div class="cli-preview-box">
          <div class="cli-head">
            <div>
              <strong>💻 等价命令行预览</strong>
              <span style="font-size:12px;color:var(--muted);margin-left:8px">
                调度器（<code>vqa-worker</code>）启动 <code>workflow.py</code> 时将显式传入以下 CLI 参数；未勾选模型自动跳过：
                <strong>{{ skippedModels.length ? skippedModels.join(', ') : '无' }}</strong>
              </span>
            </div>
            <div style="display:flex;align-items:center;gap:8px">
              <label style="font-size:12px;color:var(--muted);display:flex;align-items:center;gap:4px;cursor:pointer">
                <input type="checkbox" v-model="includeSkipFlag"> 显式附带 <code>--skip-models</code>
              </label>
              <button class="btn xs primary" @click="copyToClipboard(cliCommand, showToast)">📋 复制命令</button>
            </div>
          </div>
          <pre class="cli-code">{{ cliCommand }}</pre>
          <div class="cli-foot">
            <span v-if="judge">
              判分 Judge：<code>{{ judge.model }}</code>（{{ shortHost(judge.url) }} · {{ judge.key_present ? '🔑 就绪' : '⚠️ 未配 Key' }}）
            </span>
            <span v-if="missingKeySelected.length" style="color:var(--red);font-weight:600">
              ⚠️ 警告：已勾选模型 {{ missingKeySelected.join(', ') }} 尚未配置凭证！
            </span>
            <span v-if="evalConfig.updated_at" style="color:var(--muted)">
              配置更新时间：{{ evalConfig.updated_at }}
            </span>
          </div>
        </div>
      </div>
    </section>
  `
};
