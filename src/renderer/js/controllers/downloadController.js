/**
 * Download Controller
 * Manages active downloads queue, progress updates from Socket.IO, speeds, and archive extraction triggers.
 */

class DownloadController {
    constructor() {
        this.jobs = new Map();
        this.queueContainer = document.getElementById('downloadQueueContainer');
        this.emptyState = document.getElementById('downloadEmptyState');
        this.speedUnit = 'MB/s'; // or 'Mbps'
        this.sizeUnit = 'GB'; // 'GB' or 'MB'
        this.showSpeed = true;
        this.showPercent = true;
        this.showTotal = true;
    }

    async init() {
        this.bindEvents();
        await this.loadSettingsPreferences();
        this.loadExistingDownloads();
    }

    async loadSettingsPreferences() {
        try {
            const data = await window.apiClient.getSettings();
            if (data && data.settings) {
                if (data.settings.speed_unit) this.speedUnit = data.settings.speed_unit;
                if (data.settings.size_unit) {
                    this.sizeUnit = data.settings.size_unit;
                } else if (data.settings.show_size_in_gb !== undefined) {
                    this.sizeUnit = data.settings.show_size_in_gb ? 'GB' : 'MB';
                }
                if (data.settings.show_download_speed !== undefined) this.showSpeed = Boolean(data.settings.show_download_speed);
                if (data.settings.show_download_percent !== undefined) this.showPercent = Boolean(data.settings.show_download_percent);
                if (data.settings.show_download_total !== undefined) this.showTotal = Boolean(data.settings.show_download_total);
            }
        } catch (err) {
            console.error('[DownloadController] Failed to load preferences:', err);
        }
    }

    bindEvents() {
        window.apiClient.on('download_progress', (data) => {
            this.handleProgressUpdate(data);
        });

        window.apiClient.on('extraction_status', (data) => {
            this.handleExtractionUpdate(data);
        });

        document.addEventListener('click', (e) => {
            if (!e.target.closest('.dl-switch-source-wrap')) {
                document.querySelectorAll('.dl-source-dropdown').forEach(menu => {
                    menu.style.display = 'none';
                });
            }
        });
    }

    async loadExistingDownloads() {
        try {
            const data = await window.apiClient.getDownloads();
            if (data.jobs && Array.isArray(data.jobs)) {
                this.jobs.clear();
                data.jobs.forEach(job => {
                    if (job.status !== 'cancelled') {
                        this.jobs.set(job.id, job);
                    }
                });
                this.renderQueue();
            }
        } catch (err) {
            console.error('[DownloadController] Failed to load jobs:', err);
        }
    }

    handleProgressUpdate(data) {
        if (!data || !data.id) return;
        if (data.status === 'cancelled') {
            this.jobs.delete(data.id);
            this.renderQueue();
            return;
        }
        this.jobs.set(data.id, data);
        this.updateJobCard(data);

        // Notify if just completed
        if (data.status === 'completed' && !data._notified) {
            data._notified = true;
            window.uiController.showToast(`Download finished: ${data.filename || data.meta?.title}`, 'success');
            if (window.libraryController) {
                window.libraryController.loadGames();
            }
        }
    }

    handleExtractionUpdate(data) {
        if (!data) return;

        // Locate any matching jobs by job_id, archive/dest_file, or title
        const matchingJobs = [];
        if (data.job_id && this.jobs.has(data.job_id)) {
            matchingJobs.push(this.jobs.get(data.job_id));
        }
        for (const j of this.jobs.values()) {
            if (matchingJobs.includes(j)) continue;
            const matchFile = data.file && (j.dest_file === data.file || j.filename === data.file || (j.dest_file && j.dest_file.endsWith(data.file)));
            const matchTitle = data.title && j.meta?.title && j.meta.title.toLowerCase() === data.title.toLowerCase();
            if (matchFile || matchTitle) {
                matchingJobs.push(j);
            }
        }

        if (data.status === 'extracting') {
            window.uiController.showToast(`Extracting: ${data.title || data.file || 'archive'}...`, 'info');
            matchingJobs.forEach(j => {
                j.status = 'extracting';
                j.eta = 'Unpacking to Games directory...';
                j.error_msg = '';
                this.updateJobCard(j);
            });
        } else if (data.status === 'success' || data.status === 'extracted') {
            const destFolder = data.dest || data.game_dir;
            window.uiController.showToast(`Extraction complete! Ready to play in ${destFolder || 'Games'}`, 'success');
            matchingJobs.forEach(j => {
                j.status = 'completed';
                j.progress = 100.0;
                j.speed_bytes = 0;
                j.eta = 'Installed / Ready';
                j.error_msg = '';
                if (destFolder) {
                    j.meta = j.meta || {};
                    j.meta.extracted_dir = destFolder;
                }
                this.updateJobCard(j);
            });
            if (window.libraryController) {
                window.libraryController.loadGames();
            }
        } else if (data.status === 'error') {
            window.uiController.showToast(`Extraction notice: ${data.error}`, 'danger');
            matchingJobs.forEach(j => {
                j.status = 'completed';
                j.eta = 'Done (Extraction Failed)';
                j.error_msg = `Extraction notice: ${data.error}`;
                this.updateJobCard(j);
            });
        }
    }

    renderQueue() {
        if (!this.queueContainer) return;
        const jobList = Array.from(this.jobs.values());

        if (jobList.length === 0) {
            if (this.emptyState) this.emptyState.style.display = 'flex';
            this.queueContainer.innerHTML = '';
            return;
        }

        if (this.emptyState) this.emptyState.style.display = 'none';
        this.queueContainer.innerHTML = '';

        jobList.reverse().forEach(job => {
            const el = this.createJobElement(job);
            this.queueContainer.appendChild(el);
        });
    }

    formatDownloadProgress(downloaded, total) {
        if (!total || total === 0) {
            if (downloaded && downloaded > 0) {
                return this.formatBytes(downloaded);
            }
            return '--';
        }

        const GB = 1024 * 1024 * 1024;
        const isPreferredGB = (this.sizeUnit || 'GB').toUpperCase() === 'GB';

        if (isPreferredGB) {
            if (total >= GB) {
                const totalStr = this.formatBytes(total, 'GB');
                const downloadedStr = (downloaded >= GB)
                    ? this.formatBytes(downloaded, 'GB')
                    : this.formatBytes(downloaded, 'MB');
                return `${downloadedStr} / ${totalStr}`;
            } else {
                // When in GB mode but file is less than 1 GB, automatically switch to MB for this specific download
                const totalStr = this.formatBytes(total, 'MB');
                const downloadedStr = this.formatBytes(downloaded, 'MB');
                return `${downloadedStr} / ${totalStr}`;
            }
        } else {
            // Preferred unit is MB: format both in MB
            const totalStr = this.formatBytes(total, 'MB');
            const downloadedStr = this.formatBytes(downloaded, 'MB');
            return `${downloadedStr} / ${totalStr}`;
        }
    }

    getSubtitleContent(job) {
        if (job.error_msg) {
            return `<span style="color: var(--danger);"><i class="fa-solid fa-triangle-exclamation"></i> ${job.error_msg}</span>`;
        }
        if (job.status === 'extracting') {
            const sizeStr = this.formatBytes(job.total_bytes || job.downloaded_bytes);
            return `${job.filename || 'Archive'} &bull; <span class="download-size-text">${sizeStr} Archive</span> &bull; <span style="color: var(--accent);"><i class="fa-solid fa-gear fa-spin"></i> Unpacking to disk...</span>`;
        }
        const parts = [job.filename || 'Archive'];
        if (this.showTotal) {
            parts.push(`<span class="download-size-text">${this.formatDownloadProgress(job.downloaded_bytes, job.total_bytes)}</span>`);
        }
        return parts.join(' &bull; ');
    }

    getAvailableSourcesForJob(job) {
        if (!job) return [];
        const games = window.libraryController?.games || [];
        const gameId = job.meta?.game_id;
        const jobTitle = (job.meta?.title || '').trim().toLowerCase();
        const game = games.find(g =>
            (gameId && g.id === gameId) ||
            (jobTitle && g.title && g.title.trim().toLowerCase() === jobTitle)
        );
        if (!game) return [];

        const isFix = String(job.meta?.type || '').toLowerCase() === 'fix';
        const sources = [];
        const primaryParts = Array.isArray(game.parts) && game.parts.length > 0
            ? game.parts
            : (game.main_game_url ? [game.main_game_url] : []);
        const primaryHost = game.host || 'Primary';

        if (isFix ? Boolean(game.fix_url) : primaryParts.length > 0) {
            sources.push({
                host: primaryHost,
                parts: primaryParts,
                fix_url: game.fix_url || ''
            });
        }

        const mirrors = game.mirrors || {};
        for (const [mHost, mData] of Object.entries(mirrors)) {
            if (!mData) continue;
            const mParts = Array.isArray(mData.parts) && mData.parts.length > 0
                ? mData.parts
                : (mData.url ? [mData.url] : []);
            const mFix = mData.fix_url || '';
            if (isFix ? Boolean(mFix) : mParts.length > 0) {
                if (!sources.some(s => s.host.toLowerCase() === mHost.toLowerCase())) {
                    sources.push({
                        host: mHost,
                        parts: mParts,
                        fix_url: mFix
                    });
                }
            }
        }
        return sources;
    }

    toggleSwitchSourceMenu(jobId) {
        const targetMenu = document.getElementById(`dl-source-menu-${jobId}`);
        if (!targetMenu) return;
        const willOpen = targetMenu.style.display !== 'flex';
        document.querySelectorAll('.dl-source-dropdown').forEach(menu => {
            menu.style.display = 'none';
        });
        targetMenu.style.display = willOpen ? 'flex' : 'none';
    }

    async switchJobSource(jobId, newHost) {
        document.querySelectorAll('.dl-source-dropdown').forEach(menu => {
            menu.style.display = 'none';
        });
        const job = this.jobs.get(jobId);
        if (!job) return;
        const sources = this.getAvailableSourcesForJob(job);
        const sourceObj = sources.find(s => s.host.toLowerCase() === String(newHost).toLowerCase());
        if (!sourceObj) {
            window.uiController?.showToast(`Mirror '${newHost}' not found for this download.`, 'warning');
            return;
        }
        try {
            const res = await window.apiClient.switchDownloadSource({
                job_id: jobId,
                new_host: sourceObj.host,
                part_urls: sourceObj.parts,
                fix_url: sourceObj.fix_url,
                switch_all_parts: true
            });
            if (res && res.success) {
                window.uiController?.showToast(`Switched download source to ${sourceObj.host}!`, 'success');
            } else {
                window.uiController?.showToast(res?.error || 'Could not switch download source.', 'danger');
            }
        } catch (err) {
            window.uiController?.showToast(`Failed to switch source: ${err.message}`, 'danger');
        }
    }

    renderActionsHtml(job) {
        const percent = (job.progress || 0).toFixed(1);
        const speedFormatted = this.formatSpeed(job.speed_bytes || 0);
        const targetFolder = job.meta?.extracted_dir || job.dest_file;
        const canSwitchSource = (job.status === 'paused' || job.status === 'error' || job.status === 'queued');
        const availableSources = canSwitchSource ? this.getAvailableSourcesForJob(job) : [];
        const currentHost = String(job.meta?.host || '').toLowerCase();

        const switchSourceHtml = (canSwitchSource && availableSources.length > 1) ? `
            <div class="dl-switch-source-wrap" style="position: relative; display: inline-block;">
                <button class="btn btn-sm btn-secondary" title="Switch download mirror/source (updates all parts for this game)" onclick="event.stopPropagation(); window.downloadController.toggleSwitchSourceMenu('${job.id}')">
                    <i class="fa-solid fa-repeat"></i> Switch Source <i class="fa-solid fa-chevron-down" style="font-size: 9px; margin-left: 2px;"></i>
                </button>
                <div id="dl-source-menu-${job.id}" class="dl-source-dropdown" style="display: none;">
                    ${availableSources.map(src => {
                        const isActive = currentHost && src.host.toLowerCase() === currentHost;
                        const escapedHost = src.host.replace(/'/g, "\\'");
                        return `
                            <button type="button" class="dl-source-option ${isActive ? 'active' : ''}" onclick="event.stopPropagation(); window.downloadController.switchJobSource('${job.id}', '${escapedHost}')">
                                <span><i class="fa-solid fa-server" style="margin-right: 6px; color: var(--accent);"></i>${src.host}</span>
                                ${isActive ? '<span class="dl-source-badge">Current</span>' : `<span class="dl-source-badge">${src.parts.length} ${src.parts.length === 1 ? 'part' : 'parts'}</span>`}
                            </button>
                        `;
                    }).join('')}
                </div>
            </div>
        ` : '';

        const canInAppDownload = Boolean(
            job.url && window.api && typeof window.api.openDownloadWindow === 'function'
        );
        const needsBrowser = Boolean(job.meta?.needs_browser);
        const hasTotal = Boolean(job.total_bytes && job.total_bytes > 0);
        const showPercentBadge = this.showPercent && (
            (job.status === 'downloading' && hasTotal) ||
            job.status === 'paused' ||
            job.status === 'completed'
        );

        let errorActionsHtml = '';
        if (job.status === 'error') {
            if (canInAppDownload && needsBrowser) {
                errorActionsHtml = `
                    <button class="btn btn-sm btn-primary" title="Open in built-in browser to complete Cloudflare check and download" onclick="window.downloadController.openInAppDownload('${job.id}')">
                        <i class="fa-solid fa-window-restore"></i> In-App Download
                    </button>
                    <button class="btn btn-sm btn-secondary" title="Retry this download part" onclick="window.downloadController.retryJob('${job.id}')">
                        <i class="fa-solid fa-arrows-rotate"></i> Retry
                    </button>
                `;
            } else {
                errorActionsHtml = `
                    <button class="btn btn-sm btn-primary" title="Retry this download part" onclick="window.downloadController.retryJob('${job.id}')">
                        <i class="fa-solid fa-arrows-rotate"></i> Retry
                    </button>
                    ${canInAppDownload ? `
                        <button class="btn btn-sm btn-secondary" title="Open in built-in browser to complete download" onclick="window.downloadController.openInAppDownload('${job.id}')">
                            <i class="fa-solid fa-window-restore"></i> In-App Download
                        </button>
                    ` : ''}
                `;
            }
        }

        return `
            <span class="download-speed-badge" style="${(this.showSpeed && job.status === 'downloading') ? '' : 'display: none;'}">${speedFormatted}</span>
            <span class="download-percent-badge" style="${showPercentBadge ? '' : 'display: none;'}">${percent}%</span>
            ${job.status === 'extracting' ? `
                <span class="download-speed-badge" style="color: var(--accent); background: rgba(212, 168, 83, 0.15);"><i class="fa-solid fa-gear fa-spin"></i> Extracting...</span>
            ` : ''}
            ${job.status === 'downloading' && !job.meta?.via_browser ? `
                <button class="btn-icon" title="Pause" onclick="window.downloadController.pauseJob('${job.id}')">
                    <i class="fa-solid fa-pause"></i>
                </button>
            ` : (job.status === 'paused' ? `
                <button class="btn-icon" title="Resume" onclick="window.downloadController.resumeJob('${job.id}')">
                    <i class="fa-solid fa-play"></i>
                </button>
            ` : '')}
            ${switchSourceHtml}
            ${errorActionsHtml}
            ${job.status === 'error' && job.url ? `
                <button class="btn btn-sm btn-secondary" title="Open Link in Browser" onclick="window.downloadController.openExternalUrl('${job.url}')">
                    <i class="fa-solid fa-arrow-up-right-from-square"></i> Open Link
                </button>
            ` : ''}
            ${job.status === 'completed' && targetFolder ? `
                <button class="btn btn-sm btn-secondary" title="Open Game Folder" onclick="window.downloadController.openFolder('${targetFolder.replace(/\\/g, '\\\\')}')">
                    <i class="fa-solid fa-folder-open"></i> Open Folder
                </button>
            ` : ''}
            ${job.status === 'completed' ? `
                <button class="btn btn-sm btn-primary" title="Extract / Re-extract" onclick="window.downloadController.extractJob('${job.id}')">
                    <i class="fa-solid fa-file-zipper"></i> Extract
                </button>
            ` : ''}
            ${job.status !== 'completed' && job.status !== 'extracting' ? `
                <button class="btn-icon btn-icon-danger" title="Cancel / Remove" onclick="window.downloadController.cancelJob('${job.id}')">
                    <i class="fa-solid fa-xmark"></i>
                </button>
            ` : ''}
        `;
    }

    createJobElement(job) {
        const div = document.createElement('div');
        div.className = `glass-card download-card status-${job.status}`;
        div.id = `job-${job.id}`;
        div._lastRenderedStatus = job.status;
        div._lastNeedsBrowser = Boolean(job.meta?.needs_browser);
        div._lastHasTotal = Boolean(job.total_bytes && job.total_bytes > 0);
        div._lastViaBrowser = Boolean(job.meta?.via_browser);

        const percent = (job.progress || 0).toFixed(1);
        const hasTotal = div._lastHasTotal;
        const isIndeterminate = (
            job.status === 'resolving' ||
            job.status === 'connecting' ||
            job.status === 'extracting' ||
            (job.status === 'downloading' && !hasTotal)
        );
        const cleanJobId = String(job.id || '').replace(/^job_/i, '');
        const title = job.meta?.title || job.filename || `Download #${cleanJobId}`;

        const getStatusText = (status, pct) => {
            const pctStr = this.showPercent ? ` (${pct}%)` : '';
            switch(status) {
                case 'resolving': return 'RESOLVING LINK...';
                case 'connecting': return 'CONNECTING TO STREAM...';
                case 'downloading': return `DOWNLOADING${hasTotal ? pctStr : ''}`;
                case 'extracting': return 'EXTRACTING ARCHIVE...';
                case 'completed':
                    if (job.eta && job.eta.includes('Waiting for')) return 'WAITING FOR ALL PARTS';
                    if (job.eta && job.eta.includes('Extraction Failed')) return 'EXTRACTION FAILED';
                    return 'INSTALLED / READY';
                case 'paused': return `PAUSED${pctStr}`;
                case 'error': return 'DOWNLOAD ERROR';
                case 'cancelled': return 'CANCELLED';
                default: return `${status.toUpperCase()}${pctStr}`;
            }
        };

        const getIconClass = (status) => {
            switch(status) {
                case 'error': return 'fa-solid fa-circle-exclamation';
                case 'resolving':
                case 'connecting': return 'fa-solid fa-circle-notch fa-spin';
                case 'extracting': return 'fa-solid fa-box-archive fa-bounce';
                case 'completed':
                    if (job.eta && job.eta.includes('Waiting for')) return 'fa-solid fa-clock';
                    if (job.eta && job.eta.includes('Extraction Failed')) return 'fa-solid fa-circle-exclamation';
                    return 'fa-solid fa-circle-check';
                default: return 'fa-solid fa-cloud-arrow-down';
            }
        };

        const getIconColor = (status) => {
            switch(status) {
                case 'error': return 'color: var(--danger);';
                case 'extracting': return 'color: var(--accent);';
                case 'resolving':
                case 'connecting': return 'color: var(--accent);';
                case 'completed':
                    if (job.eta && job.eta.includes('Waiting for')) return 'color: var(--accent);';
                    if (job.eta && job.eta.includes('Extraction Failed')) return 'color: var(--danger);';
                    return 'color: var(--success);';
                default: return '';
            }
        };

        div.innerHTML = `
            <div class="download-card-header">
                <div class="download-title-area">
                    <i class="${getIconClass(job.status)} download-icon" style="${getIconColor(job.status)}"></i>
                    <div>
                        <h4 class="download-title">${title}</h4>
                        <span class="download-subtitle">${this.getSubtitleContent(job)}</span>
                    </div>
                </div>
                <div class="download-actions">
                    ${this.renderActionsHtml(job)}
                </div>
            </div>
            <div class="download-progress-bar">
                <div class="progress-bar-fill ${job.status === 'error' ? 'bg-danger' : (isIndeterminate ? 'progress-indeterminate' : '')}" style="width: ${job.status === 'completed' || isIndeterminate ? 100 : percent}%;"></div>
            </div>
            <div class="download-card-footer">
                <span class="download-status-label status-text-${job.status}">${getStatusText(job.status, percent)}</span>
                <span class="download-eta">${this.formatEtaText(job)}</span>
            </div>
        `;
        return div;
    }

    updateJobCard(job) {
        const card = document.getElementById(`job-${job.id}`);
        if (!card) {
            this.renderQueue();
            return;
        }

        card.className = `glass-card download-card status-${job.status}`;

        const percent = (job.progress || 0).toFixed(1);
        const hasTotal = Boolean(job.total_bytes && job.total_bytes > 0);
        const isIndeterminate = (
            job.status === 'resolving' ||
            job.status === 'connecting' ||
            job.status === 'extracting' ||
            (job.status === 'downloading' && !hasTotal)
        );
        const fill = card.querySelector('.progress-bar-fill');
        if (fill) {
            fill.style.width = `${job.status === 'completed' || isIndeterminate ? 100 : percent}%`;
            if (job.status === 'error') fill.classList.add('bg-danger');
            else fill.classList.remove('bg-danger');

            if (isIndeterminate) {
                fill.classList.add('progress-indeterminate');
            } else {
                fill.classList.remove('progress-indeterminate');
            }
        }

        const speedBadge = card.querySelector('.download-speed-badge');
        if (speedBadge) {
            if (this.showSpeed && job.status === 'downloading') {
                speedBadge.style.display = 'inline-flex';
                speedBadge.textContent = this.formatSpeed(job.speed_bytes || 0);
            } else {
                speedBadge.style.display = 'none';
            }
        }

        const percentBadge = card.querySelector('.download-percent-badge');
        if (percentBadge) {
            if (this.showPercent && ((job.status === 'downloading' && hasTotal) || job.status === 'paused' || job.status === 'completed')) {
                percentBadge.style.display = 'inline-flex';
                percentBadge.textContent = `${percent}%`;
            } else {
                percentBadge.style.display = 'none';
            }
        }

        const statusLabel = card.querySelector('.download-status-label');
        if (statusLabel) {
            statusLabel.className = `download-status-label status-text-${job.status}`;
            if (job.status === 'extracting') statusLabel.textContent = 'EXTRACTING ARCHIVE...';
            else if (job.status === 'completed') {
                if (job.eta && job.eta.includes('Waiting for')) statusLabel.textContent = 'WAITING FOR ALL PARTS';
                else if (job.eta && job.eta.includes('Extraction Failed')) statusLabel.textContent = 'EXTRACTION FAILED';
                else statusLabel.textContent = 'INSTALLED / READY';
            } else if (job.status === 'downloading') {
                const pctStr = (this.showPercent && hasTotal) ? ` (${percent}%)` : '';
                statusLabel.textContent = `DOWNLOADING${pctStr}`;
            } else {
                const pctStr = this.showPercent ? ` (${percent}%)` : '';
                statusLabel.textContent = `${job.status.toUpperCase()}${pctStr}`;
            }
        }

        const subtitle = card.querySelector('.download-subtitle');
        if (subtitle) {
            subtitle.innerHTML = this.getSubtitleContent(job);
        }

        const eta = card.querySelector('.download-eta');
        if (eta) {
            eta.textContent = this.formatEtaText(job);
        }

        const targetFolder = job.meta?.extracted_dir || job.dest_file;
        const currentHost = job.meta?.host || '';
        const needsBrowser = Boolean(job.meta?.needs_browser);
        const viaBrowser = Boolean(job.meta?.via_browser);
        if (
            card._lastRenderedStatus !== job.status ||
            card._lastExtractedDir !== targetFolder ||
            card._lastEta !== job.eta ||
            card._lastHost !== currentHost ||
            card._lastNeedsBrowser !== needsBrowser ||
            card._lastHasTotal !== hasTotal ||
            card._lastViaBrowser !== viaBrowser
        ) {
            card._lastRenderedStatus = job.status;
            card._lastExtractedDir = targetFolder;
            card._lastEta = job.eta;
            card._lastHost = currentHost;
            card._lastNeedsBrowser = needsBrowser;
            card._lastHasTotal = hasTotal;
            card._lastViaBrowser = viaBrowser;
            const actions = card.querySelector('.download-actions');
            if (actions) {
                actions.innerHTML = this.renderActionsHtml(job);
            }
        }

        const icon = card.querySelector('.download-icon');
        if (icon) {
            if (job.status === 'completed') {
                if (job.eta && job.eta.includes('Waiting for')) {
                    icon.className = 'fa-solid fa-clock download-icon';
                    icon.style.color = 'var(--accent)';
                } else if (job.eta && job.eta.includes('Extraction Failed')) {
                    icon.className = 'fa-solid fa-circle-exclamation download-icon';
                    icon.style.color = 'var(--danger)';
                } else {
                    icon.className = 'fa-solid fa-circle-check download-icon';
                    icon.style.color = 'var(--success)';
                }
            } else if (job.status === 'extracting') {
                icon.className = 'fa-solid fa-box-archive fa-bounce download-icon';
                icon.style.color = 'var(--accent)';
            } else if (job.status === 'error') {
                icon.className = 'fa-solid fa-circle-exclamation download-icon';
                icon.style.color = 'var(--danger)';
            } else if (job.status === 'resolving' || job.status === 'connecting') {
                icon.className = 'fa-solid fa-circle-notch fa-spin download-icon';
                icon.style.color = 'var(--accent)';
            } else {
                icon.className = 'fa-solid fa-cloud-arrow-down download-icon';
                icon.style.color = '';
            }
        }
    }

    async pauseJob(jobId) {
        try {
            await window.apiClient.pauseDownload(jobId);
        } catch (err) {
            window.uiController.showToast('Failed to pause download', 'danger');
        }
    }

    async resumeJob(jobId) {
        try {
            await window.apiClient.resumeDownload(jobId);
        } catch (err) {
            window.uiController.showToast('Failed to resume download', 'danger');
        }
    }

    async cancelJob(jobId) {
        try {
            await window.apiClient.cancelDownload(jobId);
            this.jobs.delete(jobId);
            this.renderQueue();
            window.uiController.showToast('Download cancelled', 'info');
        } catch (err) {
            window.uiController.showToast('Failed to cancel download', 'danger');
        }
    }

    async retryJob(jobId, newUrl = null) {
        try {
            window.uiController.showToast('Retrying download...', 'info');
            const res = await window.apiClient.retryDownload(jobId, newUrl);
            if (!res || !res.success) {
                window.uiController.showToast('Could not restart download', 'danger');
            }
        } catch (err) {
            console.error('[DownloadController] Retry error:', err);
            window.uiController.showToast('Failed to retry download', 'danger');
        }
    }

    async extractJob(jobId) {
        const job = this.jobs.get(jobId);
        if (!job || !job.dest_file) return;

        // Immediately update card to extracting state
        job.status = 'extracting';
        job.eta = 'Unpacking to Games directory...';
        job.error_msg = '';
        this.updateJobCard(job);

        window.uiController.showToast('Starting extraction...', 'info');
        try {
            await window.apiClient.extractArchive({
                job_id: jobId,
                archive_path: job.dest_file,
                title: job.meta?.title,
                extract_dir: job.meta?.extract_dir || ''
            });
        } catch (err) {
            job.status = 'completed';
            job.eta = 'Done (Extraction Failed)';
            job.error_msg = `Extraction trigger failed: ${err.message}`;
            this.updateJobCard(job);
            window.uiController.showToast(`Extraction trigger failed: ${err.message}`, 'danger');
        }
    }

    async openFolder(folderPath) {
        if (!folderPath) return;
        if (window.api && window.api.openPath) {
            const res = await window.api.openPath(folderPath);
            if (res && res.error) {
                window.uiController.showToast(`Could not open folder: ${res.error}`, 'danger');
            }
        } else {
            window.uiController.showToast(`Game path: ${folderPath}`, 'info');
        }
    }

    formatBytes(bytes, forceUnit = null) {
        if (!bytes || bytes <= 0) return forceUnit ? `0 ${forceUnit}` : '0 B';
        const MB = 1024 * 1024;
        const GB = 1024 * 1024 * 1024;

        if (forceUnit === 'MB') {
            const val = bytes / MB;
            return (val >= 100 ? Math.round(val).toLocaleString() : parseFloat(val.toFixed(1)).toLocaleString()) + ' MB';
        }
        if (forceUnit === 'GB') {
            const val = bytes / GB;
            return parseFloat(val.toFixed(1)) + ' GB';
        }

        const k = 1024;
        const sizes = ['B', 'KB', 'MB', 'GB', 'TB'];
        const i = Math.floor(Math.log(bytes) / Math.log(k));
        return parseFloat((bytes / Math.pow(k, i)).toFixed(1)) + ' ' + sizes[i];
    }

    formatSpeed(bytesPerSec) {
        if (!bytesPerSec || bytesPerSec === 0) return '0 MB/s';
        if (this.speedUnit === 'Mbps') {
            const mbps = (bytesPerSec * 8) / (1024 * 1024);
            return `${mbps.toFixed(1)} Mbps`;
        }
        const mb = bytesPerSec / (1024 * 1024);
        return `${mb.toFixed(1)} MB/s`;
    }

    formatEtaText(job) {
        if (job.status === 'extracting') return 'Unpacking to Games directory...';
        if (job.status === 'completed') return job.eta || 'Installed / Ready';
        if (job.eta) {
            if (
                job.eta.startsWith('In-App Browser') ||
                job.eta.startsWith('Complete download') ||
                job.eta.startsWith('Resolving via') ||
                job.eta.startsWith('Waiting for In-App') ||
                job.eta.startsWith('Bot check') ||
                job.eta.startsWith('Action required')
            ) {
                return job.eta;
            }
            return 'ETA: ' + job.eta;
        }
        if (job.error_msg) return 'Failed';
        if (job.status === 'resolving') return 'Resolving host link';
        return '';
    }

    async openInAppDownload(jobId) {
        if (!window.api || typeof window.api.openDownloadWindow !== 'function') {
            window.uiController?.showToast('In-App Download is only available in the desktop app.', 'warning');
            return;
        }
        try {
            const res = await window.api.openDownloadWindow(jobId);
            if (res && res.success) {
                window.uiController?.showToast(
                    'In-App Download window opened — complete the check and click Download.',
                    'info'
                );
            } else {
                window.uiController?.showToast(res?.error || 'Could not open In-App Download window.', 'danger');
            }
        } catch (err) {
            window.uiController?.showToast(`In-App Download failed: ${err?.message || err}`, 'danger');
        }
    }

    openExternalUrl(url) {
        if (!url) return;
        if (window.api && window.api.openExternal) {
            window.api.openExternal(url);
        } else {
            window.open(url, '_blank');
        }
    }
}

window.downloadController = new DownloadController();
