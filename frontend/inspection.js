const urlParams = new URLSearchParams(window.location.search);
const taskId = urlParams.get('id');

if (!taskId) {
    Swal.fire('Error', 'Task ID tidak ditemukan di URL!', 'error').then(() => {
        window.close();
    });
}

// Auto-detect API base URL from current page location
const API_BASE = window.location.origin;

document.getElementById('task-id-badge').textContent = `Memuat Task #${taskId}...`;

let allImages = [];
let currentImageIndex = 0;
let isRunningOCR = false;
let autofillTimerId = null;

async function loadData() {
    try {
        const res = await fetch(`${API_BASE}/api/tasks/${taskId}/details`);
        const data = await res.json();
        
        if (data.error) throw new Error(data.error);

        const task = data.task;
        const manifest = data.manifest_data || {};
        const ips = data.ips_data || {};
        
        document.getElementById('task-id-badge').textContent = task.task_id;
        
        const cleanField = (v) => (!v || v === '-') ? '' : v;

        // Populate Form
        document.getElementById('inp-container-no').value = cleanField(manifest.container_no);
        document.getElementById('inp-front-vehicle').value = cleanField(manifest.vehicle_serial);
        document.getElementById('inp-rear-vehicle').value = cleanField(manifest.rear_vehicle_no);
        document.getElementById('inp-driver').value = cleanField(manifest.driver_name);
        document.getElementById('inp-country').value = cleanField(manifest.country_of_origin);
        
        document.getElementById('inp-enter-time').value = ips.vehicle_enter_time || formatTime(task.create_time);
        document.getElementById('inp-scan-time').value = ips.scan_time ? ips.scan_time.replace(/\.\d+/, '') : '-';
        document.getElementById('inp-exit-time').value = manifest.exit_time || '-';
        
        document.getElementById('inp-weight').value = cleanField(manifest.container_weight);
        document.getElementById('inp-remark').value = cleanField(manifest.remark);

        if (ips.contents) {
            document.getElementById('inp-contents').value = ips.contents;
        }
        if (ips.conclusion === 'With Suspect' || ips.conclusion === 'Manual Control') {
            const suspectRadio = document.querySelector('input[name="conclusion"][value="With Suspect"]');
            if (suspectRadio) suspectRadio.checked = true;
        }
        
        // Populate Gallery
        const carousel = document.getElementById('carousel-container');
        carousel.innerHTML = '';
        allImages = [];
        
        // 1. Add CCR Images first
        if (ips.ccr_images) {
            // Find the 006 image if it exists
            const rearIndex = ips.ccr_images.findIndex(img => img.toLowerCase().includes('006.jpg') || img.includes('006.'));
            if (rearIndex > -1) {
                const rearImg = ips.ccr_images.splice(rearIndex, 1)[0];
                ips.ccr_images.unshift(rearImg);
            }
            
            ips.ccr_images.forEach(img => {
                allImages.push({url: img, type: 'CCR', badgeColor: '#DBEAFE'});
            });
        }
        
        // 2. Add X-Ray Images
        if (ips.images) {
            ips.images.forEach(img => {
                allImages.push({url: img, type: 'X-Ray', badgeColor: '#E2E8F0'});
            });
        }
        
        // 3. Add Camera Images
        if (ips.camera_images) {
            ips.camera_images.forEach(img => {
                allImages.push({url: img, type: 'Camera', badgeColor: '#FEF3C7'});
            });
        }
        
        if (allImages.length === 0) {
            carousel.innerHTML = `<div style="width: 100%; text-align: center; line-height: 100px; color: var(--ink-muted);">Belum ada gambar yang tersedia.</div>`;
            document.getElementById('main-img-badge').textContent = 'No Image Found';
            updateOcrButtonAvailability();
            return;
        }

        allImages.forEach((imgObj, idx) => {
            const thumb = document.createElement('button');
            thumb.type = 'button';
            thumb.className = `thumbnail ${idx === 0 ? 'active' : ''}`;
            thumb.style.backgroundImage = `url('${imgObj.url}')`;
            thumb.setAttribute('aria-label', `View ${imgObj.type} image ${idx + 1}`);
            thumb.setAttribute('aria-pressed', idx === 0 ? 'true' : 'false');
            thumb.innerHTML = `<span class="thumb-badge" style="background: ${imgObj.badgeColor}; color: #000;">${imgObj.type}</span>`;
            thumb.onclick = () => selectImage(idx, thumb);
            carousel.appendChild(thumb);
        });

        updateOcrButtonAvailability();

        // Select first image by default
        selectImage(0, carousel.firstChild);
        
    } catch (e) {
        Swal.fire('Gagal Memuat Data', e.message, 'error');
    }
}

function selectImage(index, thumbElement) {
    const thumbnails = document.querySelectorAll('.thumbnail');
    thumbnails.forEach(t => {
        t.classList.remove('active');
        t.setAttribute('aria-pressed', 'false');
    });
    if (thumbElement) {
        thumbElement.classList.add('active');
        thumbElement.setAttribute('aria-pressed', 'true');
    }

    const imgObj = allImages[index];
    if (!imgObj) return;

    currentImageIndex = index;

    const mainImg = document.getElementById('main-image-display');
    const mainBadge = document.getElementById('main-img-badge');
    const loading = document.getElementById('main-image-loading');

    // Show loading
    mainImg.style.display = 'none';
    loading.style.display = 'block';

    mainBadge.textContent = imgObj.type;
    mainBadge.style.background = imgObj.badgeColor;
    mainBadge.style.color = '#000';

    mainImg.onload = () => {
        loading.style.display = 'none';
        mainImg.style.display = 'block';
    };
    
    mainImg.onerror = () => {
        loading.style.display = 'none';
        mainBadge.textContent = 'Error loading image';
    };

    mainImg.src = imgObj.url;
}

function formatTime(unix) {
    if (!unix) return '-';
    return new Date(unix * 1000).toLocaleString('en-CA', { hour12: false }).replace(',', '');
}

function updateOcrButtonAvailability() {
    const ocrBtn = document.getElementById('btn-auto-ocr');
    if (!ocrBtn) return;

    const hasCCR = allImages.some(img => img.type === 'CCR');
    ocrBtn.disabled = !hasCCR;
    ocrBtn.title = hasCCR
        ? 'Baca nomor kontainer dari foto CCR (Alt+O)'
        : 'Tidak ada foto CCR pada task ini';
}

function selectImageByUrl(url) {
    if (!url) return false;
    const idx = allImages.findIndex(img => img.url === url);
    if (idx === -1) return false;

    const thumbs = document.querySelectorAll('#carousel-container .thumbnail');
    const thumb = thumbs[idx] || null;
    selectImage(idx, thumb);
    if (thumb) {
        const reducedMotion = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
        thumb.scrollIntoView({ behavior: reducedMotion ? 'auto' : 'smooth', block: 'nearest', inline: 'center' });
    }
    return true;
}

function clearElement(el) {
    while (el.firstChild) {
        el.removeChild(el.firstChild);
    }
}

function createMaterialIcon(name) {
    const icon = document.createElement('span');
    icon.className = 'material-symbols-outlined';
    icon.setAttribute('aria-hidden', 'true');
    icon.textContent = name;
    return icon;
}

function extractBasename(urlOrPath) {
    if (!urlOrPath) return '';
    const clean = String(urlOrPath).split('?')[0].split('#')[0];
    const parts = clean.split(/[\\/]/);
    return parts[parts.length - 1] || clean;
}

function formatConfidencePercent(confidence) {
    if (typeof confidence !== 'number' || Number.isNaN(confidence)) return null;
    return confidence <= 1 ? Math.round(confidence * 100) : Math.round(confidence);
}

function flashAutofillHighlight(inputEl) {
    if (!inputEl) return;
    if (autofillTimerId !== null) {
        clearTimeout(autofillTimerId);
    }
    inputEl.classList.remove('ocr-autofilled');
    // Force reflow so repeated OCR fills re-trigger the single highlight transition.
    void inputEl.offsetWidth;
    inputEl.classList.add('ocr-autofilled');
    autofillTimerId = setTimeout(() => {
        inputEl.classList.remove('ocr-autofilled');
        autofillTimerId = null;
    }, 1500);
}

function setOcrButtonLoading(ocrBtn, loading) {
    if (!ocrBtn) return;
    clearElement(ocrBtn);
    if (loading) {
        const spinner = document.createElement('span');
        spinner.className = 'spinner';
        spinner.style.width = '16px';
        spinner.style.height = '16px';
        spinner.style.margin = '0';
        spinner.style.borderWidth = '2px';
        spinner.style.borderTopColor = 'var(--ink-secondary)';
        spinner.setAttribute('aria-hidden', 'true');
        ocrBtn.appendChild(spinner);
        ocrBtn.appendChild(document.createTextNode('Membaca OCR...'));
        ocrBtn.disabled = true;
    } else {
        ocrBtn.appendChild(createMaterialIcon('document_scanner'));
        ocrBtn.appendChild(document.createTextNode('Auto OCR'));
        updateOcrButtonAvailability();
    }
}

function renderOcrLoading(statusBox) {
    if (!statusBox) return;
    clearElement(statusBox);
    statusBox.hidden = false;

    const header = document.createElement('div');
    header.className = 'ocr-status-header';

    const badge = document.createElement('span');
    badge.className = 'ocr-badge loading';
    badge.appendChild(createMaterialIcon('hourglass_top'));
    badge.appendChild(document.createTextNode('Memproses foto CCR...'));
    header.appendChild(badge);
    statusBox.appendChild(header);
}

function renderOcrError(statusBox, message) {
    if (!statusBox) return;
    clearElement(statusBox);
    statusBox.hidden = false;

    const header = document.createElement('div');
    header.className = 'ocr-status-header';

    const badge = document.createElement('span');
    badge.className = 'ocr-badge error';
    badge.appendChild(createMaterialIcon('error'));
    badge.appendChild(document.createTextNode('Gagal Membaca OCR'));
    header.appendChild(badge);

    const text = document.createElement('p');
    text.className = 'ocr-error-text';
    text.textContent = message;

    statusBox.appendChild(header);
    statusBox.appendChild(text);
}

function createChipButton(label, iconName, onClick, isMono = false) {
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = isMono ? 'ocr-chip ocr-chip--mono' : 'ocr-chip';
    if (iconName) {
        btn.appendChild(createMaterialIcon(iconName));
    }
    btn.appendChild(document.createTextNode(label));
    btn.addEventListener('click', onClick);
    return btn;
}

function renderOcrResult(statusBox, data, previousValue, containerInput) {
    if (!statusBox) return;
    clearElement(statusBox);
    statusBox.hidden = false;

    const header = document.createElement('div');
    header.className = 'ocr-status-header';

    const decision = String(data.decision || '').toLowerCase();
    const pct = formatConfidencePercent(data.confidence);
    const pctSuffix = pct !== null ? ` (${pct}%)` : '';

    let badgeClass = 'reject';
    let badgeIcon = 'error';
    let badgeText = `Rendah, Cek Manual${pctSuffix}`;

    if (decision === 'accept') {
        badgeClass = 'accept';
        badgeIcon = 'check_circle';
        badgeText = `Valid ISO, Yakin${pctSuffix}`;
    } else if (decision === 'review') {
        badgeClass = 'review';
        badgeIcon = 'warning';
        badgeText = `Perlu Verifikasi${pctSuffix}`;
    }

    const badge = document.createElement('span');
    badge.className = `ocr-badge ${badgeClass}`;
    badge.appendChild(createMaterialIcon(badgeIcon));
    badge.appendChild(document.createTextNode(badgeText));
    header.appendChild(badge);

    const isDual = data.container_idi === 2 || data.container_type === 'Two Short Containers';
    if (isDual) {
        const dualTag = document.createElement('span');
        dualTag.className = 'ocr-type-tag';
        dualTag.appendChild(createMaterialIcon('view_column'));
        dualTag.appendChild(document.createTextNode('Double Container (2x20ft)'));
        header.appendChild(dualTag);
    }

    statusBox.appendChild(header);

    const metaParts = [];
    const file1 = extractBasename(data.source_url || data.source_image);
    const file2 = isDual ? extractBasename(data.source_url2 || data.source_image2) : '';
    if (file1 && file2 && file1 !== file2) {
        metaParts.push(`Sumber: ${file1}, ${file2}`);
    } else if (file1) {
        metaParts.push(`Sumber: ${file1}`);
    }
    if (typeof data.elapsed_ms === 'number' && !Number.isNaN(data.elapsed_ms)) {
        metaParts.push(`${(data.elapsed_ms / 1000).toFixed(1)} dtk`);
    }
    if (data.timed_out) {
        metaParts.push('Batas waktu tercapai');
    }

    if (metaParts.length > 0) {
        const meta = document.createElement('div');
        meta.className = 'ocr-meta';
        meta.textContent = metaParts.join(' | ');
        statusBox.appendChild(meta);
    }

    if (isDual) {
        const dualRow = document.createElement('div');
        dualRow.className = 'ocr-actions-row';

        if (data.source_url) {
            dualRow.appendChild(createChipButton('Foto C1', 'photo_camera', () => {
                selectImageByUrl(data.source_url);
            }));
        }
        if (data.source_url2) {
            dualRow.appendChild(createChipButton('Foto C2', 'photo_camera', () => {
                selectImageByUrl(data.source_url2);
            }));
        }
        dualRow.appendChild(createChipButton('Tukar C1/C2', 'swap_horiz', () => {
            const parts = containerInput.value.split('\\');
            if (parts.length === 2) {
                containerInput.value = `${parts[1].trim()}\\${parts[0].trim()}`;
                flashAutofillHighlight(containerInput);
                containerInput.focus();
            }
        }));

        statusBox.appendChild(dualRow);
    } else if (Array.isArray(data.alternatives) && data.alternatives.length > 0) {
        const altRow = document.createElement('div');
        altRow.className = 'ocr-actions-row';

        const altLabel = document.createElement('span');
        altLabel.className = 'ocr-actions-label';
        altLabel.textContent = 'Alternatif:';
        altRow.appendChild(altLabel);

        data.alternatives.slice(0, 3).forEach(alt => {
            if (!alt || !alt.container_no) return;
            const altPct = formatConfidencePercent(alt.confidence);
            const chipText = altPct !== null ? `${alt.container_no} (${altPct}%)` : alt.container_no;
            const chip = createChipButton(chipText, null, () => {
                containerInput.value = alt.container_no;
                flashAutofillHighlight(containerInput);
                containerInput.focus();
                if (alt.source_url) {
                    selectImageByUrl(alt.source_url);
                }
            }, true);
            const altFile = extractBasename(alt.source_url || alt.source_image);
            if (altFile) {
                chip.title = `Pilih ${alt.container_no} dari ${altFile}`;
            }
            altRow.appendChild(chip);
        });

        if (altRow.children.length > 1) {
            statusBox.appendChild(altRow);
        }
    }

    if (previousValue && previousValue !== data.container_no) {
        const undoRow = document.createElement('div');
        undoRow.className = 'ocr-actions-row';
        const undoBtn = createChipButton(`Kembalikan (${previousValue})`, 'undo', () => {
            containerInput.value = previousValue;
            flashAutofillHighlight(containerInput);
            containerInput.focus();
        });
        undoRow.appendChild(undoBtn);
        statusBox.appendChild(undoRow);
    }
}

async function runAutoOCR() {
    const ccrImages = allImages.filter(img => img.type === 'CCR');
    if (isRunningOCR || ccrImages.length === 0) return;

    const ocrBtn = document.getElementById('btn-auto-ocr');
    const containerInput = document.getElementById('inp-container-no');
    const statusBox = document.getElementById('ocr-status-box');
    if (!containerInput || !statusBox) return;

    const ccrUrls = ccrImages.map(img => img.url);
    const currentImg = allImages[currentImageIndex];
    const activeUrl = (currentImg && currentImg.type === 'CCR') ? currentImg.url : null;
    const previousValue = containerInput.value.trim();

    isRunningOCR = true;
    setOcrButtonLoading(ocrBtn, true);
    renderOcrLoading(statusBox);

    try {
        const res = await fetch(`${API_BASE}/api/tasks/${taskId}/ocr-container`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                image_urls: ccrUrls,
                active_image_url: activeUrl
            })
        });

        let data = null;
        try {
            data = await res.json();
        } catch (_) {
            data = null;
        }

        if (!res.ok) {
            const errMsg = (data && (data.detail || data.error))
                || `Layanan OCR gagal merespons (HTTP ${res.status}). Periksa service atau isi nomor kontainer secara manual.`;
            renderOcrError(statusBox, errMsg);
            return;
        }

        const recognized = data && data.container_no ? String(data.container_no).trim() : '';
        const decision = data && data.decision ? String(data.decision).toLowerCase() : '';

        if (!recognized || decision === 'failed') {
            const failMsg = (data && data.detail)
                || 'Nomor kontainer tidak terbaca. Periksa foto CCR atau isi manual.';
            renderOcrError(statusBox, failMsg);
            return;
        }

        // Autofill only; never auto-submit so the operator verifies before saving.
        containerInput.value = recognized;
        flashAutofillHighlight(containerInput);
        containerInput.focus();

        if (data.source_url) {
            selectImageByUrl(data.source_url);
        }

        renderOcrResult(statusBox, { ...data, container_no: recognized }, previousValue, containerInput);
    } catch (_) {
        renderOcrError(
            statusBox,
            'Koneksi ke layanan Auto OCR gagal. Periksa koneksi jaringan atau isi nomor kontainer secara manual.'
        );
    } finally {
        isRunningOCR = false;
        setOcrButtonLoading(ocrBtn, false);
    }
}

async function submitInspection() {
    const btn = document.getElementById('btn-save-submit');
    const originalText = btn.innerHTML;
    
    // Gather data
    const conclusionEl = document.querySelector('input[name="conclusion"]:checked');
    const payload = {
        container_no: document.getElementById('inp-container-no').value.trim(),
        front_vehicle: document.getElementById('inp-front-vehicle').value.trim(),
        rear_vehicle: document.getElementById('inp-rear-vehicle').value.trim(),
        driver: document.getElementById('inp-driver').value.trim(),
        weight: document.getElementById('inp-weight').value.trim(),
        country: document.getElementById('inp-country').value.trim(),
        remark: document.getElementById('inp-remark').value.trim(),
        conclusion: conclusionEl ? conclusionEl.value : 'No Suspect',
        contents: document.getElementById('inp-contents').value.trim(),
        scan_time: document.getElementById('inp-scan-time').value.trim(),
        enter_time: document.getElementById('inp-enter-time').value.trim(),
        exit_time: document.getElementById('inp-exit-time').value.trim()
    };
    
    if (!payload.container_no) {
        Swal.fire('Peringatan', 'Nomor Kontainer tidak boleh kosong!', 'warning');
        document.getElementById('inp-container-no').focus();
        return;
    }

    const conclusionLabel = payload.conclusion === 'With Suspect'
        ? 'Manual Control (With Suspect)'
        : 'Pass (No Suspect)';
    
    const result = await Swal.fire({
        title: 'Konfirmasi Submit',
        text: `Anda akan menyimpan perubahan dan men-submit task ini dengan status "${conclusionLabel}". Lanjutkan?`,
        icon: 'question',
        showCancelButton: true,
        confirmButtonColor: '#2563EB',
        confirmButtonText: 'Ya, Lanjutkan'
    });
    
    if (!result.isConfirmed) return;
    
    btn.innerHTML = `<span class="spinner" style="width:16px; height:16px; margin:0; border-width:2px; border-top-color:#000;"></span> Menyimpan...`;
    btn.disabled = true;
    
    try {
        const res = await fetch(`${API_BASE}/api/tasks/${taskId}/update_and_submit`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(payload)
        });
        
        const data = await res.json();
        
        if (res.ok) {
            if (window.opener && !window.opener.closed) {
                window.opener.fetchTasks();
            }
            window.close();
        } else {
            Swal.fire('Error', data.detail || data.error, 'error');
            btn.innerHTML = originalText;
            btn.disabled = false;
        }
    } catch (e) {
        Swal.fire('Gagal', 'Koneksi gagal: ' + e.message, 'error');
        btn.innerHTML = originalText;
        btn.disabled = false;
    }
}

// Start
loadData();

// Shortcut Keys
document.addEventListener('keydown', function(e) {
    // Ctrl + Enter to Save & Submit
    if (e.ctrlKey && e.key === 'Enter') {
        e.preventDefault();
        // Use setTimeout to wait for the user to release the Enter key (keyup)
        // This prevents SweetAlert from instantly auto-confirming the dialog
        setTimeout(() => {
            submitInspection();
        }, 150);
    }
    
    // Alt + C to focus Container No. form
    if (e.altKey && e.key.toLowerCase() === 'c') {
        e.preventDefault();
        const containerInput = document.getElementById('inp-container-no');
        if (containerInput) {
            containerInput.focus();
            containerInput.select(); // Highlight existing text for quick replacement
        }
    }

    // Alt + O to run Auto OCR on CCR images
    if (e.altKey && !e.ctrlKey && !e.metaKey && e.key.toLowerCase() === 'o') {
        e.preventDefault();
        runAutoOCR();
    }
});



