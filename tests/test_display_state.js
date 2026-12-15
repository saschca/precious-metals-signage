// Regression tests for the display page's playback state machine and price ticker.
//
// display.js is a browser IIFE, so it runs here against a hand-rolled DOM stub
// with deterministic timers and a scripted fetch. No jsdom dependency.

"use strict";

const assert = require("assert");
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const SOURCE = fs.readFileSync(
    path.join(__dirname, "..", "static", "js", "display.js"), "utf8");

const ELEMENT_IDS = [
    "player", "image-player", "splash", "chart-overlay", "chart-title",
    "chart-canvas", "ticker", "ticker-content", "ticker-updated",
];

function makeElement(id) {
    const listeners = {};
    return {
        id,
        style: {},
        attributes: {},
        currentTime: 0,
        ended: false,
        muted: false,
        playCalls: 0,
        loadCalls: 0,
        pauseCalls: 0,
        textContent: "",
        innerHTML: "",
        clientWidth: 0,
        scrollWidth: 0,
        classList: { add() {}, remove() {}, toggle() {}, contains() { return false; } },
        play() { this.playCalls++; return Promise.resolve(); },
        load() { this.loadCalls++; },
        pause() { this.pauseCalls++; },
        setAttribute(k, v) { this.attributes[k] = v; },
        getAttribute(k) { return k === "src" ? (this.src || null) : (this.attributes[k] || null); },
        removeAttribute(k) { if (k === "src") delete this.src; delete this.attributes[k]; },
        addEventListener(ev, fn) { (listeners[ev] = listeners[ev] || []).push(fn); },
        dispatch(ev) { (listeners[ev] || []).forEach(fn => fn()); },
        querySelector() { return { textContent: "" }; },
        appendChild() {},
        getContext() { return {}; },
    };
}

function createHarness(options) {
    const elements = {};
    ELEMENT_IDS.forEach(id => { elements[id] = makeElement(id); });

    let nextTimerId = 1;
    const timeouts = new Map();
    const state = {
        status: options.initialStatus,
        playlist: options.playlist,
        settings: options.settings || {},
        prices: options.prices || { prices: [], failures: 0 },
        chartData: options.chartData || null,
        timers: [],
        reports: [],
        chartConfigs: [],
    };

    const pending = [];
    function respond(body) {
        return new Promise(resolve => {
            pending.push(() => resolve({ ok: true, json: () => Promise.resolve(body) }));
        });
    }

    const sandbox = {
        console: { log() {}, warn() {}, error() {} },
        setTimeout: (fn, ms) => {
            const id = nextTimerId++;
            timeouts.set(id, { fn, ms });
            return id;
        },
        clearTimeout: id => { timeouts.delete(id); },
        setInterval: (fn, ms) => { state.timers.push({ fn, ms }); return state.timers.length; },
        clearInterval: () => {},
        requestAnimationFrame: fn => fn(),
        AbortController: class { constructor() { this.signal = {}; } abort() {} },
        getComputedStyle: () => ({ fontSize: "28px" }),
        Chart: options.enableChart ? function (_ctx, cfg) {
            state.chartConfigs.push(cfg);
            return { destroy() {} };
        } : undefined,
        Date,
        Math,
        Number,
        JSON,
        encodeURIComponent,
        decodeURIComponent,
        isFinite,
        isNaN,
        document: {
            getElementById: id => elements[id] || null,
            addEventListener() {},
            removeEventListener() {},
        },
        addEventListener() {},
        fetch(url, init) {
            if (url.startsWith("/api/status")) return respond(state.status);
            if (url.startsWith("/api/playlist")) return respond(state.playlist);
            if (url.startsWith("/api/settings")) return respond(state.settings);
            if (url.startsWith("/api/prices")) return respond(state.prices);
            if (url.startsWith("/api/chart-data/")) return respond(state.chartData || { error: "none" });
            if (url.startsWith("/api/control/report")) {
                state.reports.push(JSON.parse(init.body));
                return respond({ ok: true });
            }
            return respond({});
        },
    };
    sandbox.window = sandbox;
    sandbox.globalThis = sandbox;

    vm.createContext(sandbox);
    vm.runInContext(SOURCE, sandbox);

    async function flush() {
        for (let i = 0; i < 40; i++) {
            const batch = pending.splice(0, pending.length);
            batch.forEach(fn => fn());
            await Promise.resolve();
            await Promise.resolve();
            await Promise.resolve();
            if (batch.length === 0 && pending.length === 0) break;
        }
    }

    function pollStatusAgain() {
        const timer = state.timers.find(t => t.ms === 3000);
        assert.ok(timer, "expected a 3s status poll interval to be registered");
        timer.fn();
    }

    function fetchPlaylistAgain() {
        const timer = state.timers.find(t => t.ms === 30000);
        assert.ok(timer, "expected a 30s playlist poll interval to be registered");
        timer.fn();
    }

    function tickWatchdogs() {
        state.timers.filter(t => t.ms === 5000).forEach(t => t.fn());
    }

    return { elements, state, timeouts, sandbox, flush, pollStatusAgain, fetchPlaylistAgain, tickWatchdogs };
}

const PLAYLIST = [
    { filename: "a.mp4", enabled: 1, exists: true, type: "video" },
    { filename: "b.mp4", enabled: 1, exists: true, type: "video" },
];

async function testPlayAfterStopIsHonoured() {
    const h = createHarness({
        initialStatus: { state: "stopped", skip_counter: 0 },
        playlist: PLAYLIST,
    });
    await h.flush();

    assert.strictEqual(h.elements.player.playCalls, 0);

    h.state.status = { state: "playing", skip_counter: 0 };
    h.pollStatusAgain();
    await h.flush();

    assert.ok(h.elements.player.playCalls > 0);
    assert.strictEqual(h.elements.splash.style.display, "none");
}

async function testDisplayOpenedWhileAlreadyPlaying() {
    const h = createHarness({
        initialStatus: { state: "playing", skip_counter: 0 },
        playlist: PLAYLIST,
    });
    await h.flush();

    assert.ok(h.elements.player.playCalls > 0);
}

async function testResumeFromPause() {
    const h = createHarness({
        initialStatus: { state: "playing", skip_counter: 0 },
        playlist: PLAYLIST,
    });
    await h.flush();

    h.state.status = { state: "paused", skip_counter: 0 };
    h.pollStatusAgain();
    await h.flush();
    const afterPause = h.elements.player.playCalls;

    h.state.status = { state: "playing", skip_counter: 0 };
    h.pollStatusAgain();
    await h.flush();

    assert.ok(h.elements.player.playCalls > afterPause);
}

async function testStoppedStaysStopped() {
    const h = createHarness({
        initialStatus: { state: "playing", skip_counter: 0 },
        playlist: PLAYLIST,
    });
    await h.flush();

    h.state.status = { state: "stopped", skip_counter: 0 };
    h.pollStatusAgain();
    await h.flush();

    assert.ok(h.elements.player.pauseCalls > 0);
    assert.strictEqual(h.elements.splash.style.display, "flex");
}

async function testWatchdogRescuesSplashWhilePlaying() {
    const h = createHarness({
        initialStatus: { state: "stopped", skip_counter: 0 },
        playlist: PLAYLIST,
    });
    await h.flush();
    assert.strictEqual(h.elements.splash.style.display, "flex");

    h.state.status = { state: "playing", skip_counter: 0 };
    h.tickWatchdogs();
    await h.flush();
    assert.strictEqual(h.elements.player.playCalls, 0);

    h.pollStatusAgain();
    await h.flush();
    h.elements.splash.style.display = "flex";
    const before = h.elements.player.playCalls;

    h.tickWatchdogs();
    await h.flush();

    assert.ok(h.elements.player.playCalls > before);
}

async function testWatchdogLeavesAStoppedDisplayAlone() {
    const h = createHarness({
        initialStatus: { state: "stopped", skip_counter: 0 },
        playlist: PLAYLIST,
    });
    await h.flush();

    h.tickWatchdogs();
    h.tickWatchdogs();
    await h.flush();

    assert.strictEqual(h.elements.player.playCalls, 0);
}

async function testOfflineCachedTickerStillRendersPricesWithWarning() {
    const h = createHarness({
        initialStatus: { state: "stopped", skip_counter: 0 },
        playlist: [],
        prices: {
            failures: 5,
            prices: [
                { metal: "GC=F", name: "Gold", price_cad: 3650.5, change_dollar: 25.0, change_percent: 0.69, fetched_at: "2026-12-15 06:00:00" },
                { metal: "SI=F", name: "Silver", price_cad: 42.1, change_dollar: -0.5, change_percent: -1.17, fetched_at: "2026-12-15T06:05:00Z" },
            ],
        },
    });
    await h.flush();

    assert.ok(h.elements["ticker-content"].innerHTML.includes("Gold"),
        "cached prices must render even when failures >= 3");
    assert.ok(h.elements["ticker-content"].innerHTML.includes("3,650.50"));
    assert.ok(h.elements["ticker-updated"].textContent.startsWith("\u26A0 Last updated:"),
        "stale warning prefix must be shown");
    assert.ok(!h.elements["ticker-updated"].textContent.includes("Invalid"),
        "Safari-safe timestamp must not render Invalid Date");
}

async function testSafariTimestampAndEurNullAndXssEscaping() {
    const h = createHarness({
        initialStatus: { state: "stopped", skip_counter: 0 },
        playlist: [],
        settings: { currency: "EUR" },
        prices: {
            failures: 0,
            prices: [
                { metal: "GC=F", name: "<img src=x onerror=alert(1)>", price_cad: 3600, price_eur: null, change_eur: null, change_percent: 0.5, fetched_at: "2026-12-15 06:00:00" },
            ],
        },
    });
    await h.flush();

    const helpers = h.sandbox.__tickerHelpers;
    assert.ok(helpers.parseUtcTimestamp("2026-12-15 06:00:00") instanceof Date);
    assert.ok(helpers.parseUtcTimestamp("2026-12-15T06:00:00Z") instanceof Date);
    assert.strictEqual(helpers.parseUtcTimestamp("garbage"), null);
    assert.strictEqual(helpers.fmtTime("garbage"), "--:--");

    // Mixed timestamps: latest is T06:05:00Z even though '2026-12-15 07:00:00' is later in time
    const latest = helpers.getLatestFetchedAt([
        { fetched_at: "2026-12-15T06:05:00Z" },
        { fetched_at: "2026-12-15 07:00:00" },
    ]);
    assert.strictEqual(latest, "2026-12-15 07:00:00");

    const html = h.elements["ticker-content"].innerHTML;
    assert.ok(!html.includes("<img"), "metal name must be HTML-escaped");
    assert.ok(html.includes("\u2014"), "null EUR price must render em-dash, not 0.00");
    assert.ok(!html.includes("0.00"), "null EUR price must never render 0.00");
}

async function testEmptyingPlaylistTearsDownActiveImageSlide() {
    const h = createHarness({
        initialStatus: { state: "playing", skip_counter: 0 },
        playlist: [{ filename: "slide.jpg", enabled: 1, exists: true, type: "image" }],
    });
    await h.flush();

    assert.strictEqual(h.elements["image-player"].style.display, "block");
    assert.strictEqual(h.timeouts.size, 1, "image timer should be active");

    h.state.playlist = [];
    h.fetchPlaylistAgain();
    await h.flush();

    assert.strictEqual(h.elements["image-player"].style.display, "none");
    assert.strictEqual(h.timeouts.size, 0, "image timer must be cleared when playlist is emptied");
    assert.strictEqual(h.elements.splash.style.display, "flex");
    assert.strictEqual(h.state.reports[h.state.reports.length - 1].current_video, null);
}

async function testInitialSkipCounterSyncedAndResetHandled() {
    const h = createHarness({
        initialStatus: { state: "playing", skip_counter: 5 },
        playlist: PLAYLIST,
    });
    await h.flush();

    // Must start on item 0 ("a.mp4"), NOT spuriously skip to item 1 ("b.mp4")
    assert.strictEqual(h.elements.player.src, "/videos/a.mp4");

    // Server restarts and skip_counter resets to 0 -> must NOT skip
    h.state.status = { state: "playing", skip_counter: 0 };
    h.pollStatusAgain();
    await h.flush();
    assert.strictEqual(h.elements.player.src, "/videos/a.mp4");

    // Next real skip (0 -> 1) MUST advance to "b.mp4"
    h.state.status = { state: "playing", skip_counter: 1 };
    h.pollStatusAgain();
    await h.flush();
    assert.strictEqual(h.elements.player.src, "/videos/b.mp4");
}

async function testChartFallsBackToCadWhenEurUnavailable() {
    const h = createHarness({
        initialStatus: { state: "playing", skip_counter: 0 },
        playlist: PLAYLIST,
        enableChart: true,
        settings: {
            currency: "EUR",
            chart_frequency: "1",
            chart_metals: '{"GC=F":["5d"]}',
        },
        chartData: {
            symbol: "GC=F",
            name: "Gold",
            period: "5d",
            period_label: "1 Week",
            labels: ["Dec 14", "Dec 15"],
            prices_usd: [2600, 2650],
            prices_cad: [3500, 3600],
            prices_eur: null,
        },
    });
    await h.flush();

    // Video ends -> chart slide triggers (frequency = 1)
    h.elements.player.dispatch("ended");
    await h.flush();

    assert.strictEqual(h.state.chartConfigs.length, 1);
    assert.deepStrictEqual(h.state.chartConfigs[0].data.datasets[0].data, [3500, 3600]);
    assert.ok(h.elements["chart-title"].textContent.includes("(CAD)"),
        "chart title must reflect fallback currency CAD when EUR is null");
}

async function main() {
    const tests = [
        ["play after stop is honoured", testPlayAfterStopIsHonoured],
        ["display opened while already playing", testDisplayOpenedWhileAlreadyPlaying],
        ["resume from pause", testResumeFromPause],
        ["stop returns to splash", testStoppedStaysStopped],
        ["watchdog rescues splash while playing", testWatchdogRescuesSplashWhilePlaying],
        ["watchdog leaves a stopped display alone", testWatchdogLeavesAStoppedDisplayAlone],
        ["offline cached ticker renders with warning", testOfflineCachedTickerStillRendersPricesWithWarning],
        ["safari timestamp, EUR null, and XSS escaping", testSafariTimestampAndEurNullAndXssEscaping],
        ["emptying playlist tears down active image slide", testEmptyingPlaylistTearsDownActiveImageSlide],
        ["initial skip counter synced and server reset handled", testInitialSkipCounterSyncedAndResetHandled],
        ["chart falls back to CAD when EUR is null", testChartFallsBackToCadWhenEurUnavailable],
    ];

    let failed = 0;
    for (const [name, fn] of tests) {
        try {
            await fn();
            console.log("ok - " + name);
        } catch (err) {
            failed++;
            console.error("FAIL - " + name);
            console.error("  " + (err && err.message ? err.message : err));
        }
    }

    console.log("\n" + (tests.length - failed) + "/" + tests.length + " passed");
    if (failed > 0) process.exit(1);
}

main();
