/* MangaTrack Translator Studio & Temporary Upload Reader */
const CSRF_TOKEN = document.querySelector('meta[name="csrf-token"]')?.content || "";
const HOME_CONFIG = JSON.parse(document.getElementById("mt-translator-home-config")?.textContent || "{}");
const TRANSLATOR_AUTH_TOKEN = HOME_CONFIG.translatorAuthToken || "";
const URLS = HOME_CONFIG.urls || {};

const state = {
    mode: "url",             // "url" | "upload"
    layout: "webtoon",       // "webtoon" | "manga"
    showOriginal: false,
    historyId: null,
    chapterTitle: "",
    chapterNumber: null,
    seriesId: "",
    sourceLang: "auto",
    targetLang: "fr",
    skipFreeText: false,
    referer: null,
    nextChapterUrl: null,
    prevChapterUrl: null,
    pages: [],               // [{index, url?, file?, status, data?}]
    completed: 0,
    currentMangaPage: 0,
    sessionToken: 0,
};

async function checkWorkerHealth() {
    const badge = document.getElementById("worker-status-badge");
    if (!badge) return;
    try {
        const resp = await fetch(URLS.health);
        if (resp.ok) {
            badge.className = "badge badge-success badge-lg shrink-0 gap-2 px-3 text-xs font-semibold";
            badge.innerHTML = "● Moteur prêt";
            return;
        }
    } catch (_) {}
    badge.className = "badge badge-warning gap-2 py-3 px-3 text-xs max-w-full";
    badge.title = "Le moteur de traduction est temporairement indisponible";
    badge.innerHTML = "● Moteur hors ligne";
}
checkWorkerHealth();

function switchInputTab(tab) {
    const urlForm = document.getElementById("url-translate-form");
    const uploadForm = document.getElementById("upload-translate-form");
    const btnUrl = document.getElementById("tab-btn-url");
    const btnUpload = document.getElementById("tab-btn-upload");

    hideError();
    if (tab === "url") {
        urlForm.classList.remove("hidden");
        uploadForm.classList.add("hidden");
        btnUrl.className = "btn btn-sm btn-primary rounded-full gap-2 px-4";
        btnUpload.className = "btn btn-sm btn-ghost rounded-full gap-2 px-4";
    } else {
        urlForm.classList.add("hidden");
        uploadForm.classList.remove("hidden");
        btnUrl.className = "btn btn-sm btn-ghost rounded-full gap-2 px-4";
        btnUpload.className = "btn btn-sm btn-primary rounded-full gap-2 px-4";
    }
}

function showError(msg) {
    const box = document.getElementById("translator-error");
    document.getElementById("translator-error-text").textContent = msg;
    box.classList.remove("hidden");
}
function hideError() {
    document.getElementById("translator-error").classList.add("hidden");
}

function buildStrokeShadow(strokeColor, isComplexBg) {
    if (!isComplexBg || !strokeColor) return "none";
    const c = strokeColor;
    return [
        `-1.5px -1.5px 0 ${c}`, `1.5px -1.5px 0 ${c}`,
        `-1.5px  1.5px 0 ${c}`, `1.5px  1.5px 0 ${c}`,
        `0px -1.5px 0 ${c}`, `0px  1.5px 0 ${c}`,
        `-1.5px 0px 0 ${c}`, `1.5px 0px 0 ${c}`,
    ].join(", ");
}

function fitBubbleFontSize(boxEl) {
    if (boxEl.classList.contains("server-hotspot")) return;
    const span = boxEl.querySelector(".bubble-text");
    if (!span) return;
    const maxW = Math.max(8, boxEl.clientWidth - 12);
    const maxH = Math.max(8, boxEl.clientHeight - 4);
    if (maxW < 10 || maxH < 10) return;

    const stage = boxEl.closest(".manga-page-stage");
    const lineHPct = parseFloat(boxEl.dataset.avgLineHPct || "0");
    let origLinePx = 0;
    if (stage && lineHPct > 0 && stage.clientHeight > 0) {
        origLinePx = (lineHPct / 100) * stage.clientHeight;
    }

    const heightCap = origLinePx > 6
        ? Math.min(54, Math.max(11, Math.round(origLinePx * 0.96)))
        : Math.min(48, Math.max(14, Math.floor(maxH * 0.82)));

    let lo = 9;
    let hi = Math.min(heightCap, Math.max(12, Math.floor(maxH * 0.92)));
    let best = lo;

    while (lo <= hi) {
        const mid = Math.floor((lo + hi) / 2);
        span.style.fontSize = mid + "px";
        if (span.scrollWidth <= maxW && span.scrollHeight <= maxH) {
            best = mid;
            lo = mid + 1;
        } else {
            hi = mid - 1;
        }
    }
    span.style.fontSize = best + "px";
}

function refitAllBubbles(container) {
    const boxes = (container || document).querySelectorAll(".bubble-box");
    boxes.forEach(fitBubbleFontSize);
}

const resizeObserver = new ResizeObserver((entries) => {
    for (const entry of entries) {
        refitAllBubbles(entry.target);
    }
});

function createPagePlaceholder(page) {
    const wrapper = document.createElement("div");
    wrapper.id = `page-slot-${page.index}`;
    wrapper.className = "page-slot-card rounded-xl overflow-hidden shadow bg-base-100 border border-base-300";
    wrapper.innerHTML = `
        <div id="page-header-${page.index}" class="page-slot-header flex items-center justify-between px-4 py-2 bg-base-200/70 text-xs text-base-content/70">
            <span class="font-semibold">Planche ${page.index}</span>
            <span id="page-status-${page.index}" class="flex items-center gap-1.5">
                <span class="loading loading-spinner loading-xs"></span>
                En attente…
            </span>
        </div>
        <div id="page-body-${page.index}" class="min-h-[180px] flex items-center justify-center bg-base-200/30 p-6 text-sm text-base-content/50">
            Traduction en file d'attente…
        </div>
    `;
    return wrapper;
}

function renderTranslatedPage(page) {
    const body = document.getElementById(`page-body-${page.index}`);
    const statusEl = document.getElementById(`page-status-${page.index}`);
    const headerEl = document.getElementById(`page-header-${page.index}`);
    if (!body || !page.data) return;

    const d = page.data;
    if (d.skipped_reason === "credit_page") {
        statusEl.innerHTML = `<span class="badge badge-ghost badge-xs">Crédits conservés en VO</span>`;
    } else {
        statusEl.innerHTML = `<span class="badge badge-success badge-xs">${d.bubbles_count} bulle${d.bubbles_count > 1 ? "s" : ""}</span>`;
    }
    if (headerEl) headerEl.classList.add("page-done");

    const stage = document.createElement("div");
    stage.className = "manga-page-stage";

    const renderedSrc = d.translated_image || d.cleaned_image;
    const img = document.createElement("img");
    img.src = state.showOriginal ? d.original_image : renderedSrc;
    img.alt = `Planche ${page.index}`;
    img.dataset.originalSrc = d.original_image;
    img.dataset.cleanedSrc = renderedSrc;

    const layer = document.createElement("div");
    layer.className = "bubble-layer";
    if (state.showOriginal) layer.classList.add("hidden");

    for (const b of d.bubbles) {
        const box = document.createElement("div");
        box.className = "bubble-box";
        box.style.left = `${b.x_pct}%`;
        box.style.top = `${b.y_pct}%`;
        box.style.width = `${b.w_pct}%`;
        box.style.height = `${b.h_pct}%`;
        box.title = `Original : ${b.original_text} (cliquer pour voir la VO)`;
        box.dataset.translated = b.translated_text;
        box.dataset.original = b.original_text;

        if (d.rendered_on_image) {
            box.classList.add("server-hotspot");
            const span = document.createElement("span");
            span.className = "bubble-text text-xs p-1";
            span.textContent = b.original_text;
            box.appendChild(span);

            box.addEventListener("click", (e) => {
                e.stopPropagation();
                box.classList.toggle("peek-original");
            });
        } else {
            const align = b.align || "center";
            box.style.textAlign = align;
            box.style.justifyContent = align === "left" ? "flex-start" : (align === "right" ? "flex-end" : "center");
            box.dataset.avgLineHPct = String(b.avg_line_h_pct || 0);

            const span = document.createElement("span");
            span.className = "bubble-text " + (b.is_shouting ? "comic-shout" : "comic-dialogue");
            span.style.color = b.text_color || "#111111";
            span.style.fontWeight = String(b.font_weight || (b.is_bold ? 700 : 400));
            span.style.fontStyle = b.is_italic ? "italic" : "normal";
            span.style.textTransform = b.is_uppercase ? "uppercase" : "none";
            span.style.textWrap = align === "center" ? "balance" : "pretty";
            span.style.textShadow = buildStrokeShadow(b.stroke_color, b.is_complex_bg);
            span.textContent = b.translated_text;

            box.appendChild(span);

            box.addEventListener("click", (e) => {
                e.stopPropagation();
                const isPeeking = box.classList.toggle("peek-original");
                span.textContent = isPeeking ? box.dataset.original : box.dataset.translated;
                fitBubbleFontSize(box);
            });
        }

        layer.appendChild(box);
    }

    stage.appendChild(img);
    stage.appendChild(layer);

    body.className = "p-0";
    body.innerHTML = "";
    body.appendChild(stage);

    const doFit = () => {
        refitAllBubbles(stage);
        resizeObserver.observe(stage);
        if (document.fonts && document.fonts.ready) {
            document.fonts.ready.then(() => refitAllBubbles(stage));
        }
    };
    if (img.complete) {
        requestAnimationFrame(doFit);
    } else {
        img.addEventListener("load", () => requestAnimationFrame(doFit));
    }

    if (d.detected_lang) {
        const langBadge = document.getElementById("reader-lang-badge");
        langBadge.textContent = `${d.detected_lang.toUpperCase()} → ${d.target_lang.toUpperCase()}`;
        langBadge.classList.remove("hidden");
    }
}

function renderPageError(page, errorMsg) {
    const body = document.getElementById(`page-body-${page.index}`);
    const statusEl = document.getElementById(`page-status-${page.index}`);
    if (!body) return;
    statusEl.innerHTML = `<span class="badge badge-error badge-xs text-white">Erreur</span>`;
    body.className = "p-6 text-center space-y-3 bg-base-200/40";
    const p = document.createElement("p");
    p.className = "text-sm text-error";
    p.textContent = errorMsg;
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "btn btn-xs btn-outline";
    btn.textContent = "Réessayer";
    btn.onclick = () => retryPage(page.index);
    body.innerHTML = "";
    body.appendChild(p);
    body.appendChild(btn);
}

function updateProgressUI() {
    const total = state.pages.length;
    const done = state.completed;
    const pct = total > 0 ? Math.round((done / total) * 100) : 0;
    document.getElementById("reader-progress-bar").value = pct;
    document.getElementById("reader-progress-text").textContent =
        done < total
            ? `Traduction en cours : ${done} / ${total} planches…`
            : `Terminé : ${total} planche${total > 1 ? "s" : ""} traduite${total > 1 ? "s" : ""}`;
}

async function translateSinglePage(page, token, attempt = 1) {
    if (token !== state.sessionToken) return;
    const statusEl = document.getElementById(`page-status-${page.index}`);
    if (statusEl) {
        statusEl.innerHTML = `<span class="loading loading-spinner loading-xs text-primary"></span> ${attempt > 1 ? "Nouvel essai…" : "Traduction…"}`;
    }

    try {
        let resp;
        const reqHeaders = URLS.useDirectWorker
            ? (TRANSLATOR_AUTH_TOKEN ? { "X-Translator-Token": TRANSLATOR_AUTH_TOKEN } : {})
            : { "X-CSRFToken": CSRF_TOKEN };
        if (page.file) {
            const fd = new FormData();
            fd.append("file", page.file);
            fd.append("source_lang", state.sourceLang);
            fd.append("target_lang", state.targetLang);
            fd.append("chapter_title", state.chapterTitle || "");
            fd.append("chapter_session_id", String(state.historyId || state.sessionToken));
            fd.append("skip_free_text", state.skipFreeText ? "true" : "false");
            resp = await fetch(URLS.translatePage, {
                method: "POST",
                headers: reqHeaders,
                body: fd,
            });
        } else {
            resp = await fetch(URLS.translatePage, {
                method: "POST",
                headers: {
                    "Content-Type": "application/json",
                    ...reqHeaders,
                },
                body: JSON.stringify({
                    image_url: page.url,
                    referer: state.referer,
                    source_lang: state.sourceLang,
                    target_lang: state.targetLang,
                    chapter_title: state.chapterTitle || null,
                    chapter_session_id: String(state.historyId || state.sessionToken),
                    skip_free_text: state.skipFreeText,
                }),
            });
        }

        if (token !== state.sessionToken) return;
        const data = await resp.json();
        if (!resp.ok) {
            if ((resp.status === 502 || resp.status === 503 || resp.status === 504) && attempt < 2) {
                return await translateSinglePage(page, token, attempt + 1);
            }
            const errMsg = data.error || (data.detail && data.detail.message) || "Erreur lors de la traduction.";
            throw new Error(errMsg);
        }
        page.data = data;
        page.status = "done";
        renderTranslatedPage(page);
        state.completed += 1;
        updateProgressUI();
    } catch (err) {
        if (token !== state.sessionToken) return;
        page.status = "error";
        renderPageError(page, err.message || "Impossible de traduire cette planche.");
        state.completed += 1;
        updateProgressUI();
    }
}

async function retryPage(pageIndex) {
    const page = state.pages.find((p) => p.index === pageIndex);
    if (!page) return;
    state.completed = Math.max(0, state.completed - 1);
    updateProgressUI();
    await translateSinglePage(page, state.sessionToken);
}

async function runProgressiveQueue(token) {
    const CONCURRENCY = 3;
    let cursor = 0;
    async function worker() {
        while (cursor < state.pages.length) {
            if (token !== state.sessionToken) return;
            const idx = cursor++;
            await translateSinglePage(state.pages[idx], token);
        }
    }
    const workers = [];
    for (let i = 0; i < Math.min(CONCURRENCY, state.pages.length); i++) {
        workers.push(worker());
    }
    await Promise.all(workers);
}

function openReaderWorkspace(title, pages) {
    state.pages = pages;
    state.completed = 0;
    state.currentMangaPage = 0;
    state.showOriginal = false;

    document.getElementById("reader-title").textContent = title;
    document.getElementById("reader-lang-badge").classList.add("hidden");
    document.getElementById("btn-toggle-vo-label").textContent = "Voir la VO";
    document.getElementById("mark-read-bar").classList.add("hidden");

    const container = document.getElementById("reader-pages");
    container.innerHTML = "";
    for (const page of pages) {
        container.appendChild(createPagePlaceholder(page));
    }

    const workspace = document.getElementById("reader-workspace");
    workspace.classList.remove("hidden");
    applyReaderLayout();
    updateProgressUI();
    workspace.scrollIntoView({ behavior: "smooth", block: "start" });
}

function toggleOriginalView() {
    state.showOriginal = !state.showOriginal;
    document.getElementById("btn-toggle-vo-label").textContent = state.showOriginal
        ? "Voir la traduction"
        : "Voir la VO";

    document.querySelectorAll(".manga-page-stage").forEach((stage) => {
        const img = stage.querySelector("img");
        const layer = stage.querySelector(".bubble-layer");
        if (img) {
            img.src = state.showOriginal ? img.dataset.originalSrc : img.dataset.cleanedSrc;
        }
        if (layer) {
            layer.classList.toggle("hidden", state.showOriginal);
            if (!state.showOriginal) requestAnimationFrame(() => refitAllBubbles(stage));
        }
    });
}

function toggleReaderLayout() {
    state.layout = state.layout === "webtoon" ? "manga" : "webtoon";
    applyReaderLayout();
}

function applyReaderLayout() {
    const pager = document.getElementById("manga-pager");
    const btnLabel = document.getElementById("btn-toggle-layout-label");
    const pagesContainer = document.getElementById("reader-pages");
    const slots = document.querySelectorAll("[id^='page-slot-']");

    if (state.layout === "manga") {
        pagesContainer.classList.remove("webtoon-seamless");
        btnLabel.textContent = "Mode Webtoon (Scroll)";
        pager.classList.remove("hidden");
        slots.forEach((slot, idx) => {
            slot.classList.toggle("hidden", idx !== state.currentMangaPage);
        });
        document.getElementById("manga-pager-label").textContent =
            `Page ${state.currentMangaPage + 1} / ${Math.max(1, state.pages.length)}`;
        const activeSlot = slots[state.currentMangaPage];
        if (activeSlot) requestAnimationFrame(() => refitAllBubbles(activeSlot));
    } else {
        pagesContainer.classList.add("webtoon-seamless");
        btnLabel.textContent = "Mode Manga (Page)";
        pager.classList.add("hidden");
        slots.forEach((slot) => slot.classList.remove("hidden"));
        requestAnimationFrame(() => refitAllBubbles());
    }
}

function changeMangaPage(delta) {
    if (!state.pages.length) return;
    const next = Math.max(0, Math.min(state.pages.length - 1, state.currentMangaPage + delta));
    if (next !== state.currentMangaPage) {
        state.currentMangaPage = next;
        applyReaderLayout();
        document.getElementById("reader-workspace").scrollIntoView({ behavior: "smooth", block: "start" });
    }
}

document.addEventListener("keydown", (e) => {
    if (state.layout !== "manga" || document.getElementById("reader-workspace").classList.contains("hidden")) {
        return;
    }
    if (["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement?.tagName)) return;
    if (e.key === "ArrowRight") changeMangaPage(1);
    if (e.key === "ArrowLeft") changeMangaPage(-1);
});

function openMarkReadBar() {
    if (!state.historyId) return;
    const bar = document.getElementById("mark-read-bar");
    bar.classList.toggle("hidden");
    if (state.seriesId) {
        document.getElementById("mark-read-series").value = state.seriesId;
    }
    if (state.chapterNumber) {
        document.getElementById("mark-read-chapter").value = state.chapterNumber;
    }
}

async function submitMarkAsRead() {
    if (!state.historyId) return;
    const seriesId = document.getElementById("mark-read-series").value;
    const chapterNum = document.getElementById("mark-read-chapter").value;
    const fd = new FormData();
    fd.append("series_id", seriesId);
    fd.append("chapter_number", chapterNum);

    try {
        const resp = await fetch(`${URLS.markReadBase}${state.historyId}/mark-read/`, {
            method: "POST",
            headers: { "X-CSRFToken": CSRF_TOKEN },
            body: fd,
        });
        const data = await resp.json();
        if (!resp.ok) {
            if (window.showToast) window.showToast(data.error || "Impossible d'enregistrer.", "error");
            return;
        }
        if (window.showToast) window.showToast(data.message, "success");
        document.getElementById("mark-read-bar").classList.add("hidden");
    } catch (_) {
        if (window.showToast) window.showToast("Erreur réseau.", "error");
    }
}

document.getElementById("url-translate-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    hideError();

    const url = document.getElementById("input-chapter-url").value.trim();
    const sourceLang = document.getElementById("input-source-lang").value;
    const targetLang = document.getElementById("input-target-lang").value;
    const seriesId = document.getElementById("input-series-id").value;

    const btn = document.getElementById("btn-start-url");
    btn.disabled = true;
    btn.innerHTML = `<span class="loading loading-spinner loading-sm"></span> Scan en cours…`;

    try {
        const resp = await fetch(URLS.extract, {
            method: "POST",
            headers: {
                "Content-Type": "application/json",
                "X-CSRFToken": CSRF_TOKEN,
            },
            body: JSON.stringify({
                url,
                source_lang: sourceLang,
                target_lang: targetLang,
                series_id: seriesId || null,
            }),
        });
        const data = await resp.json();
        if (!resp.ok) {
            showError(data.error || "Impossible de scanner ce lien.");
            return;
        }

        if (data.reader_url) {
            const skipFree = document.getElementById("input-skip-free-text").checked;
            window.location.href = skipFree ? `${data.reader_url}?skip_free=1` : data.reader_url;
            return;
        }

        state.sessionToken += 1;
        state.mode = "url";
        state.historyId = data.history_id;
        state.chapterTitle = data.title || "";
        state.chapterNumber = data.chapter_number;
        state.seriesId = seriesId;
        state.sourceLang = sourceLang;
        state.targetLang = targetLang;
        state.skipFreeText = document.getElementById("input-skip-free-text").checked;
        state.referer = data.referer;
        state.nextChapterUrl = data.next_chapter_url || null;
        state.prevChapterUrl = data.prev_chapter_url || null;
        updateChapterFooterNav();

        const pages = (data.pages || []).map((p) => ({
            index: p.index,
            url: p.url,
            status: "pending",
        }));
        openReaderWorkspace(data.title || "Chapitre traduit", pages);
        runProgressiveQueue(state.sessionToken);
    } catch (_) {
        showError("Erreur réseau lors du scan du chapitre.");
    } finally {
        btn.disabled = false;
        btn.innerHTML = "Scanner & Traduire";
    }
});

document.getElementById("upload-translate-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    hideError();

    const filesInput = document.getElementById("input-upload-files");
    const files = Array.from(filesInput.files || []);
    if (!files.length) {
        showError("Sélectionnez au moins une image à traduire.");
        return;
    }

    files.sort((a, b) => a.name.localeCompare(b.name, undefined, { numeric: true, sensitivity: "base" }));

    const title = document.getElementById("input-upload-title").value.trim() || `Planches (${files.length})`;
    const sourceLang = document.getElementById("input-upload-source-lang").value;
    const targetLang = document.getElementById("input-upload-target-lang").value;

    state.sessionToken += 1;
    state.mode = "upload";
    state.chapterTitle = title;
    state.sourceLang = sourceLang;
    state.targetLang = targetLang;
    state.skipFreeText = document.getElementById("input-skip-free-text").checked;
    state.referer = null;
    state.chapterNumber = null;

    try {
        const resp = await fetch(URLS.recordUpload, {
            method: "POST",
            headers: {
                "Content-Type": "application/json",
                "X-CSRFToken": CSRF_TOKEN,
            },
            body: JSON.stringify({
                title,
                pages_count: files.length,
                source_lang: sourceLang,
                target_lang: targetLang,
            }),
        });
        if (resp.ok) {
            const rec = await resp.json();
            state.historyId = rec.history_id;
        }
    } catch (_) {}

    const pages = files.map((file, i) => ({
        index: i + 1,
        file,
        status: "pending",
    }));
    openReaderWorkspace(title, pages);
    runProgressiveQueue(state.sessionToken);
});

function cleanSeriesTitleForSearch(rawTitle) {
    return (rawTitle || "")
        .replace(/\s*[-—|:]\s*(?:read\s+online|asura\s*scans?|mangadex|webtoon|scans?).*$/i, "")
        .replace(/\s*(?:chapter|chapitre|chap|ch|ep)\.?\s*\d+(?:\.\d+)?.*$/i, "")
        .trim();
}

function updateChapterFooterNav() {
    const footer = document.getElementById("reader-chapter-footer");
    const btnPrev = document.getElementById("btn-prev-chapter");
    const btnNext = document.getElementById("btn-next-chapter");
    const followBar = document.getElementById("reader-follow-series-bar");
    const followLink = document.getElementById("btn-follow-series-link");
    if (!footer) return;

    const hasNav = Boolean(state.prevChapterUrl || state.nextChapterUrl || !state.seriesId);
    footer.classList.toggle("hidden", !hasNav || state.mode !== "url");
    btnPrev.classList.toggle("hidden", !state.prevChapterUrl);
    btnNext.classList.toggle("hidden", !state.nextChapterUrl);

    if (!state.seriesId && state.chapterTitle) {
        const q = cleanSeriesTitleForSearch(state.chapterTitle);
        followLink.href = `${HOME_CONFIG.addSeriesUrl || "/library/add/"}?q=${encodeURIComponent(q)}`;
        followBar.classList.remove("hidden");
    } else {
        followBar.classList.add("hidden");
    }
}

async function goToNeighborChapter(direction) {
    const targetUrl = direction === "next" ? state.nextChapterUrl : state.prevChapterUrl;
    if (!targetUrl) return;

    const autoMark = document.getElementById("chk-auto-mark-next")?.checked;
    if (direction === "next" && autoMark && state.historyId && state.seriesId && state.chapterNumber) {
        try {
            const fd = new FormData();
            fd.append("series_id", state.seriesId);
            fd.append("chapter_number", String(state.chapterNumber));
            const r = await fetch(`${URLS.markReadBase}${state.historyId}/mark-read/`, {
                method: "POST",
                headers: { "X-CSRFToken": CSRF_TOKEN },
                body: fd,
            });
            if (r.ok) {
                const d = await r.json();
                if (window.showToast) window.showToast(d.message, "success");
            }
        } catch (_) {}
    }

    relaunchHistory(targetUrl, state.sourceLang, state.targetLang, state.seriesId);
}

function relaunchHistory(url, sourceLang, targetLang, seriesId) {
    switchInputTab("url");
    document.getElementById("input-chapter-url").value = url;
    document.getElementById("input-source-lang").value = sourceLang || "auto";
    document.getElementById("input-target-lang").value = targetLang || "fr";
    document.getElementById("input-series-id").value = seriesId || "";
    document.getElementById("url-translate-form").requestSubmit();
}

/* ==============================================================
   COMPACT SERIES-GROUPED HISTORY INTERACTIONS
   ============================================================== */
function launchNextFromCard(btnEl) {
    if (!btnEl) return;
    const url = btnEl.dataset.nextUrl;
    if (!url) return;
    btnEl.disabled = true;
    relaunchHistory(
        url,
        btnEl.dataset.sourceLang || "auto",
        btnEl.dataset.targetLang || "fr",
        btnEl.dataset.seriesId || ""
    );
}

function toggleSeriesHistoryDrawer(seriesId) {
    const drawer = document.getElementById(`series-hist-drawer-${seriesId}`);
    if (!drawer) return;
    drawer.classList.toggle("hidden");
}

function toggleExtraSeriesCards(btnEl) {
    const extras = document.querySelectorAll(".extra-series-card");
    if (!extras.length) return;
    const revealing = extras[0].classList.contains("hidden");
    extras.forEach((card) => card.classList.toggle("hidden", !revealing));
    if (btnEl) {
        const count = btnEl.dataset.extraCount || extras.length;
        btnEl.textContent = revealing
            ? "Masquer les séries plus anciennes ▴"
            : `Voir ${count} série${Number(count) > 1 ? "s" : ""} plus ancienne${Number(count) > 1 ? "s" : ""} ▾`;
    }
}

function toggleOrphanHistory() {
    const list = document.getElementById("orphan-history-list");
    const chev = document.getElementById("orphan-chevron");
    if (!list) return;
    const isHidden = list.classList.toggle("hidden");
    if (chev) chev.textContent = isHidden ? "▾" : "▴";
}

function filterTranslatorHistory(query) {
    const q = (query || "").trim().toLowerCase();
    document.querySelectorAll("[data-history-card]").forEach((card) => {
        const text = card.dataset.search || "";
        if (!q) {
            const isExtra = card.dataset.extraCard === "1";
            const toggleBtn = document.getElementById("btn-toggle-extra-series");
            const extrasExpanded = toggleBtn && toggleBtn.textContent.includes("▴");
            card.classList.toggle("hidden", isExtra && !extrasExpanded);
        } else {
            card.classList.toggle("hidden", !text.includes(q));
        }
    });

    const orphanItems = document.querySelectorAll("[data-history-orphan]");
    if (orphanItems.length) {
        let anyMatch = false;
        orphanItems.forEach((item) => {
            const match = !q || (item.dataset.search || "").includes(q);
            item.classList.toggle("hidden", !match);
            if (match) anyMatch = true;
        });
        if (q && anyMatch) {
            document.getElementById("orphan-history-list")?.classList.remove("hidden");
        }
    }
}

function decrementTotalHistoryBadge(delta) {
    const badge = document.getElementById("history-total-badge");
    if (!badge) return;
    const cur = parseInt(badge.textContent || "0", 10);
    const next = Math.max(0, cur - (delta || 1));
    if (next <= 0) badge.remove();
    else badge.textContent = `${next} ch.`;
}

async function deleteHistoryEntry(evt, formEl, mode, seriesId, itemId) {
    evt.preventDefault();
    if (mode === "series" && !window.confirm("Retirer tous les chapitres traduits de cette série de l'historique ?")) {
        return false;
    }

    try {
        const resp = await fetch(formEl.action, {
            method: "POST",
            headers: {
                "X-CSRFToken": CSRF_TOKEN,
                "X-Requested-With": "fetch",
                "Accept": "application/json",
            },
            body: new FormData(formEl),
        });
        if (!resp.ok) {
            formEl.submit();
            return false;
        }
        const data = await resp.json();
        const removed = data.deleted_count || 1;
        decrementTotalHistoryBadge(removed);

        if (mode === "series" && seriesId) {
            document.getElementById(`series-hist-card-${seriesId}`)?.remove();
        } else if (mode === "orphan" && itemId) {
            document.getElementById(`hist-item-${itemId}`)?.remove();
            const remaining = document.querySelectorAll("[data-history-orphan]").length;
            const badge = document.getElementById("orphan-count-badge");
            if (remaining === 0) document.getElementById("orphan-history-box")?.remove();
            else if (badge) badge.textContent = String(remaining);
        } else if (itemId) {
            document.getElementById(`hist-item-${itemId}`)?.remove();
            if (seriesId) {
                const remaining = document.querySelectorAll(`[data-series-item="${seriesId}"]`).length;
                const countSpan = document.querySelector(`[data-series-count="${seriesId}"]`);
                if (remaining === 0) {
                    document.getElementById(`series-hist-card-${seriesId}`)?.remove();
                } else if (countSpan) {
                    countSpan.textContent = String(remaining);
                }
            }
        }
        if (window.showToast) window.showToast("Historique mis à jour.", "success");
    } catch (_) {
        formEl.submit();
    }
    return false;
}

if (HOME_CONFIG.prefillUrl && HOME_CONFIG.autostart) {
    document.getElementById("url-translate-form")?.requestSubmit();
}

(function setupImmersiveReaderScroll() {
    let lastScrollY = window.scrollY;
    let ticking = false;
    const hairline = document.getElementById("reader-scroll-hairline");

    function showChrome() {
        document.body.classList.remove("reader-chrome-hidden");
    }

    function hideChrome() {
        const markBar = document.getElementById("mark-read-bar");
        if (markBar && !markBar.classList.contains("hidden")) return;
        document.body.classList.add("reader-chrome-hidden");
    }

    function updateScroll() {
        ticking = false;
        const workspace = document.getElementById("reader-workspace");
        const pagesEl = document.getElementById("reader-pages");
        const y = window.scrollY;

        if (!workspace || workspace.classList.contains("hidden") || !pagesEl) {
            showChrome();
            lastScrollY = y;
            return;
        }

        const pagesRect = pagesEl.getBoundingClientRect();
        const pagesTopAbs = y + pagesRect.top;
        const pagesHeight = Math.max(1, pagesEl.scrollHeight);

        if (hairline) {
            const progress = Math.max(0, Math.min(100, ((y - pagesTopAbs + window.innerHeight * 0.4) / pagesHeight) * 100));
            hairline.style.width = `${progress.toFixed(1)}%`;
        }

        const delta = y - lastScrollY;
        const inReadingZone = y > pagesTopAbs + 40;
        const nearBottom = (y + window.innerHeight) >= (document.documentElement.scrollHeight - 160);

        if (!inReadingZone || nearBottom) {
            showChrome();
        } else if (delta > 12) {
            hideChrome();
        } else if (delta < -10) {
            showChrome();
        }

        lastScrollY = y;
    }

    window.addEventListener("scroll", () => {
        if (!ticking) {
            ticking = true;
            requestAnimationFrame(updateScroll);
        }
    }, { passive: true });

    document.getElementById("reader-pages")?.addEventListener("click", (e) => {
        if (e.target.closest(".bubble-box") || e.target.closest("button") || e.target.closest("a")) {
            return;
        }
        document.body.classList.toggle("reader-chrome-hidden");
    });
})();
