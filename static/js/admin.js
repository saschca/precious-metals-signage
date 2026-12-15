// Admin panel logic
(function () {
    "use strict";

    // ======================================================================
    // Helpers
    // ======================================================================
    const CURR_MAP = {
        CAD: { priceKey: "price_cad", changeKey: "change_dollar", sym: "$" },
        USD: { priceKey: "price_usd", changeKey: "change_usd",    sym: "$" },
        EUR: { priceKey: "price_eur", changeKey: "change_eur",    sym: "\u20AC" },
    };

    let activeCurrency = "CAD";
    let lastPriceData = null;

    function post(url, body) {
        return fetch(url, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: body ? JSON.stringify(body) : undefined,
        });
    }

    function escHtml(s) {
        return String(s == null ? "" : s)
            .replace(/&/g, "&amp;")
            .replace(/</g, "&lt;")
            .replace(/>/g, "&gt;")
            .replace(/"/g, "&quot;")
            .replace(/'/g, "&#39;");
    }

    // Safari-safe UTC timestamp parser supporting ISO-8601 ('T...Z') and
    // legacy SQLite space-separated ('YYYY-MM-DD HH:MM:SS') timestamps.
    function parseUtcTimestamp(raw) {
        if (!raw || typeof raw !== "string") return null;
        var s = raw.trim().replace(" ", "T");
        if (!/[zZ]$/.test(s) && !/[+-]\d{2}:?\d{2}$/.test(s)) {
            s += "Z";
        }
        var d = new Date(s);
        return isNaN(d.getTime()) ? null : d;
    }

    function fmtLocalTimestamp(raw) {
        var d = parseUtcTimestamp(raw);
        if (!d) return "\u2014";
        try {
            return d.toLocaleString(undefined, {
                year: "numeric",
                month: "short",
                day: "2-digit",
                hour: "2-digit",
                minute: "2-digit",
                second: "2-digit",
            });
        } catch (e) {
            return d.toISOString();
        }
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

    function fmtPrice(n, currencyCode) {
        if (n == null || !isFinite(Number(n))) return "\u2014";
        var num = Number(n);
        var sym = (CURR_MAP[currencyCode || activeCurrency] || CURR_MAP.CAD).sym;
        return (num < 0 ? "-" : "") + sym + Math.abs(num).toLocaleString("en-CA", {
            minimumFractionDigits: 2, maximumFractionDigits: 2,
        });
    }

    function fmtChange(n, currencyCode) {
        if (n == null || !isFinite(Number(n))) return "\u2014";
        var num = Number(n);
        var sym = (CURR_MAP[currencyCode || activeCurrency] || CURR_MAP.CAD).sym;
        var sign = num < 0 ? "-" : "+";
        return sign + sym + Math.abs(num).toLocaleString("en-CA", {
            minimumFractionDigits: 2, maximumFractionDigits: 2,
        });
    }

    function fmtPct(n) {
        if (n == null || !isFinite(Number(n))) return "\u2014";
        var num = Number(n);
        var sign = num < 0 ? "-" : "+";
        return sign + Math.abs(num).toFixed(2) + "%";
    }

    function fmtUptime(secs) {
        const h = Math.floor(secs / 3600);
        const m = Math.floor((secs % 3600) / 60);
        const s = secs % 60;
        if (h > 0) return h + "h " + m + "m";
        if (m > 0) return m + "m " + s + "s";
        return s + "s";
    }

    // ======================================================================
    // Toast notifications (XSS-safe)
    // ======================================================================
    const toastContainer = document.getElementById("toast-container");
    let toastCounter = 0;

    function showToast(message, type) {
        const id = "toast-" + (++toastCounter);
        const iconMap = {
            success: "bi-check-circle-fill",
            danger:  "bi-x-circle-fill",
            warning: "bi-exclamation-triangle-fill",
            info:    "bi-info-circle-fill",
        };
        const safeType = Object.prototype.hasOwnProperty.call(iconMap, type) ? type : "info";
        const icon = iconMap[safeType];

        const html = '<div id="' + id + '" class="toast align-items-center text-bg-' + safeType
            + ' border-0" role="alert">'
            + '<div class="d-flex">'
            + '<div class="toast-body"><i class="bi ' + icon + ' me-2"></i>' + escHtml(message) + '</div>'
            + '<button type="button" class="btn-close btn-close-white me-2 m-auto" data-bs-dismiss="toast"></button>'
            + '</div></div>';

        toastContainer.insertAdjacentHTML("beforeend", html);
        const el = document.getElementById(id);
        if (typeof bootstrap !== "undefined" && bootstrap.Toast) {
            const toast = new bootstrap.Toast(el, { delay: 3500 });
            toast.show();
            el.addEventListener("hidden.bs.toast", () => el.remove());
        }
    }

    // ======================================================================
    // Card 1 — Now Playing / Playback Controls
    // ======================================================================
    const nowLabel = document.getElementById("now-playing-label");
    const nowState = document.getElementById("now-playing-state");

    function controlAction(url, label) {
        post(url)
            .then(r => {
                if (!r.ok) throw new Error(r.status);
                showToast(label, "success");
            })
            .catch(() => showToast(label + " failed", "danger"));
    }

    document.getElementById("btn-play").addEventListener("click",  () => controlAction("/api/control/play", "Play"));
    document.getElementById("btn-pause").addEventListener("click", () => controlAction("/api/control/pause", "Pause"));
    document.getElementById("btn-skip").addEventListener("click",  () => controlAction("/api/control/skip", "Skip"));
    document.getElementById("btn-stop").addEventListener("click",  () => controlAction("/api/control/stop", "Stop"));

    function pollStatus() {
        fetch("/api/status")
            .then(r => r.json())
            .then(s => {
                nowLabel.textContent = s.current_video
                    || (s.state === "playing" ? "Waiting for display\u2026"
                        : s.state === "paused" ? "Paused" : "Stopped");

                nowState.textContent = s.state;
                nowState.className = "badge ms-2 bg-"
                    + (s.state === "playing" ? "success"
                       : s.state === "paused" ? "warning"
                       : "secondary");

                document.getElementById("sys-version").textContent = s.version || "\u2014";
                document.getElementById("sys-uptime").textContent = fmtUptime(s.uptime || 0);
                document.getElementById("nav-version").textContent = "v" + (s.version || "");
            })
            .catch(() => {});
    }

    // ======================================================================
    // Card 2 — Playlist
    // ======================================================================
    const playlistList = document.getElementById("playlist-list");
    const videoSelect = document.getElementById("video-select");
    let currentPlaylist = [];

    function loadPlaylist() {
        fetch("/api/playlist")
            .then(r => r.json())
            .then(items => {
                currentPlaylist = Array.isArray(items) ? items : [];
                renderPlaylist(currentPlaylist);
                loadAvailableVideos();
            })
            .catch(() => showToast("Failed to load playlist", "danger"));
    }

    function renderPlaylist(items) {
        var countBadge = document.getElementById("playlist-count");
        countBadge.textContent = items.length + " item" + (items.length !== 1 ? "s" : "");

        if (items.length === 0) {
            playlistList.innerHTML = '<li class="list-group-item playlist-empty">Playlist is empty</li>';
            return;
        }
        playlistList.innerHTML = items.map(item => {
            var icon = item.type === "image" ? "bi-image" : "bi-film";
            var safeId = Number(item.id) || 0;
            return '<li class="list-group-item list-group-item-action playlist-item" data-id="' + safeId + '">'
                + '<i class="bi bi-grip-vertical drag-handle"></i>'
                + '<i class="bi ' + icon + ' me-1 text-muted"></i>'
                + '<span class="filename">' + escHtml(item.filename) + '</span>'
                + '<button class="btn btn-sm btn-outline-danger btn-remove" data-id="' + safeId + '" title="Remove">'
                + '<i class="bi bi-trash"></i></button>'
                + '</li>';
        }).join("");
    }

    // Drag-and-drop reorder via SortableJS
    if (typeof Sortable !== "undefined") {
        new Sortable(playlistList, {
            handle: ".drag-handle",
            ghostClass: "sortable-ghost",
            animation: 150,
            onEnd: function () {
                const ids = Array.from(playlistList.querySelectorAll(".playlist-item"))
                    .map(el => parseInt(el.dataset.id, 10));
                post("/api/playlist/reorder", { order: ids })
                    .then(r => {
                        if (!r.ok) throw new Error();
                        showToast("Playlist reordered", "success");
                        loadPlaylist();
                    })
                    .catch(() => {
                        showToast("Reorder failed", "danger");
                        loadPlaylist();
                    });
            },
        });
    }

    // Remove button (event delegation)
    playlistList.addEventListener("click", function (e) {
        const btn = e.target.closest(".btn-remove");
        if (!btn) return;
        const id = parseInt(btn.dataset.id, 10);
        post("/api/playlist/remove", { id: id })
            .then(r => {
                if (!r.ok) throw new Error();
                showToast("Item removed", "success");
                loadPlaylist();
            })
            .catch(() => {
                showToast("Remove failed", "danger");
                loadPlaylist();
            });
    });

    // Add video
    document.getElementById("btn-add-video").addEventListener("click", function () {
        const filename = videoSelect.value;
        if (!filename) {
            showToast("Select a file first", "warning");
            return;
        }
        post("/api/playlist/add", { filename: filename })
            .then(r => {
                if (r.status === 409) {
                    showToast("Already in playlist", "warning");
                    return;
                }
                if (!r.ok) throw new Error();
                showToast("Added: " + filename, "success");
                loadPlaylist();
            })
            .catch(() => showToast("Add failed", "danger"));
    });

    // Add all videos
    document.getElementById("btn-add-all-videos").addEventListener("click", function () {
        var btn = this;
        btn.disabled = true;
        btn.innerHTML = '<i class="bi bi-hourglass-split"></i> Adding...';
        post("/api/playlist/add-all")
            .then(function (r) {
                if (!r.ok) throw new Error();
                return r.json();
            })
            .then(function (data) {
                showToast("Added " + data.count + " item(s)", "success");
                loadPlaylist();
            })
            .catch(function () { showToast("Add all failed", "danger"); })
            .finally(function () {
                btn.disabled = false;
                btn.innerHTML = '<i class="bi bi-plus-circle"></i> Add All';
            });
    });

    function loadAvailableVideos() {
        fetch("/api/videos")
            .then(r => r.json())
            .then(files => {
                const inPlaylist = new Set(currentPlaylist.map(p => p.filename));
                const available = (Array.isArray(files) ? files : []).filter(f => !inPlaylist.has(f.filename));

                videoSelect.innerHTML = "";
                const placeholder = document.createElement("option");
                placeholder.value = "";
                placeholder.textContent = "Select a file to add...";
                videoSelect.appendChild(placeholder);

                available.forEach(f => {
                    const opt = document.createElement("option");
                    opt.value = f.filename;
                    opt.textContent = f.filename;
                    videoSelect.appendChild(opt);
                });
            })
            .catch(() => {});
    }

    // ======================================================================
    // Card 3 — Current Prices + warning badge (currency & local-time aware)
    // ======================================================================
    const pricesBody = document.querySelector("#prices-table tbody");
    const pricesUpdated = document.getElementById("prices-updated");
    const priceWarnBadge = document.getElementById("price-warn-badge");
    const pricesCurrencyLabel = document.getElementById("prices-currency-label");

    function renderPricesTable(data) {
        if (!data) return;
        const prices = Array.isArray(data.prices) ? data.prices : [];
        const cc = CURR_MAP[activeCurrency] || CURR_MAP.CAD;

        if (pricesCurrencyLabel) {
            pricesCurrencyLabel.textContent = activeCurrency;
        }

        if ((data.failures || 0) >= 3) {
            priceWarnBadge.classList.remove("d-none");
            priceWarnBadge.textContent = "API Error (" + data.failures + " failures)";
        } else {
            priceWarnBadge.classList.add("d-none");
        }

        if (prices.length === 0) {
            pricesBody.innerHTML = '<tr><td colspan="4" class="text-muted text-center">No prices loaded</td></tr>';
            pricesUpdated.textContent = "";
            return;
        }

        pricesBody.innerHTML = prices.map(p => {
            const rawPrice = p[cc.priceKey];
            const hasPrice = rawPrice != null && isFinite(Number(rawPrice)) && Number(rawPrice) > 0;
            const rawChange = hasPrice ? p[cc.changeKey] : null;
            const hasChange = rawChange != null && isFinite(Number(rawChange));
            const cls = hasChange ? (Number(rawChange) >= 0 ? "price-pos" : "price-neg") : "text-muted";

            return '<tr>'
                + '<td><strong>' + escHtml(p.name) + '</strong></td>'
                + '<td class="text-end">' + (hasPrice ? fmtPrice(rawPrice, activeCurrency) : "\u2014") + '</td>'
                + '<td class="text-end ' + cls + '">' + (hasChange ? fmtChange(rawChange, activeCurrency) : "\u2014") + '</td>'
                + '<td class="text-end ' + cls + '">' + (hasPrice ? fmtPct(p.change_percent) : "\u2014") + '</td>'
                + '</tr>';
        }).join("");

        const latest = getLatestFetchedAt(prices);
        pricesUpdated.textContent = latest ? ("Last updated: " + fmtLocalTimestamp(latest)) : "";
    }

    function loadPrices() {
        fetch("/api/prices")
            .then(r => r.json())
            .then(data => {
                lastPriceData = data;
                renderPricesTable(data);
            })
            .catch(() => {});
    }

    document.getElementById("btn-refresh-prices").addEventListener("click", function () {
        const btn = this;
        btn.disabled = true;
        btn.innerHTML = '<i class="bi bi-arrow-clockwise spin"></i> Refreshing...';
        post("/api/prices/refresh")
            .then(r => {
                if (!r.ok) throw new Error();
                showToast("Prices refreshed", "success");
                loadPrices();
            })
            .catch(() => showToast("Price refresh failed", "danger"))
            .finally(() => {
                btn.disabled = false;
                btn.innerHTML = '<i class="bi bi-arrow-clockwise"></i> Refresh';
            });
    });

    // ======================================================================
    // Card 4 — Settings
    // ======================================================================
    const setTickerEnabled   = document.getElementById("set-ticker-enabled");
    const setCurrency        = document.getElementById("set-currency");
    const setUpdateInterval  = document.getElementById("set-update-interval");
    const setChartFrequency  = document.getElementById("set-chart-frequency");
    const setChartDuration   = document.getElementById("set-chart-duration");
    const setImageDuration   = document.getElementById("set-image-duration");
    const setMediaMuted      = document.getElementById("set-media-muted");
    const setDisplayMonitor  = document.getElementById("set-display-monitor");
    const setAutoStart       = document.getElementById("set-auto-start");
    const chartMetalsTable   = document.getElementById("chart-metals-table");

    setUpdateInterval.addEventListener("input", () => {
        document.getElementById("interval-val").textContent = setUpdateInterval.value;
    });
    setChartFrequency.addEventListener("input", () => {
        document.getElementById("freq-val").textContent = setChartFrequency.value;
    });
    setChartDuration.addEventListener("input", () => {
        document.getElementById("dur-val").textContent = setChartDuration.value;
    });
    setImageDuration.addEventListener("input", () => {
        document.getElementById("imgdur-val").textContent = setImageDuration.value;
    });

    chartMetalsTable.addEventListener("change", function (e) {
        if (e.target.classList.contains("chart-metal-toggle")) {
            var row = e.target.closest("tr");
            var cbs = row.querySelectorAll(".chart-period");
            cbs.forEach(function (cb) { cb.disabled = !e.target.checked; });
        }
    });

    function getChartMetalsConfig() {
        var result = {};
        chartMetalsTable.querySelectorAll("tbody tr").forEach(function (row) {
            var symbol = row.dataset.symbol;
            var toggle = row.querySelector(".chart-metal-toggle");
            if (!toggle || !toggle.checked) return;
            var periods = [];
            row.querySelectorAll(".chart-period:checked").forEach(function (cb) {
                periods.push(cb.dataset.period);
            });
            if (periods.length > 0) result[symbol] = periods;
        });
        return JSON.stringify(result);
    }

    function setChartMetalsConfig(obj) {
        chartMetalsTable.querySelectorAll("tbody tr").forEach(function (row) {
            var symbol = row.dataset.symbol;
            var toggle = row.querySelector(".chart-metal-toggle");
            var cbs = row.querySelectorAll(".chart-period");
            var periods = obj[symbol] || [];
            var isOn = periods.length > 0;
            toggle.checked = isOn;
            cbs.forEach(function (cb) {
                cb.checked = periods.indexOf(cb.dataset.period) !== -1;
                cb.disabled = !isOn;
            });
        });
    }

    // Monitor picker (XSS-safe DOM option creation; preserves disconnected saved index)
    var savedMonitorIndex = "1";

    function ensureMonitorSelection(targetVal) {
        var val = (targetVal !== undefined && targetVal !== null && targetVal !== "")
            ? String(targetVal) : "0";
        var exists = false;
        var opts = setDisplayMonitor.options || setDisplayMonitor.children || [];
        for (var i = 0; i < opts.length; i++) {
            if (String(opts[i].value) === val) {
                exists = true;
                break;
            }
        }
        if (!exists && /^\d+$/.test(val)) {
            var opt = document.createElement("option");
            opt.value = val;
            opt.textContent = "Monitor " + (parseInt(val, 10) + 1) + " (currently disconnected)";
            setDisplayMonitor.appendChild(opt);
        }
        setDisplayMonitor.value = val;
    }

    function loadMonitors() {
        fetch("/api/monitors")
            .then(r => r.json())
            .then(monitors => {
                setDisplayMonitor.innerHTML = "";
                if (setDisplayMonitor.children && Array.isArray(setDisplayMonitor.children)) {
                    setDisplayMonitor.children.length = 0;
                }
                if (!Array.isArray(monitors) || monitors.length === 0) {
                    const opt = document.createElement("option");
                    opt.value = "0";
                    opt.textContent = "Monitor detection unavailable";
                    setDisplayMonitor.appendChild(opt);
                    ensureMonitorSelection(savedMonitorIndex);
                    return;
                }
                monitors.forEach(m => {
                    const opt = document.createElement("option");
                    opt.value = String(m.index);
                    const primaryTag = m.is_primary ? " [Primary]" : "";
                    opt.textContent = "Monitor " + (m.index + 1) + " \u2014 "
                        + m.width + "x" + m.height + " (" + m.name + ")" + primaryTag;
                    setDisplayMonitor.appendChild(opt);
                });
                ensureMonitorSelection(savedMonitorIndex);
            })
            .catch(() => {
                setDisplayMonitor.innerHTML = "";
                if (setDisplayMonitor.children && Array.isArray(setDisplayMonitor.children)) {
                    setDisplayMonitor.children.length = 0;
                }
                const opt = document.createElement("option");
                opt.value = "0";
                opt.textContent = "Could not detect monitors";
                setDisplayMonitor.appendChild(opt);
                ensureMonitorSelection(savedMonitorIndex);
            });
    }

    document.getElementById("btn-identify-monitors").addEventListener("click", function () {
        var btn = this;
        btn.disabled = true;
        post("/api/monitors/identify")
            .then(r => {
                if (!r.ok) throw new Error();
                return r.json();
            })
            .then(data => {
                showToast("Identifying " + data.count + " monitor(s)...", "info");
            })
            .catch(() => showToast("Monitor identify failed", "danger"))
            .finally(() => {
                setTimeout(() => { btn.disabled = false; }, 3500);
            });
    });

    function loadSettings() {
        fetch("/api/settings")
            .then(r => r.json())
            .then(s => {
                setTickerEnabled.checked = s.ticker_enabled !== "false";

                if (s.ticker_mode === "marquee") {
                    document.getElementById("mode-marquee").checked = true;
                } else {
                    document.getElementById("mode-static").checked = true;
                }

                activeCurrency = CURR_MAP[s.currency] ? s.currency : "CAD";
                setCurrency.value = activeCurrency;
                if (pricesCurrencyLabel) {
                    pricesCurrencyLabel.textContent = activeCurrency;
                }
                if (lastPriceData) {
                    renderPricesTable(lastPriceData);
                }

                setUpdateInterval.value = s.update_interval || "1";
                document.getElementById("interval-val").textContent = setUpdateInterval.value;

                try {
                    var defaultMetals = '{"GC=F":["5d"],"SI=F":["5d"],"PL=F":["5d"],"PA=F":["5d"]}';
                    setChartMetalsConfig(JSON.parse(s.chart_metals || defaultMetals));
                } catch (e) {}

                setChartFrequency.value = s.chart_frequency || "3";
                document.getElementById("freq-val").textContent = setChartFrequency.value;

                setChartDuration.value = s.chart_duration || "15";
                document.getElementById("dur-val").textContent = setChartDuration.value;

                setImageDuration.value = s.image_duration || "10";
                document.getElementById("imgdur-val").textContent = setImageDuration.value;

                setMediaMuted.checked = s.media_muted !== "false";

                savedMonitorIndex = (s.display_monitor !== undefined && s.display_monitor !== null && s.display_monitor !== "")
                    ? String(s.display_monitor) : "1";
                ensureMonitorSelection(savedMonitorIndex);

                setAutoStart.checked = s.auto_launch_display !== "false";
            })
            .catch(() => showToast("Failed to load settings", "danger"));
    }

    document.getElementById("btn-save-settings").addEventListener("click", function () {
        const mode = document.querySelector('input[name="tickerMode"]:checked').value;
        const selectedMonitor = (setDisplayMonitor.value !== "" && setDisplayMonitor.value != null)
            ? setDisplayMonitor.value : savedMonitorIndex;
        const payload = {
            ticker_enabled:      setTickerEnabled.checked ? "true" : "false",
            ticker_mode:         mode,
            currency:            setCurrency.value,
            update_interval:     setUpdateInterval.value,
            chart_metals:        getChartMetalsConfig(),
            chart_frequency:     setChartFrequency.value,
            chart_duration:      setChartDuration.value,
            image_duration:      setImageDuration.value,
            media_muted:         setMediaMuted.checked ? "true" : "false",
            display_monitor:     selectedMonitor,
            auto_launch_display: setAutoStart.checked ? "true" : "false",
        };

        const btn = this;
        btn.disabled = true;
        post("/api/settings", payload)
            .then(r => {
                if (!r.ok) throw new Error();
                activeCurrency = CURR_MAP[payload.currency] ? payload.currency : "CAD";
                savedMonitorIndex = payload.display_monitor;
                if (lastPriceData) {
                    renderPricesTable(lastPriceData);
                } else if (pricesCurrencyLabel) {
                    pricesCurrencyLabel.textContent = activeCurrency;
                }
                showToast("Settings saved", "success");
                btn.innerHTML = '<i class="bi bi-check-lg me-1"></i>Saved!';
                setTimeout(() => {
                    btn.innerHTML = '<i class="bi bi-check-lg me-1"></i>Save Settings';
                    btn.disabled = false;
                }, 1500);
            })
            .catch(() => {
                showToast("Failed to save settings", "danger");
                btn.disabled = false;
            });
    });

    // Show / move native display window to the selected monitor immediately
    document.getElementById("btn-launch-display").addEventListener("click", function () {
        const btn = this;
        const monitorIdx = parseInt(setDisplayMonitor.value, 10);
        const body = isFinite(monitorIdx) ? { monitor: monitorIdx } : undefined;
        btn.disabled = true;
        post("/api/launch-display", body)
            .then(r => {
                if (!r.ok) throw new Error();
                return r.json().catch(() => ({}));
            })
            .then(data => {
                const monitor = (isFinite(monitorIdx) ? monitorIdx : 0) + 1;
                const at = (data && typeof data.x === "number")
                    ? " at " + data.x + "," + data.y : "";
                if (data && data.result === "headless") {
                    showToast("Headless mode \u2014 open /display in a browser on Monitor " + monitor, "info");
                } else if (data && data.result === "moved") {
                    showToast("Display moved to Monitor " + monitor + at, "success");
                } else {
                    showToast("Display shown on Monitor " + monitor + at, "success");
                }
                btn.innerHTML = '<i class="bi bi-check-lg me-1"></i>Done!';
                setTimeout(() => {
                    btn.innerHTML = '<i class="bi bi-display me-1"></i>Show / Move Display';
                    btn.disabled = false;
                }, 2000);
            })
            .catch(() => {
                showToast("Failed to show display", "danger");
                btn.disabled = false;
            });
    });

    // ======================================================================
    // Card 5 — System / Logs
    // ======================================================================
    const logBox = document.getElementById("log-box");

    function loadLogs() {
        fetch("/api/logs")
            .then(r => r.json())
            .then(lines => {
                logBox.textContent = (Array.isArray(lines) ? lines : []).slice(-10).join("\n") || "No log entries";
                logBox.scrollTop = logBox.scrollHeight;
            })
            .catch(() => {});
    }

    // Expose pure helpers for unit testing without changing runtime behavior.
    window.__adminHelpers = {
        escHtml: escHtml,
        parseUtcTimestamp: parseUtcTimestamp,
        fmtLocalTimestamp: fmtLocalTimestamp,
        fmtPrice: fmtPrice,
        fmtChange: fmtChange,
        fmtPct: fmtPct,
        getLatestFetchedAt: getLatestFetchedAt,
    };

    // ======================================================================
    // Init & polling
    // ======================================================================
    loadPlaylist();
    loadPrices();
    loadSettings();
    loadMonitors();
    loadLogs();
    pollStatus();

    setInterval(pollStatus, 5000);
    setInterval(loadPrices, 60000);
    setInterval(loadLogs, 30000);
})();
