// Display page — video/image loop + chart slides
(function () {
    "use strict";

    const player = document.getElementById("player");
    const imagePlayer = document.getElementById("image-player");
    const splash = document.getElementById("splash");
    const chartOverlay = document.getElementById("chart-overlay");
    const chartTitle = document.getElementById("chart-title");
    const chartCanvas = document.getElementById("chart-canvas");

    let playlist = [];
    let currentIndex = -1;
    let currentFilename = null;
    let videoCounter = 0;
    let consecutiveErrors = 0;
    let imageTimer = null;
    let recoveryTimer = null;
    let playRetryTimer = null;
    let imageDuration = 10;
    let mediaMuted = true;
    let lastVideoTime = -1;
    let lastProgressAt = Date.now();
    const STALL_TIMEOUT_MS = 15000;
    const CHART_FETCH_TIMEOUT_MS = 8000;

    // ---- Chart state ------------------------------------------------------
    const METAL_INFO = {
        "GC=F": { name: "Gold",      color: "#FFD700" },
        "SI=F": { name: "Silver",    color: "#C0C0C0" },
        "PL=F": { name: "Platinum",  color: "#E5E4E2" },
        "PA=F": { name: "Palladium", color: "#CED0DD" },
    };
    const PERIOD_LABELS = {
        "5d": "1 Week", "1mo": "1 Month", "1y": "1 Year", "10y": "10 Years",
    };
    const METAL_ORDER = ["GC=F", "SI=F", "PL=F", "PA=F"];

    let chartQueue = [];       // [{symbol, name, color, period, periodLabel}]
    let chartQueueIndex = 0;
    let chartInstance = null;
    let chartDismissTimer = null;
    let chartRequestToken = 0;

    // Client-side chart data cache: "symbol:period" -> {data, time}
    const chartCache = {};
    const CHART_CACHE_TTL = 15 * 60 * 1000; // 15 minutes

    let chartFrequency = 3;
    let chartDuration = 15;
    let displayCurrency = "CAD";

    // ---- Media teardown helper --------------------------------------------
    function clearPlaybackTimers() {
        if (imageTimer) { clearTimeout(imageTimer); imageTimer = null; }
        if (recoveryTimer) { clearTimeout(recoveryTimer); recoveryTimer = null; }
        if (playRetryTimer) { clearTimeout(playRetryTimer); playRetryTimer = null; }
        if (chartDismissTimer) { clearTimeout(chartDismissTimer); chartDismissTimer = null; }
    }

    function destroyChart() {
        if (chartInstance) {
            try { chartInstance.destroy(); } catch (e) {}
            chartInstance = null;
        }
    }

    function stopAllMedia() {
        clearPlaybackTimers();
        player.pause();
        player.removeAttribute("src");
        player.style.display = "none";
        imagePlayer.style.display = "none";
        imagePlayer.removeAttribute("src");
        chartOverlay.style.display = "none";
        showingChart = false;
        chartRequestToken++;
        destroyChart();
        currentFilename = null;
    }

    // ---- Settings sync ----------------------------------------------------
    function fetchChartSettings() {
        fetch("/api/settings")
            .then(r => r.json())
            .then(s => {
                if (!s || typeof s !== "object") return;
                chartFrequency = parseInt(s.chart_frequency, 10) || 3;
                chartDuration = parseInt(s.chart_duration, 10) || 15;
                imageDuration = parseInt(s.image_duration, 10) || 10;
                mediaMuted = s.media_muted !== "false";
                player.muted = mediaMuted;
                displayCurrency = s.currency || "CAD";

                // Build chart queue from per-metal settings
                var metals = {};
                if (s.chart_metals) {
                    try { metals = JSON.parse(s.chart_metals); } catch (e) {}
                } else if (s.charts_enabled !== "false") {
                    // Backward compat: old settings without chart_metals
                    metals = {"GC=F":["5d"],"SI=F":["5d"],"PL=F":["5d"],"PA=F":["5d"]};
                }

                var newQueue = [];
                METAL_ORDER.forEach(function (sym) {
                    var periods = metals[sym];
                    if (!Array.isArray(periods)) return;
                    var info = METAL_INFO[sym];
                    periods.forEach(function (p) {
                        var label = PERIOD_LABELS[p];
                        if (!label) return;
                        newQueue.push({
                            symbol: sym, name: info.name, color: info.color,
                            period: p, periodLabel: label,
                        });
                    });
                });

                chartQueue = newQueue;
                console.log("[Charts] Queue:", chartQueue.length, "slide(s)");
            })
            .catch(() => {});
    }

    // ---- Splash helpers -----------------------------------------------------
    function showSplash(text, sub) {
        splash.querySelector(".splash-text").textContent = text;
        splash.querySelector(".splash-sub").textContent = sub;
        splash.style.display = "flex";
    }

    // ---- Playlist fetching ------------------------------------------------
    function fetchPlaylist() {
        fetch("/api/playlist")
            .then(r => r.json())
            .then(items => {
                if (!Array.isArray(items)) return;

                // Filter to enabled media that still exist on disk
                const playable = items.filter(v => v.enabled && v.exists !== false);
                const missing = items.filter(v => v.enabled && v.exists === false);

                console.log("[Playlist] Total:", items.length,
                    "| Playable:", playable.length,
                    "| Missing files:", missing.length,
                    "| Server state:", serverState);
                if (missing.length > 0) {
                    console.warn("[Playlist] Missing media files:",
                        missing.map(v => v.filename));
                }

                if (playable.length === 0 && playlist.length === 0) {
                    if (items.length > 0 && missing.length > 0) {
                        showSplash("Video files missing",
                            missing.length + " playlist item(s) not found in /videos/");
                    }
                    return;
                }

                if (playable.length === 0) {
                    playlist = [];
                    currentIndex = -1;
                    stopAllMedia();
                    reportVideo(null);
                    if (missing.length > 0) {
                        showSplash("Video files missing",
                            missing.length + " playlist item(s) not found in /videos/");
                    } else {
                        showSplash("No videos loaded", "Add videos via the admin panel");
                    }
                    return;
                }

                const oldNames = playlist.map(v => v.filename).join(",");
                const newNames = playable.map(v => v.filename).join(",");

                playlist = playable;

                if (currentIndex === -1 && serverState === "playing") {
                    console.log("[Playlist] Starting playback at index 0");
                    currentIndex = 0;
                    playCurrentVideo();
                } else if (currentIndex === -1) {
                    console.log("[Playlist] Loaded, waiting for state:", serverState);
                    if (serverState === "stopped") {
                        showSplash("Ready", playlist.length + " item(s) — press Play in admin");
                    } else {
                        showSplash("Starting…", playlist.length + " item(s) loaded");
                    }
                } else if (oldNames !== newNames) {
                    console.log("[Playlist] Playlist changed, re-syncing index");
                    const idx = currentFilename
                        ? playlist.findIndex(v => v.filename === currentFilename)
                        : -1;
                    if (idx !== -1) {
                        currentIndex = idx;
                    } else {
                        currentIndex = Math.min(currentIndex, playlist.length - 1);
                    }
                }
            })
            .catch(err => {
                console.error("[Playlist] Fetch failed:", err);
            });
    }

    // ---- Admin control state ------------------------------------------------
    let serverState = "unknown";  // last known state from /api/status
    let lastSkipCounter = null;   // synced on first poll so fresh displays do not spuriously skip
    let showingChart = false;

    function reportVideo(filename) {
        fetch("/api/control/report", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ current_video: filename || null }),
        }).catch(() => {});
    }

    function pollStatus() {
        fetch("/api/status")
            .then(r => r.json())
            .then(s => {
                if (!s || typeof s !== "object") return;

                const incomingSkip = typeof s.skip_counter === "number" ? s.skip_counter : 0;
                const prevState = serverState;

                // First poll: synchronize skip_counter without firing a spurious skip
                if (lastSkipCounter === null) {
                    lastSkipCounter = incomingSkip;
                } else if (incomingSkip < lastSkipCounter) {
                    // Server restarted and counter reset to 0
                    lastSkipCounter = incomingSkip;
                } else if (incomingSkip > lastSkipCounter) {
                    lastSkipCounter = incomingSkip;
                    serverState = s.state;
                    console.log("[Status] Skip detected, counter:", incomingSkip);
                    if (showingChart) {
                        resumeAfterChart();
                    } else if (playlist.length > 0) {
                        advanceToNext();
                    } else {
                        fetchPlaylist();
                    }
                    return;
                }

                // Commit the new state BEFORE transition handlers run.
                serverState = s.state;

                if (s.state !== prevState) {
                    console.log("[Status] State change:", prevState, "->", s.state,
                        "| Playlist:", playlist.length, "| Index:", currentIndex);
                }

                if (s.state === "stopped" && prevState !== "stopped") {
                    stopAllMedia();
                    if (playlist.length > 0) {
                        showSplash("Ready", playlist.length + " item(s) — press Play in admin");
                    } else {
                        showSplash("No videos loaded", "Add videos via the admin panel");
                    }
                    currentIndex = -1;
                    reportVideo(null);
                } else if (s.state === "playing" && prevState !== "playing" &&
                           prevState !== "paused") {
                    if (playlist.length > 0) {
                        console.log("[Status] Starting playback from", prevState, "state");
                        if (currentIndex === -1) currentIndex = 0;
                        playCurrentVideo();
                    } else {
                        console.warn("[Status] Play requested but playlist is empty — refetching");
                        fetchPlaylist();
                    }
                } else if (s.state === "playing" && prevState === "paused") {
                    if (showingChart) {
                        if (!chartDismissTimer) {
                            chartDismissTimer = setTimeout(resumeAfterChart, chartDuration * 1000);
                        }
                    } else if (imagePlayer.style.display === "block") {
                        if (imageTimer) { clearTimeout(imageTimer); imageTimer = null; }
                        imageTimer = setTimeout(advanceToNext, imageDuration * 1000);
                    } else if (player.style.display === "block" && player.getAttribute("src")) {
                        startVideoPlayback(0);
                    } else if (playlist.length > 0) {
                        if (currentIndex === -1) currentIndex = 0;
                        playCurrentVideo();
                    } else {
                        fetchPlaylist();
                    }
                } else if (s.state === "paused" && prevState !== "paused") {
                    if (recoveryTimer) { clearTimeout(recoveryTimer); recoveryTimer = null; }
                    if (playRetryTimer) { clearTimeout(playRetryTimer); playRetryTimer = null; }
                    if (showingChart) {
                        if (chartDismissTimer) {
                            clearTimeout(chartDismissTimer);
                            chartDismissTimer = null;
                        }
                    } else {
                        if (imageTimer) { clearTimeout(imageTimer); imageTimer = null; }
                        else { player.pause(); }
                    }
                }
            })
            .catch(err => {
                console.error("[Status] Poll failed:", err);
            });
    }

    // ---- Media playback (video + image) ------------------------------------
    function playCurrentVideo() {
        if (imageTimer) { clearTimeout(imageTimer); imageTimer = null; }
        if (recoveryTimer) { clearTimeout(recoveryTimer); recoveryTimer = null; }
        if (playRetryTimer) { clearTimeout(playRetryTimer); playRetryTimer = null; }

        if (playlist.length === 0) {
            console.warn("[Player] No items in playlist");
            return;
        }
        if (serverState === "stopped" || serverState === "paused") {
            console.log("[Player] Ignoring play — state is", serverState);
            return;
        }

        if (currentIndex < 0 || currentIndex >= playlist.length) {
            console.warn("[Player] Index out of bounds:", currentIndex, "- resetting to 0");
            currentIndex = 0;
        }

        splash.style.display = "none";
        chartOverlay.style.display = "none";
        showingChart = false;

        var item = playlist[currentIndex];
        var filename = item.filename;
        var isImage = item.type === "image";
        var src = "/videos/" + encodeURIComponent(filename);
        currentFilename = filename;

        console.log("[Player]", isImage ? "Showing image:" : "Playing:", filename,
            "(" + (currentIndex + 1) + "/" + playlist.length + ")");
        reportVideo(filename);

        if (isImage) {
            player.pause();
            player.removeAttribute("src");
            player.style.display = "none";
            imagePlayer.src = src;
            imagePlayer.style.display = "block";
            imageTimer = setTimeout(advanceToNext, imageDuration * 1000);
        } else {
            imagePlayer.style.display = "none";
            imagePlayer.removeAttribute("src");
            player.style.display = "block";
            player.muted = mediaMuted;
            player.src = src;
            player.load();
            lastVideoTime = -1;
            lastProgressAt = Date.now();
            startVideoPlayback(0);
        }
    }

    function startVideoPlayback(attempt) {
        if (playRetryTimer) { clearTimeout(playRetryTimer); playRetryTimer = null; }
        if (serverState === "stopped" || serverState === "paused") return;
        player.play().then(() => {
            lastProgressAt = Date.now();
        }).catch(err => {
            console.warn("[Player] Play rejected:", err && err.name ? err.name : err);
            if (attempt < 1) {
                playRetryTimer = setTimeout(function () {
                    playRetryTimer = null;
                    startVideoPlayback(attempt + 1);
                }, 750);
            } else {
                recoverFromMediaFailure("browser rejected playback");
            }
        });
    }

    function recoverFromMediaFailure(reason) {
        if (recoveryTimer || playlist.length === 0 ||
                serverState === "stopped" || serverState === "paused") return;

        consecutiveErrors++;
        console.error("[Player] Recovering from", reason,
            "| Consecutive failures:", consecutiveErrors + "/" + playlist.length);
        if (playRetryTimer) { clearTimeout(playRetryTimer); playRetryTimer = null; }
        player.pause();
        player.removeAttribute("src");
        player.load();
        player.style.display = "none";
        imagePlayer.style.display = "none";
        imagePlayer.removeAttribute("src");
        if (imageTimer) { clearTimeout(imageTimer); imageTimer = null; }

        var fullPassFailed = consecutiveErrors >= playlist.length;
        var delay = fullPassFailed ? 5000 : 500;
        if (fullPassFailed) {
            showSplash("Playback problem", "Retrying the playlist automatically…");
        }

        recoveryTimer = setTimeout(function () {
            recoveryTimer = null;
            if (serverState !== "playing" || playlist.length === 0) return;
            currentIndex = (currentIndex + 1) % playlist.length;
            playCurrentVideo();
        }, delay);
    }

    function advanceToNext() {
        if (playlist.length === 0) return;
        if (serverState === "stopped") return;

        videoCounter++;

        if (chartQueue.length > 0 && chartFrequency > 0 && videoCounter % chartFrequency === 0) {
            showChartSlide();
            return;
        }

        currentIndex = (currentIndex + 1) % playlist.length;
        playCurrentVideo();
    }

    // ---- Chart slides -----------------------------------------------------
    function showChartSlide() {
        if (chartQueue.length === 0) {
            currentIndex = (currentIndex + 1) % playlist.length;
            playCurrentVideo();
            return;
        }

        if (typeof Chart === "undefined") {
            console.warn("[Charts] Chart.js unavailable, skipping slide");
            currentIndex = (currentIndex + 1) % playlist.length;
            playCurrentVideo();
            return;
        }

        const entry = chartQueue[chartQueueIndex % chartQueue.length];
        chartQueueIndex++;
        showingChart = true;
        const requestToken = ++chartRequestToken;

        destroyChart();
        if (playRetryTimer) { clearTimeout(playRetryTimer); playRetryTimer = null; }
        if (imageTimer) { clearTimeout(imageTimer); imageTimer = null; }
        player.pause();
        player.style.display = "none";
        imagePlayer.style.display = "none";
        reportVideo("Chart: " + entry.name + " " + entry.periodLabel);

        chartTitle.textContent = entry.name.toUpperCase() + " \u2014 " + entry.periodLabel + " Price (" + displayCurrency + ")";
        chartOverlay.style.display = "flex";

        // The timer starts before the network request. A slow chart can never
        // freeze the video rotation.
        chartDismissTimer = setTimeout(resumeAfterChart, chartDuration * 1000);

        fetchChartData(entry.symbol, entry.period, function (data) {
            if (!showingChart || requestToken !== chartRequestToken) return;
            if (!data) {
                resumeAfterChart();
                return;
            }
            try {
                if (!renderChart(data, entry)) {
                    resumeAfterChart();
                }
            } catch (err) {
                console.error("[Charts] Render failed:", err);
                resumeAfterChart();
            }
        });
    }

    function resumeAfterChart() {
        if (!showingChart) return;
        showingChart = false;
        chartRequestToken++;
        if (chartDismissTimer) {
            clearTimeout(chartDismissTimer);
            chartDismissTimer = null;
        }
        destroyChart();
        chartOverlay.style.display = "none";
        if (playlist.length === 0 || serverState !== "playing") return;
        currentIndex = (currentIndex + 1) % playlist.length;
        playCurrentVideo();
    }

    function fetchChartData(symbol, period, cb) {
        var cacheKey = symbol + ":" + period;
        var cached = chartCache[cacheKey];
        if (cached && Date.now() - cached.time < CHART_CACHE_TTL) {
            cb(cached.data);
            return;
        }

        var controller = new AbortController();
        var timeout = setTimeout(function () { controller.abort(); }, CHART_FETCH_TIMEOUT_MS);

        fetch("/api/chart-data/" + encodeURIComponent(symbol) + "?period=" + encodeURIComponent(period), {
            signal: controller.signal,
        })
            .then(r => {
                if (!r.ok) throw new Error(r.status);
                return r.json();
            })
            .then(data => {
                if (!data || data.error) {
                    cb(null);
                    return;
                }
                chartCache[cacheKey] = { data: data, time: Date.now() };
                cb(data);
            })
            .catch(err => {
                console.warn("[Charts] Data unavailable:", err && err.name ? err.name : err);
                cb(null);
            })
            .finally(() => clearTimeout(timeout));
    }

    function renderChart(data, metal) {
        destroyChart();

        // Pick the right price array for the selected currency, falling back cleanly
        // when EUR FX was unavailable (never rendering a flat 0.00 line).
        var actualCurrency = displayCurrency;
        var pricesKey = "prices_" + displayCurrency.toLowerCase();
        var prices = Array.isArray(data[pricesKey]) && data[pricesKey].length > 0 ? data[pricesKey] : null;
        if (!prices) {
            if (Array.isArray(data.prices_cad) && data.prices_cad.length > 0) {
                prices = data.prices_cad;
                actualCurrency = "CAD";
            } else if (Array.isArray(data.prices_usd) && data.prices_usd.length > 0) {
                prices = data.prices_usd;
                actualCurrency = "USD";
            }
        }
        if (!prices || !Array.isArray(data.labels) || data.labels.length === 0) {
            return false;
        }

        chartTitle.textContent = metal.name.toUpperCase() + " \u2014 " + metal.periodLabel + " Price (" + actualCurrency + ")";
        var currSym = actualCurrency === "EUR" ? "\u20AC" : "$";

        const totalPoints = data.labels.length;
        const labelStep = Math.max(1, Math.floor(totalPoints / 12));
        const thinLabels = data.labels.map(
            (l, i) => (i % labelStep === 0) ? l : ""
        );

        const ctx = chartCanvas.getContext("2d");
        chartInstance = new Chart(ctx, {
            type: "line",
            data: {
                labels: thinLabels,
                datasets: [{
                    label: metal.name + " (" + actualCurrency + ")",
                    data: prices,
                    borderColor: metal.color,
                    backgroundColor: metal.color + "18",
                    borderWidth: 2.5,
                    pointRadius: 0,
                    pointHitRadius: 0,
                    tension: 0.3,
                    fill: true,
                }],
            },
            options: {
                responsive: true,
                maintainAspectRatio: false,
                animation: { duration: 600 },
                layout: { padding: { left: 10, right: 20, top: 0, bottom: 0 } },
                scales: {
                    x: {
                        ticks: { color: "#888", font: { size: 13 }, maxRotation: 0 },
                        grid: { color: "rgba(255,255,255,0.06)" },
                    },
                    y: {
                        ticks: {
                            color: "#888",
                            font: { size: 14 },
                            callback: function (v) { return currSym + v.toLocaleString(); },
                        },
                        grid: { color: "rgba(255,255,255,0.06)" },
                    },
                },
                plugins: {
                    legend: { display: false },
                    tooltip: { enabled: false },
                },
            },
        });
        return true;
    }

    // ---- Events -----------------------------------------------------------
    player.addEventListener("playing", function () {
        consecutiveErrors = 0;
        lastProgressAt = Date.now();
    });

    player.addEventListener("ended", function () {
        console.log("[Player] Video ended, advancing");
        consecutiveErrors = 0;
        advanceToNext();
    });

    player.addEventListener("error", function () {
        const src = player.getAttribute("src") || "unknown";
        recoverFromMediaFailure("video error: " + src);
    });

    player.addEventListener("timeupdate", function () {
        if (player.currentTime > lastVideoTime + 0.05) {
            lastVideoTime = player.currentTime;
            lastProgressAt = Date.now();
        }
    });

    player.addEventListener("waiting", function () {
        console.warn("[Player] Waiting for video data");
    });

    player.addEventListener("stalled", function () {
        console.warn("[Player] Browser reported a stalled video");
    });

    imagePlayer.addEventListener("error", function () {
        var src = imagePlayer.getAttribute("src") || "unknown";
        if (imageTimer) { clearTimeout(imageTimer); imageTimer = null; }
        recoverFromMediaFailure("image error: " + src);
    });

    imagePlayer.addEventListener("load", function () {
        consecutiveErrors = 0;
    });

    // Stall watchdog: recover if video clock stops progressing for 15s.
    setInterval(function () {
        if (serverState !== "playing" || showingChart ||
                player.style.display !== "block" || player.ended) return;

        if (player.currentTime > lastVideoTime + 0.05) {
            lastVideoTime = player.currentTime;
            lastProgressAt = Date.now();
        } else if (Date.now() - lastProgressAt >= STALL_TIMEOUT_MS) {
            recoverFromMediaFailure("no playback progress for 15 seconds");
        }
    }, 5000);

    // Splash deadlock watchdog: start playback if splash is up during "playing".
    setInterval(function () {
        if (serverState !== "playing" || showingChart) return;
        if (playlist.length === 0) return;
        if (recoveryTimer) return;
        if (splash.style.display === "none") return;

        console.warn("[Watchdog] Server is playing but the splash is up — starting playback");
        if (currentIndex === -1) currentIndex = 0;
        playCurrentVideo();
    }, 5000);

    // ---- Init & polling ---------------------------------------------------
    fetchChartSettings();
    fetchPlaylist();
    pollStatus();
    setInterval(fetchPlaylist, 30000);
    setInterval(fetchChartSettings, 30000);
    setInterval(pollStatus, 3000);
})();

// Display page — price ticker (separate from video loop)
(function () {
    "use strict";

    const ticker = document.getElementById("ticker");
    const tickerContent = document.getElementById("ticker-content");
    const tickerUpdated = document.getElementById("ticker-updated");

    let tickerMode = "static";
    let currency = "CAD";

    const CURR_MAP = {
        CAD: { priceKey: "price_cad", changeKey: "change_dollar", sym: "$" },
        USD: { priceKey: "price_usd", changeKey: "change_usd",    sym: "$" },
        EUR: { priceKey: "price_eur", changeKey: "change_eur",    sym: "\u20AC" },
    };

    function escHtml(s) {
        return String(s == null ? "" : s)
            .replace(/&/g, "&amp;")
            .replace(/</g, "&lt;")
            .replace(/>/g, "&gt;")
            .replace(/"/g, "&quot;")
            .replace(/'/g, "&#39;");
    }

    // Safari-safe UTC timestamp parser supporting both ISO-8601 ('T...Z')
    // and legacy SQLite space-separated ('YYYY-MM-DD HH:MM:SS') strings.
    function parseUtcTimestamp(raw) {
        if (!raw || typeof raw !== "string") return null;
        var s = raw.trim().replace(" ", "T");
        if (!/[zZ]$/.test(s) && !/[+-]\d{2}:?\d{2}$/.test(s)) {
            s += "Z";
        }
        var d = new Date(s);
        return isNaN(d.getTime()) ? null : d;
    }

    function getLatestFetchedAt(prices) {
        var bestRaw = null;
        var bestEpoch = -Infinity;
        for (var i = 0; i < prices.length; i++) {
            var raw = prices[i] && prices[i].fetched_at;
            var d = parseUtcTimestamp(raw);
            if (d && d.getTime() > bestEpoch) {
                bestEpoch = d.getTime();
                bestRaw = raw;
            }
        }
        return bestRaw;
    }

    // ---- Format helpers ---------------------------------------------------
    function fmtPrice(n) {
        if (n == null || !isFinite(Number(n))) return "\u2014";
        var num = Number(n);
        var s = (CURR_MAP[currency] || CURR_MAP.CAD).sym;
        return (num < 0 ? "-" : "") + s + Math.abs(num).toLocaleString("en-CA", {
            minimumFractionDigits: 2,
            maximumFractionDigits: 2,
        });
    }

    function fmtChange(n) {
        if (n == null || !isFinite(Number(n))) return "\u2014";
        var s = (CURR_MAP[currency] || CURR_MAP.CAD).sym;
        var abs = Math.abs(Number(n));
        return s + abs.toLocaleString("en-CA", {
            minimumFractionDigits: 2,
            maximumFractionDigits: 2,
        });
    }

    function fmtPct(n) {
        if (n == null || !isFinite(Number(n))) return "0.00%";
        return Math.abs(Number(n)).toFixed(2) + "%";
    }

    function fmtTime(iso) {
        var d = parseUtcTimestamp(iso);
        if (!d) return "--:--";
        try {
            return d.toLocaleTimeString("en-CA", { hour: "2-digit", minute: "2-digit", hour12: false });
        } catch (e) {
            return "--:--";
        }
    }

    // ---- Rendering --------------------------------------------------------
    function renderPrices(prices, fetchedAt, isStale) {
        if (!prices || prices.length === 0) {
            tickerContent.innerHTML = '<span class="ticker-loading">Prices loading\u2026</span>';
            tickerUpdated.textContent = "";
            return;
        }

        var cc = CURR_MAP[currency] || CURR_MAP.CAD;

        const items = prices.map((p, i) => {
            const price = p[cc.priceKey];
            const hasPrice = price != null && isFinite(Number(price)) && Number(price) > 0;
            const change = hasPrice && p[cc.changeKey] != null ? Number(p[cc.changeKey]) : null;
            const pct = hasPrice && p.change_percent != null ? Number(p.change_percent) : null;

            const sep = i < prices.length - 1
                ? '<span class="ticker-sep">|</span>'
                : '';

            let changeHtml = '';
            if (hasPrice && change !== null) {
                const pos = change >= 0;
                const cls = pos ? "change-pos" : "change-neg";
                const arrow = pos ? "\u25B2" : "\u25BC";
                const sign = pos ? "+" : "-";
                changeHtml = ' <span class="metal-change ' + cls + '">'
                    + arrow + fmtChange(change)
                    + ' (' + sign + fmtPct(pct) + ')'
                    + '</span>';
            }

            return '<span class="ticker-item">'
                + '<span class="metal-name">' + escHtml(p.name) + '</span> '
                + '<span class="metal-price">' + (hasPrice ? fmtPrice(price) : "\u2014") + '</span>'
                + changeHtml
                + '</span>'
                + sep;
        }).join("");

        tickerContent.innerHTML = items;

        if (tickerMode === "marquee") {
            requestAnimationFrame(() => {
                const contentW = tickerContent.scrollWidth;
                const screenW = window.innerWidth;
                const duration = (contentW + screenW) / 60;
                ticker.style.setProperty("--marquee-duration", duration + "s");
            });
        }

        var prefix = isStale ? "\u26A0 Last updated: " : "Last updated: ";
        tickerUpdated.textContent = prefix + fmtTime(fetchedAt);
        fitTicker();
    }

    function fitTicker() {
        tickerContent.style.fontSize = "";
        if (tickerMode !== "static" || !tickerContent.clientWidth) return;
        var size = parseFloat(getComputedStyle(tickerContent).fontSize);
        while (tickerContent.scrollWidth > tickerContent.clientWidth && size > 14) {
            size -= 1;
            tickerContent.style.fontSize = size + "px";
        }
    }

    // ---- Fetch prices -----------------------------------------------------
    function fetchPrices() {
        fetch("/api/prices")
            .then(r => r.json())
            .then(data => {
                if (!data || typeof data !== "object") return;
                const prices = Array.isArray(data.prices) ? data.prices : [];
                const fetchedAt = getLatestFetchedAt(prices);
                const isStale = (data.failures || 0) >= 3;

                // Always render cached prices when present, even while offline.
                renderPrices(prices, fetchedAt, isStale);
            })
            .catch(() => {});
    }

    // ---- Fetch settings (ticker mode) ------------------------------------
    function fetchSettings() {
        fetch("/api/settings")
            .then(r => r.json())
            .then(settings => {
                if (!settings || typeof settings !== "object") return;
                const newMode = settings.ticker_mode === "marquee" ? "marquee" : "static";
                if (newMode !== tickerMode) {
                    tickerMode = newMode;
                    applyMode();
                }

                var newCurrency = settings.currency || "CAD";
                if (newCurrency !== currency) {
                    currency = newCurrency;
                    fetchPrices();
                }

                if (settings.ticker_enabled === "false") {
                    ticker.style.display = "none";
                } else {
                    ticker.style.display = "flex";
                    fitTicker();
                }
            })
            .catch(() => {});
    }

    function applyMode() {
        ticker.classList.remove("mode-static", "mode-marquee");
        ticker.classList.add("mode-" + tickerMode);
        fitTicker();
    }

    // Expose pure helpers for unit testing without changing runtime behavior.
    window.__tickerHelpers = {
        parseUtcTimestamp: parseUtcTimestamp,
        fmtTime: fmtTime,
        getLatestFetchedAt: getLatestFetchedAt,
    };

    // ---- Init & polling ---------------------------------------------------
    applyMode();
    fetchSettings();
    fetchPrices();
    window.addEventListener("resize", fitTicker);
    setInterval(fetchPrices, 60000);
    setInterval(fetchSettings, 30000);
})();
