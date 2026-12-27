/* 渡口 Ferry · 管理页脚本（零依赖、零构建）
   结构：
     1. 工具与常量          2. 状态与草稿          3. 通用反馈（toast / dialog / busy / 焦点）
     4. 路由与页签          5. 状态加载与同步      6. 渠道页
     7. 模型页              8. 切换策略页          9. 网关页
    10. 用量页             11. 启动
   原则：路由是页签的唯一来源；服务端状态是持久真源；用户输入先进草稿再保存；
         局部动作只 patch 受影响的区域，不重建整张卡片，不丢焦点与其它卡片草稿。 */
(function () {
'use strict';

/* ============================================================ 1. 工具与常量 */
const $ = (s, r = document) => r.querySelector(s);
const $$ = (s, r = document) => [...r.querySelectorAll(s)];
const TABS = ['channels', 'models', 'strategy', 'gateway', 'usage'];
const CATS = [
  { key: 'chat',   label: '语言模型' },
  { key: 'vision', label: '多模态理解' },
  { key: 'gen',    label: '视觉模型' },
  { key: '3d',     label: '3D 模型' },
  { key: 'embed',  label: '向量模型' },
  { key: 'audio',  label: '语音模型' },
];

function esc(s) {
  return String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
}
function cssAttr(s) { return String(s).replace(/["\\]/g, '\\$&'); }
function fmtTime(ts) {
  if (!ts) return '';
  const m = String(ts).match(/^(\d{4})-(\d{2})-(\d{2})T(\d{2}:\d{2}:\d{2})/);
  return m ? `${m[2]}-${m[3]} ${m[4]}` : String(ts);
}
async function api(path, opts = {}) {
  const res = await fetch('/admin/api' + path, {
    ...opts,
    headers: { 'content-type': 'application/json', 'X-Gateway-Admin': '1', ...(opts.headers || {}) },
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.detail || data.error?.message || ('HTTP ' + res.status));
  return data;
}

/* ============================================================ 2. 状态与草稿 */
let state = null;                 // 服务端状态（GET /admin/api/state）
let activeTab = null;
let lastRouteKey = null;
let currentScrollKey = 'channels';
const scrollMem = {};
let pendingStrategyScroll = null; // 进入策略页时待恢复的滚动位置：大列表分帧上屏完成后才够高度，届时补一次恢复

const channelUi = {};             // cid -> { msg, kind }
const channelCollapsed = {};      // cid -> true 表示渠道卡片收起
const channelDraft = {};          // cid -> { name, prefix, base_url, api_key, enabled }
let showChannelForm = false;
let newChannel = emptyNewChannel();
let newChannelMsg = '';
const modelUi = {};               // cid -> { checked:Set, extra:Set, q, cat, onlySel, sort, msg, kind, dirty }
let modelChannel = null;
const strategy = { view: 'channel', order: [], dirty: false, preview: '', previewRes: null, previewOpen: false, collapsed: null, msg: '', kind: 'muted' };
const usageUi = { items: [], loaded: false, loading: false, err: '', updatedAt: '', status: 'all', channel: 'all', auto: false, timer: null };
const gwState = { keyVisible: true };

function emptyNewChannel() { return { name: '', prefix: '', base_url: '', api_key: '' }; }
function channelById(id) { return state ? (state.channels.find(c => c.id === id) || null) : null; }
function splitKey(k) {
  const s = String(k);
  const i = s.indexOf(':');
  if (i < 0) return [s, ''];
  return [s.slice(0, i), s.slice(i + 1)];
}
function labelForKey(k) {
  const [cid, mid] = splitKey(k);
  const ch = channelById(cid);
  return ch ? `${ch.prefix}/${mid}` : k;
}
function pickDefaultModelChannel() {
  if (!state || !state.channels.length) return null;
  return (state.channels.find(c => c.hasKey) || state.channels[0]).id || null;
}
/* 本机桥判定：只看 Base URL 主机是否回环，不依赖渠道 ID 或名称；未来任意本机 Provider 渠道都自动适配 */
function isLoopbackUrl(url) {
  try {
    const u = new URL(String(url || ''));
    const h = String(u.hostname || '').toLowerCase();
    return h === '127.0.0.1' || h === 'localhost' || h === '::1' || h === '[::1]';
  } catch (_) { return false; }
}
function isLocalBridgeChannel(ch) { return !!ch && isLoopbackUrl(ch.base_url); }
function hasAuthoritativePool(ch) { return !!ch && !!ch.availableFetchedAt; }
function invalidModelsOf(ch) {
  if (!ch || !hasAuthoritativePool(ch)) return [];
  const avail = new Set(ch.availableModels || []);
  return (ch.models || []).filter(m => !avail.has(m));
}
function bridgeOrigin(ch) {
  try { return new URL(String(ch.base_url)).origin + '/#/models'; }
  catch (_) { return 'http://127.0.0.1:18600/#/models'; }
}
function channelNoticeHtml(ch) {
  if (!ch) return '';
  const models = ch.models || [];
  const avail = ch.availableModels || [];
  const loop = isLocalBridgeChannel(ch);
  const missing = invalidModelsOf(ch);
  if (missing.length) {
    const names = missing.map(m => `<code class="inline">${esc(ch.prefix + '/' + m)}</code>`).join('、');
    return `<div class="notice warn" data-local-notice="invalid"><span class="notice-text">已启用模型中有 ${missing.length} 个不在最新模型池：${names}；可能已在本地桥取消对外或客户端下线。清理只移除本渠道失效的启用模型并同步切换顺序，不改动栈桥配置。</span><button type="button" class="btn sm" data-act="clean-invalid">清理失效模型</button></div>`;
  }
  if (models.length === 0 && avail.length > 0) {
    const lead = loop ? `已拉取 ${avail.length} 个模型但尚未启用` : `已缓存 ${avail.length} 个可用模型但尚未启用`;
    return `<div class="notice warn" data-local-notice="passthrough"><span class="notice-text">${lead}：当前为空模型清单透传模式，不参与额度耗尽自动切换。${loop ? '请到「模型」页勾选并保存要启用的模型。' : ''}</span><button type="button" class="btn sm" data-act="go-models">去模型页启用</button></div>`;
  }
  if (loop && models.length === 0 && avail.length === 0) {
    return `<div class="notice" data-local-notice="empty"><span class="notice-text">本机桥当前尚未对外任何模型（或尚未拉取模型池）。请先到栈桥「模型」页勾选要对外模型并保存，再回来点「测试连接并拉取模型」。</span><span class="notice-actions"><button type="button" class="btn sm" data-act="open-bridge" data-url="${esc(bridgeOrigin(ch))}">打开栈桥</button><button type="button" class="btn sm" data-act="test">测试连接并拉取模型</button></span></div>`;
  }
  return '';
}
function modelNoticeHtml(ch) {
  if (!ch) return '';
  const missing = invalidModelsOf(ch);
  const loop = isLocalBridgeChannel(ch);
  const avail = ch.availableModels || [];
  if (missing.length) {
    const names = missing.map(m => `<code class="inline">${esc(ch.prefix + '/' + m)}</code>`).join('、');
    return `<div class="notice warn" data-local-notice="invalid"><span class="notice-text">已启用模型中有 ${missing.length} 个不在最新模型池：${names}；可能已在本地桥取消对外或客户端下线。清理只移除本渠道失效的启用模型并同步切换顺序，不改动栈桥配置。</span><button type="button" class="btn sm" data-act="clean-invalid">清理失效模型</button></div>`;
  }
  if (loop && avail.length === 0 && (ch.models || []).length === 0) {
    return `<div class="notice" data-local-notice="empty"><span class="notice-text">本机桥当前尚未对外任何模型：请先在栈桥「模型」页勾选并保存，再回来点「刷新模型列表」。</span><button type="button" class="btn sm" data-act="open-bridge" data-url="${esc(bridgeOrigin(ch))}">打开栈桥</button></div>`;
  }
  return '';
}
function ensureModelUi(ch) {
  let ui = modelUi[ch.id];
  if (!ui) {
    ui = { checked: new Set(ch.models || []), extra: new Set(), q: '', cat: 'all', onlySel: false, sort: 'default', msg: '', kind: 'muted', dirty: false };
    modelUi[ch.id] = ui;
  }
  return ui;
}
function poolOf(ch, ui) {
  const seen = new Set(), out = [];
  for (const m of [...(ch.models || []), ...(ch.availableModels || []), ...((ui && ui.extra) || [])]) {
    if (!seen.has(m)) { seen.add(m); out.push(m); }
  }
  return out;
}
function categoryOf(ch, m) { return (ch.modelCategories && ch.modelCategories[m]) || 'chat'; }
function syncModelDirty(ch, ui) {
  const base = new Set(ch.models || []);
  let same = base.size === ui.checked.size;
  if (same) for (const m of base) if (!ui.checked.has(m)) { same = false; break; }
  ui.dirty = !same;
}

/* ------------------------------------------------------------ 渠道草稿 */
function resetChannelDraft(ch) {
  channelDraft[ch.id] = { name: ch.name, prefix: ch.prefix, base_url: ch.base_url, api_key: '', enabled: !!ch.enabled };
}
function channelDraftOf(ch) {
  if (!channelDraft[ch.id]) resetChannelDraft(ch);
  return channelDraft[ch.id];
}
function channelDirty(ch) {
  const d = channelDraft[ch.id];
  if (!d) return false;
  return d.name !== ch.name || d.prefix !== ch.prefix || d.base_url !== ch.base_url || !!d.enabled !== !!ch.enabled || !!d.api_key;
}
function newChannelDirty() {
  return showChannelForm && ['name', 'prefix', 'base_url', 'api_key'].some(k => String(newChannel[k] || '').trim() !== '');
}
function anyDirty() {
  if (state && state.channels.some(c => channelDirty(c))) return true;
  if (newChannelDirty()) return true;
  if (Object.values(modelUi).some(u => u.dirty)) return true;
  if (strategy.dirty) return true;
  return false;
}
function syncState(s) {
  const prev = state;
  const keep = new Set();
  if (prev) {
    for (const cid of Object.keys(channelDraft)) {
      const p = prev.channels.find(c => c.id === cid);
      const d = channelDraft[cid];
      if (!p || !d) continue;
      const dirty = d.name !== p.name || d.prefix !== p.prefix || d.base_url !== p.base_url || !!d.enabled !== !!p.enabled || !!d.api_key;
      if (dirty && s.channels.some(c => c.id === cid)) keep.add(cid);
    }
  }
  state = s;
  for (const ch of s.channels) {
    if (!keep.has(ch.id)) resetChannelDraft(ch);
    const ui = modelUi[ch.id];
    if (!ui) ensureModelUi(ch);
    else if (!ui.dirty) ui.checked = new Set(ch.models || []);
  }
  for (const cid of Object.keys(modelUi)) if (!s.channels.some(c => c.id === cid)) delete modelUi[cid];
  for (const cid of Object.keys(channelDraft)) if (!s.channels.some(c => c.id === cid)) delete channelDraft[cid];
  for (const cid of Object.keys(channelUi)) if (!s.channels.some(c => c.id === cid)) delete channelUi[cid];
  for (const cid of Object.keys(channelCollapsed)) if (!s.channels.some(c => c.id === cid)) delete channelCollapsed[cid];
  if (!strategy.dirty) strategy.order = [...((s.fallback && s.fallback.order) || [])];
  if (!modelChannel || !channelById(modelChannel)) modelChannel = pickDefaultModelChannel();
}
async function loadState() {
  const s = await api('/state');
  syncState(s);
  const hint = $('#listenHint');
  if (hint) hint.textContent = `管理页 ${state.listen} · 仅本机可访问`;
  updateTabDots();
}

/* ============================================================ 3. 通用反馈 */
const toastTimes = new Map();
function toast(msg, kind = 'ok') {
  const box = $('#toast');
  if (!box) return;
  const key = kind + '\u0000' + msg;
  const now = Date.now();
  const last = toastTimes.get(key);
  if (last && now - last < 800) return;
  toastTimes.set(key, now);
  while (box.children.length >= 3) box.firstElementChild.remove();
  const el = document.createElement('div');
  el.className = 'toast' + (kind === 'err' ? ' err' : '');
  el.dataset.kind = kind === 'err' ? 'err' : 'ok';
  if (kind === 'err') el.setAttribute('role', 'alert');
  const text = document.createElement('span');
  text.className = 'toast-text';
  text.textContent = msg;
  const close = document.createElement('button');
  close.type = 'button';
  close.className = 'icon-btn toast-x';
  close.setAttribute('aria-label', '关闭通知');
  close.textContent = '×';
  let timer = null;
  const dismiss = () => { if (timer) clearTimeout(timer); el.remove(); };
  close.addEventListener('click', dismiss);
  el.append(text, close);
  box.appendChild(el);
  timer = setTimeout(dismiss, kind === 'err' ? 5000 : 2600);
}

function confirmDlg({ title, text = '', okText = '确定', cancelText = '取消', danger = true }) {
  return new Promise((resolve) => {
    const d = $('#dlg');
    if (d.open) { resolve(false); return; }   // 已有确认框在前：忽略重复触发
    const ok = $('#dlgOk', d), cancel = $('#dlgCancel', d), body = $('#dlgText', d);
    $('#dlgTitle', d).textContent = title;
    body.textContent = text;
    ok.textContent = okText;
    cancel.textContent = cancelText;
    cancel.hidden = false;
    ok.className = 'btn ' + (danger ? 'danger' : 'primary');
    d.returnValue = '';
    d.onclose = () => { d.onclose = null; resolve(d.returnValue === 'ok'); };
    d.showModal();
    cancel.focus();
  });
}
function textDlg(title, text) {
  return new Promise((resolve) => {
    const d = $('#dlg');
    if (d.open) { resolve(); return; }
    const ok = $('#dlgOk', d), cancel = $('#dlgCancel', d), body = $('#dlgText', d);
    $('#dlgTitle', d).textContent = title;
    body.textContent = '';
    const ta = document.createElement('textarea');
    ta.className = 'dlg-copy';
    ta.readOnly = true;
    ta.value = text;
    ta.setAttribute('aria-label', '待复制文本');
    body.appendChild(ta);
    ok.textContent = '关闭';
    ok.className = 'btn primary';
    cancel.hidden = true;
    d.returnValue = '';
    d.onclose = () => { d.onclose = null; body.textContent = ''; resolve(); };
    d.showModal();
    ta.focus();
    ta.select();
  });
}
async function copyText(text) {
  try { await navigator.clipboard.writeText(text); toast('已复制'); }
  catch (_) { await textDlg('手动复制（自动复制被浏览器拦截）', String(text)); }
}

/* 统一动作守卫：在途期间按钮 aria-busy/aria-disabled，重复点击直接忽略（不改 disabled，避免焦点丢失） */
async function runAction(btn, task) {
  if (!btn) return task();
  if (btn.dataset.busy === '1') return undefined;
  btn.dataset.busy = '1';
  btn.classList.add('is-busy');
  btn.setAttribute('aria-busy', 'true');
  btn.setAttribute('aria-disabled', 'true');
  try { return await task(); }
  finally {
    if (btn.isConnected) {
      delete btn.dataset.busy;
      btn.classList.remove('is-busy');
      btn.removeAttribute('aria-busy');
      btn.removeAttribute('aria-disabled');
    }
  }
}
function restoreFocus(el) { if (el && el.isConnected) el.focus({ preventScroll: true }); }
function describeControl(el) {
  if (!el) return null;
  if (el.dataset && el.dataset.act) return { act: el.dataset.act };
  if (el.name) return { name: el.name };
  return null;
}
function findControl(root, d) {
  if (!root || !d) return null;
  if (d.act) return root.querySelector(`[data-act="${cssAttr(d.act)}"]`);
  if (d.name) return root.querySelector(`[name="${cssAttr(d.name)}"]`);
  return null;
}

/* ============================================================ 4. 路由与页签 */
function parseRoute() {
  const h = location.hash || '';
  let m;
  if (!h || h === '#' || h === '#/') return { tab: 'channels' };
  if (/^#\/channels\/?$/.test(h)) return { tab: 'channels' };
  if ((m = h.match(/^#\/models(?:\/([^/?#]+))?\/?$/))) return { tab: 'models', cid: m[1] ? decodeURIComponent(m[1]) : null };
  if ((m = h.match(/^#\/strategy\/?(?:\?view=(channel|model))?$/))) return { tab: 'strategy', view: m[1] || null };
  if (/^#\/gateway\/?$/.test(h)) return { tab: 'gateway' };
  if (/^#\/usage\/?$/.test(h)) return { tab: 'usage' };
  return null;
}
function activateTabDom(tab) {
  for (const name of TABS) {
    const sec = $('#tab-' + name);
    const btn = $(`nav.tabs button[data-tab="${name}"]`);
    const on = name === tab;
    if (sec) sec.hidden = !on;
    if (btn) {
      btn.classList.toggle('active', on);
      btn.setAttribute('aria-selected', on ? 'true' : 'false');
      btn.tabIndex = on ? 0 : -1;
    }
  }
}
function applyRoute() {
  let r = parseRoute();
  if (!r) { history.replaceState(null, '', '#/channels'); r = { tab: 'channels' }; }
  if (r.tab === 'models') {
    if (!modelChannel || !channelById(modelChannel)) modelChannel = pickDefaultModelChannel();
    if (r.cid && channelById(r.cid)) modelChannel = r.cid;
    if (modelChannel && r.cid !== modelChannel) history.replaceState(null, '', '#/models/' + encodeURIComponent(modelChannel));
    else if (!modelChannel && r.cid) history.replaceState(null, '', '#/models');
  }
  if (r.tab === 'strategy') {
    if (r.view) strategy.view = r.view;
    else history.replaceState(null, '', '#/strategy?view=' + strategy.view);
  }
  const key = r.tab === 'models' ? 'models:' + (modelChannel || '')
    : r.tab === 'strategy' ? 'strategy:' + strategy.view
    : r.tab;
  if (key === lastRouteKey) return;
  if (activeTab && currentScrollKey) scrollMem[currentScrollKey] = window.scrollY;
  lastRouteKey = key;
  activeTab = r.tab;
  currentScrollKey = r.tab === 'strategy' ? 'strategy' : key;
  activateTabDom(r.tab);
  if (!state) return;
  renderTab(r.tab);
  const y = scrollMem[currentScrollKey] || 0;
  if (r.tab === 'strategy' && y > 0) pendingStrategyScroll = y;
  requestAnimationFrame(() => window.scrollTo(0, y));
}
function goto(tab) {
  let h;
  if (tab === 'models') {
    if (!modelChannel || !channelById(modelChannel)) modelChannel = pickDefaultModelChannel();
    h = '#/models' + (modelChannel ? '/' + encodeURIComponent(modelChannel) : '');
  } else if (tab === 'strategy') {
    h = '#/strategy?view=' + strategy.view;
  } else {
    h = '#/' + tab;
  }
  if (location.hash !== h) location.hash = h;
  applyRoute();
}
function renderTab(tab) {
  if (tab === 'channels') renderChannels();
  else if (tab === 'models') renderModels();
  else if (tab === 'strategy') renderStrategy();
  else if (tab === 'gateway') renderGateway();
  else if (tab === 'usage') { renderUsageShell(); loadUsage({ manual: false }); }
  updateTabDots();
}
function updateTabDots() {
  const chDirty = !!state && (state.channels.some(c => channelDirty(c)) || newChannelDirty());
  const mDirty = Object.values(modelUi).some(u => u.dirty);
  const set = (tab, on) => { const b = $(`nav.tabs button[data-tab="${tab}"]`); if (b) b.classList.toggle('has-dirty', !!on); };
  set('channels', chDirty);
  set('models', mDirty);
  set('strategy', strategy.dirty);
}
function syncTopbarHeight() {
  const tb = $('#topbar');
  if (!tb) return;
  let st = document.getElementById('dyn-metrics');
  if (!st) { st = document.createElement('style'); st.id = 'dyn-metrics'; document.head.appendChild(st); }
  // 桌面端菜单是左侧竖栏，不占页面顶部粘性偏移；窄屏回退为顶部导航时才需要高度
  const mobile = window.matchMedia && window.matchMedia('(max-width: 760px)').matches;
  const h = mobile ? tb.offsetHeight : 0;
  const css = `:root{--topbar-h:${h}px}`;
  if (st.textContent !== css) st.textContent = css; // 高度未变时不重写样式表，避免整页无谓的样式重算
}

/* ============================================================ 6. 渠道页 */
function channelCardHtml(ch) {
  const d = channelDraftOf(ch);
  const m = channelUi[ch.id] || { msg: '', kind: 'muted' };
  const dirty = channelDirty(ch);
  const collapsed = !!channelCollapsed[ch.id];
  const cid = esc(ch.id);
  const keyPlaceholder = ch.hasKey ? `已配置 ${ch.keyHint}（留空表示不修改）` : '未配置，请粘贴 API Key';
  return `
  <div class="card ch-card${dirty ? ' is-dirty' : ''}${collapsed ? ' is-collapsed' : ''}" data-card="${cid}">
    <div class="card-head">
      <h3><span>${esc(ch.name)}</span>
        ${isLocalBridgeChannel(ch) ? '<span class="badge ok" title="Base URL 指向本机回环地址，作为本机模型桥渠道">本机桥</span>' : ''}
        <span class="badge ${ch.hasKey ? 'ok' : 'err'}">${ch.hasKey ? 'Key 已配置' : '未配置 Key'}</span>
        <span class="badge ${ch.enabled ? 'ok' : ''}">${ch.enabled ? '已启用' : '已停用'}</span>
        <span class="badge">已启用 ${ch.models.length} 个模型</span>
        <span class="badge">已缓存 ${ch.availableModels.length} 个可用模型</span>
        <span class="badge warn" data-dirty ${dirty ? '' : 'hidden'}>未保存</span>
      </h3>
      <div class="ch-head-actions">
        <label class="switch"><input type="checkbox" name="enabled" ${d.enabled ? 'checked' : ''}><span>启用</span></label>
        <button type="button" class="ch-toggle" data-act="toggle-card" aria-expanded="${collapsed ? 'false' : 'true'}" aria-controls="ch-body-${cid}">
          <span class="ch-chev" aria-hidden="true">▾</span><span data-toggle-label>${collapsed ? '展开' : '收起'}</span>
        </button>
      </div>
    </div>
    <div class="ch-body" id="ch-body-${cid}" ${collapsed ? 'hidden' : ''}>
    <div class="grid">
      <div class="field"><label for="f-${cid}-name">名称</label><input id="f-${cid}-name" type="text" name="name" value="${esc(d.name)}" autocomplete="off"></div>
      <div class="field"><label for="f-${cid}-prefix">模型前缀<span class="hint-inline">调用时写成 前缀/模型id</span></label><input id="f-${cid}-prefix" type="text" name="prefix" value="${esc(d.prefix)}" autocomplete="off"></div>
      <div class="field full"><label for="f-${cid}-url">Base URL</label><input id="f-${cid}-url" type="text" name="base_url" value="${esc(d.base_url)}" autocomplete="off"></div>
      <div class="field full"><label for="f-${cid}-key">API Key</label><input id="f-${cid}-key" type="password" name="api_key" autocomplete="off" placeholder="${esc(keyPlaceholder)}" value="${esc(d.api_key)}"></div>
    </div>
    ${channelNoticeHtml(ch)}
    <div class="actions-row">
      <div class="actions-main">
        <button type="button" class="btn primary" data-act="save">保存</button>
        <button type="button" class="btn" data-act="test">测试连接并拉取模型</button>
        <button type="button" class="btn ghost" data-act="go-models">去「模型」页配置 →</button>
        <span class="msg ${m.kind}" data-msg role="status">${esc(m.msg)}</span>
      </div>
      <div class="actions-danger">
        ${ch.hasKey ? '<button type="button" class="btn danger" data-act="clear">清除 Key</button>' : ''}
        <button type="button" class="btn danger" data-act="delete">删除渠道</button>
      </div>
    </div>
    ${ch.availableFetchedAt ? `<div class="card-note">模型池缓存于 ${esc(fmtTime(ch.availableFetchedAt))}${ch.availableSourceUrl ? ' · 来源 ' + esc(ch.availableSourceUrl) : ''}</div>` : ''}
    </div>
  </div>`;
}
function cardSig(ch) {
  const d = channelDraftOf(ch);
  const m = channelUi[ch.id] || { msg: '', kind: 'muted' };
  return JSON.stringify([ch.name, ch.prefix, ch.base_url, ch.hasKey, ch.keyHint, ch.enabled, (ch.models || []).join('|'), (ch.availableModels || []).join('|'),
    ch.availableFetchedAt, ch.availableSourceUrl, d.name, d.prefix, d.base_url, d.api_key, d.enabled, m.msg, m.kind]);
}
function newChannelFormHtml() {
  if (!showChannelForm) return '';
  return `
  <div class="card new-channel" id="newChannelCard">
    <div class="card-head"><h3>新增渠道</h3><span class="badge warn">未保存</span></div>
    <div class="grid">
      <div class="field"><label for="nc_name">名称</label><input id="nc_name" type="text" name="nc_name" value="${esc(newChannel.name)}" placeholder="例如 硅基流动" autocomplete="off"></div>
      <div class="field"><label for="nc_prefix">模型前缀<span class="hint-inline">调用时写成 前缀/模型id</span></label><input id="nc_prefix" type="text" name="nc_prefix" value="${esc(newChannel.prefix)}" placeholder="小写字母/数字/-/_，最长 16 位" autocomplete="off"></div>
      <div class="field full"><label for="nc_base_url">Base URL<span class="hint-inline">OpenAI 兼容，一般以 /v1 结尾</span></label><input id="nc_base_url" type="text" name="nc_base_url" value="${esc(newChannel.base_url)}" placeholder="https://example.com/v1" autocomplete="off"></div>
      <div class="field full"><label for="nc_api_key">API Key<span class="hint-inline">可留空，保存后再填</span></label><input id="nc_api_key" type="password" name="nc_api_key" autocomplete="off" value="${esc(newChannel.api_key)}" placeholder="粘贴 API Key"></div>
    </div>
    <div class="actions-row">
      <div class="actions-main">
        <button type="button" class="btn primary" data-act="create-channel">创建渠道</button>
        <button type="button" class="btn" data-act="cancel-create">取消</button>
        <span class="msg ${newChannelMsg ? 'err' : 'muted'}" data-new-msg role="status">${esc(newChannelMsg)}</span>
      </div>
    </div>
  </div>`;
}
function patchNewChannelForm() {
  const box = $('#tab-channels [data-new-channel]');
  if (!box) return;
  box.innerHTML = newChannelFormHtml();
  const btn = $('#tab-channels [data-act="show-create"]');
  if (btn) btn.setAttribute('aria-expanded', showChannelForm ? 'true' : 'false');
}
function renderChannels() {
  const sec = $('#tab-channels');
  if (sec.dataset.built !== '1') {
    sec.innerHTML = `
      <div class="page-head">
        <div>
          <h2>渠道</h2>
          <p class="page-sub">只管对接：填好 Base URL 与 API Key 并测试连接；启用哪些模型请到「模型」页勾选。</p>
        </div>
        <button type="button" class="btn primary" data-act="show-create" aria-expanded="false">+ 新增渠道</button>
      </div>
      <div class="steps" aria-label="配置步骤">
        <span class="step is-current"><b>1</b> 对接渠道</span><span class="step-arrow" aria-hidden="true">→</span>
        <span class="step"><b>2</b> 选模型</span><span class="step-arrow" aria-hidden="true">→</span>
        <span class="step"><b>3</b> 设切换顺序</span>
      </div>
      <div class="notice info"><span class="notice-text">API Key 只保存在本机 <code class="inline">data/config.json</code>（权限仅当前用户），页面与接口只回显末四位。</span></div>
      <div data-new-channel></div>
      <div data-ch-list></div>`;
    sec.dataset.built = '1';
    bindChannels();
  }
  patchNewChannelForm();
  syncChannelCards();
}
function syncChannelCards() {
  const sec = $('#tab-channels');
  if (!sec || !state) return;
  const list = $('[data-ch-list]', sec);
  if (!list) return;
  if (!state.channels.length) {
    list.innerHTML = '<div class="card"><div class="empty">还没有渠道，点击右上角「+ 新增渠道」开始对接。</div></div>';
    list.dataset.empty = '1';
    return;
  }
  if (list.dataset.empty === '1') { list.innerHTML = ''; delete list.dataset.empty; }
  for (const el of [...list.querySelectorAll('[data-card]')]) {
    if (!state.channels.some(c => c.id === el.dataset.card)) el.remove();
  }
  for (const ch of state.channels) {
    const sig = cardSig(ch);
    const el = list.querySelector(`[data-card="${cssAttr(ch.id)}"]`);
    if (el && el.dataset.sig === sig) continue;
    const tpl = document.createElement('div');
    tpl.innerHTML = channelCardHtml(ch).trim();
    const fresh = tpl.firstElementChild;
    fresh.dataset.sig = sig;
    if (el) {
      const active = document.activeElement;
      const desc = el.contains(active) ? describeControl(active) : null;
      el.replaceWith(fresh);
      if (desc) { const t = findControl(fresh, desc); if (t) t.focus({ preventScroll: true }); }
    } else {
      list.appendChild(fresh);
    }
  }
}
function patchChannelCard(cid, opts = {}) {
  const sec = $('#tab-channels');
  if (!sec) return;
  const list = $('[data-ch-list]', sec);
  if (!list) return;
  const ch = channelById(cid);
  const el = list.querySelector(`[data-card="${cssAttr(cid)}"]`);
  if (!ch) { if (el) el.remove(); return; }
  if (!el) { syncChannelCards(); return; }
  const active = document.activeElement;
  const desc = el.contains(active) ? describeControl(active) : null;
  const tpl = document.createElement('div');
  tpl.innerHTML = channelCardHtml(ch).trim();
  const fresh = tpl.firstElementChild;
  fresh.dataset.sig = cardSig(ch);
  el.replaceWith(fresh);
  let target = opts.focusAct ? fresh.querySelector(`[data-act="${opts.focusAct}"]`) : null;
  if (!target && desc) target = findControl(fresh, desc);
  if (!target) target = fresh.querySelector('[data-act="save"]');
  restoreFocus(target);
}
function updateChannelMsg(cid) {
  const card = $(`#tab-channels [data-card="${cssAttr(cid)}"]`);
  if (!card) return;
  const m = channelUi[cid] || { msg: '', kind: 'muted' };
  const el = $('[data-msg]', card);
  if (el) { el.textContent = m.msg; el.className = 'msg ' + m.kind; }
}
function refreshChannelDirtyUi(card, ch) {
  const dirty = channelDirty(ch);
  card.classList.toggle('is-dirty', dirty);
  const b = $('[data-dirty]', card);
  if (b) b.hidden = !dirty;
  updateTabDots();
}
function setChannelCollapsed(cid, collapsed) {
  channelCollapsed[cid] = !!collapsed;
  const card = $(`#tab-channels [data-card="${cssAttr(cid)}"]`);
  if (!card) return;
  card.classList.toggle('is-collapsed', !!collapsed);
  const body = $('.ch-body', card);
  if (body) body.hidden = !!collapsed;
  const btn = $('[data-act="toggle-card"]', card);
  if (btn) {
    btn.setAttribute('aria-expanded', collapsed ? 'false' : 'true');
    const lbl = $('[data-toggle-label]', btn);
    if (lbl) lbl.textContent = collapsed ? '展开' : '收起';
  }
}
function readChannelFields(cid) {
  const ch = channelById(cid);
  const d = channelDraftOf(ch);
  const payload = { name: (d.name || '').trim(), prefix: (d.prefix || '').trim(), base_url: (d.base_url || '').trim(), enabled: !!d.enabled };
  const key = (d.api_key || '').trim();
  if (key) payload.api_key = key;
  return payload;
}
function bindChannels() {
  const sec = $('#tab-channels');
  sec.addEventListener('input', (e) => {
    const t = e.target;
    if (!t.matches || !t.matches('input')) return;
    if (t.name && t.name.startsWith('nc_')) {
      newChannel[t.name.slice(3)] = t.value;
      if (newChannelMsg) {
        newChannelMsg = '';
        const m = $('#tab-channels [data-new-msg]');
        if (m) { m.textContent = ''; m.className = 'msg muted'; }
      }
      updateTabDots();
      return;
    }
    const card = t.closest('[data-card]');
    if (!card) return;
    const ch = channelById(card.dataset.card);
    if (!ch) return;
    const d = channelDraftOf(ch);
    if (['name', 'prefix', 'base_url', 'api_key'].includes(t.name)) {
      d[t.name] = t.value;
      refreshChannelDirtyUi(card, ch);
    }
  });
  sec.addEventListener('change', (e) => {
    const t = e.target;
    const card = t.closest && t.closest('[data-card]');
    if (card && t.name === 'enabled') {
      const ch = channelById(card.dataset.card);
      if (!ch) return;
      channelDraftOf(ch).enabled = t.checked;
      refreshChannelDirtyUi(card, ch);
    }
  });
  sec.addEventListener('click', onChannelClick);
}
async function onChannelClick(e) {
  const sec = $('#tab-channels');
  const t = e.target.closest('[data-act]');
  if (!t || !sec.contains(t)) return;
  const act = t.dataset.act;
  if (act === 'show-create') {
    if (!showChannelForm) { showChannelForm = true; patchNewChannelForm(); updateTabDots(); }
    const inp = $('#nc_name');
    if (inp) inp.focus();
    return;
  }
  if (act === 'cancel-create') {
    if (newChannelDirty()) {
      const ok = await confirmDlg({ title: '放弃新增渠道草稿？', text: '已填写的名称、前缀、Base URL 与 Key 将被清空。', okText: '放弃草稿', danger: true });
      if (!ok) return;
    }
    showChannelForm = false;
    newChannelMsg = '';
    newChannel = emptyNewChannel();
    patchNewChannelForm();
    updateTabDots();
    const btn = $('#tab-channels [data-act="show-create"]');
    if (btn) btn.focus();
    return;
  }
  if (act === 'create-channel') { await createChannel(t); return; }
  const card = t.closest('[data-card]');
  if (!card) return;
  const cid = card.dataset.card;
  if (!channelById(cid)) return;
  if (act === 'toggle-card') { setChannelCollapsed(cid, !channelCollapsed[cid]); return; }
  if (act === 'save') { await saveChannel(t, cid); return; }
  if (act === 'test') { await testChannel(t, cid); return; }
  if (act === 'go-models') { modelChannel = cid; goto('models'); return; }
  if (act === 'open-bridge') { const u = t.dataset.url; if (u) window.open(u, '_blank', 'noopener'); return; }
  if (act === 'clean-invalid') {
    const ch = channelById(cid);
    if (!ch) return;
    await runAction(t, async () => {
      try { await cleanInvalidModels(ch); }
      catch (err) { channelUi[cid] = { msg: err.message, kind: 'err' }; patchChannelCard(cid, { focusAct: 'test' }); }
    });
    return;
  }
  if (act === 'clear') { await clearChannelKey(t, cid); return; }
  if (act === 'delete') { await deleteChannel(t, cid); return; }
}
async function createChannel(btn) {
  await runAction(btn, async () => {
    const msg = $('#tab-channels [data-new-msg]');
    const setMsg = (text, kind) => { newChannelMsg = text; if (msg) { msg.textContent = text; msg.className = 'msg ' + kind; } };
    try {
      const created = await api('/channels', {
        method: 'POST',
        body: JSON.stringify({ name: newChannel.name.trim(), prefix: newChannel.prefix.trim(), base_url: newChannel.base_url.trim(), api_key: newChannel.api_key.trim() }),
      });
      toast(`已新增渠道「${created.name}」`);
      showChannelForm = false;
      newChannelMsg = '';
      newChannel = emptyNewChannel();
      await loadState();
      channelCollapsed[created.id] = false;
      patchNewChannelForm();
      syncChannelCards();
      updateTabDots();
      const fresh = $(`#tab-channels [data-card="${cssAttr(created.id)}"] [name=name]`);
      if (fresh) fresh.focus();
    } catch (err) {
      setMsg(err.message, 'err');
    }
  });
}
async function saveChannel(btn, cid) {
  await runAction(btn, async () => {
    if (!channelById(cid)) return;
    try {
      const updated = await api('/channels/' + encodeURIComponent(cid), { method: 'PUT', body: JSON.stringify(readChannelFields(cid)) });
      state.channels = state.channels.map(c => c.id === cid ? updated : c);
      resetChannelDraft(updated);
      channelUi[cid] = { msg: '已保存', kind: 'ok' };
      if (!modelChannel || !channelById(modelChannel)) modelChannel = pickDefaultModelChannel();
      patchChannelCard(cid, { focusAct: 'save' });
      updateTabDots();
    } catch (err) {
      channelUi[cid] = { msg: err.message, kind: 'err' };
      updateChannelMsg(cid);
    }
  });
}
async function testChannel(btn, cid) {
  await runAction(btn, async () => {
    if (!channelById(cid)) return;
    try {
      const updated = await api('/channels/' + encodeURIComponent(cid), { method: 'PUT', body: JSON.stringify(readChannelFields(cid)) });
      state.channels = state.channels.map(c => c.id === cid ? updated : c);
      resetChannelDraft(updated);
      channelUi[cid] = { msg: '正在请求上游模型列表…', kind: 'muted' };
      updateChannelMsg(cid);
      const r = await api(`/channels/${encodeURIComponent(cid)}/test`, { method: 'POST' });
      if (r.ok) {
        channelUi[cid] = { msg: `连接成功：从 ${r.url} 拉取到 ${r.models.length} 个模型并已缓存；请到「模型」页勾选要启用的模型并保存`, kind: 'ok' };
        toast(`拉取到 ${r.models.length} 个模型`);
        const s = await api('/state');
        syncState(s);
        patchChannelCard(cid, { focusAct: 'test' });
        syncChannelCards();
      } else {
        channelUi[cid] = { msg: '失败：' + r.error, kind: 'err' };
        patchChannelCard(cid, { focusAct: 'test' });
      }
      updateTabDots();
    } catch (err) {
      channelUi[cid] = { msg: err.message, kind: 'err' };
      patchChannelCard(cid, { focusAct: 'test' });
      updateTabDots();
    }
  });
}
async function clearChannelKey(btn, cid) {
  const ch = channelById(cid);
  if (!ch) return;
  const ok = await confirmDlg({
    title: '清除 API Key？',
    text: `将清除渠道「${ch.name}」已保存的 API Key；在重新填写 Key 之前，该渠道的模型调用会失败。`,
    okText: '清除 Key',
    danger: true,
  });
  if (!ok) { restoreFocus(btn); return; }
  await runAction(btn, async () => {
    try {
      const updated = await api('/channels/' + encodeURIComponent(cid), { method: 'PUT', body: JSON.stringify({ clear_key: true }) });
      state.channels = state.channels.map(c => c.id === cid ? updated : c);
      const d = channelDraftOf(updated);
      d.api_key = '';
      channelUi[cid] = { msg: 'Key 已清除', kind: 'muted' };
      patchChannelCard(cid, { focusAct: 'save' });
      updateTabDots();
    } catch (err) {
      channelUi[cid] = { msg: err.message, kind: 'err' };
      updateChannelMsg(cid);
    }
  });
}
async function deleteChannel(btn, cid) {
  const ch = channelById(cid);
  if (!ch) return;
  const ok = await confirmDlg({
    title: `删除渠道「${ch.name}」？`,
    text: `将同时删除该渠道的 API Key、已缓存模型（${ch.availableModels.length} 个）与启用模型（${ch.models.length} 个），并自动从切换顺序中移除。此操作不可撤销。`,
    okText: '删除渠道',
    danger: true,
  });
  if (!ok) { restoreFocus(btn); return; }
  await runAction(btn, async () => {
    try {
      await api('/channels/' + encodeURIComponent(cid), { method: 'DELETE' });
      delete channelUi[cid];
      delete channelDraft[cid];
      delete channelCollapsed[cid];
      delete modelUi[cid];
      if (modelChannel === cid) modelChannel = null;
      toast('渠道已删除');
      await loadState();
      syncChannelCards();
      updateTabDots();
      const target = $('#tab-channels [data-act="show-create"]');
      if (target) target.focus();
    } catch (err) {
      channelUi[cid] = { msg: err.message, kind: 'err' };
      updateChannelMsg(cid);
    }
  });
}

/* ============================================================ 7. 模型页 */
function modelBadgesHtml(ch, ui) {
  return `${isLocalBridgeChannel(ch) ? '<span class="badge ok" title="Base URL 指向本机回环地址">本机桥</span>' : ''}
    <span class="badge">前缀 ${esc(ch.prefix)}</span>
    <span class="badge ${ch.hasKey ? 'ok' : 'err'}">${ch.hasKey ? 'Key 已配置' : '未配置 Key'}</span>
    <span class="badge warn" data-dirty ${ui.dirty ? '' : 'hidden'}>未保存</span>`;
}
function renderModels() {
  const sec = $('#tab-models');
  if (!state.channels.length) {
    sec.innerHTML = `
      <div class="page-head"><div><h2>模型</h2><p class="page-sub">只管勾选：选择渠道，勾选要启用的模型并保存。</p></div></div>
      <div class="card"><div class="empty">还没有渠道，请先到「渠道」页新增并测试连接。
        <div class="empty-action"><button type="button" class="btn primary" data-act="goto-channels">去「渠道」页</button></div>
      </div></div>`;
    sec.onclick = (e) => { if (e.target.closest('[data-act="goto-channels"]')) goto('channels'); };
    sec.oninput = null;
    sec.onchange = null;
    return;
  }
  const ch = channelById(modelChannel) || state.channels[0];
  modelChannel = ch.id;
  const ui = ensureModelUi(ch);
  const bar = state.channels.map(c => {
    const cu = ensureModelUi(c);
    const total = poolOf(c, cu).length;
    const on = c.id === ch.id;
    return `<button type="button" class="ch-btn ${on ? 'active' : ''}" data-ch="${esc(c.id)}" aria-pressed="${on}">${esc(c.name)}${isLocalBridgeChannel(c) ? ' · 本机桥' : ''}<span data-ch-count="${esc(c.id)}">${cu.checked.size}/${total}</span></button>`;
  }).join('');
  const fetchInfo = ch.availableFetchedAt ? `模型池更新于 ${esc(fmtTime(ch.availableFetchedAt))}` : '尚未拉取模型列表';
  sec.innerHTML = `
    <div class="page-head"><div><h2>模型</h2><p class="page-sub">只管勾选：选择渠道，勾选要启用的模型并保存。已启用的模型才会被调用并参与额度耗尽自动切换。</p></div></div>
    <div class="ch-bar">${bar}</div>
    ${modelNoticeHtml(ch)}
    <div class="card" data-models-card="${esc(ch.id)}">
      <div class="card-head">
        <h3><span>${esc(ch.name)}</span><span data-badges>${modelBadgesHtml(ch, ui)}</span></h3>
        <span class="addr" data-pool-time>${fetchInfo}</span>
      </div>
      <div class="toolbar model-bar">
        <div class="search-wrap">
          <input type="search" class="search" placeholder="搜索模型 id…" aria-label="搜索模型 id" value="${esc(ui.q)}" autocomplete="off">
          <button type="button" class="icon-btn search-clear" data-act="clear-search" aria-label="清除搜索" title="清除搜索" ${ui.q ? '' : 'hidden'}>×</button>
        </div>
        <select class="sortby" aria-label="排序方式" title="排序方式">
          <option value="default" ${ui.sort === 'default' ? 'selected' : ''}>排序：上游默认</option>
          <option value="name" ${ui.sort === 'name' ? 'selected' : ''}>排序：名称 A→Z</option>
          <option value="cat" ${ui.sort === 'cat' ? 'selected' : ''}>排序：按分类</option>
        </select>
        <label class="onlysel"><input type="checkbox" class="onlySel" ${ui.onlySel ? 'checked' : ''}><span>仅看已选</span></label>
        <div class="toolbar-group" role="group" aria-label="批量选择">
          <button type="button" class="btn sm" data-act="all">全选筛选结果</button>
          <button type="button" class="btn sm" data-act="none">取消筛选结果</button>
        </div>
        <button type="button" class="btn sm" data-act="refresh-models">刷新模型列表</button>
      </div>
      <div class="cats" data-cats role="group" aria-label="按分类筛选"></div>
      <div class="model-list" data-mlist></div>
      <div class="row manual-add">
        <label class="sr-only" for="manualModel">手动添加模型 id</label>
        <input id="manualModel" type="text" name="manual" placeholder="手动添加模型 id，例如 qwen3.6-plus" autocomplete="off">
        <button type="button" class="btn" data-act="add">添加</button>
        <span class="addr">分类由网关识别；勾选并点「保存已启用模型」后生效</span>
      </div>
      <div class="actions-row">
        <div class="actions-main">
          <button type="button" class="btn primary" data-act="save-models">保存已启用模型</button>
          <span class="msg ${ui.kind}" data-msg role="status">${esc(ui.msg)}</span>
        </div>
        <span class="cnt addr" data-count></span>
      </div>
      <div data-passthrough></div>
    </div>`;
  sec.onclick = onModelsClick;
  sec.oninput = onModelsInput;
  sec.onchange = onModelsChange;
  renderModelArea(ch, ui);
  const card = $('[data-models-card]', sec);
  patchPassthrough(ch);
  syncModelDirty(ch, ui);
  updateModelDirtyUi(ch, ui);
}
function patchPassthrough(ch) {
  const box = $('[data-models-card] [data-passthrough]');
  if (!box) return;
  if (!(ch.hasKey) || (ch.models || []).length > 0) { box.innerHTML = ''; return; }
  const avail = (ch.availableModels || []).length;
  if (avail > 0) {
    box.innerHTML = `<div class="notice warn" data-passthrough-notice><span class="notice-text">已拉取 ${avail} 个模型但尚未启用：当前为空模型清单透传模式——带此前缀的任意模型 id 都可直接调用，但不参与额度耗尽自动切换。请勾选模型后点「保存已启用模型」。</span></div>`;
  } else if (isLocalBridgeChannel(ch)) {
    box.innerHTML = `<div class="notice" data-passthrough-notice><span class="notice-text">本机桥当前尚未对外任何模型：请先到栈桥「模型」页勾选要对外模型并保存，再回来点「刷新模型列表」；空模型清单模式下带此前缀的任意模型 id 会透传，但不参与额度耗尽自动切换。</span><button type="button" class="btn sm" data-act="open-bridge" data-url="${esc(bridgeOrigin(ch))}">打开栈桥</button></div>`;
  } else {
    box.innerHTML = `<div class="notice" data-passthrough-notice><span class="notice-text">当前未启用任何模型：该渠道处于透传模式——带此前缀的任意模型 id 都可直接调用，但不参与额度耗尽自动切换。勾选并保存后才会作为正式启用模型参与切换。</span></div>`;
  }
}
function visibleModels(ch, ui) {
  const pool = poolOf(ch, ui);
  const q = ui.q.trim().toLowerCase();
  let base = pool.filter(m => !q || m.toLowerCase().includes(q));
  if (ui.onlySel) base = base.filter(m => ui.checked.has(m));
  return { pool, base };
}
function renderModelArea(ch, ui, { keepScroll = false, keepFocus = false } = {}) {
  const card = $('[data-models-card]');
  if (!card || card.dataset.modelsCard !== ch.id) return;
  const { pool, base } = visibleModels(ch, ui);
  const counts = {};
  for (const m of base) { const c = categoryOf(ch, m); counts[c] = (counts[c] || 0) + 1; }
  const chips = [{ key: 'all', label: '全部', n: base.length }]
    .concat(CATS.filter(c => counts[c.key]).map(c => ({ key: c.key, label: c.label, n: counts[c.key] })));
  if (!chips.some(c => c.key === ui.cat)) ui.cat = 'all';
  const activeEl = document.activeElement;
  const prevCat = keepFocus && activeEl && activeEl.dataset ? activeEl.dataset.cat : null;
  const catsEl = $('[data-cats]', card);
  catsEl.innerHTML = chips.map(c =>
    `<button type="button" class="chip ${ui.cat === c.key ? 'active' : ''}" data-act="cat" data-cat="${c.key}" aria-pressed="${ui.cat === c.key}">${c.label}<span>${c.n}</span></button>`).join('');
  if (prevCat) {
    const b = catsEl.querySelector(`[data-cat="${cssAttr(prevCat)}"]`);
    if (b) b.focus({ preventScroll: true });
  }
  let list = base.filter(m => ui.cat === 'all' || categoryOf(ch, m) === ui.cat);
  if (ui.sort === 'name') {
    list = list.slice().sort((a, b) => a.localeCompare(b, 'en', { numeric: true, sensitivity: 'base' }));
  } else if (ui.sort === 'cat') {
    const order = Object.fromEntries(CATS.map((c, i) => [c.key, i]));
    list = list.slice().sort((a, b) => (order[categoryOf(ch, a)] - order[categoryOf(ch, b)])
      || a.localeCompare(b, 'en', { numeric: true, sensitivity: 'base' }));
  }
  const listEl = $('[data-mlist]', card);
  const prevScroll = listEl.scrollTop;
  listEl.innerHTML = list.length
    ? list.map(m => `<label class="model${ui.checked.has(m) ? ' is-checked' : ''}" title="${esc(m)}"><input type="checkbox" data-model value="${esc(m)}" ${ui.checked.has(m) ? 'checked' : ''}><span>${esc(m)}</span></label>`).join('')
    : `<div class="empty">${pool.length ? '没有匹配的模型' : '暂无模型：点「刷新模型列表」从上游拉取，或手动添加'}</div>`;
  if (keepScroll) listEl.scrollTop = prevScroll;
  $('[data-count]', card).textContent = `共 ${pool.length} 个 · 已选 ${ui.checked.size} 个`;
  const bulk = $('[data-act="all"]', card);
  if (bulk) bulk.textContent = `全选筛选结果（${base.length}）`;
  syncModelDirty(ch, ui);
  updateModelDirtyUi(ch, ui);
}
function updateModelCount(ch, ui) {
  const card = $('[data-models-card]');
  if (!card || card.dataset.modelsCard !== ch.id) return;
  const el = $('[data-count]', card);
  if (el) el.textContent = `共 ${poolOf(ch, ui).length} 个 · 已选 ${ui.checked.size} 个`;
  const chip = $(`#tab-models .ch-btn[data-ch="${cssAttr(ch.id)}"] [data-ch-count]`);
  if (chip) chip.textContent = `${ui.checked.size}/${poolOf(ch, ui).length}`;
}
function updateModelDirtyUi(ch, ui) {
  const card = $('[data-models-card]');
  if (card && card.dataset.modelsCard === ch.id) {
    card.classList.toggle('is-dirty', ui.dirty);
    const b = $('[data-dirty]', card);
    if (b) b.hidden = !ui.dirty;
  }
  updateTabDots();
}
function setModelMsg(ui) {
  const el = $('[data-models-card] [data-msg]');
  if (el) { el.textContent = ui.msg; el.className = 'msg ' + ui.kind; }
}
function switchModelChannel(cid) {
  if (!channelById(cid)) return;
  scrollMem[currentScrollKey] = window.scrollY;
  modelChannel = cid;
  const h = '#/models/' + encodeURIComponent(cid);
  if (location.hash !== h) history.replaceState(null, '', h);
  lastRouteKey = 'models:' + cid;
  currentScrollKey = 'models:' + cid;
  renderModels();
  updateTabDots();
  const y = scrollMem[currentScrollKey] || 0;
  requestAnimationFrame(() => window.scrollTo(0, y));
  const btn = $(`#tab-models .ch-btn[data-ch="${cssAttr(cid)}"]`);
  if (btn) btn.focus({ preventScroll: true });
}
function onModelsInput(e) {
  const t = e.target;
  if (!t.matches || !t.matches('.model-bar .search')) return;
  const ch = channelById(modelChannel);
  if (!ch) return;
  const ui = ensureModelUi(ch);
  ui.q = t.value;
  const c = $('#tab-models .search-clear');
  if (c) c.hidden = !t.value;
  renderModelArea(ch, ui);
}
function onModelsChange(e) {
  const t = e.target;
  const ch = channelById(modelChannel);
  if (!ch) return;
  const ui = ensureModelUi(ch);
  if (t.matches('input[data-model]')) {
    if (t.checked) ui.checked.add(t.value); else ui.checked.delete(t.value);
    const row = t.closest('.model');
    if (row) row.classList.toggle('is-checked', t.checked);
    syncModelDirty(ch, ui);
    updateModelCount(ch, ui);
    updateModelDirtyUi(ch, ui);
    return;
  }
  if (t.matches('.onlySel')) { ui.onlySel = t.checked; renderModelArea(ch, ui); return; }
  if (t.matches('select.sortby')) { ui.sort = t.value; renderModelArea(ch, ui); return; }
}
async function onModelsClick(e) {
  const sec = $('#tab-models');
  const chBtn = e.target.closest('[data-ch]');
  if (chBtn && $('.ch-bar', sec).contains(chBtn)) { switchModelChannel(chBtn.dataset.ch); return; }
  const t = e.target.closest('[data-act]');
  if (!t || !sec.contains(t)) return;
  const act = t.dataset.act;
  if (act === 'goto-channels') { goto('channels'); return; }
  if (act === 'open-bridge') { const u = t.dataset.url; if (u) window.open(u, '_blank', 'noopener'); return; }
  const ch = channelById(modelChannel);
  if (!ch) return;
  const ui = ensureModelUi(ch);
  if (act === 'clean-invalid') {
    await runAction(t, async () => {
      try { await cleanInvalidModels(ch); }
      catch (err) { ui.msg = err.message; ui.kind = 'err'; setModelMsg(ui); }
    });
    return;
  }
  if (act === 'cat') { ui.cat = t.dataset.cat; renderModelArea(ch, ui, { keepFocus: true }); return; }
  if (act === 'all') { visibleModels(ch, ui).base.forEach(m => ui.checked.add(m)); renderModelArea(ch, ui, { keepScroll: true }); return; }
  if (act === 'none') { visibleModels(ch, ui).base.forEach(m => ui.checked.delete(m)); renderModelArea(ch, ui, { keepScroll: true }); return; }
  if (act === 'clear-search') {
    ui.q = '';
    const inp = $('.model-bar .search', sec);
    if (inp) { inp.value = ''; inp.focus(); }
    const c = $('.search-clear', sec);
    if (c) c.hidden = true;
    renderModelArea(ch, ui);
    return;
  }
  if (act === 'add') { addManualModel(ch, ui); return; }
  if (act === 'save-models') {
    await runAction(t, async () => {
      try { await saveModels(ch, ui); }
      catch (err) { ui.msg = err.message; ui.kind = 'err'; setModelMsg(ui); }
    });
    return;
  }
  if (act === 'refresh-models') {
    await runAction(t, async () => {
      ui.msg = '正在请求上游模型列表…'; ui.kind = 'muted'; setModelMsg(ui);
      try {
        const r = await api(`/channels/${encodeURIComponent(ch.id)}/test`, { method: 'POST' });
        if (r.ok) {
          ui.msg = `已刷新模型列表：从 ${r.url} 拉取到 ${r.models.length} 个模型并已缓存（已勾选内容保留，记得保存）`;
          ui.kind = 'ok';
          toast(`拉取到 ${r.models.length} 个模型`);
          const s = await api('/state');
          syncState(s);
          if (modelChannel === ch.id) {
            renderModels();
            const b = $('[data-act="refresh-models"]', $('#tab-models'));
            if (b) b.focus({ preventScroll: true });
          }
        } else {
          ui.msg = '刷新失败：' + r.error; ui.kind = 'err'; setModelMsg(ui);
        }
      } catch (err) {
        ui.msg = err.message; ui.kind = 'err'; setModelMsg(ui);
      }
    });
    return;
  }
}
function addManualModel(ch, ui) {
  const card = $('[data-models-card]');
  const input = $('[name=manual]', card);
  if (!input) return;
  const v = input.value.trim();
  if (!v) { input.focus(); return; }
  if (v.length > 200 || /[\x00-\x1f\x7f]/.test(v)) {
    ui.msg = '模型 id 不合法（不能含控制字符，长度 ≤ 200）'; ui.kind = 'err'; setModelMsg(ui);
    input.focus();
    return;
  }
  const existing = poolOf(ch, ui);
  if (!existing.includes(v)) ui.extra.add(v);
  ui.checked.add(v);
  ui.msg = ''; ui.kind = 'muted'; setModelMsg(ui);
  input.value = '';
  renderModelArea(ch, ui);
  (async () => {
    try {
      const r = await api('/classify?model=' + encodeURIComponent(v));
      const live = channelById(modelChannel);
      if (!live) return;
      live.modelCategories = live.modelCategories || {};
      live.modelCategories[v] = r.category;
      const liveUi = ensureModelUi(live);
      renderModelArea(live, liveUi, { keepScroll: true });
    } catch (_) { /* 分类失败不影响添加 */ }
  })();
}
/* 失效模型清理：只清理渡口自己的 channel.models（PUT 模型接口），不修改栈桥本地桥配置；保存后既有逻辑自动同步 fallback.order */
async function cleanInvalidModels(ch) {
  const missing = invalidModelsOf(ch);
  if (!missing.length) { toast('没有失效模型需要清理'); return; }
  const names = missing.map(m => `${ch.prefix}/${m}`);
  const ok = await confirmDlg({
    title: `清理 ${missing.length} 个失效模型？`,
    text: `以下已启用模型不在最新模型池中：\n${names.join('、')}\n\n将只从渠道「${ch.name}」的已启用模型中移除它们，并同步切换顺序；不会改动栈桥本地桥配置，也不会删除渠道或其它可用模型。`,
    okText: '清理失效模型',
    danger: true,
  });
  if (!ok) return;
  const remaining = (ch.models || []).filter(m => !missing.includes(m));
  const r = await api(`/channels/${encodeURIComponent(ch.id)}/models`, { method: 'PUT', body: JSON.stringify({ models: remaining }) });
  state.channels = state.channels.map(c => c.id === ch.id ? r.channel : c);
  state.fallback = r.fallback;
  if (!strategy.dirty) strategy.order = [...r.fallback.order];
  const liveUi = modelUi[ch.id];
  if (liveUi) {
    liveUi.checked = new Set(r.channel.models || []);
    liveUi.dirty = false;
    liveUi.msg = `已清理 ${missing.length} 个失效模型，切换顺序已同步`;
    liveUi.kind = 'ok';
  }
  channelUi[ch.id] = { msg: `已清理 ${missing.length} 个失效模型`, kind: 'ok' };
  toast(`已清理 ${missing.length} 个失效模型`);
  if (activeTab === 'channels') {
    syncChannelCards();
    patchChannelCard(ch.id, { focusAct: 'test' });
  } else if (activeTab === 'models' && modelChannel === ch.id) {
    renderModels();
  } else {
    syncChannelCards();
  }
  updateTabDots();
}
async function saveModels(ch, ui) {
  const pool = poolOf(ch, ui);
  const models = pool.filter(m => ui.checked.has(m));
  const r = await api(`/channels/${encodeURIComponent(ch.id)}/models`, { method: 'PUT', body: JSON.stringify({ models }) });
  ui.extra = new Set();
  ui.checked = new Set(r.channel.models);
  ui.dirty = false;
  ui.msg = `已保存 ${r.channel.models.length} 个启用模型，切换顺序已同步`;
  ui.kind = 'ok';
  state.channels = state.channels.map(c => c.id === ch.id ? r.channel : c);
  state.fallback = r.fallback;
  if (!strategy.dirty) strategy.order = [...r.fallback.order];
  // 局部更新：徽章 / 消息 / 计数 / 直通提示，不重建列表，保留滚动位置与焦点
  const card = $('[data-models-card]');
  if (card && card.dataset.modelsCard === ch.id) {
    const badges = $('[data-badges]', card);
    if (badges) badges.innerHTML = modelBadgesHtml(r.channel, ui);
    const msg = $('[data-msg]', card);
    if (msg) { msg.textContent = ui.msg; msg.className = 'msg ok'; }
    card.classList.toggle('is-dirty', false);
    patchPassthrough(r.channel);
    updateModelCount(r.channel, ui);
  }
  updateTabDots();
}

/* ============================================================ 8. 切换策略页 */
function groupStrategyOrder(order) {
  const groups = [], map = new Map();
  for (const k of order) {
    const [cid] = splitKey(k);
    if (!map.has(cid)) { const g = { cid, keys: [] }; map.set(cid, g); groups.push(g); }
    map.get(cid).keys.push(k);
  }
  return groups;
}
function flatFromGroups(groups) { return groups.flatMap(g => g.keys); }
function strategyGroups() { return groupStrategyOrder(strategy.order); }
function ensureCollapsed(groups) {
  if (strategy.collapsed === null) {
    strategy.collapsed = new Set();
    if (strategy.order.length > 100) groups.slice(1).forEach(g => strategy.collapsed.add(g.cid));
  }
  for (const cid of [...strategy.collapsed]) if (!groups.some(g => g.cid === cid)) strategy.collapsed.delete(cid);
  return strategy.collapsed;
}
function strategyRowHtml(k, gi, giNum, ki, first, last, isSub) {
  const label = labelForKey(k);
  const idx = isSub ? `${giNum}.${ki + 1}` : String(ki + 1);
  return `<div class="fb-row ${isSub ? 'fb-sub' : 'fb-flat'}" data-key="${esc(k)}" data-ki="${ki}"><span class="fb-idx">${idx}</span><span class="fb-label" title="${esc(label)}">${esc(label)}</span><span class="fb-actions"><button type="button" class="icon-btn" data-act="m-up" data-gi="${gi}" data-ki="${ki}" ${first ? 'disabled' : ''} title="上移" aria-label="上移 ${esc(label)}">▲</button><button type="button" class="icon-btn" data-act="m-down" data-gi="${gi}" data-ki="${ki}" ${last ? 'disabled' : ''} title="下移" aria-label="下移 ${esc(label)}">▼</button></span></div>`;
}
function subsHtml(g, gi) {
  return g.keys.map((k, ki) => strategyRowHtml(k, gi, gi + 1, ki, ki === 0, ki === g.keys.length - 1, true)).join('');
}
function groupName(g) { const ch = channelById(g.cid); return ch ? ch.name : g.cid; }
function strategyGroupHtml(g, gi, total, isCollapsed) {
  const ch = channelById(g.cid);
  const displayName = groupName(g);
  const name = ch ? `${ch.name}（前缀 ${ch.prefix}）` : g.cid;
  const flag = !ch ? '渠道已不存在' : (!ch.enabled ? '渠道已停用，运行时会跳过' : (!ch.hasKey ? '未配置 Key，运行时会跳过' : ''));
  const sub = isCollapsed ? '' : `<div class="fb-subs">${subsHtml(g, gi)}</div>`;
  return `<div class="fb-group${isCollapsed ? ' is-collapsed' : ''}" data-gi="${gi}" data-gcid="${esc(g.cid)}">
    <div class="fb-row fb-head">
      <button type="button" class="icon-btn fb-toggle" data-act="toggle-group" data-gi="${gi}" aria-expanded="${isCollapsed ? 'false' : 'true'}" aria-label="${isCollapsed ? '展开' : '折叠'}渠道 ${esc(displayName)} 的分组" title="${isCollapsed ? '展开' : '折叠'}"><span class="chev" aria-hidden="true">▾</span></button>
      <span class="fb-idx">${gi + 1}</span>
      <span class="fb-name">${esc(name)} ${flag ? `<span class="badge warn">${esc(flag)}</span>` : ''}<span class="badge fb-gcount" ${isCollapsed ? '' : 'hidden'}>${g.keys.length} 个模型</span></span>
      <span class="fb-actions">
        <button type="button" class="icon-btn" data-act="g-up" data-gi="${gi}" ${gi === 0 ? 'disabled' : ''} title="整个渠道上移" aria-label="上移渠道 ${esc(displayName)}">▲</button>
        <button type="button" class="icon-btn" data-act="g-down" data-gi="${gi}" ${gi === total - 1 ? 'disabled' : ''} title="整个渠道下移" aria-label="下移渠道 ${esc(displayName)}">▼</button>
      </span>
    </div>
    ${sub}
  </div>`;
}
function strategyListHtml(view, groups, collapsed) {
  if (!strategy.order.length) return '<div class="empty">还没有已启用的模型。请先到「渠道」页对接并测试连接，再到「模型」页勾选要启用的模型并保存。</div>';
  if (view === 'channel') return groups.map((g, gi) => strategyGroupHtml(g, gi, groups.length, collapsed.has(g.cid))).join('');
  return strategy.order.map((k, i) => strategyRowHtml(k, -1, -1, i, i === 0, i === strategy.order.length - 1, false)).join('');
}
function renderStrategy(focusSel) {
  const sec = $('#tab-strategy');
  const on = !!state.autoFallback;
  const view = strategy.view;
  const groups = strategyGroups();
  const collapsed = ensureCollapsed(groups);
  const interleaved = view === 'channel' && flatFromGroups(groups).join('\n') !== strategy.order.join('\n');
  const opts = [];
  for (const c of state.channels) {
    for (const m of (c.models || [])) {
      const v = `${c.prefix}/${m}`;
      opts.push(`<option value="${esc(v)}" ${strategy.preview === v ? 'selected' : ''}>${esc(v)}${c.enabled ? '' : '（渠道停用）'}</option>`);
    }
  }
  sec.innerHTML = `
    <div class="page-head"><div><h2>切换策略</h2><p class="page-sub">一张有序表、两种编辑视图；额度耗尽时按顺序向后面的候选尝试，只向后、不环绕。</p></div></div>
    <div class="card">
      <div class="card-head">
        <h3><span>额度耗尽自动切换</span> <span class="badge ${on ? 'ok' : ''}" data-auto-badge>${on ? '已开启' : '已关闭'}</span></h3>
        <label class="switch"><input type="checkbox" id="autoFallback" ${on ? 'checked' : ''}><span>启用</span></label>
      </div>
      <details class="rule-details"><summary>规则说明</summary>
        <div class="rule-text">开启后：当某个模型返回「额度耗尽 / 限流」类错误（HTTP 402、429，或 4xx 错误体含额度特征，如腾讯云 401008），且尚未向客户端输出任何内容时，按下方顺序表中该模型之后的位置依次尝试下一个可用候选（同分类；渠道需启用且有 Key；模型需已启用）。生图 / 视频 / 3D / 语音 / 向量模型不参与。</div>
      </details>
    </div>
    <div class="card" data-order-card>
      <div class="card-head">
        <h3><span>切换顺序</span> <span class="badge" data-order-count>${strategy.order.length} 个已启用模型</span></h3>
        <div class="seg" role="group" aria-label="编辑视图">
          <button type="button" class="btn sm ${view === 'channel' ? 'active' : ''}" data-act="view-channel" aria-pressed="${view === 'channel'}">按渠道</button>
          <button type="button" class="btn sm ${view === 'model' ? 'active' : ''}" data-act="view-model" aria-pressed="${view === 'model'}">按模型</button>
        </div>
      </div>
      <div class="action-bar" data-action-bar>
        <span class="action-bar-info">
          <span class="badge warn" data-dirty ${strategy.dirty ? '' : 'hidden'}>有未保存修改</span>
          <span class="msg ${strategy.kind}" data-order-msg role="status">${esc(strategy.msg)}</span>
        </span>
        <span class="action-bar-btns">
          <button type="button" class="btn sm ghost" data-act="reset-order" ${strategy.dirty ? '' : 'hidden'}>重置为已保存顺序</button>
          <button type="button" class="btn primary" data-act="save-order">保存切换顺序</button>
        </span>
      </div>
      <div class="msg muted order-hint">${view === 'channel'
        ? '按渠道视图：可整组上移 / 下移渠道，也可调整渠道内模型顺序。'
        : '按模型视图：平铺全部已启用模型，直接调整优先级。'} 两个视图编辑的是同一份顺序表；失败后只往后找，不环绕。</div>
      ${interleaved ? '<div class="notice warn" data-interleaved><span class="notice-text">当前顺序在「按模型」视图中是跨渠道交错的（同一渠道的模型被其它渠道隔开）。在「按渠道」视图中调整或保存，会按渠道分组重排为连续块。</span></div>' : ''}
      <div class="fb-list" data-fb-list></div>
      <div class="msg muted order-foot">保存时：新启用但未列入的模型按渠道顺序追加到末尾；已删除渠道 / 取消启用的模型自动剔除。</div>
    </div>
    <div class="card" data-preview-card>
      <div class="card-head"><h3>生效顺序预览</h3></div>
      <div class="row preview-controls">
        <label class="sr-only" for="fbPreviewModel">选择要预览的已启用模型</label>
        <select id="fbPreviewModel" class="sortby" aria-label="选择要预览的已启用模型">${opts.length ? opts.join('') : '<option value="">（没有已启用模型）</option>'}</select>
        <button type="button" class="btn" data-act="preview">预览候选</button>
        <span class="msg muted preview-hint">基于已保存的顺序，用与网关运行时同一套算法计算；修改顺序保存后自动更新。</span>
      </div>
      <div id="fbPreviewOut" class="preview-out" aria-live="polite"></div>
    </div>`;
  sec.onclick = onStrategyClick;
  sec.onchange = onStrategyChange;
  renderPreview();
  fillStrategyList($('[data-fb-list]', sec));
  if (focusSel) { const b = $(focusSel, sec); if (b) b.focus({ preventScroll: true }); }
}
/* 大列表分帧上屏：≤150 行同步渲染；超过时先铺分组外壳（或先铺空列表），随后每帧最多搬运 200 行。
   原因：一次布局 500+ 行会把切页签帧推到 50ms 以上；分帧后每帧只做一小段布局。
   数据模型 strategy.order 始终是唯一事实来源；分帧未完成期间若操作需要完整 DOM，
   moveStrategyRow / moveStrategyGroup 会走整组重建兜底。 */
const PAINT_SYNC_MAX = 150, PAINT_CHUNK = 200;
let paintSeq = 0;
function finishStrategyScroll() {
  if (pendingStrategyScroll == null) return;
  const y = pendingStrategyScroll;
  pendingStrategyScroll = null;
  // 分帧上屏完成后补一次滚动恢复（进入时页面还不够高，先前的 scrollTo 会被浏览器截断）
  if (activeTab === 'strategy') requestAnimationFrame(() => window.scrollTo(0, y));
}
function fillStrategyList(list) {
  if (!list) return;
  const seq = ++paintSeq;
  const view = strategy.view;
  const groups = strategyGroups();
  const collapsed = ensureCollapsed(groups);
  if (!strategy.order.length) {
    list.innerHTML = '<div class="empty">还没有已启用的模型。请先到「渠道」页对接并测试连接，再到「模型」页勾选要启用的模型并保存。</div>';
    finishStrategyScroll();
    return;
  }
  const totalRows = view === 'channel'
    ? groups.reduce((n, g) => n + (collapsed.has(g.cid) ? 0 : g.keys.length), 0)
    : strategy.order.length;
  const html = strategyListHtml(view, groups, collapsed);
  if (totalRows <= PAINT_SYNC_MAX) { list.innerHTML = html; finishStrategyScroll(); return; }
  // 第一步放到下一个宏任务：让切页签这一帧只绘制外壳（页头/卡片/空列表），解析与入页在下一任务里做
  const first = () => {
    if (seq !== paintSeq || !list.isConnected) return;
    const tpl = document.createElement('template');
    tpl.innerHTML = html;
    const batches = []; // [parent, rows[]]：按渠道时 parent 为各 .fb-subs（随组外壳先入页），按模型时 parent 为 list 本身
    const shells = document.createDocumentFragment();
    if (view === 'channel') {
      for (const gEl of [...tpl.content.children]) {
        const subs = gEl.querySelector('.fb-subs');
        if (subs && subs.children.length) {
          const rows = [...subs.children];
          for (const r of rows) r.remove();
          batches.push([subs, rows]);
        }
        shells.appendChild(gEl);
      }
      list.appendChild(shells);
    } else {
      batches.push([list, [...tpl.content.children]]);
    }
    let bi = 0, ri = 0;
    const pump = () => {
      if (seq !== paintSeq || !list.isConnected) return;
      let budget = PAINT_CHUNK;
      while (bi < batches.length && budget > 0) {
        const [parent, rows] = batches[bi];
        if (parent !== list && !parent.isConnected) { bi++; ri = 0; continue; } // 所在分组已折叠/移除
        const frag = document.createDocumentFragment();
        while (ri < rows.length && budget > 0) { frag.appendChild(rows[ri++]); budget--; }
        parent.appendChild(frag);
        if (ri >= rows.length) { bi++; ri = 0; }
      }
      if (bi < batches.length) requestAnimationFrame(pump);
      else finishStrategyScroll();
    };
    requestAnimationFrame(pump); // 本帧只铺外壳，行从下一帧开始搬运
  };
  setTimeout(first, 0);
}
function renderStrategyList() {
  const list = $('#tab-strategy [data-fb-list]');
  if (!list) return;
  fillStrategyList(list);
}
function updateStrategyChrome() {
  const sec = $('#tab-strategy');
  if (!sec) return;
  const dirtyBadge = $('[data-dirty]', sec);
  if (dirtyBadge) dirtyBadge.hidden = !strategy.dirty;
  const resetBtn = $('[data-act="reset-order"]', sec);
  if (resetBtn) resetBtn.hidden = !strategy.dirty;
  const msgEl = $('[data-order-msg]', sec);
  if (msgEl) { msgEl.textContent = strategy.msg; msgEl.className = 'msg ' + strategy.kind; }
  const groups = strategyGroups();
  const interleaved = strategy.view === 'channel' && flatFromGroups(groups).join('\n') !== strategy.order.join('\n');
  const old = $('[data-interleaved]', sec);
  const hint = $('.order-hint', sec);
  if (interleaved && !old && hint) {
    const d = document.createElement('div');
    d.className = 'notice warn';
    d.dataset.interleaved = '1';
    d.innerHTML = '<span class="notice-text">当前顺序在「按模型」视图中是跨渠道交错的（同一渠道的模型被其它渠道隔开）。在「按渠道」视图中调整或保存，会按渠道分组重排为连续块。</span>';
    hint.after(d);
  } else if (!interleaved && old) {
    old.remove();
  }
  const cnt = $('[data-order-count]', sec);
  if (cnt) cnt.textContent = `${strategy.order.length} 个已启用模型`;
  renderPreview();
  updateTabDots();
}
function patchStrategyGroup(gi, opts = {}) {
  const list = $('#tab-strategy [data-fb-list]');
  if (!list) return;
  const groups = strategyGroups();
  const g = groups[gi];
  if (!g) return;
  const collapsed = ensureCollapsed(groups);
  const old = list.querySelector(`.fb-group[data-gi="${gi}"]`);
  if (!old) return;
  const tpl = document.createElement('div');
  tpl.innerHTML = strategyGroupHtml(g, gi, groups.length, collapsed.has(g.cid)).trim();
  const fresh = tpl.firstElementChild;
  old.replaceWith(fresh);
  let target = opts.focusSel ? fresh.querySelector(opts.focusSel) : null;
  if (!target || target.disabled) {
    target = fresh.querySelector('[data-act="m-up"]:not([disabled]), [data-act="m-down"]:not([disabled])');
  }
  restoreFocus(target);
  if (opts.flashKey) {
    const row = fresh.querySelector(`.fb-row[data-key="${cssAttr(opts.flashKey)}"]`);
    if (row) { row.classList.add('just-moved'); setTimeout(() => row.classList.remove('just-moved'), 560); }
  }
}
function focusRowButton(row, act) {
  const b1 = row.querySelector(`[data-act="${act}"]`);
  if (b1 && !b1.disabled) { b1.focus({ preventScroll: true }); return; }
  const other = row.querySelector(`[data-act="${act === 'm-up' ? 'm-down' : 'm-up'}"]`);
  if (other && !other.disabled) other.focus({ preventScroll: true });
}
function refreshFlatRow(row, idx, total) {
  row.dataset.ki = idx;
  const idxEl = row.querySelector('.fb-idx');
  if (idxEl) idxEl.textContent = String(idx + 1);
  for (const act of ['m-up', 'm-down']) {
    const b = row.querySelector(`[data-act="${act}"]`);
    if (!b) continue;
    b.dataset.ki = idx;
    b.disabled = act === 'm-up' ? idx === 0 : idx === total - 1;
  }
}
function switchStrategyView(view) {
  if (strategy.view === view) return;
  strategy.view = view;
  const h = '#/strategy?view=' + view;
  if (location.hash !== h) history.replaceState(null, '', h);
  lastRouteKey = 'strategy:' + view;
  renderStrategy(`[data-act="view-${view}"]`);
}
/* 展开/折叠只动该组的 .fb-subs 与表头状态，不重建整组（500 行时也不卡主线程） */
function toggleStrategyGroup(gi) {
  const groups = strategyGroups();
  const g = groups[gi];
  if (!g) return;
  const set = ensureCollapsed(groups);
  const list = $('#tab-strategy [data-fb-list]');
  if (!list) return;
  const collapse = !set.has(g.cid);
  const groupEl = list.querySelector(`.fb-group[data-gi="${gi}"]`);
  if (!groupEl) { // 分帧上屏尚未开始：先记账展开/折叠状态，再重排一次
    if (collapse) set.add(g.cid); else set.delete(g.cid);
    fillStrategyList(list);
    return;
  }
  const toggle = $('[data-act="toggle-group"]', groupEl);
  const badge = $('.fb-gcount', groupEl);
  const head = $('.fb-head', groupEl);
  if (collapse) {
    set.add(g.cid);
    groupEl.classList.add('is-collapsed');
    const subs = $('.fb-subs', groupEl);
    if (subs) subs.remove();
  } else {
    set.delete(g.cid);
    groupEl.classList.remove('is-collapsed');
    const div = document.createElement('div');
    div.className = 'fb-subs';
    div.innerHTML = subsHtml(g, gi);
    if (head) head.after(div);
  }
  const label = `${collapse ? '展开' : '折叠'}渠道 ${groupName(g)} 的分组`;
  if (toggle) {
    toggle.setAttribute('aria-expanded', collapse ? 'false' : 'true');
    toggle.setAttribute('aria-label', label);
    toggle.title = collapse ? '展开' : '折叠';
  }
  if (badge) badge.hidden = !collapse;
  restoreFocus(toggle);
}
function refreshChannelGroup(el, gi, total) {
  el.dataset.gi = gi;
  for (const n of el.querySelectorAll('[data-gi]')) n.dataset.gi = gi;
  const hidx = el.querySelector('.fb-head .fb-idx');
  if (hidx) hidx.textContent = String(gi + 1);
  const up = el.querySelector('.fb-head [data-act="g-up"]');
  const down = el.querySelector('.fb-head [data-act="g-down"]');
  if (up) up.disabled = gi === 0;
  if (down) down.disabled = gi === total - 1;
  for (const row of el.querySelectorAll('.fb-subs .fb-sub')) {
    const i = row.querySelector('.fb-idx');
    if (i) i.textContent = `${gi + 1}.${Number(row.dataset.ki) + 1}`;
  }
}
function moveStrategyGroup(gi, delta, act) {
  const groups = strategyGroups();
  const nj = gi + delta;
  if (nj < 0 || nj >= groups.length) return;
  [groups[gi], groups[nj]] = [groups[nj], groups[gi]];
  strategy.order = flatFromGroups(groups);
  strategy.dirty = true;
  strategy.msg = '';
  strategy.kind = 'muted';
  const list = $('#tab-strategy [data-fb-list]');
  const a = list && list.querySelector(`.fb-group[data-gi="${gi}"]`);
  const b = list && list.querySelector(`.fb-group[data-gi="${nj}"]`);
  if (a && b) {
    // 相邻整组交换：直接移动两个节点并刷新序号/边界按钮，不重建整个列表
    if (delta > 0) list.insertBefore(b, a); else list.insertBefore(a, b);
    refreshChannelGroup(a, nj, groups.length);
    refreshChannelGroup(b, gi, groups.length);
    const sec = $('#tab-strategy');
    const altAct = act === 'g-up' ? 'g-down' : 'g-up';
    let target = $(`[data-act="${act}"][data-gi="${nj}"]`, sec);
    if (target && target.disabled) target = $(`[data-act="${altAct}"][data-gi="${nj}"]`, sec);
    if (target && !target.disabled) target.focus({ preventScroll: true });
    const head = $(`.fb-group[data-gi="${nj}"] .fb-head`, sec);
    if (head) { head.classList.add('just-moved'); setTimeout(() => head.classList.remove('just-moved'), 560); }
    updateStrategyChrome();
    return;
  }
  renderStrategyList();
  // 兜底路径：列表分帧上屏，等下一帧外壳入页后再恢复焦点
  requestAnimationFrame(() => {
    const sec = $('#tab-strategy');
    const altAct = act === 'g-up' ? 'g-down' : 'g-up';
    let target = $(`[data-act="${act}"][data-gi="${nj}"]`, sec);
    if (target && target.disabled) target = $(`[data-act="${altAct}"][data-gi="${nj}"]`, sec);
    if (target && !target.disabled) target.focus({ preventScroll: true });
    const head = $(`.fb-group[data-gi="${nj}"] .fb-head`, sec);
    if (head) { head.classList.add('just-moved'); setTimeout(() => head.classList.remove('just-moved'), 560); }
  });
  updateStrategyChrome();
}
function refreshChannelRow(row, gi, idx, total) {
  row.dataset.ki = idx;
  const idxEl = row.querySelector('.fb-idx');
  if (idxEl) idxEl.textContent = `${gi + 1}.${idx + 1}`;
  for (const b of row.querySelectorAll('.fb-actions .icon-btn')) {
    b.dataset.ki = idx;
    b.disabled = b.dataset.act === 'm-up' ? idx === 0 : idx === total - 1;
  }
}
function moveStrategyRow(gi, ki, delta, act) {
  if (gi >= 0) {
    const groups = strategyGroups();
    const g = groups[gi];
    if (!g) return;
    const nk = ki + delta;
    if (nk < 0 || nk >= g.keys.length) return;
    const subs = $(`#tab-strategy [data-fb-list] .fb-group[data-gi="${gi}"] .fb-subs`);
    const rows = subs ? [...subs.children].filter(el => el.classList.contains('fb-sub')) : [];
    const a = rows[ki], b = rows[nk];
    [g.keys[ki], g.keys[nk]] = [g.keys[nk], g.keys[ki]];
    strategy.order = flatFromGroups(groups);
    strategy.dirty = true;
    strategy.msg = '';
    strategy.kind = 'muted';
    if (subs && a && b) {
      // 只交换这两行的 DOM 并刷新序号/边界，不重建整组
      if (delta > 0) subs.insertBefore(b, a); else subs.insertBefore(a, b);
      refreshChannelRow(a, gi, nk, g.keys.length);
      refreshChannelRow(b, gi, ki, g.keys.length);
      focusRowButton(a, act);
      a.classList.add('just-moved');
      setTimeout(() => a.classList.remove('just-moved'), 560);
      updateStrategyChrome();
      return;
    }
    patchStrategyGroup(gi, { focusSel: `[data-act="${act}"][data-gi="${gi}"][data-ki="${nk}"]`, flashKey: g.keys[nk] });
    updateStrategyChrome();
    return;
  }
  const list = $('#tab-strategy [data-fb-list]');
  if (!list) return;
  const rows = [...list.children].filter(el => el.classList.contains('fb-row'));
  const i = ki, j = ki + delta;
  if (i < 0 || i >= rows.length || j < 0 || j >= rows.length) return;
  const a = rows[i], b = rows[j];
  if (!a || !b) return;
  const arr = [...strategy.order];
  [arr[i], arr[j]] = [arr[j], arr[i]];
  strategy.order = arr;
  strategy.dirty = true;
  strategy.msg = '';
  strategy.kind = 'muted';
  if (j > i) list.insertBefore(b, a); else list.insertBefore(a, b);
  refreshFlatRow(a, j, arr.length);
  refreshFlatRow(b, i, arr.length);
  focusRowButton(a, act);
  a.classList.add('just-moved');
  setTimeout(() => a.classList.remove('just-moved'), 560);
  updateStrategyChrome();
}
async function saveStrategyOrder(btn) {
  const order = strategy.view === 'channel' ? flatFromGroups(strategyGroups()) : strategy.order;
  await runAction(btn, async () => {
    try {
      const r = await api('/fallback', { method: 'PUT', body: JSON.stringify({ order }) });
      strategy.order = [...r.order];
      strategy.dirty = false;
      state.fallback = { order: [...r.order] };
      strategy.msg = `已保存 ${r.order.length} 项切换顺序`;
      strategy.kind = 'ok';
      renderStrategyList();
      updateStrategyChrome();
      if (strategy.preview) loadPreview(strategy.preview);
      const b = $('[data-act="save-order"]', $('#tab-strategy'));
      if (b) b.focus({ preventScroll: true });
    } catch (err) {
      strategy.msg = err.message;
      strategy.kind = 'err';
      updateStrategyChrome();
    }
  });
}
function resetStrategyOrder() {
  strategy.order = [...((state.fallback && state.fallback.order) || [])];
  strategy.dirty = false;
  strategy.msg = '已重置为已保存顺序';
  strategy.kind = 'muted';
  renderStrategy('[data-act="save-order"]');
}
async function toggleAutoFallback(sw) {
  if (sw.dataset.busy === '1') { sw.checked = !!state.autoFallback; return; }
  sw.dataset.busy = '1';
  sw.setAttribute('aria-busy', 'true');
  const want = sw.checked;
  try {
    const r = await api('/settings', { method: 'PUT', body: JSON.stringify({ auto_fallback: want }) });
    state.autoFallback = r.autoFallback;
    const badge = $('[data-auto-badge]', $('#tab-strategy'));
    if (badge) {
      badge.textContent = r.autoFallback ? '已开启' : '已关闭';
      badge.className = 'badge ' + (r.autoFallback ? 'ok' : '');
    }
    toast(r.autoFallback ? '已开启额度耗尽自动切换' : '已关闭自动切换');
  } catch (err) {
    sw.checked = !want;
    toast(err.message, 'err');
  } finally {
    delete sw.dataset.busy;
    sw.removeAttribute('aria-busy');
  }
}
function onStrategyChange(e) {
  if (e.target.id === 'autoFallback') { toggleAutoFallback(e.target); return; }
  if (e.target.id === 'fbPreviewModel') { strategy.preview = e.target.value; loadPreview(strategy.preview); return; }
}
async function onStrategyClick(e) {
  const sec = $('#tab-strategy');
  const t = e.target.closest('[data-act]');
  if (!t || !sec.contains(t)) return;
  const act = t.dataset.act;
  if (act === 'view-channel' || act === 'view-model') { switchStrategyView(act === 'view-channel' ? 'channel' : 'model'); return; }
  if (act === 'toggle-group') { toggleStrategyGroup(Number(t.dataset.gi)); return; }
  if (act === 'g-up' || act === 'g-down') { moveStrategyGroup(Number(t.dataset.gi), act === 'g-up' ? -1 : 1, act); return; }
  if (act === 'm-up' || act === 'm-down') { moveStrategyRow(Number(t.dataset.gi), Number(t.dataset.ki), act === 'm-up' ? -1 : 1, act); return; }
  if (act === 'save-order') { await saveStrategyOrder(t); return; }
  if (act === 'reset-order') { resetStrategyOrder(); return; }
  if (act === 'preview') {
    const sel = $('#fbPreviewModel');
    strategy.preview = sel ? sel.value : '';
    loadPreview(strategy.preview);
    return;
  }
  if (act === 'pv-more') {
    strategy.previewOpen = !strategy.previewOpen;
    renderPreview();
    const b = $('[data-act="pv-more"]', sec);
    if (b) b.focus({ preventScroll: true });
    return;
  }
  if (act === 'pv-copy') { copyPreview(); return; }
}
let previewSeq = 0;
async function loadPreview(model) {
  strategy.preview = model || '';
  const prevModel = strategy.previewRes && strategy.previewRes.model;
  if (prevModel !== strategy.preview) strategy.previewOpen = false;
  const seq = ++previewSeq;
  if (!strategy.preview) {
    strategy.previewRes = { model: '', loading: false, data: null, error: '' };
    renderPreview();
    return;
  }
  strategy.previewRes = { model: strategy.preview, loading: true, data: null, error: '' };
  renderPreview();
  try {
    const r = await api('/fallback/preview?model=' + encodeURIComponent(strategy.preview));
    if (seq !== previewSeq) return;
    strategy.previewRes = { model: strategy.preview, loading: false, data: r, error: '' };
  } catch (err) {
    if (seq !== previewSeq) return;
    strategy.previewRes = { model: strategy.preview, loading: false, data: null, error: err.message };
  }
  renderPreview();
}
function renderPreview() {
  const out = $('#fbPreviewOut');
  if (!out) return;
  const res = strategy.previewRes;
  if (!res) {
    out.innerHTML = '<div class="msg muted">选择已启用模型后点「预览候选」查看候选顺序。</div>';
    return;
  }
  const stale = strategy.dirty
    ? '<div class="notice warn pv-stale"><span class="notice-text">顺序已修改但尚未保存：下方仍是上次保存顺序的结果，保存后会自动更新预览。</span></div>'
    : '';
  if (res.loading) { out.innerHTML = stale + '<div class="msg muted">正在按已保存顺序计算候选…</div>'; return; }
  if (res.error) { out.innerHTML = stale + `<div class="msg err" role="alert">${esc(res.error)}</div>`; return; }
  const r = res.data || {};
  const model = res.model || strategy.preview || '';
  const cands = Array.isArray(r.candidates) ? r.candidates : [];
  if (!cands.length) {
    out.innerHTML = `${stale}<div class="msg muted">${esc(model)}：当前没有可切换的候选${r.reason ? '（' + esc(r.reason) + '）' : ''}</div>`;
    return;
  }
  const limit = 8;
  const expanded = strategy.previewOpen || cands.length <= limit;
  const shown = expanded ? cands : cands.slice(0, limit);
  const chips = shown.map((c, i) => `<span class="pv-chip"><i>${i + 1}</i><code>${esc(c)}</code></span>`).join('');
  const more = cands.length > limit
    ? `<button type="button" class="btn sm ghost" data-act="pv-more">${expanded ? '收起' : `展开其余 ${cands.length - limit} 个`}</button>`
    : '';
  out.innerHTML = `${stale}
    <div class="pv-title"><code class="inline">${esc(model)}</code><span>额度耗尽时，将依次尝试：</span><span class="pv-muted">共 ${cands.length} 个候选</span>
      <button type="button" class="btn sm ghost" data-act="pv-copy">复制顺序</button></div>
    <div class="pv-chips">${chips}${more}</div>`;
}
function copyPreview() {
  const res = strategy.previewRes;
  const cands = (res && res.data && res.data.candidates) || [];
  if (!cands.length) return;
  copyText(`${res.model} 额度耗尽时，将依次尝试：${cands.join(' → ')}`);
}

/* ============================================================ 9. 网关页 */
function demoModel() {
  if (!state) return null;
  for (const c of state.channels) {
    if (c.enabled && c.hasKey && (c.models || []).length) return `${c.prefix}/${c.models[0]}`;
  }
  return null;
}
function maskKey(k) {
  const s = String(k || '');
  if (s.length <= 12) return '••••••••';
  return s.slice(0, 8) + '••••••••' + s.slice(-4);
}
function renderGateway() {
  const sec = $('#tab-gateway');
  const base = state.listen;
  const key = state.gatewayKey;
  const demo = demoModel();
  const modelExample = demo || '<模型id>';
  const keyText = gwState.keyVisible ? key : maskKey(key);
  const exOpenai = `from openai import OpenAI\n\nclient = OpenAI(base_url="${base}/v1", api_key="${key}")\nresp = client.chat.completions.create(\n    model="${modelExample}",\n    messages=[{"role": "user", "content": "你好"}],\n    stream=True,\n)`;
  const exClaude = `$env:ANTHROPIC_BASE_URL = "${base}"\n$env:ANTHROPIC_AUTH_TOKEN = "${key}"\nclaude --model "${modelExample}"`;
  const exCurl = `curl.exe ${base}/v1/chat/completions \\\n  -H "Authorization: Bearer ${key}" -H "Content-Type: application/json" \\\n  -d '{"model":"${modelExample}","messages":[{"role":"user","content":"你好"}]}'`;
  const exTrae = `Trae CN：设置 → 模型 → 添加模型 → 自定义模型\nAPI 格式：OpenAI Chat Completions\n请求地址：${base}/v1\n模型 ID：${modelExample}\nAPI Key：渡口网关 Key（上方「网关 Key」，点显示/复制）\n\n说明：Trae 是渡口的下游消费方，不是渡口渠道；Trae 内置模型不在此管理。`;
  sec.innerHTML = `
    <div class="page-head"><div><h2>网关</h2><p class="page-sub">把接入地址与网关 Key 填进客户端，即可通过本服务调用已启用的模型。</p></div></div>
    ${demo ? '' : '<div class="notice warn"><span class="notice-text">当前还没有可用的示例模型：请先到「渠道」页配置 API Key，并在「模型」页勾选保存至少一个已启用模型。</span><button type="button" class="btn sm" data-act="goto-channels">去渠道页</button></div>'}
    <div class="card">
      <div class="card-head"><h3>接入信息</h3></div>
      <div class="kv"><span class="k">OpenAI 兼容 Base URL</span><code class="inline">${esc(base)}/v1</code><button type="button" class="btn sm" data-copy="${esc(base + '/v1')}">复制</button></div>
      <div class="kv"><span class="k">Anthropic Base URL</span><code class="inline">${esc(base)}</code><button type="button" class="btn sm" data-copy="${esc(base)}">复制</button></div>
      <div class="kv"><span class="k">网关 Key（客户端填这个）</span>
        <code class="inline${gwState.keyVisible ? '' : ' is-masked'}" id="gwKey">${esc(keyText)}</code>
        <span class="key-actions">
          <button type="button" class="btn sm" data-act="toggle-key" aria-pressed="${!gwState.keyVisible}">${gwState.keyVisible ? '隐藏' : '显示'}</button>
          <button type="button" class="btn sm" data-copy="${esc(key)}">复制</button>
          <button type="button" class="btn sm danger" id="rotateKey">轮换</button>
        </span>
      </div>
      <div class="msg muted kv-note">网关 Key 由本服务首次启动自动生成，用于给本机客户端鉴权；填进下方示例里的 api_key / ANTHROPIC_AUTH_TOKEN。${demo ? `示例使用当前可用模型：<code class="inline">${esc(demo)}</code>` : ''}</div>
    </div>
    <div class="card">
      <div class="card-head"><h3>客户端接入示例</h3></div>
      <div class="code-block">
        <div class="code-head"><span class="code-label">OpenAI SDK（Python）</span><button type="button" class="btn sm" data-copy="${esc(exOpenai)}">复制</button></div>
        <pre>${esc(exOpenai)}</pre>
      </div>
      <div class="code-block">
        <div class="code-head"><span class="code-label">Claude Code（PowerShell）</span><button type="button" class="btn sm" data-copy="${esc(exClaude)}">复制</button></div>
        <pre>${esc(exClaude)}</pre>
      </div>
      <div class="code-block">
        <div class="code-head"><span class="code-label">curl（Windows 自带 curl.exe）</span><button type="button" class="btn sm" data-copy="${esc(exCurl)}">复制</button></div>
        <pre>${esc(exCurl)}</pre>
      </div>
      <div class="code-block">
        <div class="code-head"><span class="code-label">Trae CN（自定义模型，经渡口接入）</span><button type="button" class="btn sm" data-copy="${esc(exTrae)}">复制</button></div>
        <pre>${esc(exTrae)}</pre>
      </div>
    </div>`;
  sec.onclick = onGatewayClick;
}
async function onGatewayClick(e) {
  const sec = $('#tab-gateway');
  const copyBtn = e.target.closest('[data-copy]');
  if (copyBtn && sec.contains(copyBtn)) { copyText(copyBtn.dataset.copy); return; }
  if (e.target.closest('#rotateKey')) { await rotateGatewayKey(); return; }
  const t = e.target.closest('[data-act]');
  if (!t) return;
  if (t.dataset.act === 'goto-channels') { goto('channels'); return; }
  if (t.dataset.act === 'toggle-key') {
    gwState.keyVisible = !gwState.keyVisible;
    renderGateway();
    const b = $('[data-act="toggle-key"]', sec);
    if (b) b.focus({ preventScroll: true });
  }
}
async function rotateGatewayKey() {
  const btn = $('#rotateKey');
  if (!btn || btn.dataset.busy === '1') return;
  const ok = await confirmDlg({
    title: '轮换网关 Key？',
    text: '轮换后旧 Key 立即失效，各客户端需要改成新 Key；页面上的示例会自动更新。',
    okText: '轮换 Key',
    danger: true,
  });
  if (!ok) { restoreFocus(btn); return; }
  await runAction(btn, async () => {
    try {
      const r = await api('/gateway-key/rotate', { method: 'POST' });
      state.gatewayKey = r.gatewayKey;
      toast('已轮换');
      renderGateway();
      const nb = $('#rotateKey');
      if (nb) nb.focus({ preventScroll: true });
    } catch (err) {
      toast(err.message, 'err');
    }
  });
}

/* ============================================================ 10. 用量页 */
function endpointLabel(ep) {
  const s = String(ep || '');
  if (s.endsWith('/chat/completions')) return 'chat';
  if (s.endsWith('/count_tokens')) return 'count';
  if (s.endsWith('/messages')) return 'messages';
  return s || '—';
}
function channelNameById(id) {
  const ch = state && state.channels.find(c => c.id === id);
  if (ch) return ch.name;
  const row = usageUi.items.find(it => it.channel === id && it.channel_name);
  return (row && row.channel_name) || id || '—';
}
function channelColorIdx(id) {
  const idx = state ? state.channels.findIndex(c => c.id === id) : -1;
  return idx >= 0 ? idx % 4 : -1;
}
function filteredUsage() {
  return usageUi.items.filter(it => {
    const st = usageUi.status;
    const statusNum = typeof it.status === 'number' ? it.status : 0;
    if (st === 'ok' && !(statusNum > 0 && statusNum < 400 && !it.error)) return false;
    if (st === 'err' && !(statusNum >= 400 || !!it.error)) return false;
    if (st === 'fb' && !it.fallback_used) return false;
    if (usageUi.channel !== 'all' && it.channel !== usageUi.channel) return false;
    return true;
  });
}
function usageRowHtml(it) {
  const st = it.status ?? '';
  const failed = (typeof st === 'number' ? st >= 400 : false) || !!it.error;
  const badge = `<span class="badge ${failed ? 'err' : 'ok'}">${esc(String(st))}</span>`;
  const errLine = it.error
    ? `<span class="u-err" title="${esc(it.error + (it.sniffed ? '（200 内检测）' : ''))}">${esc(it.error)}${it.sniffed ? '（200 内检测）' : ''}</span>`
    : '';
  const chName = channelNameById(it.channel);
  const ci = channelColorIdx(it.channel);
  const chCell = `<span class="u-ch"><span class="u-dot${ci >= 0 ? ' c' + ci : ''}" aria-hidden="true"></span><span class="u-ch-name">${esc(chName)}</span></span>`;
  const fb = it.fallback_used ? `<span class="u-fb">→ ${esc(it.fallback_to || '')}</span>` : '';
  const tokens = (it.prompt_tokens != null || it.completion_tokens != null)
    ? `${it.prompt_tokens ?? '-'} / ${it.completion_tokens ?? '-'}` : '—';
  const ep = it.endpoint || '';
  return `<tr>
    <td data-label="时间" title="${esc(it.ts || '')}">${esc(fmtTime(it.ts))}</td>
    <td data-label="类型" title="${esc(ep)}">${esc(endpointLabel(ep))}</td>
    <td data-label="渠道" title="${esc(chName)}">${chCell}</td>
    <td data-label="模型" class="u-model" title="${esc((it.model || '') + (it.fallback_used ? ' → ' + (it.fallback_to || '') : ''))}"><code>${esc(it.model || '')}</code>${fb}</td>
    <td data-label="流式">${it.stream ? '是' : '否'}</td>
    <td data-label="状态" title="${esc(String(st) + (it.error ? ' ' + it.error : ''))}">${badge}${errLine}</td>
    <td data-label="耗时 ms" class="num">${esc(String(it.ms ?? ''))}</td>
    <td data-label="tokens 入/出" class="num">${esc(tokens)}</td>
  </tr>`;
}
const USAGE_COLS = '<colgroup><col class="c-time"><col class="c-type"><col class="c-ch"><col class="c-model"><col class="c-stream"><col class="c-status"><col class="c-ms"><col class="c-tok"></colgroup>';
function renderUsageShell() {
  const sec = $('#tab-usage');
  if (sec.dataset.built !== '1') {
    sec.innerHTML = `
      <div class="page-head"><div><h2>用量</h2><p class="page-sub">最近 100 条请求记录（从日志尾部读取，不整文件加载）。</p></div></div>
      <div class="card" data-usage-card>
        <div class="card-head">
          <h3><span>最近请求</span> <span class="badge">usage.jsonl</span> <span class="addr" data-usage-updated></span></h3>
          <div class="usage-tools">
            <label class="switch"><input type="checkbox" id="usageAuto"><span>自动刷新 30s</span></label>
            <button type="button" class="btn sm" id="refreshUsage">刷新</button>
          </div>
        </div>
        <div class="toolbar usage-filters" data-usage-filters>
          <div class="seg" role="group" aria-label="按状态筛选">
            <button type="button" class="btn sm active" data-uf="status" data-val="all" aria-pressed="true">全部</button>
            <button type="button" class="btn sm" data-uf="status" data-val="ok" aria-pressed="false">成功</button>
            <button type="button" class="btn sm" data-uf="status" data-val="err" aria-pressed="false">失败</button>
            <button type="button" class="btn sm" data-uf="status" data-val="fb" aria-pressed="false">含切换</button>
          </div>
          <label class="filter-label">渠道
            <select data-uf="channel" aria-label="按渠道筛选"><option value="all">全部渠道</option></select>
          </label>
        </div>
        <div class="usage-msg" data-usage-msg></div>
        <div class="table-wrap" data-usage-body></div>
      </div>`;
    sec.dataset.built = '1';
    sec.addEventListener('click', onUsageClick);
    sec.addEventListener('change', onUsageChange);
  }
  const auto = $('#usageAuto', sec);
  if (auto) auto.checked = usageUi.auto;
  renderUsage();
}
function renderUsage() {
  const sec = $('#tab-usage');
  if (sec.dataset.built !== '1') return;
  const sel = $('[data-uf="channel"]', sec);
  if (sel) {
    const ids = [...new Set([...(state ? state.channels.map(c => c.id) : []), ...usageUi.items.map(it => it.channel).filter(Boolean)])];
    if (!ids.includes(usageUi.channel)) usageUi.channel = 'all';
    sel.innerHTML = '<option value="all">全部渠道</option>' + ids.map(id => `<option value="${esc(id)}">${esc(channelNameById(id))}</option>`).join('');
    sel.value = usageUi.channel;
  }
  $$('[data-uf="status"]', sec).forEach(b => {
    const on = b.dataset.val === usageUi.status;
    b.classList.toggle('active', on);
    b.setAttribute('aria-pressed', on ? 'true' : 'false');
  });
  const up = $('[data-usage-updated]', sec);
  if (up) up.textContent = usageUi.updatedAt ? `更新于 ${usageUi.updatedAt}` : '';
  const msg = $('[data-usage-msg]', sec);
  if (msg) {
    msg.innerHTML = usageUi.err
      ? `<div class="notice err" role="alert"><span class="notice-text">刷新失败：${esc(usageUi.err)}${usageUi.loaded ? '（下方为上次结果）' : ''}</span><button type="button" class="btn sm" data-act="retry-usage">重试</button></div>`
      : '';
  }
  renderUsageBody();
}
const usageSkeleton = () => '<div class="skeleton-wrap" aria-hidden="true"><div class="sk"></div><div class="sk"></div><div class="sk"></div></div><div class="sr-only" role="status">正在加载用量记录…</div>';
/* 首屏只放前 40 行（此时表格已在视口之外），余下每帧 40 行补入：窄屏卡片化时 100 行一次布局会把任务推到 50ms 上下 */
const USAGE_PAINT_FIRST = 40, USAGE_PAINT_STEP = 40;
let usagePaintSeq = 0;
function renderUsageBody() {
  const body = $('[data-usage-body]', $('#tab-usage'));
  if (!body) return;
  const seq = ++usagePaintSeq;
  if (!usageUi.loaded && usageUi.loading) { body.innerHTML = usageSkeleton(); return; }
  if (!usageUi.loaded && !usageUi.loading) {
    if (usageUi.err) {
      body.innerHTML = `<div class="state-block" role="alert"><div class="state-title">用量记录加载失败</div><div class="state-text">${esc(usageUi.err)}</div><button type="button" class="btn primary" data-act="retry-usage">重试</button></div>`;
      return;
    }
    body.innerHTML = '';
    return;
  }
  if (!usageUi.items.length) { body.innerHTML = '<div class="empty">还没有调用记录</div>'; return; }
  const rows = filteredUsage().map(usageRowHtml);
  if (!rows.length) { body.innerHTML = '<div class="empty">没有符合筛选条件的记录</div>'; return; }
  const tpl = document.createElement('template');
  tpl.innerHTML = `<table class="usage-table">${USAGE_COLS}<caption class="sr-only">最近请求记录</caption><thead><tr><th>时间</th><th>类型</th><th>渠道</th><th>模型</th><th>流式</th><th>状态</th><th class="num">耗时 ms</th><th class="num">tokens 入/出</th></tr></thead><tbody>${rows.join('')}</tbody></table>`;
  const table = tpl.content.firstElementChild;
  if (!table) { body.innerHTML = ''; return; }
  const tb = table.querySelector('tbody');
  const trs = [...tb.children];
  if (trs.length <= USAGE_PAINT_FIRST + USAGE_PAINT_STEP) { body.innerHTML = ''; body.appendChild(tpl.content); return; }
  const rest = trs.slice(USAGE_PAINT_FIRST);
  for (const tr of rest) tr.remove();
  body.innerHTML = '';
  body.appendChild(tpl.content);
  let i = 0;
  const step = () => {
    if (seq !== usagePaintSeq || !tb.isConnected) return;
    const frag = document.createDocumentFragment();
    for (const tr of rest.slice(i, i + USAGE_PAINT_STEP)) frag.appendChild(tr);
    i += USAGE_PAINT_STEP;
    tb.appendChild(frag);
    if (i < rest.length) requestAnimationFrame(step);
  };
  requestAnimationFrame(step);
}
function onUsageClick(e) {
  const sec = $('#tab-usage');
  if (e.target.closest('[data-act="retry-usage"]')) { loadUsage({ manual: false }); return; }
  const f = e.target.closest('[data-uf="status"]');
  if (f) {
    usageUi.status = f.dataset.val;
    renderUsage();
    const nb = $(`[data-uf="status"][data-val="${cssAttr(f.dataset.val)}"]`, sec);
    if (nb) nb.focus({ preventScroll: true });
    return;
  }
  if (e.target.closest('#refreshUsage')) { loadUsage(); }
}
function onUsageChange(e) {
  if (e.target.matches('[data-uf="channel"]')) { usageUi.channel = e.target.value; renderUsage(); return; }
  if (e.target.id === 'usageAuto') { usageUi.auto = e.target.checked; syncUsageTimer(); }
}
function syncUsageTimer() {
  if (usageUi.timer) { clearInterval(usageUi.timer); usageUi.timer = null; }
  if (usageUi.auto) {
    usageUi.timer = setInterval(() => {
      if (activeTab === 'usage' && !document.hidden && !usageUi.loading) loadUsage({ manual: false });
    }, 30000);
  }
}
async function loadUsage({ manual = true } = {}) {
  const sec = $('#tab-usage');
  if (usageUi.loading) return;
  usageUi.loading = true;
  const btn = sec ? $('#refreshUsage', sec) : null;
  if (btn) { btn.dataset.busy = '1'; btn.classList.add('is-busy'); btn.setAttribute('aria-busy', 'true'); btn.setAttribute('aria-disabled', 'true'); }
  if (!usageUi.loaded) { usageUi.err = ''; renderUsage(); }
  try {
    const r = await api('/usage?limit=100');
    usageUi.items = r.items || [];
    usageUi.loaded = true;
    usageUi.err = '';
    const now = new Date();
    const pad = (n) => String(n).padStart(2, '0');
    usageUi.updatedAt = `${pad(now.getHours())}:${pad(now.getMinutes())}:${pad(now.getSeconds())}`;
  } catch (err) {
    usageUi.err = err.message;
  } finally {
    usageUi.loading = false;
    if (btn && btn.isConnected) {
      delete btn.dataset.busy;
      btn.classList.remove('is-busy');
      btn.removeAttribute('aria-busy');
      btn.removeAttribute('aria-disabled');
    }
    if (sec && sec.dataset.built === '1') renderUsage();
  }
}

/* ============================================================ 11. 启动 */
function renderFileNotice() {
  const sec = $('#tab-channels');
  sec.innerHTML = `
    <div class="page-head"><div><h2>渠道</h2><p class="page-sub">只管对接：填好 Base URL 与 API Key 并测试连接。</p></div></div>
    <div class="card">
      <div class="card-head"><h3>请通过服务地址打开这个页面</h3></div>
      <div class="msg muted">你现在是直接打开的本机文件（file://），页面无法调用网关的配置接口。<br>请在项目目录启动服务（双击 <code class="inline">start.bat</code>），然后用浏览器访问：</div>
      <div class="row kv-note"><code class="inline">http://127.0.0.1:18901/</code><button type="button" class="btn primary" data-copy="http://127.0.0.1:18901/">复制地址</button></div>
    </div>`;
  sec.dataset.built = '0';
  sec.addEventListener('click', (e) => { const b = e.target.closest('[data-copy]'); if (b) copyText(b.dataset.copy); });
  const hint = $('#listenHint');
  if (hint) hint.textContent = '未连接服务';
  $$('nav.tabs button').forEach(b => { if (b.dataset.tab !== 'channels') b.disabled = true; });
}
function renderBootError(e, focus) {
  activeTab = 'channels';
  lastRouteKey = 'channels';
  currentScrollKey = 'channels';
  activateTabDom('channels');
  const hint = $('#listenHint');
  if (hint) hint.textContent = '连接失败';
  const sec = $('#tab-channels');
  delete sec.dataset.built;
  sec.innerHTML = `
    <div class="page-head"><div><h2>渠道</h2><p class="page-sub">只管对接：填好 Base URL 与 API Key 并测试连接。</p></div></div>
    <div class="card"><div class="state-block" role="alert">
      <div class="state-title">加载失败，无法读取网关配置</div>
      <div class="state-text">${esc(e && e.message ? e.message : e)}</div>
      <button type="button" class="btn primary" data-act="retry-boot">重试</button>
    </div></div>`;
  const btn = $('[data-act="retry-boot"]', sec);
  if (btn) {
    if (focus) btn.focus();
    btn.addEventListener('click', async () => {
      if (btn.dataset.busy === '1') return;
      btn.dataset.busy = '1';
      btn.setAttribute('aria-busy', 'true');
      try {
        await loadState();
        delete sec.dataset.built;
        lastRouteKey = null;
        applyRoute();
      } catch (err) {
        renderBootError(err, true);
      }
    });
  }
}
function onNavKeydown(e) {
  const cur = e.target.closest ? e.target.closest('[role="tab"]') : null;
  if (!cur) return;
  const btns = $$('nav.tabs button[data-tab]').filter(b => !b.disabled);
  const i = btns.indexOf(cur);
  if (i < 0) return;
  let ni = -1;
  if (e.key === 'ArrowRight') ni = (i + 1) % btns.length;
  else if (e.key === 'ArrowLeft') ni = (i - 1 + btns.length) % btns.length;
  else if (e.key === 'Home') ni = 0;
  else if (e.key === 'End') ni = btns.length - 1;
  if (ni < 0) return;
  e.preventDefault();
  btns[ni].focus();
  goto(btns[ni].dataset.tab);
}
function bindStatic() {
  const nav = $('nav.tabs');
  nav.addEventListener('click', (e) => {
    const b = e.target.closest('button[data-tab]');
    if (!b || b.disabled) return;
    goto(b.dataset.tab);
  });
  nav.addEventListener('keydown', onNavKeydown);
  const skip = $('#skipLink');
  if (skip) skip.addEventListener('click', () => { const m = $('#main'); if (m) m.focus(); });
  window.addEventListener('hashchange', () => applyRoute());
  window.addEventListener('beforeunload', (e) => {
    if (anyDirty()) { e.preventDefault(); e.returnValue = ''; }
  });
  window.addEventListener('resize', syncTopbarHeight);
  for (const ev of ['wheel', 'touchmove', 'keydown']) window.addEventListener(ev, () => { pendingStrategyScroll = null; }, { passive: true });
  if (typeof ResizeObserver !== 'undefined') {
    const tb = $('#topbar');
    if (tb) new ResizeObserver(syncTopbarHeight).observe(tb);
  }
}
async function boot() {
  bindStatic();
  syncTopbarHeight();
  if (location.protocol === 'file:') { renderFileNotice(); return; }
  try {
    await loadState();
  } catch (e) {
    renderBootError(e, false);
    return;
  }
  lastRouteKey = null;
  applyRoute();
}
if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot);
else boot();
})();