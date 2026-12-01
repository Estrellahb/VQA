import { computed, nextTick, ref, watch } from '../vendor/vue.esm-browser.prod.js';

const EvidenceEditor = {
  name: 'EvidenceEditor',
  props: {
    list: { type: Array, default: () => [] }
  },
  emits: ['add', 'remove', 'dirty'],
  setup(props, { emit }) {
    function textKeyOf(ev) {
      if ('evidence_text' in ev) return 'evidence_text';
      if ('description' in ev) return 'description';
      if ('observation' in ev) return 'observation';
      return 'description';
    }
    function setNum(ev, field, raw) {
      ev[field] = raw === '' ? null : Number(raw);
      emit('dirty');
    }
    function setText(ev, raw) {
      ev[textKeyOf(ev)] = raw;
      emit('dirty');
    }
    return { textKeyOf, setNum, setText, emit };
  },
  template: `
    <div class="qedit-field" style="margin-bottom:4px">
      <div style="display:flex;align-items:center;justify-content:space-between;margin-bottom:4px">
        <label style="margin:0">证据区间（start_sec / end_sec / 说明）</label>
        <button class="btn sm" @click="emit('add')">＋ 添加证据</button>
      </div>
      <div v-if="!list || !list.length" style="font-size:12px;color:var(--muted)">暂无证据条目</div>
      <div v-for="(ev, idx) in list" :key="idx" class="ev-edit-row">
        <input class="qedit-input" type="number" step="0.1" placeholder="开始秒" title="start_sec"
          :value="ev.start_sec ?? ''" @input="setNum(ev, 'start_sec', $event.target.value)">
        <input class="qedit-input" type="number" step="0.1" placeholder="结束秒" title="end_sec"
          :value="ev.end_sec ?? ''" @input="setNum(ev, 'end_sec', $event.target.value)">
        <input class="qedit-input" type="text" :placeholder="'证据描述 (' + textKeyOf(ev) + ')'"
          :value="ev[textKeyOf(ev)] ?? ''" @input="setText(ev, $event.target.value)">
        <button class="btn sm" title="删除证据" @click="emit('remove', idx)">🗑️</button>
      </div>
    </div>
  `
};

export const QuestionSidebar = {
  name: 'QuestionSidebar',
  components: { EvidenceEditor },
  props: {
    open: { type: Boolean, default: false },
    vid: { type: String, default: '' },
    inboxFilename: { type: String, default: '' },
    focusQid: { type: String, default: '' },
    excelCompliance: { type: Object, default: () => ({ hasDelivery: false, pending: 0, notifyFeishu: true }) },
    getExcelUpdates: { type: Function, default: () => [] },
    showToast: { type: Function, required: true }
  },
  emits: ['close', 'saved', 'uploaded-gdrive', 'dirty-change'],
  setup(props, { emit }) {
    const loading = ref(false);
    const loadError = ref('');
    const sourceLabel = ref('');
    const hasDeliveryZip = ref(false);
    const card = ref(null);
    const rawJson = ref('');
    const mode = ref('form'); // 'form' | 'json'
    const dirty = ref(false);
    const busy = ref(false);
    const note = ref('');

    watch(dirty, (v) => emit('dirty-change', v), { immediate: true });

    function markDirty() {
      dirty.value = true;
    }

    async function load() {
      if (!props.open || !props.vid) return;
      loading.value = true;
      loadError.value = '';
      dirty.value = false;
      mode.value = 'form';
      note.value = '';
      const qs = props.inboxFilename ? `?inbox_filename=${encodeURIComponent(props.inboxFilename)}` : '';
      try {
        const res = await fetch(`/api/video/${encodeURIComponent(props.vid)}/questions${qs}`, { cache: 'no-store' });
        const data = await res.json();
        if (!res.ok) throw new Error(data.error || ('HTTP ' + res.status));
        sourceLabel.value = data.source_label || '';
        hasDeliveryZip.value = Boolean(data.has_delivery_zip);
        card.value = JSON.parse(JSON.stringify(data.card || {}));
        rawJson.value = JSON.stringify(card.value, null, 2);
        if (props.focusQid) {
          await nextTick();
          const el = document.getElementById(`qedit_card_${props.focusQid}`);
          if (el) el.scrollIntoView({ behavior: 'smooth', block: 'center' });
        }
      } catch (err) {
        loadError.value = err.message;
        card.value = null;
      } finally {
        loading.value = false;
      }
    }

    watch([() => props.open, () => props.vid], ([isOpen]) => {
      if (isOpen) load();
    });

    watch(() => props.focusQid, async (qid) => {
      if (props.open && qid && !loading.value) {
        await nextTick();
        const el = document.getElementById(`qedit_card_${qid}`);
        if (el) el.scrollIntoView({ behavior: 'smooth', block: 'center' });
      }
    });

    function requestClose(force = false) {
      if (!force && dirty.value) {
        if (!confirm('侧边栏中还有未保存的文本/内容修改，确认关闭吗？')) return;
      }
      dirty.value = false;
      emit('close');
    }

    function switchMode(next) {
      if (mode.value === next) return;
      if (next === 'json') {
        rawJson.value = JSON.stringify(card.value || {}, null, 2);
      } else {
        try {
          const parsed = JSON.parse(rawJson.value || '{}');
          if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
            throw new Error('根节点必须是 JSON 对象');
          }
          card.value = parsed;
        } catch (e) {
          props.showToast('❌ JSON 语法有误，无法切换回表单：' + e.message);
          return;
        }
      }
      mode.value = next;
    }

    function getValidatedCard() {
      if (mode.value === 'json') {
        try {
          const parsed = JSON.parse(rawJson.value || '{}');
          if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) {
            throw new Error('JSON 根节点必须是对象');
          }
          card.value = parsed;
          return parsed;
        } catch (e) {
          props.showToast('❌ JSON 语法错误：' + e.message);
          return null;
        }
      }
      return card.value;
    }

    function addEvidence(targetObj) {
      if (!Array.isArray(targetObj.evidence)) targetObj.evidence = [];
      targetObj.evidence.push({ start_sec: 0, end_sec: 0, description: '' });
      dirty.value = true;
    }

    function removeEvidence(targetObj, idx) {
      if (Array.isArray(targetObj.evidence)) {
        targetObj.evidence.splice(idx, 1);
        dirty.value = true;
      }
    }

    function setNumField(obj, field, raw) {
      obj[field] = raw === '' ? null : Number(raw);
      dirty.value = true;
    }

    async function saveEdits(recheckPi = false) {
      if (busy.value) return;
      const payloadCard = getValidatedCard();
      if (!payloadCard) return;
      if (recheckPi) {
        const ok = confirm(
          `确认保存修改后的题卡，并立即触发 pi 1.6.12（prepare + language-input），使视频 #${props.vid} 重新回到 pi 质检状态？`
        );
        if (!ok) return;
      }
      busy.value = true;
      try {
        const res = await fetch(`/api/video/${encodeURIComponent(props.vid)}/questions`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            card: payloadCard,
            recheck_pi: Boolean(recheckPi),
            note: note.value || '',
            inbox_filename: props.inboxFilename || null
          })
        });
        const data = await res.json();
        if (!res.ok) throw new Error(data.error || ('HTTP ' + res.status));
        card.value = data.card || payloadCard;
        rawJson.value = JSON.stringify(card.value, null, 2);
        dirty.value = false;
        props.showToast(
          recheckPi
            ? `✅ 已保存并触发 pi 1.6.12，#${props.vid} 已回到 pi 质检状态`
            : `✅ 已保存 #${props.vid} 的题卡修改`
        );
        emit('saved', { recheckPi });
      } catch (err) {
        props.showToast('❌ 保存失败：' + err.message);
      } finally {
        busy.value = false;
      }
    }

    const pendingExcel = computed(() => props.excelCompliance?.pending || 0);

    async function uploadToDrive() {
      if (busy.value) return;
      if (!hasDeliveryZip.value) {
        props.showToast('❌ 当前视频尚未生成本地交付包，无法直接上传云盘');
        return;
      }
      if (pendingExcel.value > 0) {
        props.showToast(`❌ 评分表尚有 ${pendingExcel.value} 条待审核项，请先在主详情区审核完成`);
        return;
      }
      const msg = dirty.value
        ? `检测到未保存的题卡修改，将先保存修改到交付包，再上传 #${props.vid} 至 Google 云盘（gdrive:VQA交付），确认继续？`
        : `确认视频 #${props.vid} 内容无问题，立即上传至 Google 云盘（gdrive:VQA交付）？`;
      if (!confirm(msg)) return;

      busy.value = true;
      try {
        if (dirty.value) {
          const payloadCard = getValidatedCard();
          if (!payloadCard) { busy.value = false; return; }
          const sres = await fetch(`/api/video/${encodeURIComponent(props.vid)}/questions`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ card: payloadCard, recheck_pi: false, note: note.value || '' })
          });
          const sdata = await sres.json();
          if (!sres.ok) throw new Error(sdata.error || '保存题卡失败');
          dirty.value = false;
        }
        const updates = props.getExcelUpdates ? props.getExcelUpdates() : [];
        const ures = await fetch(`/api/delivery/${encodeURIComponent(props.vid)}/upload-gdrive`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            updates,
            notify_feishu: props.excelCompliance?.notifyFeishu !== false,
            auto_package: true,
            standardize_name: true,
            clean_extra_members: true,
            note: note.value || `侧边栏复核无误后打包上传 | #${props.vid}`
          })
        });
        const udata = await ures.json();
        if (!ures.ok) throw new Error(udata.error || ('HTTP ' + ures.status));
        props.showToast(`✅ #${props.vid} 已成功上传至 Google 云盘！`);
        dirty.value = false;
        emit('uploaded-gdrive');
        emit('close');
      } catch (err) {
        props.showToast('❌ 上传云盘失败：' + err.message);
      } finally {
        busy.value = false;
      }
    }

    function dialogueTurns(dlg) {
      return Array.isArray(dlg) ? dlg : (dlg?.turns || []);
    }

    function questionInstances(q) {
      return q.instances || q.time_points || [];
    }

    function isHighlighted(qid) {
      if (!props.focusQid) return false;
      return props.focusQid === qid || String(props.focusQid).startsWith(qid + '_');
    }

    return {
      loading,
      loadError,
      sourceLabel,
      hasDeliveryZip,
      card,
      rawJson,
      mode,
      dirty,
      busy,
      note,
      pendingExcel,
      markDirty,
      requestClose,
      switchMode,
      addEvidence,
      removeEvidence,
      setNumField,
      saveEdits,
      uploadToDrive,
      dialogueTurns,
      questionInstances,
      isHighlighted
    };
  },
  template: `
    <div v-if="open" class="qedit-backdrop" @click.self="requestClose()">
      <div class="qedit-sidebar">
        <div class="qedit-head">
          <div style="min-width:0;flex:1">
            <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
              <span class="vid-badge" style="height:28px;font-size:12px">#{{ vid }}</span>
              <strong style="font-size:16px">内容编辑侧边栏</strong>
              <span v-if="dirty" class="tag blue">✏️ 未保存</span>
            </div>
            <div style="font-size:12px;color:var(--muted);margin-top:4px;word-break:break-all">
              来源：{{ sourceLabel || '读取中...' }}
            </div>
          </div>
          <div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center">
            <button class="btn sm" :class="{ primary: mode === 'form' }" @click="switchMode('form')">📝 表单编辑</button>
            <button class="btn sm" :class="{ primary: mode === 'json' }" @click="switchMode('json')">{} 原始 JSON</button>
            <button class="btn sm" @click="requestClose()">关闭</button>
          </div>
        </div>

        <div class="qedit-body">
          <div v-if="loading" class="empty-state">正在读取 questions.json...</div>
          <div v-else-if="loadError" class="info-box" style="color:var(--red)">
            无法加载可编辑的 questions.json：{{ loadError }}
          </div>
          <template v-else-if="card">
            <div v-if="mode === 'json'" class="qedit-card">
              <div style="font-size:12px;color:var(--muted);margin-bottom:8px">
                直接编辑完整 <code>questions.json</code>，保存时自动校验 JSON 格式并备份原文件。
              </div>
              <textarea class="qedit-json" v-model="rawJson" @input="markDirty"></textarea>
            </div>

            <template v-else>
              <!-- Video metadata -->
              <div class="qedit-card">
                <div style="font-size:14px;font-weight:700;margin-bottom:10px">🎬 视频基本信息</div>
                <div class="qedit-field">
                  <label>视频标题（video_title）</label>
                  <input class="qedit-input" v-model="card.video_title" @input="markDirty">
                </div>
                <div class="qedit-grid">
                  <div class="qedit-field" style="margin-bottom:0">
                    <label>视频大类（video_category）</label>
                    <input class="qedit-input" v-model="card.video_category" @input="markDirty">
                  </div>
                  <div class="qedit-field" style="margin-bottom:0">
                    <label>视频子类（video_subcategory）</label>
                    <input class="qedit-input" v-model="card.video_subcategory" @input="markDirty">
                  </div>
                </div>
              </div>

              <!-- Standalone / Multi-timepoint Questions -->
              <template v-if="Array.isArray(card.questions) && card.questions.length">
                <div style="font-size:13px;font-weight:700;color:#334155;margin:12px 0 8px">
                  📝 独立题目 / 多时点题目（{{ card.questions.length }} 题）
                </div>
                <div
                  v-for="(q, qi) in card.questions"
                  :key="q.question_id || qi"
                  :id="'qedit_card_' + (q.question_id || ('Q' + (qi + 1)))"
                  class="qedit-card"
                  :class="{ highlight: isHighlighted(q.question_id || ('Q' + (qi + 1))) }"
                >
                  <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:10px;flex-wrap:wrap">
                    <div>
                      <strong style="font-size:14px">{{ q.question_id || ('Q' + (qi + 1)) }}</strong>
                      <span v-if="q.question_subcategory" class="tag" style="margin-left:6px">{{ q.question_subcategory }}</span>
                    </div>
                    <div v-if="('query_time_sec' in q) && !questionInstances(q).length" style="display:flex;align-items:center;gap:6px;font-size:12px">
                      <span>截止秒：</span>
                      <input class="qedit-input" style="width:92px;padding:4px 8px" type="number" step="0.1"
                        :value="q.query_time_sec ?? ''" @input="setNumField(q, 'query_time_sec', $event.target.value)">
                    </div>
                  </div>

                  <div class="qedit-field">
                    <label>题干（question_text）</label>
                    <textarea class="qedit-textarea" style="min-height:56px" v-model="q.question_text" @input="markDirty"></textarea>
                  </div>
                  <div v-if="'question_text_zh' in q" class="qedit-field">
                    <label>中文题干（question_text_zh）</label>
                    <textarea class="qedit-textarea" style="min-height:48px" v-model="q.question_text_zh" @input="markDirty"></textarea>
                  </div>

                  <template v-if="!questionInstances(q).length">
                    <div class="qedit-field">
                      <label>参考答案（answer_text）</label>
                      <textarea class="qedit-textarea" v-model="q.answer_text" @input="markDirty"></textarea>
                    </div>
                    <div v-if="'answer_text_zh' in q" class="qedit-field">
                      <label>中文答案（answer_text_zh）</label>
                      <textarea class="qedit-textarea" style="min-height:48px" v-model="q.answer_text_zh" @input="markDirty"></textarea>
                    </div>
                    <EvidenceEditor
                      :list="q.evidence || []"
                      @dirty="markDirty"
                      @add="addEvidence(q)"
                      @remove="removeEvidence(q, $event)"
                    />
                  </template>

                  <template v-else>
                    <div
                      v-for="(inst, ii) in questionInstances(q)"
                      :key="inst.instance_id || ii"
                      style="margin-top:10px;padding:10px;border-radius:10px;background:#f8fafc;border:1px solid var(--border)"
                    >
                      <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:8px">
                        <strong style="font-size:12px">时点实例 {{ inst.instance_id || ((q.question_id || 'Q') + '_I' + String(ii + 1).padStart(2, '0')) }}</strong>
                        <div style="display:flex;align-items:center;gap:6px;font-size:12px">
                          <span>截止秒：</span>
                          <input class="qedit-input" style="width:92px;padding:4px 8px" type="number" step="0.1"
                            :value="inst.query_time_sec ?? ''" @input="setNumField(inst, 'query_time_sec', $event.target.value)">
                        </div>
                      </div>
                      <div v-if="'question_text' in inst" class="qedit-field">
                        <label>实例题干（question_text）</label>
                        <textarea class="qedit-textarea" style="min-height:52px" v-model="inst.question_text" @input="markDirty"></textarea>
                      </div>
                      <div class="qedit-field">
                        <label>参考答案（answer_text）</label>
                        <textarea class="qedit-textarea" v-model="inst.answer_text" @input="markDirty"></textarea>
                      </div>
                      <div v-if="'answer_text_zh' in inst" class="qedit-field">
                        <label>中文答案（answer_text_zh）</label>
                        <textarea class="qedit-textarea" style="min-height:52px" v-model="inst.answer_text_zh" @input="markDirty"></textarea>
                      </div>
                      <EvidenceEditor
                        :list="inst.evidence || []"
                        @dirty="markDirty"
                        @add="addEvidence(inst)"
                        @remove="removeEvidence(inst, $event)"
                      />
                    </div>
                  </template>
                </div>
              </template>

              <!-- Dialogues -->
              <template v-if="Array.isArray(card.dialogues) && card.dialogues.length">
                <div style="font-size:13px;font-weight:700;color:#334155;margin:12px 0 8px">
                  💬 多轮对话题目（{{ card.dialogues.length }} 组对话）
                </div>
                <template v-for="(dlg, di) in card.dialogues" :key="di">
                  <div
                    v-for="(turn, ti) in dialogueTurns(dlg)"
                    :key="turn.question_id || turn.turn_id || (di + '_' + ti)"
                    :id="'qedit_card_' + (turn.question_id || turn.turn_id || ('D' + (di + 1) + '_T' + (ti + 1)))"
                    class="qedit-card"
                    :class="{ highlight: isHighlighted(turn.question_id || turn.turn_id || '') }"
                  >
                    <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;margin-bottom:8px;flex-wrap:wrap">
                      <div>
                        <strong>{{ turn.question_id || turn.turn_id || ('D' + (di + 1) + '_T' + (ti + 1)) }}</strong>
                        <span class="tag blue" style="margin-left:6px">对话 {{ di + 1 }} · 第 {{ ti + 1 }} 轮</span>
                      </div>
                      <div style="display:flex;align-items:center;gap:6px;font-size:12px">
                        <span>截止秒：</span>
                        <input class="qedit-input" style="width:92px;padding:4px 8px" type="number" step="0.1"
                          :value="turn.query_time_sec ?? ''" @input="setNumField(turn, 'query_time_sec', $event.target.value)">
                      </div>
                    </div>
                    <div class="qedit-field">
                      <label>题干（question_text）</label>
                      <textarea class="qedit-textarea" style="min-height:54px" v-model="turn.question_text" @input="markDirty"></textarea>
                    </div>
                    <div class="qedit-field">
                      <label>参考答案（answer_text）</label>
                      <textarea class="qedit-textarea" v-model="turn.answer_text" @input="markDirty"></textarea>
                    </div>
                    <EvidenceEditor
                      :list="turn.evidence || []"
                      @dirty="markDirty"
                      @add="addEvidence(turn)"
                      @remove="removeEvidence(turn, $event)"
                    />
                  </div>
                </template>
              </template>
            </template>
          </template>
        </div>

        <div class="qedit-footer">
          <input class="qedit-input" style="font-size:12px;padding:7px 10px"
            placeholder="修改备注（可选，点击回到 pi 质检或上传云盘时会附带记录）"
            v-model="note">
          <div class="qedit-footer-actions">
            <div style="display:flex;gap:8px;flex-wrap:wrap">
              <button class="btn sm" :disabled="busy || !card" @click="saveEdits(false)">💾 仅保存修改</button>
              <button class="btn sm amber" :disabled="busy || !card" @click="saveEdits(true)">
                {{ busy ? '⏳ 处理中...' : '🔁 保存并回到 pi 质检' }}
              </button>
            </div>
            <button
              class="btn sm success"
              :disabled="busy || !hasDeliveryZip || pendingExcel > 0"
              :title="!hasDeliveryZip ? '当前视频尚未生成本地 pi 交付包，需先完成 pi 质检装包或上传已审交付包' : (pendingExcel > 0 ? '交付包评分表尚有 ' + pendingExcel + ' 条待审核项，请先在主详情区审改' : '确认内容无问题，立即上传至 Google 云盘')"
              @click="uploadToDrive"
            >
              {{ busy ? '⏳ 处理中...' : '☁️ 没问题，上传云盘' }}
            </button>
          </div>
        </div>
      </div>
    </div>
  `
};
