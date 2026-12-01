import { computed, reactive, ref, watch } from '../vendor/vue.esm-browser.prod.js';
import {
  computeExcelSummary,
  evalExcelRow,
  findForbiddenTerm,
  fmtSec,
  fmtSize,
  formatModelLabel
} from '../utils.js';

const TrajectoryDetailCard = {
  name: 'TrajectoryDetailCard',
  props: {
    detail: { type: Object, required: true }
  },
  setup() {
    return { formatModelLabel, fmtSec };
  },
  template: `
    <div>
      <div style="display:flex;flex-wrap:wrap;gap:8px;align-items:center;margin-bottom:8px;font-size:12px">
        <span class="tag blue">{{ formatModelLabel(detail.model) }} ({{ detail.model }})</span>
        <span class="tag">{{ detail.round }}</span>
        <span class="tag">{{ detail.question_id }}</span>
        <span v-if="detail.reference?.query_time_sec !== null && detail.reference?.query_time_sec !== undefined" class="tag">
          截止 {{ fmtSec(detail.reference.query_time_sec) }}
        </span>
        <span v-if="(detail.request?.media_summary || []).length" style="color:var(--muted)">
          输入媒体：{{ detail.request.media_summary.join(' · ') }}
        </span>
        <span v-if="detail.response?.usage && Object.keys(detail.response.usage).length" style="color:var(--muted)">
          用量：<code>{{ JSON.stringify(detail.response.usage) }}</code>
        </span>
      </div>
      <div class="traj-grid">
        <div class="traj-card">
          <h4>📌 题目与标准参考答案（questions.json）</h4>
          <div class="traj-text"><strong>Question:</strong>
{{ detail.reference?.question_text || '(无)' }}

<strong>Reference Answer:</strong>
{{ detail.reference?.answer_text || '(无)' }}</div>
        </div>
        <div class="traj-card" style="border-color:#93c5fd">
          <h4>🤖 模型实测回答（{{ detail.response?.model_version || detail.model }}）</h4>
          <div class="traj-text">{{ detail.response?.answer_text || detail.response?.raw_text || '(无文本回答)' }}</div>
        </div>
      </div>
      <details v-if="detail.response?.thinking" style="margin-top:8px">
        <summary style="cursor:pointer;font-size:12px;font-weight:600;color:var(--muted)">🧠 查看模型思考过程（Thinking / Thought）</summary>
        <pre class="md-box" style="max-height:240px;margin-top:6px">{{ detail.response.thinking }}</pre>
      </details>
      <details style="margin-top:8px">
        <summary style="cursor:pointer;font-size:12px;font-weight:600;color:var(--muted)">📨 查看请求 Prompt 与原始 Request / Response JSON</summary>
        <div class="traj-grid" style="margin-top:6px">
          <div class="traj-card">
            <h4>Request ({{ detail.request_member || '-' }})</h4>
            <pre class="md-box" style="max-height:260px">{{ JSON.stringify(detail.request?.raw || {}, null, 2) }}</pre>
          </div>
          <div class="traj-card">
            <h4>Response ({{ detail.response_member || '-' }})</h4>
            <pre class="md-box" style="max-height:260px">{{ JSON.stringify(detail.response?.raw || {}, null, 2) }}</pre>
          </div>
        </div>
      </details>
    </div>
  `
};

export const DeliveryReviewPanel = {
  name: 'DeliveryReviewPanel',
  components: { TrajectoryDetailCard },
  props: {
    vid: { type: String, required: true },
    initialPendingOnly: { type: Boolean, default: false },
    reloadKey: { type: Number, default: 0 },
    showToast: { type: Function, required: true }
  },
  emits: ['updated', 'compliance-change', 'dirty-change'],
  setup(props, { emit, expose }) {
    const loading = ref(false);
    const notFound = ref(false);
    const loadError = ref('');
    const data = ref(null);
    const edits = reactive({});
    const subtab = ref('excel');
    const pendingOnly = ref(Boolean(props.initialPendingOnly));
    const modelFilter = ref('all');
    const roundFilter = ref('all');
    const expandedTrajRow = ref(null);
    const selectedTrajKey = ref(null);
    const trajCache = reactive({});
    const trajLoading = reactive({});
    const trajError = reactive({});
    const busy = ref(false);
    const notifyFeishu = ref(true);

    function clearEdits() {
      for (const k of Object.keys(edits)) delete edits[k];
      emit('dirty-change', 0);
    }

    function getEffectiveRow(raw) {
      const ed = edits[raw.row_index];
      return ed ? { ...raw, ...ed } : raw;
    }

    const effectiveRows = computed(() =>
      (data.value?.excel?.detail_rows || []).map(raw => {
        const eff = getEffectiveRow(raw);
        const ev = evalExcelRow(eff);
        return {
          ...eff,
          _eval: ev,
          _dirty: Boolean(edits[raw.row_index]),
          _reasonHasIssue: Boolean(findForbiddenTerm(eff.reason))
        };
      })
    );

    const summaryRows = computed(() => computeExcelSummary(effectiveRows.value));

    const counts = computed(() => {
      let total = effectiveRows.value.length;
      let pending = 0;
      let correct = 0;
      let incorrect = 0;
      for (const r of effectiveRows.value) {
        if (r._eval.isPending) pending++;
        if (r.verdict === '正确' && r.score === 1) correct++;
        else if (r.verdict === '错误' && r.score === 0) incorrect++;
      }
      const dirtyCount = Object.keys(edits).length;
      return { total, pending, correct, incorrect, dirtyCount };
    });

    watch(counts, (c) => {
      emit('compliance-change', {
        hasDelivery: Boolean(data.value),
        pending: c.pending,
        dirtyCount: c.dirtyCount,
        notifyFeishu: notifyFeishu.value
      });
      emit('dirty-change', c.dirtyCount);
    }, { immediate: true });

    const models = computed(() => data.value?.excel?.models || []);
    const rounds = computed(() => Array.from(new Set(effectiveRows.value.map(r => r.round))));
    const evidenceOptions = computed(() => data.value?.excel?.evidence_options || ['充分', '部分支持', '不支持', '未提供']);

    const filteredRows = computed(() =>
      effectiveRows.value.filter(r => {
        if (pendingOnly.value && !r._eval.isPending) return false;
        if (modelFilter.value !== 'all' && r.model !== modelFilter.value) return false;
        if (roundFilter.value !== 'all' && r.round !== roundFilter.value) return false;
        return true;
      })
    );

    const filteredTrajs = computed(() =>
      (data.value?.trajectories?.items || []).filter(t => {
        if (modelFilter.value !== 'all' && t.model !== modelFilter.value) return false;
        if (roundFilter.value !== 'all' && t.round !== roundFilter.value) return false;
        return true;
      })
    );

    function ensureEdit(rawRow) {
      if (!edits[rawRow.row_index]) {
        edits[rawRow.row_index] = {
          row_index: rawRow.row_index,
          verdict: rawRow.verdict,
          score: rawRow.score,
          evidence: rawRow.evidence || '',
          reason: rawRow.reason || ''
        };
      }
      return edits[rawRow.row_index];
    }

    function setVerdict(row, verdict) {
      const ed = ensureEdit(row);
      ed.verdict = verdict;
      ed.score = verdict === '正确' ? 1 : (verdict === '错误' ? 0 : null);
      if (!ed.evidence) ed.evidence = verdict === '正确' ? '充分' : '不支持';
    }

    function setEvidence(row, evidence) {
      const ed = ensureEdit(row);
      ed.evidence = evidence;
    }

    function setReason(row, reason) {
      const ed = ensureEdit(row);
      ed.reason = reason;
    }

    function collectUpdates() {
      return Object.values(edits).map(ed => ({
        row_index: ed.row_index,
        verdict: ed.verdict,
        evidence: ed.evidence,
        reason: ed.reason
      }));
    }

    async function load() {
      if (!props.vid) return;
      loading.value = true;
      notFound.value = false;
      loadError.value = '';
      expandedTrajRow.value = null;
      clearEdits();
      try {
        const res = await fetch(`/api/delivery/${encodeURIComponent(props.vid)}`, { cache: 'no-store' });
        if (res.status === 404) {
          data.value = null;
          notFound.value = true;
          return;
        }
        const out = await res.json();
        if (!res.ok) throw new Error(out.error || ('HTTP ' + res.status));
        data.value = out;
        if (pendingOnly.value && (out.compliance?.pending_count || 0) === 0) {
          pendingOnly.value = false;
        }
        const firstT = (out.trajectories?.items || [])[0];
        if (firstT) {
          selectedTrajKey.value = `${firstT.model}|${firstT.round}|${firstT.question_id}`;
        }
      } catch (err) {
        loadError.value = err.message;
      } finally {
        loading.value = false;
      }
    }

    async function fetchTrajectory(model, rnd, qid) {
      const key = `${props.vid}|${model}|${rnd}|${qid}`;
      if (trajCache[key]) return trajCache[key];
      trajLoading[key] = true;
      trajError[key] = '';
      try {
        const url = `/api/delivery/${encodeURIComponent(props.vid)}/trajectory?model=${encodeURIComponent(model)}&round=${encodeURIComponent(rnd)}&qid=${encodeURIComponent(qid)}`;
        const res = await fetch(url, { cache: 'no-store' });
        const out = await res.json();
        if (!res.ok) throw new Error(out.error || ('HTTP ' + res.status));
        trajCache[key] = out;
        return out;
      } catch (err) {
        trajError[key] = err.message;
        return null;
      } finally {
        trajLoading[key] = false;
      }
    }

    async function toggleInlineTraj(row) {
      if (expandedTrajRow.value === row.row_index) {
        expandedTrajRow.value = null;
        return;
      }
      expandedTrajRow.value = row.row_index;
      await fetchTrajectory(row.model, row.round, row.question_id);
    }

    async function selectTrajTab(t) {
      selectedTrajKey.value = `${t.model}|${t.round}|${t.question_id}`;
      await fetchTrajectory(t.model, t.round, t.question_id);
    }

    watch(subtab, (val) => {
      if (val === 'trajectories' && selectedTrajKey.value) {
        const [m, r, q] = selectedTrajKey.value.split('|');
        if (m && r && q) fetchTrajectory(m, r, q);
      }
    });

    async function saveScores() {
      const updates = collectUpdates();
      if (!updates.length || busy.value) return;
      busy.value = true;
      try {
        const res = await fetch(`/api/delivery/${encodeURIComponent(props.vid)}/scores`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ updates })
        });
        const out = await res.json();
        if (!res.ok) throw new Error(out.error || ('HTTP ' + res.status));
        data.value = out;
        clearEdits();
        const cacheTip = out.audit?.scores_cache_ok ? '（已同步公式缓存，可直接过 deliver.py audit）' : '';
        props.showToast(`✅ 已保存 ${updates.length} 条修改并更新 scores.xlsx${cacheTip}`);
        emit('updated');
      } catch (err) {
        props.showToast('❌ 保存失败：' + err.message);
      } finally {
        busy.value = false;
      }
    }

    async function packageOnly() {
      if (busy.value) return;
      const meta = data.value?.meta || {};
      const audit = data.value?.audit || {};
      const targetName = audit.standard_zip_name || meta.standard_zip_name || meta.zip_name;
      const parts = [];
      if (counts.value.dirtyCount > 0) parts.push(`保存 ${counts.value.dirtyCount} 处修改`);
      if (!audit.scores_cache_ok) parts.push('修复 scores.xlsx 汇总公式与 OOXML 缓存');
      if ((audit.extra_members || []).length > 0) parts.push(`清理 ${audit.extra_members.length} 个非 SOP 多余文件（自动备份原包）`);
      if (targetName && targetName !== meta.zip_name) parts.push(`按组内命名规范打包为「${targetName}」`);
      const msg = parts.length
        ? `即将执行规范打包：\n• ${parts.join('\n• ')}\n\n确认继续？`
        : `确认重新校验并规范打包「${meta.zip_name}」？`;
      if (!confirm(msg)) return;
      busy.value = true;
      try {
        const updates = collectUpdates();
        const res = await fetch(`/api/delivery/${encodeURIComponent(props.vid)}/package`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            updates,
            standardize_name: true,
            clean_extra_members: true
          })
        });
        const out = await res.json();
        if (!res.ok) throw new Error(out.error || ('HTTP ' + res.status));
        data.value = out;
        clearEdits();
        const pkg = out.packaging || {};
        props.showToast(`📦 已规范打包为「${pkg.zip_name || out.meta?.zip_name}」（公式缓存已就绪）`);
        emit('updated');
      } catch (err) {
        props.showToast('❌ 打包失败：' + err.message);
      } finally {
        busy.value = false;
      }
    }

    async function submitToGdrive() {
      if (busy.value) return;
      if (counts.value.pending > 0) {
        props.showToast(`❌ 还有 ${counts.value.pending} 条待审核/不合规项，请全部审改后再提交云盘`);
        return;
      }
      const meta = data.value?.meta || {};
      const audit = data.value?.audit || {};
      const targetName = audit.standard_zip_name || meta.standard_zip_name || meta.zip_name;
      const steps = [];
      if (counts.value.dirtyCount > 0) {
        steps.push(`保存 ${counts.value.dirtyCount} 处修改并写入 scores.xlsx 公式缓存`);
      } else if (!audit.scores_cache_ok) {
        steps.push('自动写入/修复 scores.xlsx 公式缓存（过 deliver.py audit）');
      }
      if ((audit.extra_members || []).length > 0) {
        steps.push(`清理 ${audit.extra_members.length} 个非 SOP 多余文件（原包自动备份）`);
      }
      if (targetName && targetName !== meta.zip_name) {
        steps.push(`按组内命名规范打包为「${targetName}」`);
      }
      steps.push(`直接上传「${targetName}」至 Google 云盘（gdrive:VQA交付）`);
      const msg = `确认人工复核无误并执行以下操作？\n\n• ${steps.join('\n• ')}`;
      if (!confirm(msg)) return;
      busy.value = true;
      try {
        const updates = collectUpdates();
        const res = await fetch(`/api/delivery/${encodeURIComponent(props.vid)}/upload-gdrive`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            updates,
            notify_feishu: notifyFeishu.value,
            auto_package: true,
            standardize_name: true,
            clean_extra_members: true,
            note: `人工复核通过后打包上传 | #${props.vid} | ${targetName}`
          })
        });
        const out = await res.json();
        if (!res.ok) throw new Error(out.error || ('HTTP ' + res.status));
        clearEdits();
        const uploadedName = out.zip_name || targetName;
        props.showToast(`✅ 已规范打包并上传「${uploadedName}」至 Google 云盘！`);
        await load();
        emit('updated');
      } catch (err) {
        props.showToast('❌ 打包上传云盘失败：' + err.message);
      } finally {
        busy.value = false;
      }
    }

    watch([() => props.vid, () => props.reloadKey], () => load(), { immediate: true });
    watch(() => props.initialPendingOnly, (v) => { pendingOnly.value = Boolean(v); });

    expose({
      collectUpdates,
      clearEdits,
      getNotifyFeishu: () => notifyFeishu.value,
      getDirtyCount: () => counts.value.dirtyCount,
      getPendingCount: () => counts.value.pending,
      reload: load
    });

    function trajKeyFor(m, r, q) {
      return `${props.vid}|${m}|${r}|${q}`;
    }

    const selectedTrajFullKey = computed(() =>
      selectedTrajKey.value ? `${props.vid}|${selectedTrajKey.value}` : ''
    );

    return {
      loading,
      notFound,
      loadError,
      data,
      subtab,
      pendingOnly,
      modelFilter,
      roundFilter,
      expandedTrajRow,
      selectedTrajKey,
      selectedTrajFullKey,
      trajCache,
      trajLoading,
      trajError,
      busy,
      notifyFeishu,
      summaryRows,
      counts,
      models,
      rounds,
      evidenceOptions,
      filteredRows,
      filteredTrajs,
      fmtSize,
      formatModelLabel,
      setVerdict,
      setEvidence,
      setReason,
      toggleInlineTraj,
      selectTrajTab,
      saveScores,
      packageOnly,
      submitToGdrive,
      trajKeyFor
    };
  },
  template: `
    <div>
      <div v-if="loading" class="info-box" style="color:var(--muted)">
        正在读取 pi 交付包（scores.xlsx 与轨迹记录）...
      </div>
      <div v-else-if="notFound" class="info-box" style="color:var(--muted)">
        该视频暂未生成本地 pi 交付包（<code>deliveries/*.zip</code>）。完成 pi 质检打包或通过顶部「📦 上传已审 pi 交付包」上传后，可在此直接审阅 Excel 评分表与轨迹，并人工确认上传 Google 云盘。
      </div>
      <div v-else-if="loadError" class="info-box" style="color:var(--red)">
        读取交付包失败：{{ loadError }}
      </div>
      <div v-else-if="data" class="deliv-panel">
        <div class="deliv-bar">
          <div>
            <div style="font-size:14px;font-weight:700;display:flex;flex-wrap:wrap;align-items:center;gap:8px">
              <span>📦 {{ data.meta?.zip_name }}</span>
              <span class="tag" :class="counts.pending > 0 ? 'red' : 'green'">
                {{ counts.pending > 0 ? '⚠️ 仍有 ' + counts.pending + ' 条待审核/不合规（禁止上传云盘）' : '✅ 全部 ' + counts.total + ' 条合规，可提交 Google 云盘' }}
              </span>
              <span
                v-if="data.compliance?.model_coverage"
                class="tag"
                :class="(data.compliance.model_coverage.meets_new_multi_model_rule || data.compliance.model_coverage.has_opus_two_rounds) ? 'green' : 'amber'"
                :title="data.compliance.model_coverage.meets_new_multi_model_rule
                  ? '已满足 Opus 5.5 + Gemini (Neon/Argon) 各 2 轮要求'
                  : (data.compliance.model_coverage.has_opus_two_rounds
                    ? '单 Opus 5.5 已含完整 2 轮轨迹，无需补跑 Gemini，直接修复交付表即可'
                    : (data.compliance.model_coverage.missing_requirements || []).join('；'))"
              >
                {{ data.compliance.model_coverage.meets_new_multi_model_rule
                  ? '🎯 多模型轨迹齐全（Opus 5.5 + ' + (data.compliance.model_coverage.gemini_models_with_two_rounds || []).join('/') + ' 各 2 轮）'
                  : (data.compliance.model_coverage.has_opus_two_rounds
                    ? '✅ 单 Opus 5.5（2 轮齐全，免跑 Gemini，直接修表）'
                    : 'ℹ️ 历史/单模型包（' + (data.compliance.model_coverage.missing_requirements || []).join('；') + '）') }}
              </span>
              <span
                v-if="data.audit"
                class="tag"
                :class="data.audit.scores_cache_ok ? 'green' : 'amber'"
                :title="data.audit.scores_cache_detail"
              >
                {{ data.audit.scores_cache_ok ? '📐 Excel 公式缓存就绪（过 audit）' : '⚠️ Excel 公式缓存待修复（保存/打包自动修）' }}
              </span>
              <span v-if="counts.dirtyCount > 0" class="tag blue">✏️ 未保存修改 {{ counts.dirtyCount }} 处</span>
            </div>
            <div style="font-size:12px;color:var(--muted);margin-top:4px">
              包大小 {{ fmtSize(data.meta?.zip_size) }} · 更新于 {{ data.meta?.zip_mtime }} · Excel：<code>{{ data.meta?.xlsx_member }}</code> · 轨迹：{{ data.trajectories?.count || 0 }} 条
              <template v-if="data.drive?.uploaded && data.drive?.file?.link">
                · <a :href="data.drive.file.link" target="_blank" rel="noopener">
                  {{ data.drive.match_kind === 'exact_name' ? '☁️ 云盘已有同名包' : '☁️ 云盘有异版包（' + (data.drive.file.name || '旧版') + '）' }}
                </a>
              </template>
              <template v-else> · 尚未上传云盘</template>
            </div>
            <div
              v-if="data.audit && data.audit.needs_packaging"
              style="font-size:12px;color:#b45309;margin-top:4px"
            >
              📦 打包上传时将自动规范化：
              <template v-if="!data.audit.is_standard_name && data.audit.standard_zip_name">
                重命名为 <code>{{ data.audit.standard_zip_name }}</code>
              </template>
              <template v-if="!data.audit.scores_cache_ok">
                {{ !data.audit.is_standard_name ? ' · ' : '' }}写入汇总公式 OOXML 缓存
              </template>
              <template v-if="(data.audit.extra_members || []).length">
                {{ (!data.audit.is_standard_name || !data.audit.scores_cache_ok) ? ' · ' : '' }}清理 {{ data.audit.extra_members.length }} 个多余文件
              </template>
            </div>
          </div>

          <div style="display:flex;flex-wrap:wrap;gap:8px;align-items:center">
            <label class="toggle-wrap" style="font-size:12px">
              <input type="checkbox" v-model="notifyFeishu">上传后发飞书通知
            </label>
            <button class="btn sm primary" :disabled="busy || counts.dirtyCount === 0" @click="saveScores">
              {{ counts.dirtyCount > 0 ? '💾 保存修改 (' + counts.dirtyCount + ')' : '💾 已同步' }}
            </button>
            <button
              v-if="data.audit && data.audit.needs_packaging"
              class="btn sm amber"
              :disabled="busy"
              title="按组内命名规范重命名、写入 scores.xlsx 公式缓存并清理非 SOP 多余文件（原包自动备份）"
              @click="packageOnly"
            >
              📦 仅规范打包
            </button>
            <button
              class="btn sm success"
              :disabled="busy || counts.pending > 0"
              :title="counts.pending > 0 ? '请先审改完所有待审核/不合规项后再打包上传' : '自动写入公式缓存、规范打包并直接上传到 Google 云盘'"
              @click="submitToGdrive"
            >
              {{ busy ? '⏳ 打包上传中...' : (counts.dirtyCount > 0 ? '☁️ 保存、打包并上传 Google 云盘' : '☁️ 打包并上传 Google 云盘') }}
            </button>
          </div>
        </div>

        <div class="deliv-subtabs">
          <button class="deliv-subtab" :class="{ active: subtab === 'excel' }" @click="subtab = 'excel'">
            📊 Excel 评分表（{{ counts.total }} 条{{ counts.pending > 0 ? ' · ⚠️' + counts.pending + '待审' : '' }}）
          </button>
          <button class="deliv-subtab" :class="{ active: subtab === 'trajectories' }" @click="subtab = 'trajectories'">
            🧭 轨迹浏览（{{ data.trajectories?.count || 0 }} 条）
          </button>
        </div>

        <!-- Excel Subtab -->
        <div v-if="subtab === 'excel'">
          <div style="margin-bottom:12px">
            <div style="font-size:12px;font-weight:700;color:#334155;margin-bottom:6px">📈 Sheet 1：逐轮汇总（随下方修改实时重算）</div>
            <div class="excel-wrap">
              <table class="excel-tbl">
                <thead>
                  <tr>
                    <th>模型</th><th>轮次</th><th>应评作答项</th><th>正确项数</th><th>已评分</th><th>待审核</th><th>逐题正确率</th><th>整轮全对</th><th>下一步</th>
                  </tr>
                </thead>
                <tbody>
                  <tr v-for="s in summaryRows" :key="s.model + '|' + s.round" :class="{ 'row-pending': s.pending > 0 }">
                    <td><strong>{{ formatModelLabel(s.model) }}</strong> <span style="color:var(--muted)">({{ s.model }})</span></td>
                    <td>{{ s.round }}</td>
                    <td>{{ s.expected }}</td>
                    <td>{{ s.correct }}</td>
                    <td>{{ s.scored }}</td>
                    <td><span class="tag" :class="s.pending > 0 ? 'red' : 'green'">{{ s.pending }}</span></td>
                    <td>{{ s.acc }}</td>
                    <td>
                      <span class="tag" :class="s.allCorrect === '否' ? 'green' : (s.allCorrect === '是' ? 'red' : 'amber')">
                        {{ s.allCorrect === '否' ? '否（达标）' : (s.allCorrect === '是' ? '是（全对）' : s.allCorrect) }}
                      </span>
                    </td>
                    <td>{{ s.nextStep }}</td>
                  </tr>
                </tbody>
              </table>
            </div>
          </div>

          <div style="display:flex;flex-wrap:wrap;gap:8px;align-items:center;justify-content:space-between;margin-bottom:8px">
            <div style="display:flex;flex-wrap:wrap;gap:6px;align-items:center">
              <span style="font-size:12px;font-weight:700;color:#334155">📋 Sheet 2：逐题结果（人工逐条核验）</span>
              <button class="btn sm" :class="{ primary: !pendingOnly }" @click="pendingOnly = false">全部 ({{ counts.total }})</button>
              <button class="btn sm" :class="pendingOnly ? 'danger' : (counts.pending > 0 ? 'amber' : '')" @click="pendingOnly = true">
                ⚠️ 仅看待审核 ({{ counts.pending }})
              </button>
            </div>
            <div style="display:flex;gap:6px;flex-wrap:wrap">
              <select class="ev-select" v-model="modelFilter">
                <option value="all">全部模型</option>
                <option v-for="m in models" :key="m" :value="m">{{ m }}</option>
              </select>
              <select class="ev-select" v-model="roundFilter">
                <option value="all">全部轮次</option>
                <option v-for="r in rounds" :key="r" :value="r">{{ r }}</option>
              </select>
            </div>
          </div>

          <div class="excel-wrap" style="max-height:520px;overflow:auto">
            <table class="excel-tbl">
              <thead>
                <tr>
                  <th>模型 / 轮次</th><th>题号</th><th>人工判定</th><th>得分</th><th>证据评价</th><th>判分理由（可直接修改）</th><th>轨迹对照</th>
                </tr>
              </thead>
              <tbody>
                <tr v-if="!filteredRows.length">
                  <td colspan="7" style="text-align:center;padding:24px;color:var(--muted)">
                    {{ pendingOnly ? '🎉 没有待审核或不合规项！' : '当前筛选下无记录' }}
                  </td>
                </tr>
                <template v-for="r in filteredRows" :key="r.row_index">
                  <tr :class="{ 'row-pending': r._eval.isPending, 'row-dirty': r._dirty }">
                    <td style="white-space:nowrap">
                      <div><strong>{{ formatModelLabel(r.model) }}</strong></div>
                      <div style="color:var(--muted);font-size:11px">{{ r.round }} · 行{{ r.row_index }}</div>
                    </td>
                    <td style="white-space:nowrap">
                      <strong>{{ r.question_id }}</strong>
                      <div v-if="r._eval.isPending" style="margin-top:4px">
                        <div v-for="(iss, ii) in r._eval.issues" :key="ii" class="tag red" style="margin-top:2px;white-space:normal">{{ iss }}</div>
                      </div>
                    </td>
                    <td style="white-space:nowrap">
                      <div class="vbtn-group">
                        <button class="vbtn" :class="{ 'ok-active': r.verdict === '正确' }" @click="setVerdict(r, '正确')">✅ 正确</button>
                        <button class="vbtn" :class="{ 'bad-active': r.verdict === '错误' }" @click="setVerdict(r, '错误')">❌ 错误</button>
                      </div>
                      <div v-if="r.verdict !== '正确' && r.verdict !== '错误'" style="margin-top:4px;font-size:11px;color:var(--red)">
                        当前：{{ r.verdict || '(空)' }}
                      </div>
                    </td>
                    <td style="font-weight:700;text-align:center">{{ r.score === 1 || r.score === 0 ? r.score : '-' }}</td>
                    <td>
                      <select class="ev-select" :value="r.evidence || ''" @change="setEvidence(r, $event.target.value)">
                        <option value="">(未选)</option>
                        <option v-for="opt in Array.from(new Set([...evidenceOptions, ...(r.evidence ? [r.evidence] : [])]))" :key="opt" :value="opt">{{ opt }}</option>
                      </select>
                    </td>
                    <td>
                      <textarea
                        class="reason-input"
                        :class="{ 'has-issue': r._reasonHasIssue }"
                        :value="r.reason || ''"
                        @input="setReason(r, $event.target.value)"
                      ></textarea>
                    </td>
                    <td style="white-space:nowrap">
                      <button
                        v-if="r.has_trajectory"
                        class="btn sm"
                        :class="{ primary: expandedTrajRow === r.row_index }"
                        @click="toggleInlineTraj(r)"
                      >
                        {{ expandedTrajRow === r.row_index ? '收起轨迹' : '🔍 看轨迹' }}
                      </button>
                      <span v-else style="color:var(--muted)">无轨迹</span>
                    </td>
                  </tr>
                  <tr v-if="expandedTrajRow === r.row_index">
                    <td colspan="7" style="padding:0">
                      <div class="traj-inline">
                        <div v-if="trajLoading[trajKeyFor(r.model, r.round, r.question_id)]" style="color:var(--muted);font-size:12px">
                          正在加载 {{ r.model }} / {{ r.round }} / {{ r.question_id }} 的轨迹...
                        </div>
                        <div v-else-if="trajError[trajKeyFor(r.model, r.round, r.question_id)]" style="color:var(--red);font-size:12px">
                          轨迹加载失败：{{ trajError[trajKeyFor(r.model, r.round, r.question_id)] }}
                        </div>
                        <TrajectoryDetailCard
                          v-else-if="trajCache[trajKeyFor(r.model, r.round, r.question_id)]"
                          :detail="trajCache[trajKeyFor(r.model, r.round, r.question_id)]"
                        />
                      </div>
                    </td>
                  </tr>
                </template>
              </tbody>
            </table>
          </div>
        </div>

        <!-- Trajectories Subtab -->
        <div v-else>
          <div style="display:flex;gap:8px;flex-wrap:wrap;margin-bottom:10px;align-items:center">
            <select class="ev-select" v-model="modelFilter">
              <option value="all">全部模型</option>
              <option v-for="m in models" :key="m" :value="m">{{ m }}</option>
            </select>
            <select class="ev-select" v-model="roundFilter">
              <option value="all">全部轮次</option>
              <option v-for="r in rounds" :key="r" :value="r">{{ r }}</option>
            </select>
            <span style="font-size:12px;color:var(--muted)">共 {{ filteredTrajs.length }} 条成对轨迹（Request + Response）</span>
          </div>
          <div class="traj-chips">
            <button
              v-for="t in filteredTrajs"
              :key="t.model + '|' + t.round + '|' + t.question_id"
              class="traj-chip"
              :class="{ active: selectedTrajKey === (t.model + '|' + t.round + '|' + t.question_id) }"
              @click="selectTrajTab(t)"
            >
              {{ formatModelLabel(t.model) }} · {{ t.round }} · {{ t.question_id }}
            </button>
            <span v-if="!filteredTrajs.length" style="color:var(--muted)">暂无轨迹</span>
          </div>
          <div style="border:1px solid var(--border);border-radius:12px;padding:14px;background:#f8fafc">
            <div v-if="trajLoading[selectedTrajFullKey]" class="empty-state" style="padding:20px">正在加载完整轨迹...</div>
            <div v-else-if="trajError[selectedTrajFullKey]" class="info-box" style="color:var(--red)">加载轨迹失败：{{ trajError[selectedTrajFullKey] }}</div>
            <TrajectoryDetailCard v-else-if="trajCache[selectedTrajFullKey]" :detail="trajCache[selectedTrajFullKey]" />
            <div v-else style="color:var(--muted);font-size:12px">点击上方任意题号即可查看完整 Request / Response 轨迹。</div>
          </div>
        </div>
      </div>
    </div>
  `
};
