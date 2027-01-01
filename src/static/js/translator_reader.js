/* MangaTrack Dedicated Fullscreen Reader (AniVerse-style 3-pass progressive pipeline) */
const CSRF_TOKEN = document.querySelector('meta[name="csrf-token"]')?.content || "";
const READER_CONFIG = JSON.parse(document.getElementById("mt-reader-config")?.textContent || "{}");
const INITIAL_EXTRACT = JSON.parse(document.getElementById("mt-initial-extract")?.textContent || "null");

const TRANSLATOR_AUTH_TOKEN = READER_CONFIG.translatorAuthToken || "";
const READER_CONCURRENCY = READER_CONFIG.readerConcurrency || 2;
const READ_MODE = READER_CONFIG.readMode || "translated";
const BRIDGE_INFO = READER_CONFIG.bridgeInfo || { isBridge: false };
const CHAPTER_META = READER_CONFIG.chapterMeta || {};
const URLS = READER_CONFIG.urls || {};

const state = {
    pages: [],
    completed: 0,
    layout: localStorage.getItem("mt_reader_layout") || "webtoon",
    width: localStorage.getItem("mt_reader_width") || "756",
    bg: localStorage.getItem("mt_reader_bg") || "black",
    showOriginal: false,
    skipFreeText: Boolean(CHAPTER_META.skipFreeText),
    currentPageIdx: 0,
    referer: null,
    nextChapterUrl: null,
    prevChapterUrl: null,
    nextReaderUrl: READER_CONFIG.nextReaderUrl || null,
    prevReaderUrl: READER_CONFIG.prevReaderUrl || null,
    chapterTitle: CHAPTER_META.title || "",
    sessionToken: 0,
    abortController: null,
};

/* ==============================================================
   EPHEMERAL BROWSER INDEXEDDB CACHE (0 server image storage!)
   Reloading F5 or re-opening a chapter restores pages in <100ms.
   ============================================================== */
const IDB_NAME = "mt_reader_cache_v8";
const IDB_STORE = "pages";
const CACHE_TTL_MS = 24 * 60 * 60 * 1000;
const CACHE_MAX_ITEMS = 90;
let _idbPromise = null;

function openCacheDB() {
    if (_idbPromise) return _idbPromise;
    _idbPromise = new Promise((resolve) => {
        if (!window.indexedDB) return resolve(null);
        try {
            const req = indexedDB.open(IDB_NAME, 1);
            req.onupgradeneeded = () => {
                const db = req.result;
                if (!db.objectStoreNames.contains(IDB_STORE)) {
                    db.createObjectStore(IDB_STORE, { keyPath: "key" });
                }
            };
            req.onsuccess = () => {
                const db = req.result;
                db.onclose = () => { _idbPromise = null; };
                db.onversionchange = () => { db.close(); _idbPromise = null; };
                resolve(db);
            };
            req.onerror = () => { _idbPromise = null; resolve(null); };
        } catch (_) {
            _idbPromise = null;
            resolve(null);
        }
    });
    return _idbPromise;
}

function pageCacheKey(pageUrl) {
    return `${CHAPTER_META.historyId}|${CHAPTER_META.sourceLang}|${CHAPTER_META.targetLang}|${state.skipFreeText ? 1 : 0}|${pageUrl}`;
}

async function getCachedPage(pageUrl) {
    const db = await openCacheDB();
    if (!db) return null;
    return new Promise((resolve) => {
        try {
            const tx = db.transaction(IDB_STORE, "readonly");
            const req = tx.objectStore(IDB_STORE).get(pageCacheKey(pageUrl));
            req.onsuccess = () => {
                const rec = req.result;
                if (!rec || (Date.now() - rec.ts > CACHE_TTL_MS)) return resolve(null);
                resolve(rec.data);
            };
            req.onerror = () => resolve(null);
        } catch (_) {
            resolve(null);
        }
    });
}

async function getCachedPagesBatch(pages) {
    const db = await openCacheDB();
    if (!db || !pages.length) return new Map();
    const now = Date.now();
    return new Promise((resolve) => {
        const hits = new Map();
        try {
            const tx = db.transaction(IDB_STORE, "readonly");
            const store = tx.objectStore(IDB_STORE);
            let pending = pages.length;
            for (const p of pages) {
                const req = store.get(pageCacheKey(p.url));
                req.onsuccess = () => {
                    const rec = req.result;
                    if (rec && (now - rec.ts <= CACHE_TTL_MS) && rec.data) {
                        hits.set(p.url, rec.data);
                    }
                    if (--pending === 0) resolve(hits);
                };
                req.onerror = () => {
                    if (--pending === 0) resolve(hits);
                };
            }
        } catch (_) {
            resolve(hits);
        }
    });
}

async function setCachedPage(pageUrl, data) {
    const db = await openCacheDB();
    if (!db) return;
    try {
        const tx = db.transaction(IDB_STORE, "readwrite");
        const store = tx.objectStore(IDB_STORE);
        store.put({ key: pageCacheKey(pageUrl), ts: Date.now(), data });
        const countReq = store.count();
        countReq.onsuccess = () => {
            if (countReq.result > CACHE_MAX_ITEMS) {
                const allReq = store.getAll();
                allReq.onsuccess = () => {
                    const items = (allReq.result || []).sort((a, b) => a.ts - b.ts);
                    const removeCount = items.length - CACHE_MAX_ITEMS;
                    for (let i = 0; i < removeCount; i++) {
                        store.delete(items[i].key);
                    }
                };
            }
        };
    } catch (_) {}
}

async function clearChapterCache() {
    const db = await openCacheDB();
    if (!db) return;
    const prefix = `${CHAPTER_META.historyId}|`;
    return new Promise((resolve) => {
        try {
            const tx = db.transaction(IDB_STORE, "readwrite");
            const store = tx.objectStore(IDB_STORE);
            const req = store.getAllKeys();
            req.onsuccess = () => {
                (req.result || []).forEach((k) => {
                    if (String(k).startsWith(prefix)) store.delete(k);
                });
                resolve();
            };
            req.onerror = () => resolve();
        } catch (_) {
            resolve();
        }
    });
}

/* ==============================================================
   TOAST & PREFERENCES
   ============================================================== */
function showToast(msg, type = "info") {
    const c = document.getElementById("reader-toast-container");
    if (!c) return;
    const el = document.createElement("div");
    const accent = type === "success" ? "border-emerald-500/40 text-emerald-200" :
                   type === "error" ? "border-red-500/40 text-red-200" :
                   "border-white/15 text-white";
    el.className = `pointer-events-auto reader-sheet rounded-2xl px-4 py-2.5 text-xs font-medium border ${accent} shadow-xl`;
    el.textContent = msg;
    c.appendChild(el);
    setTimeout(() => el.remove(), 3500);
}

function setReaderBg(bg) {
    state.bg = bg;
    localStorage.setItem("mt_reader_bg", bg);
    document.body.setAttribute("data-reader-bg", bg);
    document.querySelectorAll("[data-bg-opt]").forEach((b) => {
        b.classList.toggle("ring-2", b.dataset.bgOpt === bg);
        b.classList.toggle("ring-primary", b.dataset.bgOpt === bg);
    });
}

function setReaderWidth(w) {
    state.width = w;
    localStorage.setItem("mt_reader_width", w);
    document.getElementById("reader-pages")?.setAttribute("data-width", w);
    document.querySelectorAll("[data-width-opt]").forEach((b) => {
        const active = b.dataset.widthOpt === w;
        b.className = active
            ? "btn btn-xs sm:btn-sm btn-primary rounded-xl"
            : "btn btn-xs sm:btn-sm bg-white/8 text-white/80 border-white/10 rounded-xl";
    });
}

function setLayoutMode(mode) {
    state.layout = mode;
    localStorage.setItem("mt_reader_layout", mode);
    const isManga = mode === "manga";
    const btnWebtoon = document.getElementById("set-mode-webtoon");
    const btnManga = document.getElementById("set-mode-manga");
    if (btnWebtoon) {
        btnWebtoon.className = !isManga
            ? "btn btn-sm btn-primary rounded-xl"
            : "btn btn-sm bg-white/8 text-white/80 border-white/10 rounded-xl";
    }
    if (btnManga) {
        btnManga.className = isManga
            ? "btn btn-sm btn-primary rounded-xl"
            : "btn btn-sm bg-white/8 text-white/80 border-white/10 rounded-xl";
    }

    document.getElementById("single-page-controls")?.classList.toggle("hidden", !isManga);
    document.querySelectorAll("[id^='page-slot-']").forEach((slot, idx) => {
        slot.classList.toggle("hidden", isManga && idx !== state.currentPageIdx);
    });
    updatePageIndicator(state.currentPageIdx);
}

function changeSinglePage(delta) {
    if (!state.pages.length) return;
    const next = Math.max(0, Math.min(state.pages.length - 1, state.currentPageIdx + delta));
    if (next !== state.currentPageIdx) {
        state.currentPageIdx = next;
        setLayoutMode("manga");
        window.scrollTo({ top: 0, behavior: "smooth" });
    }
}

function toggleOriginalView() {
    state.showOriginal = !state.showOriginal;
    const label = document.getElementById("btn-top-vo-label");
    if (label) label.textContent = state.showOriginal ? "TRAD" : "VO";
    document.getElementById("btn-top-vo")?.classList.toggle("bg-primary", state.showOriginal);
    const chk = document.getElementById("chk-settings-vo");
    if (chk) chk.checked = state.showOriginal;

    document.querySelectorAll(".manga-page-stage").forEach((stage) => {
        const img = stage.querySelector("img");
        const layer = stage.querySelector(".bubble-layer");
        if (img) img.src = state.showOriginal ? img.dataset.originalSrc : img.dataset.translatedSrc;
        if (layer) layer.classList.toggle("hidden", state.showOriginal);
    });
}

function toggleSkipFreeText(checked) {
    state.skipFreeText = checked;
    clearChapterCacheAndRetranslate();
}

async function clearChapterCacheAndRetranslate() {
    closeDrawers();
    await clearChapterCache();
    state.bypassSharedCache = true;
    showToast("Cache vidé — retraduction complète en cours…", "info");
    bootReader(true);
}

function toggleFullscreen() {
    if (!document.fullscreenElement) {
        document.documentElement.requestFullscreen?.().catch(() => {});
    } else {
        document.exitFullscreen?.().catch(() => {});
    }
}

/* ==============================================================
   DRAWERS & PAGE JUMP POPOVER
   ============================================================== */
function closeDrawers() {
    document.getElementById("drawer-backdrop")?.classList.add("hidden");
    document.getElementById("drawer-chapters")?.classList.add("hidden");
    document.getElementById("drawer-settings")?.classList.add("hidden");
    document.getElementById("page-popover")?.classList.add("hidden");
}

function toggleDrawer(which) {
    const target = document.getElementById(which === "chapters" ? "drawer-chapters" : "drawer-settings");
    if (!target) return;
    const wasOpen = !target.classList.contains("hidden");
    closeDrawers();
    if (!wasOpen) {
        document.getElementById("drawer-backdrop")?.classList.remove("hidden");
        target.classList.remove("hidden");
    }
}

function togglePagePopover(evt) {
    evt?.stopPropagation();
    document.getElementById("page-popover")?.classList.toggle("hidden");
}

function filterChapterSheet(query) {
    const q = (query || "").trim().toLowerCase();
    document.querySelectorAll(".chapter-sheet-item").forEach((el) => {
        const text = el.dataset.search || "";
        el.classList.toggle("hidden", Boolean(q && !text.includes(q)));
    });
}

function buildPagePopoverGrid() {
    const grid = document.getElementById("page-popover-grid");
    if (!grid) return;
    grid.innerHTML = "";
    state.pages.forEach((p, idx) => {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.id = `pop-page-btn-${idx}`;
        btn.textContent = String(idx + 1);
        btn.className = "h-8 rounded-full text-xs font-mono-num font-bold transition-colors cursor-pointer bg-white/8 text-white/80 hover:bg-white/20";
        btn.onclick = () => {
            closeDrawers();
            if (state.layout === "manga") {
                state.currentPageIdx = idx;
                setLayoutMode("manga");
                window.scrollTo({ top: 0, behavior: "smooth" });
            } else {
                const slot = document.getElementById(`page-slot-${p.index}`);
                slot?.scrollIntoView({ behavior: "smooth", block: "start" });
            }
        };
        grid.appendChild(btn);
    });
}

function updatePageIndicator(idx) {
    const total = Math.max(1, state.pages.length);
    const human = Math.min(total, idx + 1);
    const curEl = document.getElementById("current-page-num");
    const totEl = document.getElementById("total-pages-num");
    const sumEl = document.getElementById("popover-page-summary");
    const indEl = document.getElementById("single-page-indicator");
    if (curEl) curEl.textContent = String(human);
    if (totEl) totEl.textContent = String(total);
    if (sumEl) sumEl.textContent = `${human} / ${total}`;
    if (indEl) indEl.textContent = `${human} / ${total}`;

    document.querySelectorAll("[id^='pop-page-btn-']").forEach((btn, i) => {
        const active = i === idx;
        btn.className = active
            ? "h-8 rounded-full text-xs font-mono-num font-bold bg-primary text-white cursor-pointer"
            : "h-8 rounded-full text-xs font-mono-num font-bold bg-white/8 text-white/80 hover:bg-white/20 cursor-pointer";
    });
}

/* ==============================================================
   NEIGHBOR CHAPTER NAVIGATION (Prev / Next)
   ============================================================== */
function updateNeighborButtons() {
    const prevBtn = document.getElementById("btn-nav-prev");
    const nextBtn = document.getElementById("btn-nav-next");
    const endNextBtn = document.getElementById("btn-end-next-chapter");

    const hasPrev = Boolean(state.prevReaderUrl || state.prevChapterUrl);
    const hasNext = Boolean(state.nextReaderUrl || state.nextChapterUrl);

    if (prevBtn) prevBtn.disabled = !hasPrev;
    if (nextBtn) nextBtn.disabled = !hasNext;
    if (endNextBtn) endNextBtn.classList.toggle("hidden", !hasNext);
}

async function navigateToNeighbor(direction) {
    // Bridge transition modal when crossing from last FR chapter to first Early Access translated chapter
    if (direction === "next" && BRIDGE_INFO.isBridge) {
        const modal = document.getElementById("bridge-transition-modal");
        if (modal) {
            modal.classList.remove("hidden");
            return;
        }
    }

    const directReaderUrl = direction === "next" ? state.nextReaderUrl : state.prevReaderUrl;
    if (directReaderUrl) {
        window.location.href = state.skipFreeText ? `${directReaderUrl}?skip_free=1` : directReaderUrl;
        return;
    }

    const targetUrl = direction === "next" ? state.nextChapterUrl : state.prevChapterUrl;
    if (!targetUrl) return;

    const btn = direction === "next" ? document.getElementById("btn-nav-next") : document.getElementById("btn-nav-prev");
    const endBtn = document.getElementById("btn-end-next-chapter");
    if (btn) btn.disabled = true;
    if (endBtn) endBtn.disabled = true;
    showToast(direction === "next" ? "Ouverture du chapitre suivant…" : "Ouverture du chapitre précédent…", "info");

    try {
        const resp = await fetch(URLS.extract, {
            method: "POST",
            headers: {
                "Content-Type": "application/json",
                "X-CSRFToken": CSRF_TOKEN,
            },
            body: JSON.stringify({
                url: targetUrl,
                source_lang: CHAPTER_META.sourceLang,
                target_lang: CHAPTER_META.targetLang,
                series_id: CHAPTER_META.seriesId || null,
            }),
        });
        const data = await resp.json();
        if (!resp.ok || !data.reader_url) {
            showToast(data.error || "Impossible d'ouvrir ce chapitre.", "error");
            updateNeighborButtons();
            if (endBtn) endBtn.disabled = false;
            return;
        }
        const nextUrl = state.skipFreeText ? `${data.reader_url}?skip_free=1` : data.reader_url;
        window.location.href = nextUrl;
    } catch (_) {
        showToast("Erreur réseau lors du chargement du chapitre.", "error");
        updateNeighborButtons();
        if (endBtn) endBtn.disabled = false;
    }
}

/* ==============================================================
   PAGE RENDERING & FULL-CHAPTER 3-PASS TRANSLATION
   ============================================================== */
function updateTranslateStatus() {
    const total = state.pages.length;
    const el = document.getElementById("top-translate-status");
    if (!el) return;
    if (READ_MODE === "direct") {
        el.className = "font-mono-num text-[10px] text-emerald-400 font-semibold whitespace-nowrap";
        el.textContent = total && state.completed >= total ? "VF" : `${state.completed}/${total || "…"}`;
        return;
    }
    if (!total || state.completed < total) {
        el.className = "font-mono-num text-[10px] text-white/60 font-semibold whitespace-nowrap";
        el.textContent = "Chargement…";
        return;
    }
    el.className = "font-mono-num text-[10px] text-emerald-400 font-semibold whitespace-nowrap";
    el.textContent = (CHAPTER_META.targetLang || "fr").toUpperCase();
}

function createPageSlot(page) {
    const slot = document.createElement("figure");
    slot.id = `page-slot-${page.index}`;
    slot.dataset.pageIdx = String(page.index - 1);
    slot.className = "w-full m-0";
    slot.innerHTML = `
        <div id="page-body-${page.index}" class="w-full min-h-[280px] flex flex-col items-center justify-center gap-3 py-16 px-6 bg-[#111115] border-b border-white/5">
            <span class="loading loading-spinner loading-md text-primary"></span>
            <p class="font-mono-num text-xs font-medium text-white/50">Planche ${page.index}</p>
        </div>
    `;
    return slot;
}

function renderPageResult(page) {
    const body = document.getElementById(`page-body-${page.index}`);
    if (!body || !page.data) return;
    const d = page.data;
    const renderedSrc = d.translated_image || d.cleaned_image || d.original_image;
    const origSrc = d.original_image || renderedSrc;
    const imgSrc = state.showOriginal ? origSrc : renderedSrc;

    body.className = "w-full";
    body.innerHTML = "";

    const stage = document.createElement("div");
    stage.className = "manga-page-stage";

    const img = document.createElement("img");
    img.src = imgSrc;
    img.alt = `Planche ${page.index}`;
    img.dataset.originalSrc = origSrc;
    img.dataset.translatedSrc = renderedSrc;
    img.loading = "eager";
    img.decoding = "async";
    stage.appendChild(img);

    const layer = document.createElement("div");
    layer.className = "bubble-layer" + (state.showOriginal ? " hidden" : "");

    for (const b of d.bubbles || []) {
        const box = document.createElement("div");
        box.className = "bubble-box server-hotspot";
        box.style.left = `${b.x_pct}%`;
        box.style.top = `${b.y_pct}%`;
        box.style.width = `${b.w_pct}%`;
        box.style.height = `${b.h_pct}%`;
        box.title = `VO : ${b.original_text}`;

        const span = document.createElement("span");
        span.className = "bubble-text";
        span.textContent = b.original_text;
        box.appendChild(span);

        box.addEventListener("click", (evt) => {
            evt.stopPropagation();
            box.classList.toggle("peek-original");
        });
        layer.appendChild(box);
    }

    stage.appendChild(layer);
    body.appendChild(stage);
}

function renderPageError(page, msg) {
    const body = document.getElementById(`page-body-${page.index}`);
    if (!body) return;
    body.className = "w-full py-12 px-6 bg-[#141013] border-b border-red-500/20 flex flex-col items-center justify-center gap-3 text-center";
    const p = document.createElement("p");
    p.className = "text-xs text-red-300 font-medium";
    p.textContent = `Planche ${page.index} : ${msg}`;
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "btn btn-xs btn-outline border-white/20 text-white rounded-full px-4";
    btn.textContent = "↻ Réessayer cette planche";
    btn.onclick = () => retryPage(page.index);
    body.innerHTML = "";
    body.appendChild(p);
    body.appendChild(btn);
}

async function postWorkerJsonWithRetry(url, payload, retries = 1) {
    let lastErr = null;
    const signal = state.abortController ? state.abortController.signal : undefined;
    for (let attempt = 0; attempt <= retries; attempt++) {
        if (signal && signal.aborted) {
            const abortErr = new Error("Aborted");
            abortErr.name = "AbortError";
            throw abortErr;
        }
        try {
            const headers = { "Content-Type": "application/json" };
            if (URLS.useDirectWorker) {
                if (TRANSLATOR_AUTH_TOKEN) headers["X-Translator-Token"] = TRANSLATOR_AUTH_TOKEN;
            } else {
                headers["X-CSRFToken"] = CSRF_TOKEN;
            }

            const resp = await fetch(url, {
                method: "POST",
                headers,
                body: JSON.stringify(payload),
                signal,
            });
            let data = {};
            try {
                data = await resp.json();
            } catch (_) {
                throw new Error(`Le moteur redémarre (HTTP ${resp.status}).`);
            }
            if (!resp.ok) {
                const errMsg = data.error || (data.detail && data.detail.message) || `Erreur moteur (HTTP ${resp.status}).`;
                throw new Error(errMsg);
            }
            return data;
        } catch (err) {
            if (err && err.name === "AbortError") throw err;
            lastErr = err;
            if (attempt < retries) {
                await new Promise((r) => setTimeout(r, 1500 * (attempt + 1)));
            }
        }
    }
    throw lastErr || new Error("Erreur de communication avec le moteur.");
}

async function fetchTranslatedPageWithRetry(page, retries = 2) {
    return postWorkerJsonWithRetry(
        URLS.translatePage,
        {
            image_url: page.url,
            referer: state.referer,
            source_lang: CHAPTER_META.sourceLang,
            target_lang: CHAPTER_META.targetLang,
            chapter_title: state.chapterTitle,
            chapter_session_id: String(CHAPTER_META.historyId),
            series_synopsis: CHAPTER_META.seriesSynopsis || null,
            series_genres: CHAPTER_META.seriesGenres || null,
            skip_free_text: state.skipFreeText,
        },
        retries
    );
}

function flushOrderedPages(token) {
    if (token !== state.sessionToken) return;
    while (state.nextDisplayIdx < state.pages.length) {
        const p = state.pages[state.nextDisplayIdx];
        if (p.readyState === "done") {
            p.status = "done";
            renderPageResult(p);
            state.completed += 1;
            state.nextDisplayIdx += 1;
            updateTranslateStatus();
        } else if (p.readyState === "error") {
            p.status = "error";
            renderPageError(p, p.readyError || "Erreur réseau.");
            state.completed += 1;
            state.nextDisplayIdx += 1;
            updateTranslateStatus();
        } else {
            break;
        }
    }
}

async function renderScannedPage(page, detectedLang, token, ordered = true, saveCache = true) {
    if (token !== state.sessionToken) return;
    try {
        const data = await postWorkerJsonWithRetry(
            URLS.renderPage,
            {
                image_url: page.url,
                referer: state.referer,
                source_lang: CHAPTER_META.sourceLang,
                target_lang: CHAPTER_META.targetLang,
                detected_lang: detectedLang || "en",
                skip_free_text: state.skipFreeText,
                save_cache: saveCache,
                omit_duplicate_original: true,
                bubbles: page.scanBubbles || [],
            },
            1
        );
        if (token !== state.sessionToken) return;
        page.data = data;
        setCachedPage(page.url, data);
        if (ordered) {
            page.readyState = "done";
            flushOrderedPages(token);
        } else {
            page.status = "done";
            renderPageResult(page);
            state.completed += 1;
            updateTranslateStatus();
        }
    } catch (err) {
        if (token !== state.sessionToken) return;
        if (ordered) {
            page.readyState = "error";
            page.readyError = err.message || "Erreur réseau.";
            flushOrderedPages(token);
        } else {
            page.status = "error";
            renderPageError(page, err.message || "Erreur réseau.");
            state.completed += 1;
            updateTranslateStatus();
        }
    }
}

async function translateSinglePage(page, token, ordered = false) {
    if (token !== state.sessionToken) return;

    const cached = await getCachedPage(page.url);
    if (cached) {
        if (token !== state.sessionToken) return;
        page.data = cached;
        if (ordered) {
            page.readyState = "done";
            flushOrderedPages(token);
        } else {
            page.status = "done";
            renderPageResult(page);
            state.completed += 1;
            updateTranslateStatus();
        }
        return;
    }

    try {
        const data = await fetchTranslatedPageWithRetry(page, 2);
        if (token !== state.sessionToken) return;
        page.data = data;
        setCachedPage(page.url, data);
        if (ordered) {
            page.readyState = "done";
            flushOrderedPages(token);
        } else {
            page.status = "done";
            renderPageResult(page);
            state.completed += 1;
            updateTranslateStatus();
        }
    } catch (err) {
        if (token !== state.sessionToken) return;
        if (ordered) {
            page.readyState = "error";
            page.readyError = err.message || "Erreur réseau.";
            flushOrderedPages(token);
        } else {
            page.status = "error";
            renderPageError(page, err.message || "Erreur réseau.");
            state.completed += 1;
            updateTranslateStatus();
        }
    }
}

async function retryPage(pageIndex) {
    const page = state.pages.find((p) => p.index === pageIndex);
    if (!page) return;
    state.completed = Math.max(0, state.completed - 1);
    updateTranslateStatus();
    const body = document.getElementById(`page-body-${page.index}`);
    if (body) {
        body.className = "w-full min-h-[280px] flex flex-col items-center justify-center gap-3 py-16 px-6 bg-[#111115] border-b border-white/5";
        body.innerHTML = `<span class="loading loading-spinner loading-md text-primary"></span>`;
    }
    if (page.bubblesTranslated && Array.isArray(page.scanBubbles)) {
        await renderScannedPage(page, state.detectedLang || "en", state.sessionToken, false);
    } else {
        await translateSinglePage(page, state.sessionToken, false);
    }
}

async function runPool(items, concurrency, fn, token) {
    let cursor = 0;
    async function worker() {
        while (cursor < items.length) {
            if (token !== state.sessionToken) return;
            const idx = cursor++;
            await fn(items[idx]);
        }
    }
    const workers = [];
    for (let i = 0; i < Math.min(concurrency, items.length); i++) {
        workers.push(worker());
    }
    await Promise.all(workers);
}

async function runChapterPipeline(token) {
    const CONCURRENCY = READER_CONCURRENCY;
    // Fast Page-1 paint ([1]), quick viewport fill ([3]), then wide contextual batches ([6, 8])
    // to halve Groq round-trips while keeping multi-page dialogue continuity sharp!
    const RAMP_SIZES = [1, 3, 6, 8];
    state.nextDisplayIdx = 0;

    // Single-transaction parallel IndexedDB lookup (<5ms for 40 pages instead of 40 serial opens)
    const cacheHits = await getCachedPagesBatch(state.pages);
    if (token !== state.sessionToken) return;

    const uncachedPages = [];
    for (const page of state.pages) {
        const cached = cacheHits.get(page.url);
        if (cached) {
            page.data = cached;
            page.readyState = "done";
        } else {
            uncachedPages.push(page);
        }
    }
    flushOrderedPages(token);
    if (!uncachedPages.length || token !== state.sessionToken) return;

    const batches = [];
    let pos = 0;
    let rampIdx = 0;
    while (pos < uncachedPages.length) {
        const sz = RAMP_SIZES[Math.min(rampIdx, RAMP_SIZES.length - 1)];
        batches.push(uncachedPages.slice(pos, pos + sz));
        pos += sz;
        rampIdx += 1;
    }

    let detectedLang = CHAPTER_META.sourceLang === "auto" ? "auto" : CHAPTER_META.sourceLang;
    let rollingContext = [];
    const pendingRenderPromises = [];
    const bypassShared = Boolean(state.bypassSharedCache);
    state.bypassSharedCache = false;

    async function scanBatchPages(batch) {
        const pagesWithBubbles = [];
        const scanFailedPages = [];
        const fastZeroOrHitPages = [];

        await runPool(batch, CONCURRENCY, async (page) => {
            try {
                const scan = await postWorkerJsonWithRetry(
                    URLS.scanPage,
                    {
                        image_url: page.url,
                        referer: state.referer,
                        source_lang: detectedLang === "auto" ? CHAPTER_META.sourceLang : detectedLang,
                        target_lang: CHAPTER_META.targetLang,
                        chapter_title: state.chapterTitle,
                        skip_free_text: state.skipFreeText,
                        bypass_cache: bypassShared,
                    },
                    1
                );
                if (token !== state.sessionToken) return;
                page.scanBubbles = Array.isArray(scan.bubbles) ? scan.bubbles : [];
                if (scan.already_translated) {
                    page.bubblesTranslated = true;
                    const hitLang = scan.detected_lang || (detectedLang === "auto" ? "en" : detectedLang);
                    if (scan.detected_lang && scan.detected_lang !== "auto") {
                        detectedLang = scan.detected_lang;
                        state.detectedLang = detectedLang;
                    }
                    fastZeroOrHitPages.push({ page, lang: hitLang, saveCache: false, isHit: true });
                } else if (!page.scanBubbles.length) {
                    page.bubblesTranslated = true;
                    fastZeroOrHitPages.push({
                        page,
                        lang: detectedLang === "auto" ? "en" : detectedLang,
                        saveCache: true,
                        isHit: false,
                    });
                } else {
                    pagesWithBubbles.push(page);
                }
            } catch (_) {
                if (token !== state.sessionToken) return;
                scanFailedPages.push(page);
            }
        }, token);

        pagesWithBubbles.sort((a, b) => a.index - b.index);
        fastZeroOrHitPages.sort((a, b) => a.page.index - b.page.index);
        return { pagesWithBubbles, scanFailedPages, fastZeroOrHitPages };
    }

    // Kick off Batch 0 scan immediately; each subsequent batch starts scanning IN PARALLEL
    // while the current batch is waiting on Groq network I/O (`/api/translate-chapter` uses 0 ONNX CPU!)
    let nextScanPromise = scanBatchPages(batches[0]);

    for (let bIdx = 0; bIdx < batches.length; bIdx++) {
        if (token !== state.sessionToken) return;
        const { pagesWithBubbles, scanFailedPages, fastZeroOrHitPages } = await nextScanPromise;
        if (token !== state.sessionToken) return;

        for (const item of fastZeroOrHitPages) {
            if (item.isHit) {
                for (const b of item.page.scanBubbles) {
                    if (b.original_text && b.translated_text) {
                        rollingContext.push([b.original_text, b.translated_text]);
                    }
                }
                rollingContext = rollingContext.slice(-10);
            }
            pendingRenderPromises.push(
                renderScannedPage(item.page, item.lang, token, true, item.saveCache)
            );
        }

        // Overlap: start scanning Batch (bIdx + 1) on the ONNX worker right now while Groq translates Batch bIdx!
        const triggerLookaheadAfterRender = (bIdx === 0 && pagesWithBubbles.length > 0);
        if (!triggerLookaheadAfterRender) {
            nextScanPromise = (bIdx + 1 < batches.length) ? scanBatchPages(batches[bIdx + 1]) : null;
        }

        if (pagesWithBubbles.length) {
            const allTexts = [];
            const bubbleMap = [];
            for (const page of pagesWithBubbles) {
                page.scanBubbles.forEach((b, j) => {
                    allTexts.push(b.original_text || "");
                    bubbleMap.push({ page, bIdx: j });
                });
            }

            // For Batch 0 (Page 1), start lookahead scan during Groq I/O if concurrency >= 2 so Page 1 render isn't starved
            if (triggerLookaheadAfterRender && CONCURRENCY >= 2) {
                nextScanPromise = (bIdx + 1 < batches.length) ? scanBatchPages(batches[bIdx + 1]) : null;
            }

            let batchTranslatedOk = false;
            if (allTexts.length) {
                try {
                    const trData = await postWorkerJsonWithRetry(
                        URLS.translateChapter,
                        {
                            texts: allTexts,
                            source_lang: detectedLang === "auto" ? CHAPTER_META.sourceLang : detectedLang,
                            target_lang: CHAPTER_META.targetLang,
                            chapter_title: state.chapterTitle,
                            chapter_session_id: String(CHAPTER_META.historyId),
                            series_synopsis: CHAPTER_META.seriesSynopsis || null,
                            series_genres: CHAPTER_META.seriesGenres || null,
                            previous_context: rollingContext.length ? rollingContext : null,
                        },
                        1
                    );
                    if (token !== state.sessionToken) return;
                    if (Array.isArray(trData.translations) && trData.translations.length === allTexts.length) {
                        const hasEmptyTranslation = trData.translations.some(
                            (tr, idx) => Boolean((allTexts[idx] || "").trim()) && !String(tr || "").trim()
                        );
                        if (!hasEmptyTranslation) {
                            if (trData.detected_lang && trData.detected_lang !== "auto") {
                                detectedLang = trData.detected_lang;
                                state.detectedLang = detectedLang;
                            }
                            const trStyles = Array.isArray(trData.styles) && trData.styles.length === allTexts.length ? trData.styles : null;
                            for (let i = 0; i < bubbleMap.length; i++) {
                                const { page, bIdx: j } = bubbleMap[i];
                                const tr = trData.translations[i];
                                page.scanBubbles[j].translated_text = tr;
                                if (trStyles && trStyles[i]) {
                                    const curTone = page.scanBubbles[j].tone || "dialogue";
                                    const llmTone = trStyles[i];
                                    if (curTone === "dialogue" || llmTone === "thought" || llmTone === "emotion" || llmTone === "whisper" || llmTone === "system") {
                                        page.scanBubbles[j].tone = llmTone;
                                    }
                                }
                                if (allTexts[i] && tr) {
                                    rollingContext.push([allTexts[i], tr]);
                                }
                            }
                            rollingContext = rollingContext.slice(-10);
                            pagesWithBubbles.forEach((p) => { p.bubblesTranslated = true; });
                            batchTranslatedOk = true;
                        }
                    }
                } catch (_) {
                    batchTranslatedOk = false;
                }
            }

            const renderLang = detectedLang === "auto" ? "en" : detectedLang;
            const renderTask = batchTranslatedOk
                ? runPool(pagesWithBubbles, CONCURRENCY, async (page) => {
                      await renderScannedPage(page, renderLang, token, true);
                  }, token)
                : runPool(pagesWithBubbles, CONCURRENCY, async (page) => {
                      await translateSinglePage(page, token, true);
                  }, token);

            if (bIdx === 0) {
                // Prioritize painting Page 1 on screen immediately
                await renderTask;
                if (triggerLookaheadAfterRender && CONCURRENCY < 2) {
                    nextScanPromise = (bIdx + 1 < batches.length) ? scanBatchPages(batches[bIdx + 1]) : null;
                }
            } else {
                if (pendingRenderPromises.length) {
                    await Promise.all(pendingRenderPromises.splice(0));
                }
                pendingRenderPromises.push(renderTask);
            }
        } else if (triggerLookaheadAfterRender) {
            nextScanPromise = (bIdx + 1 < batches.length) ? scanBatchPages(batches[bIdx + 1]) : null;
        }

        if (scanFailedPages.length && token === state.sessionToken) {
            pendingRenderPromises.push(
                runPool(scanFailedPages, CONCURRENCY, async (page) => {
                    await translateSinglePage(page, token, true);
                }, token)
            );
        }
    }

    await Promise.all(pendingRenderPromises);
    flushOrderedPages(token);
}

async function runDirectImagePipeline(token) {
    const proxyBase = URLS.proxyImage || "/translator/api/proxy-image/";
    const useDirectWorker = Boolean(URLS.useDirectWorker && TRANSLATOR_AUTH_TOKEN);

    async function loadOne(page) {
        if (token !== state.sessionToken) return;
        const params = new URLSearchParams({ url: page.url });
        if (state.referer) params.set("referer", state.referer);
        const fullProxyUrl = `${proxyBase}?${params.toString()}`;

        const body = document.getElementById(`page-body-${page.index}`);
        if (!body) return;

        try {
            let imgSrc = fullProxyUrl;
            if (useDirectWorker) {
                const resp = await fetch(fullProxyUrl, {
                    headers: { "X-Translator-Token": TRANSLATOR_AUTH_TOKEN },
                    signal: state.abortController?.signal,
                });
                if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
                const blob = await resp.blob();
                imgSrc = URL.createObjectURL(blob);
            }
            if (token !== state.sessionToken) return;

            body.className = "w-full";
            body.innerHTML = "";
            const stage = document.createElement("div");
            stage.className = "manga-page-stage";
            const img = document.createElement("img");
            img.src = imgSrc;
            img.alt = `Planche ${page.index}`;
            img.loading = page.index <= 3 ? "eager" : "lazy";
            img.decoding = "async";
            stage.appendChild(img);
            body.appendChild(stage);
            page.status = "done";
            state.completed += 1;
            updateTranslateStatus();
        } catch (err) {
            if (token !== state.sessionToken) return;
            body.innerHTML = `<div class="py-12 px-4 text-center text-xs text-red-300">Erreur de chargement planche ${page.index}</div>`;
        }
    }

    await runPool(state.pages, Math.max(4, READER_CONCURRENCY), loadOne, token);
}

async function bootReader(forceReExtract = false) {
    if (state.abortController) {
        try { state.abortController.abort(); } catch (_) {}
    }
    state.abortController = new AbortController();
    state.sessionToken += 1;
    const token = state.sessionToken;
    document.getElementById("reader-error-box")?.classList.add("hidden");

    let extractData = (!forceReExtract && INITIAL_EXTRACT) ? INITIAL_EXTRACT : null;

    if (!extractData) {
        try {
            const resp = await fetch(URLS.extract, {
                method: "POST",
                headers: {
                    "Content-Type": "application/json",
                    "X-CSRFToken": CSRF_TOKEN,
                },
                body: JSON.stringify({
                    url: CHAPTER_META.sourceUrl,
                    source_lang: CHAPTER_META.sourceLang,
                    target_lang: CHAPTER_META.targetLang,
                    series_id: CHAPTER_META.seriesId || null,
                }),
            });
            const data = await resp.json();
            if (!resp.ok) {
                throw new Error(data.error || "Impossible d'extraire les planches de ce chapitre.");
            }
            extractData = data;
        } catch (err) {
            document.getElementById("initial-loader")?.remove();
            const errTxt = document.getElementById("reader-error-text");
            if (errTxt) errTxt.textContent = err.message || "Erreur réseau.";
            document.getElementById("reader-error-box")?.classList.remove("hidden");
            return;
        }
    }

    if (token !== state.sessionToken) return;

    if (extractData.auto_added_to_library && extractData.series_title) {
        showToast(`« ${extractData.series_title} » ajoutée automatiquement à ta bibliothèque !`, "success");
    } else if (extractData.progress_updated && extractData.series_title) {
        showToast(`Progression mise à jour pour ${extractData.series_title}`, "success");
    }

    state.referer = extractData.referer || null;
    state.chapterTitle = extractData.title || CHAPTER_META.title;
    state.nextChapterUrl = extractData.next_chapter_url || null;
    state.prevChapterUrl = extractData.prev_chapter_url || null;
    state.pages = (extractData.pages || []).map((p) => ({
        index: p.index,
        url: p.url,
        status: "pending",
        data: null,
    }));
    state.completed = 0;

    const container = document.getElementById("reader-pages");
    if (container) {
        container.innerHTML = "";
        state.pages.forEach((p) => container.appendChild(createPageSlot(p)));
    }

    buildPagePopoverGrid();
    updateNeighborButtons();
    updateTranslateStatus();
    setLayoutMode(state.layout);
    document.getElementById("reader-end-card")?.classList.remove("hidden");

    if (READ_MODE === "direct") {
        runDirectImagePipeline(token);
    } else {
        runChapterPipeline(token);
    }
}

/* ==============================================================
   IMMERSIVE SCROLL CHROME + PROGRESS RING + ACTIVE PAGE TRACKER
   ============================================================== */
(function initImmersiveChrome() {
    let lastY = window.scrollY || 0;
    let scrollDelta = 0;
    const ring = document.getElementById("scroll-progress-ring");
    const topBtn = document.getElementById("btn-scroll-top");
    const hairline = document.getElementById("reader-hairline");
    const CIRC = 131.95;

    function onScroll() {
        const y = window.scrollY || 0;
        const docH = Math.max(1, document.documentElement.scrollHeight - window.innerHeight);
        const pct = Math.min(1, Math.max(0, y / docH));

        if (hairline) hairline.style.width = `${(pct * 100).toFixed(1)}%`;
        if (ring) ring.style.strokeDashoffset = String((CIRC * (1 - pct)).toFixed(2));
        if (topBtn) {
            const showTop = y > 260;
            topBtn.style.opacity = showTop ? "1" : "0";
            topBtn.style.pointerEvents = showTop ? "auto" : "none";
        }

        if (state.layout === "webtoon" && state.pages.length) {
            const mid = window.innerHeight * 0.4;
            const slots = document.querySelectorAll("[id^='page-slot-']");
            for (let i = 0; i < slots.length; i++) {
                const rect = slots[i].getBoundingClientRect();
                if (rect.top <= mid && rect.bottom >= mid) {
                    if (state.currentPageIdx !== i) {
                        state.currentPageIdx = i;
                        updatePageIndicator(i);
                    }
                    break;
                }
            }
        }

        const dy = y - lastY;
        lastY = y;
        if (y <= 60) {
            document.body.classList.remove("chrome-hidden");
            scrollDelta = 0;
            return;
        }
        if ((dy > 0 && scrollDelta < 0) || (dy < 0 && scrollDelta > 0)) {
            scrollDelta = 0;
        }
        scrollDelta += dy;
        if (scrollDelta > 28) {
            document.body.classList.add("chrome-hidden");
            document.getElementById("page-popover")?.classList.add("hidden");
            scrollDelta = 0;
        } else if (scrollDelta < -18) {
            document.body.classList.remove("chrome-hidden");
            scrollDelta = 0;
        }
    }

    window.addEventListener("scroll", onScroll, { passive: true });

    document.getElementById("reader-canvas")?.addEventListener("click", (evt) => {
        if (evt.target.closest("a, button, input, .bubble-box, #reader-end-card")) return;
        document.getElementById("page-popover")?.classList.add("hidden");
        document.body.classList.toggle("chrome-hidden");
    });

    document.addEventListener("click", (evt) => {
        if (!evt.target.closest("#page-popover") && !evt.target.closest("#btn-page-popover")) {
            document.getElementById("page-popover")?.classList.add("hidden");
        }
    });

    document.addEventListener("keydown", (e) => {
        if (["INPUT", "TEXTAREA", "SELECT"].includes(document.activeElement?.tagName)) return;
        if (e.key === "Escape") closeDrawers();
        else if (e.key.toLowerCase() === "b") document.body.classList.toggle("chrome-hidden");
        else if (e.key.toLowerCase() === "v") toggleOriginalView();
        else if (e.key === "ArrowRight" && state.layout === "manga") changeSinglePage(1);
        else if (e.key === "ArrowLeft" && state.layout === "manga") changeSinglePage(-1);
    });
})();

window.addEventListener("pagehide", () => {
    if (state.abortController) {
        try { state.abortController.abort(); } catch (_) {}
    }
});

setReaderBg(state.bg);
setReaderWidth(state.width);
bootReader(false);
