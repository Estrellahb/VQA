export const STATUS_ZH = {
  correct: { label: '✅ 通过', cls: 'green' },
  incomplete: { label: '🟠 信息遗漏，需补全', cls: 'amber' },
  incorrect: { label: '🔴 答案有误，需修正', cls: 'red' },
  invalid_evidence: { label: '🟠 证据区间不充分', cls: 'amber' },
  invalid_question: { label: '🔴 题干存在问题', cls: 'red' },
  ambiguous: { label: '🟠 存在歧义，需明确', cls: 'amber' },
  unverified: { label: '🟠 材料不足以核实', cls: 'amber' },
  missing: { label: '🔴 缺少有效答案', cls: 'red' },
  pending: { label: '⏳ 核验中 / 待审', cls: 'blue' }
};

export const FORBIDDEN_PENDING_TERMS = [
  '待审核', '待复核', '待评分', '待评完', '待确认', '待评价', '人工复核', '未完成'
];

export const VALID_EVIDENCE_OPTIONS = ['充分', '部分支持', '不支持', '未提供'];

export const STAGE_NAMES = [
  '① 收件入库',
  '② 多模型测难度',
  '③ Gemini 质检（pi）',
  '④ 修复与装包',
  '⑤ 云盘交付'
];

export function fmtSize(bytes) {
  if (bytes === null || bytes === undefined || bytes === '') return '-';
  const b = Number(bytes);
  if (!b) return '0 B';
  if (b < 1024) return b + ' B';
  if (b < 1024 * 1024) return (b / 1024).toFixed(1) + ' KB';
  if (b < 1024 * 1024 * 1024) return (b / 1024 / 1024).toFixed(1) + ' MB';
  return (b / 1024 / 1024 / 1024).toFixed(2) + ' GB';
}

export function fmtSec(sec) {
  if (sec === null || sec === undefined || sec === '') return '';
  const s = Number(sec);
  if (Number.isNaN(s)) return '';
  const m = Math.floor(s / 60);
  const r = (s - m * 60).toFixed(1).replace(/\.0$/, '');
  return m > 0 ? `${m}分${r}秒` : `${r}秒`;
}

export function formatModelLabel(m) {
  if (!m) return '';
  if (/^claude-opus-5[-.]5$/i.test(m)) return 'OPUS 5.5';
  return String(m).replace(/^claude-/i, '').replace(/^gemini-4-/i, '').toUpperCase();
}

export function findForbiddenTerm(str) {
  if (!str) return null;
  const s = String(str);
  for (const kw of FORBIDDEN_PENDING_TERMS) {
    if (s.includes(kw)) return kw;
  }
  return null;
}

export function evalExcelRow(row) {
  const issues = [];
  const verdict = String(row.verdict || '').trim();
  const score = row.score;
  if (verdict !== '正确' && verdict !== '错误') {
    issues.push(`判定不合规：${verdict || '(空)'}`);
  }
  if (score !== 0 && score !== 1) {
    issues.push(`得分无效：${score ?? '(空)'}`);
  } else if ((verdict === '正确' && score !== 1) || (verdict === '错误' && score !== 0)) {
    issues.push('判定与得分不一致');
  }
  let evidenceHasForbidden = false;
  for (const [label, val] of [['判定', verdict], ['证据评价', row.evidence], ['判分理由', row.reason]]) {
    const hit = findForbiddenTerm(val);
    if (hit) {
      if (label === '证据评价') evidenceHasForbidden = true;
      issues.push(`${label}含「${hit}」`);
    }
  }
  const evText = String(row.evidence || '').trim();
  if (!evidenceHasForbidden && !VALID_EVIDENCE_OPTIONS.includes(evText)) {
    issues.push(`证据评价不合规：${evText || '(空)'}`);
  }
  return { isPending: issues.length > 0, issues };
}

export function computeExcelSummary(rows) {
  const groups = new Map();
  const byModelRounds = new Map();
  for (const r of rows) {
    const key = `${r.model}||${r.round}`;
    if (!groups.has(key)) groups.set(key, { model: r.model, round: r.round, items: [] });
    groups.get(key).items.push(r);
    if (!byModelRounds.has(r.model)) byModelRounds.set(r.model, []);
    if (!byModelRounds.get(r.model).includes(r.round)) byModelRounds.get(r.model).push(r.round);
  }
  const out = [];
  for (const g of groups.values()) {
    const expected = g.items.length;
    let scored = 0;
    let correct = 0;
    let pending = 0;
    for (const it of g.items) {
      const ev = evalExcelRow(it);
      if (ev.isPending) pending++;
      if ((it.verdict === '正确' || it.verdict === '错误') && (it.score === 0 || it.score === 1)) {
        scored++;
        if (it.verdict === '正确' && it.score === 1) correct++;
      }
    }
    const acc = scored > 0 ? (correct / scored * 100).toFixed(1) + '%' : '-';
    const allCorrect = (pending > 0 || scored !== expected) ? '待评完' : (correct === expected ? '是' : '否');
    const rnds = byModelRounds.get(g.model) || [];
    let nextStep = '补齐审核';
    if (pending === 0 && scored === expected) {
      if (correct === expected) nextStep = '未达难度要求（全对）';
      else nextStep = (rnds.length >= 2 && g.round === rnds[rnds.length - 1]) ? '可提前停止' : '继续下一轮';
    }
    out.push({ model: g.model, round: g.round, expected, correct, scored, pending, acc, allCorrect, nextStep });
  }
  return out;
}

export async function copyToClipboard(txt, showToast) {
  try {
    await navigator.clipboard.writeText(txt);
    showToast('已复制到剪贴板');
  } catch {
    showToast('复制失败，请手动选中复制');
  }
}
