import { reactive } from './vendor/vue.esm-browser.prod.js';
import { fmtSize } from './utils.js';

export const FAST_CHUNK_BYTES = 4 * 1024 * 1024; // 4 MiB (stable over cross-border/proxy links)
export const FAST_CONCURRENCY = 4;
export const FAST_MAX_RETRIES = 5;
export const CHUNK_TIMEOUT_MS = 180000; // 180s per chunk
const STORAGE_KEY = 'vqa_resumable_uploads_v1';

export const CHANNELS = {
  inbox: {
    id: 'inbox',
    title: '📤 上传返修 ZIP 到收件箱',
    accept: '.zip',
    zipOnly: true,
    initUrl: '/api/upload/init',
    statusPrefix: '/api/upload/status/',
    chunkPrefix: '/api/upload/chunk/',
    completePrefix: '/api/upload/complete/',
    cancelPrefix: '/api/upload/cancel/',
    completeText: '正在校验 ZIP 完整性...'
  },
  pi_delivery: {
    id: 'pi_delivery',
    title: '📦 上传已完成 pi 审核的交付包',
    accept: '.zip',
    zipOnly: true,
    initUrl: '/api/delivery/upload/init',
    statusPrefix: '/api/delivery/upload/status/',
    chunkPrefix: '/api/delivery/upload/chunk/',
    completePrefix: '/api/delivery/upload/complete/',
    cancelPrefix: '/api/delivery/upload/cancel/',
    completeText: '正在严格校验交付包结构（内包/题卡/评分表/轨迹）...'
  },
  general: {
    id: 'general',
    title: '📁 上传普通文件（独立目录）',
    accept: '',
    zipOnly: false,
    initUrl: '/api/files/upload/init',
    statusPrefix: '/api/files/upload/status/',
    chunkPrefix: '/api/files/upload/chunk/',
    completePrefix: '/api/files/upload/complete/',
    cancelPrefix: '/api/files/upload/cancel/',
    completeText: '正在完成落盘...'
  }
};

function readSavedStore() {
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    const parsed = raw ? JSON.parse(raw) : {};
    return (parsed && typeof parsed === 'object') ? parsed : {};
  } catch {
    return {};
  }
}

function writeSavedStore(obj) {
  try {
    localStorage.setItem(STORAGE_KEY, JSON.stringify(obj));
  } catch {
    // Ignore storage quota errors
  }
}

export function fileFingerprint(channelId, file) {
  return `${channelId}|${file.name}|${file.size}|${file.lastModified || 0}`;
}

export function getSavedSessionsForChannel(channelId) {
  const all = readSavedStore();
  const now = Date.now();
  const out = [];
  let changed = false;
  for (const [fp, rec] of Object.entries(all)) {
    if (!rec || !rec.uploadId || (now - (rec.savedAt || 0) > 48 * 3600 * 1000)) {
      delete all[fp];
      changed = true;
      continue;
    }
    if (rec.channel === channelId) {
      out.push({ fp, ...rec });
    }
  }
  if (changed) writeSavedStore(all);
  out.sort((a, b) => (b.savedAt || 0) - (a.savedAt || 0));
  return out;
}

export function saveSessionRecord(fp, rec) {
  const all = readSavedStore();
  all[fp] = { ...rec, savedAt: Date.now() };
  writeSavedStore(all);
}

export function removeSessionRecord(fp) {
  const all = readSavedStore();
  if (fp in all) {
    delete all[fp];
    writeSavedStore(all);
  }
}

export function clearChannelSavedSessions(channelId) {
  const all = readSavedStore();
  for (const [fp, rec] of Object.entries(all)) {
    if (rec?.channel === channelId) delete all[fp];
  }
  writeSavedStore(all);
}

function isRangeCovered(ranges, start, end) {
  for (const pair of ranges || []) {
    if (Number(pair[0]) <= start && Number(pair[1]) >= end) return true;
  }
  return false;
}

function sendChunkXhr(url, blob, offset, onChunkProgress, registerXhr, method = 'POST') {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    registerXhr(xhr);
    xhr.open(method, `${url}?offset=${offset}`, true);
    xhr.setRequestHeader('X-Chunk-Offset', String(offset));
    xhr.setRequestHeader('Content-Type', 'application/octet-stream');
    xhr.upload.onprogress = (ev) => {
      if (ev.lengthComputable && onChunkProgress) {
        onChunkProgress(Math.min(blob.size, ev.loaded));
      }
    };
    xhr.onload = () => {
      let data = {};
      try { data = JSON.parse(xhr.responseText || '{}'); } catch {}
      if (xhr.status >= 200 && xhr.status < 300) {
        if (onChunkProgress) onChunkProgress(blob.size);
        resolve(data);
      } else {
        const err = new Error(data.error || `HTTP ${xhr.status}`);
        err.status = xhr.status;
        reject(err);
      }
    };
    xhr.onerror = () => reject(new Error('网络中断或连接被代理重置'));
    xhr.ontimeout = () => reject(new Error(`分片上传超时（${Math.round(CHUNK_TIMEOUT_MS / 1000)}s）`));
    xhr.onabort = () => {
      const err = new Error('已暂停');
      err.aborted = true;
      reject(err);
    };
    xhr.timeout = CHUNK_TIMEOUT_MS;
    xhr.send(blob);
  });
}

async function uploadChunkWithFallback(url, blob, offset, onChunkProgress, registerXhr) {
  try {
    return await sendChunkXhr(url, blob, offset, onChunkProgress, registerXhr, 'POST');
  } catch (err) {
    // Fallback to PUT only if an older endpoint/proxy rejects POST with 405
    if (err && err.status === 405 && !err.aborted) {
      return await sendChunkXhr(url, blob, offset, onChunkProgress, registerXhr, 'PUT');
    }
    throw err;
  }
}

let NEXT_ITEM_ID = 1;

export function createUploadManager({ onChannelComplete, showToast }) {
  const itemsByChannel = reactive({
    inbox: [],
    pi_delivery: [],
    general: []
  });
  const savedRefreshTick = reactive({ v: 0 });
  const runtimeMap = new Map(); // item.id -> { file, xhrs: Set<XMLHttpRequest>, paused: bool, cancelled: bool }

  function bumpSaved() {
    savedRefreshTick.v++;
  }

  function enqueueFiles(channelId, files, completeBody = null) {
    const ch = CHANNELS[channelId];
    if (!ch) return;
    for (const file of files) {
      const id = NEXT_ITEM_ID++;
      const fp = fileFingerprint(channelId, file);
      const item = reactive({
        id,
        channel: channelId,
        fp,
        name: file.name,
        size: file.size,
        uploadId: null,
        status: 'preparing', // preparing | uploading | paused | finalizing | done | error
        pct: 0,
        loaded: 0,
        resumedBytes: 0,
        speed: '',
        workers: 0,
        message: '准备上传...',
        validationErrors: [],
        result: null,
        completeBody: completeBody ? { ...completeBody } : null
      });
      itemsByChannel[channelId].unshift(item);

      if (ch.zipOnly && !file.name.toLowerCase().endsWith('.zip')) {
        item.status = 'error';
        item.pct = 100;
        item.message = channelId === 'pi_delivery'
          ? '已打回：仅支持 .zip 交付包'
          : '仅支持 .zip 文件';
        continue;
      }

      runtimeMap.set(id, { file, xhrs: new Set(), paused: false, cancelled: false });
      startOrResumeItem(item);
    }
  }

  async function startOrResumeItem(item) {
    const rt = runtimeMap.get(item.id);
    const ch = CHANNELS[item.channel];
    if (!rt || !ch) return;
    const file = rt.file;
    rt.paused = false;
    rt.cancelled = false;
    rt.xhrs.clear();
    item.validationErrors = [];
    item.status = 'uploading';
    item.message = '正在检查断点信息...';

    try {
      // 1) Try resuming from item.uploadId or saved localStorage session
      let uploadId = item.uploadId;
      if (!uploadId) {
        const saved = readSavedStore()[item.fp];
        if (saved && saved.uploadId) uploadId = saved.uploadId;
      }

      let serverRanges = [];
      let resumed = false;
      if (uploadId) {
        try {
          const sres = await fetch(`${ch.statusPrefix}${encodeURIComponent(uploadId)}`, { cache: 'no-store' });
          if (sres.ok) {
            const sdata = await sres.json();
            if (sdata.ok && Number(sdata.size) === file.size) {
              serverRanges = Array.isArray(sdata.ranges) ? sdata.ranges : [];
              if (!serverRanges.length && Number(sdata.received) > 0) {
                serverRanges = [[0, Number(sdata.received)]];
              }
              resumed = Number(sdata.received) > 0;
            } else {
              uploadId = null;
            }
          } else {
            uploadId = null;
          }
        } catch {
          uploadId = null;
        }
      }

      // 2) Initialize fresh parallel upload session if no valid breakpoint
      if (!uploadId) {
        const initRes = await fetch(ch.initUrl, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ filename: file.name, size: file.size, parallel: true })
        });
        const initData = await initRes.json();
        if (!initRes.ok) throw new Error(initData.error || '初始化失败');
        uploadId = initData.upload_id;
        serverRanges = [];
      }

      item.uploadId = uploadId;
      saveSessionRecord(item.fp, {
        channel: item.channel,
        uploadId,
        filename: file.name,
        size: file.size,
        lastModified: file.lastModified || 0
      });
      bumpSaved();

      // 3) Build chunk plan & skip already-persisted chunks
      const chunks = [];
      let skippedBytes = 0;
      for (let off = 0, idx = 0; off < file.size; off += FAST_CHUNK_BYTES, idx++) {
        const end = Math.min(off + FAST_CHUNK_BYTES, file.size);
        const sz = end - off;
        const alreadyDone = isRangeCovered(serverRanges, off, end);
        if (alreadyDone) skippedBytes += sz;
        chunks.push({ idx, offset: off, end, size: sz, done: alreadyDone });
      }
      const pendingChunks = chunks.filter(c => !c.done);
      item.resumedBytes = skippedBytes;

      const progressByChunk = chunks.map(c => (c.done ? c.size : 0));
      const t0 = Date.now();
      let lastEmit = 0;
      let retryNotice = '';
      const workersCount = Math.min(FAST_CONCURRENCY, Math.max(1, pendingChunks.length));
      item.workers = workersCount;

      function updateProgress(force = false) {
        const now = Date.now();
        if (!force && now - lastEmit < 120) return;
        lastEmit = now;
        const loaded = progressByChunk.reduce((a, b) => a + b, 0);
        const deltaBytes = Math.max(0, loaded - skippedBytes);
        const elapsed = Math.max(0.1, (now - t0) / 1000);
        item.loaded = loaded;
        item.pct = file.size > 0 ? Math.min(99, Math.round(loaded / file.size * 100)) : 99;
        item.speed = fmtSize(deltaBytes / elapsed) + '/s';
        const resumeTag = resumed && skippedBytes > 0 ? `⚡ 续传跳过 ${fmtSize(skippedBytes)} · ` : '';
        item.message = `${resumeTag}${item.pct}% (${fmtSize(loaded)} / ${fmtSize(file.size)} · ${item.speed} · ${workersCount}路并行)${retryNotice}`;
      }

      updateProgress(true);

      // 4) Run 4-way parallel chunk workers with retry & pause support
      if (pendingChunks.length > 0) {
        let cursor = 0;
        let firstErr = null;

        async function worker() {
          while (!rt.paused && !rt.cancelled && !firstErr) {
            const pos = cursor++;
            if (pos >= pendingChunks.length) return;
            const c = pendingChunks[pos];
            const blob = file.slice(c.offset, c.end);
            let ok = false;
            let lastErr = null;
            for (let attempt = 1; attempt <= FAST_MAX_RETRIES; attempt++) {
              if (rt.paused || rt.cancelled || firstErr) return;
              let myXhr = null;
              try {
                progressByChunk[c.idx] = 0;
                await uploadChunkWithFallback(
                  `${ch.chunkPrefix}${encodeURIComponent(uploadId)}`,
                  blob,
                  c.offset,
                  (bytes) => {
                    progressByChunk[c.idx] = bytes;
                    updateProgress(false);
                  },
                  (xhr) => {
                    myXhr = xhr;
                    rt.xhrs.add(xhr);
                  }
                );
                if (myXhr) rt.xhrs.delete(myXhr);
                progressByChunk[c.idx] = c.size;
                c.done = true;
                retryNotice = '';
                updateProgress(true);
                ok = true;
                break;
              } catch (err) {
                if (myXhr) rt.xhrs.delete(myXhr);
                if (err.aborted || rt.paused || rt.cancelled) return;
                lastErr = err;
                if (err.status && err.status >= 400 && err.status < 500 && err.status !== 408 && err.status !== 429) {
                  break;
                }
                if (attempt < FAST_MAX_RETRIES) {
                  retryNotice = `（分片#${c.idx + 1} 重试 ${attempt}/${FAST_MAX_RETRIES - 1}）`;
                  updateProgress(true);
                  await new Promise(r => setTimeout(r, 600 * Math.pow(2, attempt - 1)));
                }
              }
            }
            if (!ok && !rt.paused && !rt.cancelled) {
              firstErr = lastErr || new Error('分片上传失败');
              // Abort sibling active XHRs cleanly while keeping server breakpoint intact!
              for (const x of rt.xhrs) {
                try { x.abort(); } catch {}
              }
              rt.xhrs.clear();
              return;
            }
          }
        }

        await Promise.all(Array.from({ length: workersCount }, () => worker()));

        if (rt.cancelled) return;
        if (rt.paused) {
          item.status = 'paused';
          item.message = `⏸️ 已暂停（断点已保留 ${item.pct}%，点击「继续续传」从断点恢复）`;
          return;
        }
        if (firstErr) {
          // Keep breakpoint intact so user can click Resume!
          item.status = 'paused';
          item.message = `⚠️ 传输中断（${firstErr.message}），断点已保留 ${item.pct}%，可点击「继续续传」`;
          return;
        }
      }

      if (rt.paused || rt.cancelled) return;

      // 5) Finalize upload
      item.status = 'finalizing';
      item.message = ch.completeText;
      const completeOpts = { method: 'POST' };
      if (item.completeBody && typeof item.completeBody === 'object') {
        completeOpts.headers = { 'Content-Type': 'application/json' };
        completeOpts.body = JSON.stringify(item.completeBody);
      }
      const doneRes = await fetch(`${ch.completePrefix}${encodeURIComponent(uploadId)}`, completeOpts);
      const doneData = await doneRes.json();
      if (!doneRes.ok) {
        // Strict validation rejection cleans up temp file on backend -> remove local breakpoint too
        if (doneRes.status === 400 || doneRes.status === 404) {
          removeSessionRecord(item.fp);
          item.uploadId = null;
          bumpSaved();
        }
        if (Array.isArray(doneData.validation_errors)) {
          item.validationErrors = doneData.validation_errors;
        }
        throw new Error(doneData.error || '落盘校验失败');
      }

      removeSessionRecord(item.fp);
      bumpSaved();
      item.status = 'done';
      item.pct = 100;
      item.result = doneData;
      if (item.channel === 'pi_delivery') {
        item.message = `✅ 校验通过，已入待上传状态：#${doneData.video_id}`;
        showToast(`✅ pi 交付包 #${doneData.video_id} 已入待上传状态`);
      } else if (item.channel === 'inbox') {
        item.message = `✅ 上传成功：${doneData.saved_name}`;
        showToast(`上传成功：${doneData.saved_name}`);
      } else {
        item.message = `✅ 已保存：${doneData.saved_name}`;
        showToast(`普通文件已保存：${doneData.saved_name}`);
      }
      if (onChannelComplete) onChannelComplete(item.channel, doneData);
    } catch (err) {
      if (rt.paused || rt.cancelled) return;
      item.status = 'error';
      item.pct = item.pct || 100;
      item.message = `❌ ${String(err.message || err).split('\n')[0]}`;
    }
  }

  function pauseItem(item) {
    const rt = runtimeMap.get(item.id);
    if (!rt) return;
    rt.paused = true;
    for (const x of rt.xhrs) {
      try { x.abort(); } catch {}
    }
    rt.xhrs.clear();
    item.status = 'paused';
    item.message = `⏸️ 已暂停（断点已保留 ${item.pct}%，点击「继续续传」从断点恢复）`;
  }

  function resumeItem(item) {
    if (item.status !== 'paused' && item.status !== 'error') return;
    startOrResumeItem(item);
  }

  async function cancelItem(item) {
    const rt = runtimeMap.get(item.id);
    if (rt) {
      rt.cancelled = true;
      for (const x of rt.xhrs) {
        try { x.abort(); } catch {}
      }
      rt.xhrs.clear();
    }
    const ch = CHANNELS[item.channel];
    if (item.uploadId && ch) {
      fetch(`${ch.cancelPrefix}${encodeURIComponent(item.uploadId)}`, { method: 'POST' }).catch(() => {});
    }
    removeSessionRecord(item.fp);
    bumpSaved();
    const list = itemsByChannel[item.channel];
    const idx = list.findIndex(x => x.id === item.id);
    if (idx >= 0) list.splice(idx, 1);
    runtimeMap.delete(item.id);
  }

  return {
    itemsByChannel,
    savedRefreshTick,
    enqueueFiles,
    pauseItem,
    resumeItem,
    cancelItem,
    getSavedSessionsForChannel,
    clearChannelSavedSessions(channelId) {
      clearChannelSavedSessions(channelId);
      bumpSaved();
    }
  };
}
