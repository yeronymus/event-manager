let botLogsItems = [];
let botLogsOffset = 0;
const BOT_LOGS_LIMIT = 40;
let botLogsFilter = 'all';
let botLogsScope = 'group';
let botLogsTargetUserId = null;
let botLogsTargetUserLabel = '';
let botLogsSearchTimer = null;

function _buildBotLogsQuery(offsetVal) {
    const params = new URLSearchParams();
    params.set('limit', String(BOT_LOGS_LIMIT));
    params.set('offset', String(offsetVal));
    params.set('scope', botLogsScope);

    if (botLogsFilter === 'dm') params.set('direction', 'dm');
    else if (botLogsFilter === 'posts') params.set('direction', 'group_post');
    else if (botLogsFilter === 'failed') params.set('status', 'failed');
    else if (botLogsFilter === 'files') params.set('content_type', 'document');

    if (botLogsTargetUserId !== null) {
        params.set('target_user_id', String(botLogsTargetUserId));
    }

    const searchInput = document.getElementById('bot-logs-search-input');
    const q = searchInput ? searchInput.value.trim() : '';
    if (q) params.set('search', q);
    return params.toString();
}

async function loadGroupBotLogs(chatId, reset = true) {
    if (!chatId) return;
    const listEl = document.getElementById('bot-logs-list');
    const moreBtn = document.getElementById('bot-logs-load-more');
    if (reset) {
        botLogsOffset = 0;
        botLogsItems = [];
        if (listEl) listEl.innerHTML = '<div class="loading-spinner"></div>';
        if (moreBtn) moreBtn.classList.add('hidden');
    }

    try {
        const qs = _buildBotLogsQuery(botLogsOffset);
        const res = await apiCall(`/groups/${chatId}/bot-logs?${qs}`);
        const newItems = Array.isArray(res.items) ? res.items : [];
        botLogsItems = reset ? newItems : botLogsItems.concat(newItems);
        botLogsOffset += newItems.length;

        const scopeBtn = document.getElementById('btn-bot-logs-scope');
        if (scopeBtn) {
            scopeBtn.classList.toggle('hidden', !res.is_superadmin);
            scopeBtn.classList.toggle('active', botLogsScope === 'all');
        }

        if (moreBtn) {
            moreBtn.classList.toggle('hidden', !res.has_more);
        }
        renderBotLogsList();
    } catch (e) {
        if (listEl) {
            listEl.innerHTML = `<div class="card" style="padding:14px; color:var(--danger);">${escapeHtml(e.message)}</div>`;
        }
    }
}

function loadMoreBotLogs() {
    if (currentGroupId) {
        loadGroupBotLogs(currentGroupId, false);
    }
}

function filterBotLogs(mode) {
    botLogsFilter = mode || 'all';
    ['all', 'dm', 'posts', 'failed', 'files'].forEach(k => {
        const el = document.getElementById(`chip-log-${k}`);
        if (el) el.classList.toggle('active', k === botLogsFilter);
    });
    if (currentGroupId) {
        loadGroupBotLogs(currentGroupId, true);
    }
}

function toggleBotLogsScope() {
    botLogsScope = botLogsScope === 'all' ? 'group' : 'all';
    if (currentGroupId) {
        loadGroupBotLogs(currentGroupId, true);
    }
}

function onBotLogsSearchInput() {
    clearTimeout(botLogsSearchTimer);
    botLogsSearchTimer = setTimeout(() => {
        if (currentGroupId) loadGroupBotLogs(currentGroupId, true);
    }, 300);
}

function clearBotLogsPlayerFilter() {
    botLogsTargetUserId = null;
    botLogsTargetUserLabel = '';
    const banner = document.getElementById('bot-logs-player-banner');
    if (banner) banner.classList.add('hidden');
    if (currentGroupId) loadGroupBotLogs(currentGroupId, true);
}

function openPlayerBotLogs(targetUserId, displayName) {
    botLogsTargetUserId = targetUserId;
    botLogsTargetUserLabel = displayName || `User #${targetUserId}`;
    const banner = document.getElementById('bot-logs-player-banner');
    const txt = document.getElementById('bot-logs-player-banner-text');
    if (txt) txt.textContent = `👤 ${botLogsTargetUserLabel} (#${targetUserId})`;
    if (banner) banner.classList.remove('hidden');
    switchGroupTab('logs');
}

function openPlayerBotLogsFromModal() {
    if (typeof currentModalUserId === 'undefined' || !currentModalUserId) return;
    const nameEl = document.getElementById('modal-player-name');
    const label = nameEl ? nameEl.textContent.trim() : `User #${currentModalUserId}`;
    const targetUid = currentModalUserId;
    if (typeof closePlayerModalDirect === 'function') closePlayerModalDirect();
    openPlayerBotLogs(targetUid, label);
}

function toggleBotLogExpand(id) {
    const previewEl = document.getElementById(`bot-log-text-${id}`);
    if (!previewEl) return;
    const isCollapsed = previewEl.dataset.collapsed !== '0';
    previewEl.dataset.collapsed = isCollapsed ? '0' : '1';
    previewEl.style.maxHeight = isCollapsed ? 'none' : '4.4em';
    previewEl.style.overflow = isCollapsed ? 'visible' : 'hidden';
}

function _typeIconAndLabel(item) {
    if (item.content_type === 'document') return '📎 File';
    if (item.content_type === 'photo') return '🖼 Photo';
    if (item.content_type === 'video') return '🎬 Video';
    if (item.content_type === 'poll') return '📊 Poll';
    if (item.content_type === 'edit') return '✏️ Edit';
    if (item.content_type === 'delete') return '🗑 Delete';
    return item.direction === 'dm' ? '✉️ DM' : '📢 Post';
}

function renderBotLogsList() {
    const listEl = document.getElementById('bot-logs-list');
    if (!listEl) return;

    if (!botLogsItems.length) {
        const emptyText = escapeHtml(getAdminText('bot_logs_empty', 'Сообщений пока нет.'));
        listEl.innerHTML = `<div class="card" style="padding:20px; text-align:center; color:var(--text-muted);">${emptyText}</div>`;
        return;
    }

    listEl.innerHTML = botLogsItems.map(item => {
        const isFailed = item.status === 'failed';
        const statusColor = isFailed ? '#f87171' : '#34d399';
        const statusBg = isFailed ? 'rgba(239, 68, 68, 0.14)' : 'rgba(16, 185, 129, 0.14)';
        const statusLabel = isFailed ? '❌ Failed' : '✅ Sent';
        const typeBadge = _typeIconAndLabel(item);

        const recName = escapeHtml(item.recipient_name || `ID ${item.target_chat_id}`);
        const recHandle = item.recipient_username ? ` (@${escapeHtml(item.recipient_username)})` : '';
        const recPrefix = item.direction === 'dm' ? '👤' : '🏟';
        const when = escapeHtml(item.created_at_local || '');
        const dur = item.duration_ms != null ? ` · ${item.duration_ms}ms` : '';

        const fileHtml = item.file_name
            ? `<div style="margin-top:6px;"><span style="display:inline-block; font-size:0.74rem; padding:2px 8px; border-radius:999px; background:rgba(168,85,247,0.16); color:#d8b4fe; border:1px solid rgba(168,85,247,0.35);">📎 ${escapeHtml(item.file_name)}</span></div>`
            : '';

        const rawText = (item.text_preview || '').trim();
        const textHtml = rawText
            ? `<div id="bot-log-text-${item.id}" data-collapsed="1" onclick="toggleBotLogExpand(${item.id})" style="margin-top:8px; font-size:0.82rem; line-height:1.42; color:var(--text-main); white-space:pre-wrap; word-break:break-word; max-height:4.4em; overflow:hidden; cursor:pointer; background:rgba(255,255,255,0.03); padding:8px 10px; border-radius:8px; border:1px solid rgba(255,255,255,0.06);">${escapeHtml(rawText)}</div>`
            : '';

        const errHtml = item.error_detail
            ? `<div style="margin-top:6px; font-size:0.76rem; color:#fca5a5; background:rgba(239,68,68,0.12); border:1px solid rgba(239,68,68,0.3); padding:6px 8px; border-radius:8px; word-break:break-word;">⚠️ ${escapeHtml(item.error_detail)}</div>`
            : '';

        return `
            <div class="card" style="padding:12px 14px; margin-bottom:10px; border-left:3px solid ${statusColor};">
                <div style="display:flex; justify-content:space-between; align-items:center; gap:6px; flex-wrap:wrap;">
                    <div style="display:flex; align-items:center; gap:6px; flex-wrap:wrap;">
                        <span style="font-size:0.72rem; font-weight:700; padding:2px 8px; border-radius:999px; background:${statusBg}; color:${statusColor};">${statusLabel}</span>
                        <span style="font-size:0.72rem; font-weight:600; padding:2px 8px; border-radius:999px; background:rgba(56,189,248,0.12); color:#7dd3fc;">${typeBadge}</span>
                    </div>
                    <span style="font-size:0.72rem; color:var(--text-muted);">${when}${dur}</span>
                </div>
                <div style="margin-top:6px; font-size:0.84rem; font-weight:600; color:var(--text-main);">
                    ${recPrefix} ${recName}<span style="color:var(--text-muted); font-weight:400;">${recHandle}</span>
                </div>
                ${fileHtml}
                ${textHtml}
                ${errHtml}
            </div>
        `;
    }).join('');
}
