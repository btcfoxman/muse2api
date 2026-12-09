/* ================= S3 结果存储 ================= */
let resultStorageSettings = null;
let resultStorageDirty = false;
let resultStorageBusy = false;
let resultStorageTransferBusy = false;

function storageMessage(id, message, kind){
  const el = $(id);
  el.textContent = message;
  el.className = 'storage-feedback' + (kind ? ' ' + kind : '');
}

function updateStorageTransferControls(){
  const enabled = resultStorageSettings && resultStorageSettings.result_s3_enabled === true;
  $('storageTransferButton').disabled = !enabled || resultStorageTransferBusy;
  $('storageTransferHint').textContent = enabled
    ? '可转存已有成品，原文件会保留。' : '请先保存并启用 S3 结果存储。';
  document.querySelectorAll('[data-storage-transfer]').forEach(button => {
    button.disabled = resultStorageTransferBusy || resultStorageSettings !== null && !enabled;
  });
}

function renderResultStorage(settings){
  resultStorageSettings = settings;
  $('storageEnabled').checked = settings.result_s3_enabled === true;
  $('storageBase').value = settings.result_s3_center_api_base || '';
  $('storageBucket').value = settings.result_s3_bucket || 'assets';
  $('storagePrefix').value = settings.result_s3_key_prefix || 'aicontent/ai-muse';
  $('storageToken').value = '';
  $('storageTokenHint').textContent = settings.result_s3_center_token_configured
    ? '已配置密钥，留空保留。' : '尚未配置密钥，请填写后保存。';
  $('storageBadge').className = 'badge ' + (settings.result_s3_enabled ? 'ok' : 'mute');
  $('storageBadge').textContent = settings.result_s3_enabled ? '已启用' : '未启用';
  resultStorageDirty = false;
  updateStorageTransferControls();
}

async function loadResultStorage(force){
  if (resultStorageBusy || resultStorageDirty && !force) return;
  resultStorageBusy = true;
  $('storageFields').disabled = true;
  storageMessage('storageFeedback', '正在读取存储设置…');
  try{
    renderResultStorage(await api('/admin/result-storage'));
    storageMessage('storageFeedback', '存储设置已读取。');
  }catch(e){
    $('storageBadge').className = 'badge bad';
    $('storageBadge').textContent = '读取失败';
    storageMessage('storageFeedback', '读取存储设置失败，请重新读取。', 'bad');
    $('storageReload').disabled = false;
  }finally{
    resultStorageBusy = false;
    // Keep the reload button reachable even if the initial request failed.
    $('storageFields').disabled = false;
  }
}

function reloadResultStorage(){
  if (resultStorageDirty && !confirm('重新读取会丢弃未保存的设置，是否继续？')) return;
  loadResultStorage(true);
}

$('storageForm').addEventListener('input', () => {
  resultStorageDirty = true;
  storageMessage('storageFeedback', '设置已修改，尚未保存。');
});

async function saveResultStorage(event){
  event.preventDefault();
  if (resultStorageBusy) return;
  resultStorageBusy = true;
  const payload = {
    result_s3_enabled: $('storageEnabled').checked,
    result_s3_backend: 's3_center_direct',
    result_s3_center_api_base: $('storageBase').value.trim(),
    result_s3_bucket: $('storageBucket').value.trim(),
    result_s3_key_prefix: $('storagePrefix').value.trim(),
  };
  const token = $('storageToken').value.trim();
  if (token) payload.result_s3_center_token = token;
  $('storageFields').disabled = true;
  storageMessage('storageFeedback', '正在保存存储设置…');
  try{
    renderResultStorage(await api('/admin/result-storage', {method:'POST', body:JSON.stringify(payload)}));
    storageMessage('storageFeedback', 'S3 结果存储设置已保存。', 'ok');
    toast('S3 结果存储设置已保存。', 'ok');
  }catch(e){
    $('storageBadge').className = 'badge bad';
    $('storageBadge').textContent = '保存失败';
    storageMessage('storageFeedback', '保存存储设置失败，请检查配置后重试。' + (e.message ? '\n' + e.message : ''), 'bad');
  }finally{
    resultStorageBusy = false;
    $('storageFields').disabled = false;
  }
}

async function transferResultToStorage(identity, button){
  if (resultStorageTransferBusy) return;
  if (!resultStorageSettings) await loadResultStorage();
  if (!resultStorageSettings || resultStorageSettings.result_s3_enabled !== true){
    toast('请先保存并启用 S3 结果存储。', 'warn');
    goTab('storage');
    return;
  }
  resultStorageTransferBusy = true;
  updateStorageTransferControls();
  if (button) button.disabled = true;
  storageMessage('storageTransferFeedback', '正在转存已有成品…');
  try{
    const result = await api('/admin/result-storage/transfer', {method:'POST', body:JSON.stringify(identity)});
    if (result.storage_status !== 'stored'){
      const message = result.storage_error || '转存未完成，本地原文件已保留，可重试转存。';
      storageMessage('storageTransferFeedback', message, 'bad');
      toast(message, 'warn');
      return;
    }
    storageMessage('storageTransferFeedback', '转存完成，结果链接已更新。', 'ok');
    toast('转存完成，结果链接已更新。', 'ok');
    loadMedia(); loadTasks();
  }catch(e){
    storageMessage('storageTransferFeedback', '转存失败，本地原文件已保留。' + (e.message ? '\n' + e.message : ''), 'bad');
    toast('转存失败，本地原文件已保留。', 'bad');
  }finally{
    resultStorageTransferBusy = false;
    updateStorageTransferControls();
  }
}

async function transferStoredResult(event){
  event.preventDefault();
  const value = $('storageTransferIdentity').value.trim();
  if (!value) return toast('请填写任务 ID 或媒体文件名。', 'warn');
  const key = $('storageTransferType').value === 'filename' ? 'filename' : 'task_id';
  await transferResultToStorage({[key]:value});
}

/* ================= 媒体库 ================= */
let _allMedia = [];
let _selectedMedia = new Set();
let _mediaKind = '';
let _mediaPage = 1;
let _mediaPageSize = 24;

function releaseMediaPlayer(){
  const video = $('mediaPlayer').querySelector('video');
  if (video){
    video.pause();
    video.removeAttribute('src');
    video.load();
  }
  $('mediaPlayer').replaceChildren();
}

function closeMediaPreview(){
  releaseMediaPlayer();
  if ($('mediaDialog').open) $('mediaDialog').close();
}

$('mediaDialog').addEventListener('close', releaseMediaPlayer);
$('mediaDialog').addEventListener('click', e => {
  if (e.target === $('mediaDialog')) closeMediaPreview();
});

function openMediaPreview(name){
  const media = _allMedia.find(m => m.name === name && m.kind === 'video');
  if (!media) return;
  releaseMediaPlayer();
  $('mediaPreviewTitle').textContent = name;
  const video = document.createElement('video');
  video.controls = true;
  video.playsInline = true;
  video.preload = 'none';
  // The original video URL is assigned only after an explicit click.
  video.src = media.url;
  $('mediaPlayer').appendChild(video);
  if (!$('mediaDialog').open) $('mediaDialog').showModal();
  video.play().catch(() => {}); // Controls remain available if autoplay is blocked.
}

$('mediaGrid').addEventListener('click', e => {
  const trigger = e.target.closest('[data-play-video]');
  if (!trigger || e.ctrlKey || e.metaKey || e.shiftKey || e.altKey) return;
  e.preventDefault();
  openMediaPreview(trigger.closest('.tile').dataset.name);
});

function getFilteredMedia(){
  if (!_mediaKind) return _allMedia;
  return _allMedia.filter(m => m.kind === _mediaKind);
}

function updateMediaSelectionUI(){
  const count = _selectedMedia.size;
  const list = getFilteredMedia();
  const allSelected = list.length > 0 && list.every(m => _selectedMedia.has(m.name));
  const btnSelAll = $('btnSelectAllMedia');
  const btnDel = $('btnDelSelectedMedia');
  const countEl = $('selMediaCount');

  if (countEl) countEl.textContent = count;
  if (btnDel) {
    btnDel.style.display = count > 0 ? 'inline-flex' : 'none';
    const delTip = LANG === 'en' ? `Delete selected (${count})` : `删除选中 (${count})`;
    btnDel.title = delTip;
    btnDel.setAttribute('aria-label', delTip);
  }
  if (btnSelAll) {
    btnSelAll.classList.toggle('is-active', allSelected);
    const tip = allSelected
      ? (LANG === 'en' ? 'Deselect all' : '取消全选')
      : (LANG === 'en' ? 'Select all' : '全选');
    btnSelAll.title = tip;
    btnSelAll.setAttribute('aria-label', tip);
  }

  document.querySelectorAll('.tile[data-name]').forEach(el => {
    const name = el.getAttribute('data-name');
    const chk = el.querySelector('.tile-check');
    const isSel = _selectedMedia.has(name);
    if (chk) chk.checked = isSel;
    if (isSel) el.classList.add('selected');
    else el.classList.remove('selected');
  });
}

function toggleMediaSelect(name){
  if (_selectedMedia.has(name)) {
    _selectedMedia.delete(name);
  } else {
    _selectedMedia.add(name);
  }
  updateMediaSelectionUI();
}

function toggleSelectAllMedia(){
  const list = getFilteredMedia();
  if (!list.length) return;
  const allSelected = list.every(m => _selectedMedia.has(m.name));
  if (allSelected) {
    list.forEach(m => _selectedMedia.delete(m.name));
  } else {
    list.forEach(m => _selectedMedia.add(m.name));
  }
  updateMediaSelectionUI();
}

function setMediaKind(kind){
  _mediaKind = kind;
  _mediaPage = 1;
  document.querySelectorAll('.media-seg .seg-btn').forEach(b => {
    b.classList.toggle('active', b.dataset.mkind === kind);
  });
  renderMedia();
}

function goMediaPage(p){ _mediaPage = Math.max(1, p); renderMedia(); }
function onMediaPageSizeChange(){
  _mediaPageSize = Number($('mediaPageSize')?.value) || 24;
  _mediaPage = 1;
  renderMedia();
}

function renderMedia(){
  const list = getFilteredMedia();
  const total = list.length;
  const pages = Math.max(1, Math.ceil(total / _mediaPageSize));
  if (_mediaPage > pages) _mediaPage = pages;
  const start = (_mediaPage - 1) * _mediaPageSize;
  const slice = list.slice(start, start + _mediaPageSize);

  if ($('mediaPagerInfo')){
    $('mediaPagerInfo').textContent = _mediaKind
      ? (LANG === 'en' ? `Showing ${total} of ${_allMedia.length} files` : `筛选出 ${total} / ${_allMedia.length} 个文件`)
      : (LANG === 'en' ? `${total} files total` : `共 ${total} 个文件`);
  }

  if ($('mediaPagerBtns')){
    const btns = [];
    btns.push(`<button type="button" class="pg-btn" ${_mediaPage <= 1 ? 'disabled' : ''} onclick="goMediaPage(${_mediaPage - 1})" aria-label="上一页">‹</button>`);
    const winStart = Math.max(1, Math.min(_mediaPage - 2, pages - 4));
    const winEnd = Math.min(pages, winStart + 4);
    if (winStart > 1) btns.push(`<button type="button" class="pg-btn" onclick="goMediaPage(1)">1</button>${winStart > 2 ? '<span class="pg-dots">…</span>' : ''}`);
    for (let p = winStart; p <= winEnd; p++){
      btns.push(`<button type="button" class="pg-btn ${p === _mediaPage ? 'active' : ''}" onclick="goMediaPage(${p})">${p}</button>`);
    }
    if (winEnd < pages) btns.push(`${winEnd < pages - 1 ? '<span class="pg-dots">…</span>' : ''}<button type="button" class="pg-btn" onclick="goMediaPage(${pages})">${pages}</button>`);
    btns.push(`<button type="button" class="pg-btn" ${_mediaPage >= pages ? 'disabled' : ''} onclick="goMediaPage(${_mediaPage + 1})" aria-label="下一页">›</button>`);
    $('mediaPagerBtns').innerHTML = btns.join('');
  }

  if (!_allMedia.length){
    $('mediaGrid').innerHTML = '<div class="empty">还没有生成任何媒体文件</div>';
    updateMediaSelectionUI();
    return;
  }
  if (!slice.length){
    $('mediaGrid').innerHTML = '<div class="empty">该分类下暂无媒体文件</div>';
    updateMediaSelectionUI();
    return;
  }

  $('mediaGrid').innerHTML = slice.map(m => {
    const isSel = _selectedMedia.has(m.name);
      const storageBadge = m.storage_status === 'stored' ? '<span class="badge ok">已转存 S3</span>'
        : m.storage_status === 'failed' ? `<span class="badge warn" title="${esc(m.storage_error || '')}">转存失败</span>`
        : m.storage_status === 'uploading' ? '<span class="badge info">转存中</span>' : '';
    const kindLabel = m.kind === 'video' ? '视频' : '图片';
    const openTip = m.kind === 'video' ? '播放视频' : '打开';
    return `
    <div class="tile ${isSel ? 'selected' : ''}" data-name="${esc(m.name)}">
      <label class="check-tag" title="勾选以批量操作" onclick="event.stopPropagation()">
        <input type="checkbox" class="tile-check" ${isSel ? 'checked' : ''} onchange="toggleMediaSelect('${esc(m.name)}')">
      </label>
      <span class="tile-kind ${m.kind === 'video' ? 'is-vid' : 'is-img'}">${kindLabel}</span>
      ${m.kind === 'video'
        ? `<button type="button" class="thumb" data-play-video aria-label="播放视频" title="播放视频">
            ${m.thumbnail_url ? `<img src="${esc(m.thumbnail_url)}" loading="lazy" decoding="async" alt="" onerror="this.hidden=true">` : ''}
            <span class="play-icon" aria-hidden="true">▶</span>
          </button>`
        : `<div class="thumb"><img src="${esc(m.url)}" loading="lazy" alt=""></div>`}
      <div class="meta">
        <div class="nm" title="${esc(m.name)}">${esc(m.name)}</div>
        <div style="margin-top:3px">${fmtBytes(m.bytes)} · ${fmtTime(m.mtime)}</div>
          ${storageBadge ? `<div style="margin-top:6px">${storageBadge}</div>` : ''}
        <div class="ac">
          <a class="tile-ic-btn info" href="${esc(m.url)}" target="_blank" ${m.kind === 'video' ? 'data-play-video' : ''} title="${openTip}" aria-label="${openTip}">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/><polyline points="15 3 21 3 21 9"/><line x1="10" y1="14" x2="21" y2="3"/></svg>
          </a>
          <a class="tile-ic-btn" href="${esc(m.url)}" download title="下载" aria-label="下载">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg>
          </a>
          <button type="button" class="ghost mini" data-storage-transfer onclick="transferResultToStorage({filename:this.closest('.tile').dataset.name},this)">转存 S3</button>
          <button type="button" class="tile-ic-btn danger" onclick="delSingleMedia('${esc(m.name)}')" title="删除" aria-label="删除">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="3 6 5 6 21 6"/><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/><path d="M10 11v6"/><path d="M14 11v6"/><path d="M9 6V4a1 1 0 0 1 1-1h4a1 1 0 0 1 1 1v2"/></svg>
          </button>
        </div>
      </div>
    </div>`;
  }).join('');
  updateStorageTransferControls();
  updateMediaSelectionUI();
}

async function delSingleMedia(name){
  if (!confirm(`确定要删除媒体文件「${name}」？此操作无法撤销。`)) return;
  try{
    const r = await api('/admin/media/delete', {
      method: 'POST',
      body: JSON.stringify({ names: [name] })
    });
    if (r.removed > 0) {
      toast('删除成功', 'ok');
      _selectedMedia.delete(name);
      loadMedia();
    } else {
      toast('文件不存在或已被删除', 'warn');
      loadMedia();
    }
  }catch(e){
    toast('删除失败：' + e.message, 'bad');
  }
}

async function delSelectedMedia(){
  const count = _selectedMedia.size;
  if (!count) return toast('请先选择要删除的媒体文件', 'warn');
  if (!confirm(`确定要永久删除选中的 ${count} 个媒体文件？此操作无法撤销。`)) return;

  const names = Array.from(_selectedMedia);
  const btn = $('btnDelSelectedMedia');
  if (btn) btn.disabled = true;

  try{
    const r = await api('/admin/media/delete', {
      method: 'POST',
      body: JSON.stringify({ names })
    });
    toast(`已成功删除 ${r.removed || 0} 个文件`, 'ok');
    _selectedMedia.clear();
    loadMedia();
  }catch(e){
    toast('批量删除失败：' + e.message, 'bad');
  }finally{
    if (btn) btn.disabled = false;
  }
}

async function loadMedia(){
  closeMediaPreview();
  try{
    const d = await api('/admin/media');
    const ms = d.media || [];
    _allMedia = ms;
    const validNames = new Set(ms.map(m => m.name));
    for (const name of Array.from(_selectedMedia)) {
      if (!validNames.has(name)) _selectedMedia.delete(name);
    }
    $('mediaCount').textContent = ms.length;
    $('sMedia').textContent = ms.length;
    renderMedia();
    updateStorageTransferControls();
  }catch(e){ $('mediaGrid').innerHTML = `<div class="empty">加载失败：${esc(e.message)}</div>`; }
}
