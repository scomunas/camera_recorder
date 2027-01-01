let globalConfig = null;
let allCameraFiles = {};        // { camId: [files...] }
let dayFiles = [];              // Files currently loaded in the top player
let currentFileIndex = -1;
let selectedCamId = null;
let selectedDate = null;
let historicalLoaded = false;
let statusMonitors = [];        // Active realtime health-check interval IDs

const SECONDS_IN_DAY = 86400;   // 24 * 60 * 60

document.addEventListener('DOMContentLoaded', () => {
    initTabs();
    loadConfiguration();
});

// Handle Tab Switching
function initTabs() {
    const tabs = document.querySelectorAll('.tab');
    const sections = document.querySelectorAll('.section');

    tabs.forEach(tab => {
        tab.addEventListener('click', () => {
            const targetId = tab.getAttribute('data-tab');

            // 1. Cambiar clases activas en pestañas y secciones
            tabs.forEach(t => t.classList.remove('active'));
            sections.forEach(s => s.classList.remove('active'));

            tab.classList.add('active');
            document.getElementById(targetId).classList.add('active');

            // 2. Gestionar los streams según la pestaña visible
            if (targetId === 'realtime') {
                // Pausar el vídeo del historial si regresa a Realtime
                const historicalVideo = document.getElementById('historicalVideo');
                if (historicalVideo) {
                    historicalVideo.pause();
                }

                // Reconstruir las cámaras en directo si la configuración ya está cargada
                if (globalConfig) {
                    initializeCameras(globalConfig);
                }
            } else {
                // Vaciar el grid elimina los streams y libera las conexiones al instante
                clearStatusMonitors();
                document.getElementById('cameraGrid').innerHTML = '';
                if (targetId === 'historical' && globalConfig && !historicalLoaded) {
                    loadAllHistoricalTimelines(globalConfig);
                }
                const historicalVideo = document.getElementById('historicalVideo');
                if (historicalVideo && targetId !== 'historical') {
                    historicalVideo.pause();
                }
            }
        });
    });
}

// Load configuration and initialize cameras
async function loadConfiguration() {
    try {
        const baseUrl = getBaseUrl();
        const response = await fetch(`${baseUrl}/api/config`);
        if (!response.ok) {
            throw new Error(`HTTP error! status: ${response.status}`);
        }
        globalConfig = await response.json();
        initializeCameras(globalConfig);
        initHistoricalEvents();
        renderConfiguration(globalConfig);
    } catch (error) {
        console.error('Failed to load configuration:', error);
        showError('Could not load camera configuration. Is the backend server running?');
    }
}

function getBaseUrl() {
    // Si estás en local (ej. Live Server en el puerto 5500 o abriendo el HTML directo)
    if (window.location.hostname === 'localhost' || window.location.hostname === '127.0.0.1') {
        return 'http://localhost:5000'; // Apunta directo al Uvicorn de tu PC
    }
    
    // Si estás en producción (servidor LXC / Nginx)
    return window.location.origin; // Usa la misma IP y puerto del servidor
}

function clearStatusMonitors() {
    statusMonitors.forEach(id => clearInterval(id));
    statusMonitors = [];
}

function setCameraStatus(statusEl, state, label) {
    if (!statusEl) return;
    statusEl.className = `camera-status ${state}`;
    statusEl.innerHTML = `<span class="status-dot"></span> ${label}`;
}

function initializeCameras(config) {
    const grid = document.getElementById('cameraGrid');
    clearStatusMonitors();
    grid.innerHTML = '';
    
    const { server, cameras } = config;
    
    cameras.forEach(camera => {
        let wsUrl = "";
        if (window.location.hostname === 'localhost' || window.location.hostname === '127.0.0.1') {
            wsUrl = `ws://${server.ip}:${server.http_port}/api/ws?src=${encodeURIComponent(camera.id)}`;
        }
        else {
            wsUrl = `wss://${server.secure_url}/api/ws?src=${encodeURIComponent(camera.id)}`;
        }

        // IMPRIME LA URL GENERADA EN LA CONSOLA
        console.log(`[Cámara ${camera.id}] URL final generada:`, wsUrl);

        const card = document.createElement('div');
        card.className = 'camera-card';
        
        card.innerHTML = `
            <div class="camera-header">
                <div class="camera-title">
                    <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M23 19a2 2 0 0 1-2 2H3a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h4l2-3h6l2 3h4a2 2 0 0 1 2 2z"></path><circle cx="12" cy="13" r="4"></circle></svg>
                    ${camera.name}
                </div>
                <div class="camera-status connecting" id="status-${camera.id}">
                    <span class="status-dot"></span> Connecting
                </div>
            </div>
            <div class="video-container"></div>
        `;

        const container = card.querySelector('.video-container');
        const statusEl = card.querySelector(`#status-${camera.id}`);
        const videoStream = document.createElement('video-stream');
        videoStream.background = true;
        videoStream.src = wsUrl;
        container.appendChild(videoStream);

        grid.appendChild(card);

        // Monitor real stream health & detect frozen video frames
        let lastTime = -1;
        let lastProgressAt = Date.now();
        let connectedAt = Date.now();

        const monitorId = setInterval(() => {
            if (!videoStream.isConnected) {
                clearInterval(monitorId);
                return;
            }

            const modeEl = videoStream.querySelector('.mode');
            const modeText = (modeEl?.innerText || '').trim().toLowerCase();
            const video = videoStream.video || videoStream.querySelector('video');
            const now = Date.now();

            // 1. Explicit stream error reported by go2rtc
            if (modeText === 'error') {
                setCameraStatus(statusEl, 'offline', 'Offline');
                return;
            }

            // 2. Check WebSocket / frame progress
            const wsClosed = videoStream.ws && videoStream.ws.readyState === WebSocket.CLOSED;
            const hasVideo = video && video.readyState >= 2 && !video.paused;

            if (hasVideo && video.currentTime !== lastTime) {
                lastTime = video.currentTime;
                lastProgressAt = now;
                setCameraStatus(statusEl, 'online', 'Online');
                return;
            }

            // 3. Frozen: was playing, but currentTime stopped advancing for >= 8s
            if (lastTime >= 0 && (now - lastProgressAt) >= 8000) {
                setCameraStatus(statusEl, 'offline', 'Frozen');
                return;
            }

            // 4. Connection dropped or stuck loading for >= 12s
            if (wsClosed && (now - lastProgressAt) >= 5000) {
                setCameraStatus(statusEl, 'offline', 'Offline');
                return;
            }
            if (lastTime < 0 && (now - connectedAt) >= 12000) {
                setCameraStatus(statusEl, 'offline', 'No signal');
                return;
            }

            setCameraStatus(statusEl, 'connecting', 'Connecting');
        }, 2000);

        statusMonitors.push(monitorId);
    });
}

function showError(message) {
    const grid = document.getElementById('cameraGrid');
    grid.innerHTML = `
        <div class="placeholder" style="grid-column: 1 / -1;">
            <svg width="48" height="48" viewBox="0 0 24 24" fill="none" stroke="var(--danger)" stroke-width="2"><circle cx="12" cy="12" r="10"></circle><line x1="12" y1="8" x2="12" y2="12"></line><line x1="12" y1="16" x2="12.01" y2="16"></line></svg>
            <p style="color: var(--danger)">${message}</p>
        </div>
    `;
}

// ============================================
// Historical Section Logic
// ============================================

function formatLocalDate(dt) {
    const y = dt.getFullYear();
    const m = String(dt.getMonth() + 1).padStart(2, '0');
    const d = String(dt.getDate()).padStart(2, '0');
    return `${y}-${m}-${d}`;
}

function getSecondsInDay(dt) {
    return dt.getHours() * 3600 + dt.getMinutes() * 60 + dt.getSeconds();
}

function getCameraName(camId) {
    const cam = (globalConfig?.cameras || []).find(c => c.id === camId);
    return cam ? cam.name : camId;
}

function initHistoricalEvents() {
    const timelineBar = document.getElementById('timelineBar');
    const video = document.getElementById('historicalVideo');
    if (!timelineBar || !video) return;

    // Top timeline bar interaction: click and drag
    let isDragging = false;

    timelineBar.addEventListener('mousedown', (e) => {
        isDragging = true;
        handleTimelineClick(e);
    });

    document.addEventListener('mousemove', (e) => {
        if (isDragging) {
            handleTimelineClick(e);
        }
    });

    document.addEventListener('mouseup', () => {
        if (isDragging) {
            isDragging = false;
        }
    });

    // Touch support
    timelineBar.addEventListener('touchstart', (e) => {
        isDragging = true;
        handleTimelineClick(e.touches[0]);
        e.preventDefault();
    });

    document.addEventListener('touchmove', (e) => {
        if (isDragging) {
            handleTimelineClick(e.touches[0]);
        }
    });

    document.addEventListener('touchend', () => {
        isDragging = false;
    });

    // Auto-advance to next file when current ends
    video.addEventListener('ended', () => {
        if (currentFileIndex >= 0 && currentFileIndex + 1 < dayFiles.length) {
            playFileByIndex(currentFileIndex + 1);
        }
    });

    // Prev / Next clip buttons
    const prevBtn = document.getElementById('prevClipBtn');
    const nextBtn = document.getElementById('nextClipBtn');
    if (prevBtn) {
        prevBtn.addEventListener('click', () => {
            if (currentFileIndex > 0) {
                playFileByIndex(currentFileIndex - 1);
            }
        });
    }
    if (nextBtn) {
        nextBtn.addEventListener('click', () => {
            if (currentFileIndex >= 0 && currentFileIndex + 1 < dayFiles.length) {
                playFileByIndex(currentFileIndex + 1);
            }
        });
    }
}

async function loadAllHistoricalTimelines(config) {
    const listEl = document.getElementById('historyDaysList');
    if (!listEl) return;
    listEl.innerHTML = '<div class="history-loading">Loading available recordings...</div>';

    const cameras = config.cameras || [];
    const grouped = {}; // { 'YYYY-MM-DD': { camId: [files...] } }

    try {
        await Promise.all(cameras.map(async (cam) => {
            const res = await fetch(`${getBaseUrl()}/api/timeline?cam_name=${encodeURIComponent(cam.id)}`);
            if (!res.ok) return;
            const data = await res.json();
            const files = data.files || [];
            allCameraFiles[cam.id] = files;

            files.forEach(file => {
                const dateKey = formatLocalDate(new Date(file.timestamp * 1000));
                if (!grouped[dateKey]) grouped[dateKey] = {};
                if (!grouped[dateKey][cam.id]) grouped[dateKey][cam.id] = [];
                grouped[dateKey][cam.id].push(file);
            });
        }));

        historicalLoaded = true;
        renderHistoricalDaysList(grouped, cameras);
    } catch (err) {
        console.error(err);
        listEl.innerHTML = '<div class="history-loading" style="color: var(--danger)">Error loading recordings from backend API.</div>';
    }
}

function renderHistoricalDaysList(grouped, cameras) {
    const listEl = document.getElementById('historyDaysList');
    const dates = Object.keys(grouped).sort((a, b) => b.localeCompare(a)); // newest first

    if (dates.length === 0) {
        listEl.innerHTML = '<div class="history-loading">No historical recordings found.</div>';
        return;
    }

    listEl.innerHTML = '';

    dates.forEach(dateKey => {
        const dayCard = document.createElement('div');
        dayCard.className = 'history-day-card';

        const header = document.createElement('div');
        header.className = 'history-day-header';
        header.innerHTML = `<span class="history-day-title">${dateKey}</span>`;
        dayCard.appendChild(header);

        const hoursRow = document.createElement('div');
        hoursRow.className = 'history-day-hours';
        hoursRow.innerHTML = `
            <span></span>
            <div class="timeline-hours">
                <span>00</span><span>03</span><span>06</span><span>09</span><span>12</span><span>15</span><span>18</span><span>21</span><span>24</span>
            </div>
        `;
        dayCard.appendChild(hoursRow);

        cameras.forEach(cam => {
            const files = grouped[dateKey][cam.id] || [];
            if (files.length === 0) return;

            const row = document.createElement('div');
            row.className = 'history-cam-row';
            row.dataset.camId = cam.id;
            row.dataset.date = dateKey;

            const nameEl = document.createElement('div');
            nameEl.className = 'history-cam-name';
            nameEl.textContent = cam.name;
            row.appendChild(nameEl);

            const bar = document.createElement('div');
            bar.className = 'timeline-bar compact';

            const track = document.createElement('div');
            track.className = 'timeline-track';

            files.forEach((file) => {
                const dt = new Date(file.timestamp * 1000);
                const pct = (getSecondsInDay(dt) / SECONDS_IN_DAY) * 100;
                const marker = document.createElement('div');
                marker.className = 'timeline-marker';
                marker.style.left = `${pct}%`;
                marker.title = `${cam.name} · ${dt.toLocaleTimeString('es-ES')}`;
                track.appendChild(marker);
            });

            bar.appendChild(track);
            bar.addEventListener('click', (e) => {
                const rect = bar.getBoundingClientRect();
                const x = Math.max(0, Math.min(e.clientX - rect.left, rect.width));
                const secondsInDay = Math.floor((x / rect.width) * SECONDS_IN_DAY);
                selectCameraDayAndPlay(cam.id, dateKey, files, secondsInDay);
            });

            row.appendChild(bar);
            dayCard.appendChild(row);
        });

        listEl.appendChild(dayCard);
    });
}

function selectCameraDayAndPlay(camId, dateKey, files, targetSeconds) {
    selectedCamId = camId;
    selectedDate = dateKey;
    dayFiles = files;

    // Highlight active row in list below
    document.querySelectorAll('.history-cam-row').forEach(r => r.classList.remove('active'));
    const activeRow = document.querySelector(`.history-cam-row[data-cam-id="${camId}"][data-date="${dateKey}"]`);
    if (activeRow) activeRow.classList.add('active');

    // Show top timeline controls for selected camera + day
    document.getElementById('historyControls').style.display = 'flex';
    document.getElementById('selectedHistoryLabel').textContent = `${getCameraName(camId)} · ${dateKey}`;
    renderTimelineMarkers();

    // Find closest clip at or before clicked position (fallback to first clip)
    let targetIndex = 0;
    for (let i = 0; i < dayFiles.length; i++) {
        const fileSec = getSecondsInDay(new Date(dayFiles[i].timestamp * 1000));
        if (fileSec <= targetSeconds) {
            targetIndex = i;
        } else {
            break;
        }
    }

    currentFileIndex = -1;
    playFileByIndex(targetIndex);

    // Smooth scroll back up to the video player
    const playerCard = document.getElementById('historicalPlayerCard');
    if (playerCard) {
        playerCard.scrollIntoView({ behavior: 'smooth', block: 'start' });
    }
}

function renderTimelineMarkers() {
    const track = document.getElementById('timelineTrack');
    track.innerHTML = '';

    dayFiles.forEach((file, index) => {
        const dt = new Date(file.timestamp * 1000);
        const pct = (getSecondsInDay(dt) / SECONDS_IN_DAY) * 100;

        const marker = document.createElement('div');
        marker.className = 'timeline-marker';
        marker.style.left = `${pct}%`;
        marker.title = dt.toLocaleTimeString('es-ES');
        marker.dataset.index = index;
        track.appendChild(marker);
    });
}

function handleTimelineClick(e) {
    if (dayFiles.length === 0) return;

    const bar = document.getElementById('timelineBar');
    const rect = bar.getBoundingClientRect();
    let x = e.clientX - rect.left;
    x = Math.max(0, Math.min(x, rect.width));
    const pct = x / rect.width;
    const secondsInDay = Math.floor(pct * SECONDS_IN_DAY);

    // Update cursor position
    const cursor = document.getElementById('timelineCursor');
    cursor.style.display = 'block';
    cursor.style.left = `${pct * 100}%`;

    // Update time display
    const h = Math.floor(secondsInDay / 3600);
    const m = Math.floor((secondsInDay % 3600) / 60);
    const s = secondsInDay % 60;
    const timeStr = `${h.toString().padStart(2, '0')}:${m.toString().padStart(2, '0')}:${s.toString().padStart(2, '0')}`;
    document.getElementById('timelineTimeDisplay').textContent = timeStr;

    // Find the closest file at or before this time
    let targetIndex = -1;
    for (let i = 0; i < dayFiles.length; i++) {
        const fileSec = getSecondsInDay(new Date(dayFiles[i].timestamp * 1000));
        if (fileSec <= secondsInDay) {
            targetIndex = i;
        } else {
            break;
        }
    }

    if (targetIndex >= 0 && targetIndex !== currentFileIndex) {
        playFileByIndex(targetIndex);
    }
}

function playFileByIndex(index) {
    if (index < 0 || index >= dayFiles.length) return;

    const file = dayFiles[index];
    const video = document.getElementById('historicalVideo');
    const videoUrl = `${getBaseUrl()}/api/video/${file.filepath}`;

    // Update active marker in top timeline
    document.querySelectorAll('#timelineTrack .timeline-marker').forEach(m => m.classList.remove('active'));
    const activeMarker = document.querySelector(`#timelineTrack .timeline-marker[data-index="${index}"]`);
    if (activeMarker) activeMarker.classList.add('active');

    // Update cursor to marker position
    if (activeMarker) {
        const cursor = document.getElementById('timelineCursor');
        cursor.style.display = 'block';
        cursor.style.left = activeMarker.style.left;
    }

    // Update time display
    const dt = new Date(file.timestamp * 1000);
    document.getElementById('timelineTimeDisplay').textContent = dt.toLocaleTimeString('es-ES');

    document.getElementById('videoOverlay').style.display = 'none';

    currentFileIndex = index;
    updateClipNavButtons();
    video.src = videoUrl;
    video.load();
    video.play().catch(e => console.log('Autoplay prevented:', e));
}

function updateClipNavButtons() {
    const prevBtn = document.getElementById('prevClipBtn');
    const nextBtn = document.getElementById('nextClipBtn');
    if (prevBtn) prevBtn.disabled = currentFileIndex <= 0;
    if (nextBtn) nextBtn.disabled = currentFileIndex < 0 || currentFileIndex >= dayFiles.length - 1;
}

// ============================================
// Configuration Section Logic
// ============================================

function renderConfiguration(config) {
    const grid = document.getElementById('rebootGrid');
    if (!grid) return;
    grid.innerHTML = '';

    const rebootable = (config.cameras || []).filter(cam => cam.can_reboot);
    if (rebootable.length === 0) {
        grid.innerHTML = '<p class="config-empty">No rebootable cameras configured.</p>';
        return;
    }

    rebootable.forEach(camera => {
        const item = document.createElement('div');
        item.className = 'reboot-item';
        item.innerHTML = `
            <div class="reboot-info">
                <div class="reboot-name">${camera.name}</div>
                <div class="reboot-meta">${camera.brand || 'ONVIF'}${camera.ip ? ` · ${camera.ip}` : ''}</div>
                <div class="reboot-status" id="reboot-status-${camera.id}"></div>
            </div>
            <button class="reboot-btn" data-cam-id="${camera.id}">
                <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polyline points="23 4 23 10 17 10"></polyline><path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"></path></svg>
                Reboot
            </button>
        `;

        const btn = item.querySelector('.reboot-btn');
        btn.addEventListener('click', () => handleCameraReboot(camera, btn));
        grid.appendChild(item);
    });

    initNotificationsForm();
}

let notificationsInitialized = false;

async function initNotificationsForm() {
    const form = document.getElementById('notifForm');
    if (!form) return;

    await loadNotificationSettings();

    if (notificationsInitialized) return;
    notificationsInitialized = true;

    form.addEventListener('submit', async (e) => {
        e.preventDefault();
        await saveNotificationSettings();
    });

    const testBtn = document.getElementById('notifTestBtn');
    if (testBtn) {
        testBtn.addEventListener('click', sendTestNotification);
    }
}

async function loadNotificationSettings() {
    const statusEl = document.getElementById('notifStatus');
    try {
        const res = await fetch(`${getBaseUrl()}/api/notifications`);
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const data = await res.json();

        document.getElementById('notifEnabled').checked = !!data.enabled;
        document.getElementById('notifChatId').value = data.telegram_chat_id || '';
        document.getElementById('notifCooldown').value = Math.max(1, Math.round((data.alert_cooldown_seconds || 900) / 60));
        document.getElementById('notifStale').value = data.stale_file_seconds || 60;
        document.getElementById('notifRecovery').checked = data.notify_on_recovery !== false;
        document.getElementById('autoRebootEnabled').checked = !!data.auto_reboot_enabled;
        document.getElementById('autoRebootAfter').value = Math.max(1, Math.round((data.auto_reboot_after_seconds || 180) / 60));
        document.getElementById('autoRebootCooldown').value = Math.max(5, Math.round((data.auto_reboot_cooldown_seconds || 1800) / 60));
        document.getElementById('autoRebootNotify').checked = data.auto_reboot_notify !== false;

        const tokenInput = document.getElementById('notifBotToken');
        const tokenHint = document.getElementById('notifTokenHint');
        tokenInput.value = '';
        if (data.has_token) {
            tokenInput.placeholder = `Saved (${data.telegram_bot_token_masked}) — leave blank to keep`;
            if (tokenHint) tokenHint.textContent = 'Token is stored safely on the server.';
        } else {
            tokenInput.placeholder = '123456789:ABC...';
            if (tokenHint) tokenHint.textContent = 'Create a bot with @BotFather on Telegram';
        }
    } catch (err) {
        if (statusEl) {
            statusEl.className = 'notif-status error';
            statusEl.textContent = `Could not load settings: ${err.message}`;
        }
    }
}

async function saveNotificationSettings() {
    const saveBtn = document.getElementById('notifSaveBtn');
    const statusEl = document.getElementById('notifStatus');
    saveBtn.disabled = true;
    statusEl.className = 'notif-status';
    statusEl.textContent = 'Saving...';

    const payload = {
        enabled: document.getElementById('notifEnabled').checked,
        telegram_bot_token: document.getElementById('notifBotToken').value.trim(),
        telegram_chat_id: document.getElementById('notifChatId').value.trim(),
        alert_cooldown_seconds: Math.max(1, parseInt(document.getElementById('notifCooldown').value, 10) || 15) * 60,
        stale_file_seconds: Math.max(20, parseInt(document.getElementById('notifStale').value, 10) || 60),
        notify_on_recovery: document.getElementById('notifRecovery').checked,
        auto_reboot_enabled: document.getElementById('autoRebootEnabled').checked,
        auto_reboot_after_seconds: Math.max(1, parseInt(document.getElementById('autoRebootAfter').value, 10) || 3) * 60,
        auto_reboot_cooldown_seconds: Math.max(5, parseInt(document.getElementById('autoRebootCooldown').value, 10) || 30) * 60,
        auto_reboot_notify: document.getElementById('autoRebootNotify').checked,
    };

    try {
        const res = await fetch(`${getBaseUrl()}/api/notifications`, {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);

        document.getElementById('notifBotToken').value = '';
        if (data.has_token) {
            document.getElementById('notifBotToken').placeholder = `Saved (${data.telegram_bot_token_masked}) — leave blank to keep`;
            const tokenHint = document.getElementById('notifTokenHint');
            if (tokenHint) tokenHint.textContent = 'Token is stored safely on the server.';
        }
        statusEl.className = 'notif-status success';
        statusEl.textContent = 'Settings saved';
    } catch (err) {
        statusEl.className = 'notif-status error';
        statusEl.textContent = `Error: ${err.message}`;
    } finally {
        saveBtn.disabled = false;
    }
}

async function sendTestNotification() {
    const testBtn = document.getElementById('notifTestBtn');
    const statusEl = document.getElementById('notifStatus');
    testBtn.disabled = true;
    statusEl.className = 'notif-status';
    statusEl.textContent = 'Sending test message...';

    try {
        const res = await fetch(`${getBaseUrl()}/api/notifications/test`, { method: 'POST' });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
        statusEl.className = 'notif-status success';
        statusEl.textContent = data.message || 'Test message sent';
    } catch (err) {
        statusEl.className = 'notif-status error';
        statusEl.textContent = `Error: ${err.message}`;
    } finally {
        testBtn.disabled = false;
    }
}

async function handleCameraReboot(camera, btn) {
    const statusEl = document.getElementById(`reboot-status-${camera.id}`);
    if (!confirm(`Reboot ${camera.name} (${camera.ip || camera.id})? Recording will pause for ~60–90 seconds.`)) {
        return;
    }

    const originalText = btn.innerHTML;
    btn.disabled = true;
    btn.textContent = 'Rebooting...';
    if (statusEl) {
        statusEl.className = 'reboot-status';
        statusEl.textContent = 'Sending ONVIF reboot command...';
    }

    try {
        const baseUrl = getBaseUrl();
        const res = await fetch(`${baseUrl}/api/camera/${encodeURIComponent(camera.id)}/reboot`, {
            method: 'POST',
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) {
            throw new Error(data.detail || `HTTP ${res.status}`);
        }
        if (statusEl) {
            statusEl.className = 'reboot-status success';
            statusEl.textContent = data.message || 'Reboot command accepted';
        }
    } catch (err) {
        if (statusEl) {
            statusEl.className = 'reboot-status error';
            statusEl.textContent = `Error: ${err.message}`;
        }
    } finally {
        btn.disabled = false;
        btn.innerHTML = originalText;
    }
}
