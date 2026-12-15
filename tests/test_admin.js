// Unit tests for admin.js currency/negative-price/UTC formatting and XSS safety.

"use strict";

const assert = require("assert");
const fs = require("fs");
const path = require("path");
const vm = require("vm");

const SOURCE = fs.readFileSync(
    path.join(__dirname, "..", "static", "js", "admin.js"), "utf8");

function makeElement(id) {
    const listeners = {};
    const el = {
        id,
        _value: "",
        checked: false,
        disabled: false,
        textContent: "",
        innerHTML: "",
        className: "",
        children: [],
        dataset: {},
        classList: {
            classes: new Set(),
            add(c) { this.classes.add(c); },
            remove(c) { this.classes.delete(c); },
            contains(c) { return this.classes.has(c); },
        },
        addEventListener(ev, fn) { (listeners[ev] = listeners[ev] || []).push(fn); },
        dispatch(ev) { (listeners[ev] || []).forEach(fn => fn.call(this, { target: this })); },
        appendChild(child) { this.children.push(child); },
        insertAdjacentHTML(_pos, html) { this.innerHTML += html; },
        querySelectorAll() { return []; },
        querySelector() { return null; },
        remove() {},
    };
    // Simulate real browser <select> behavior: setting .value to an option that
    // does not exist resets .value to "".
    Object.defineProperty(el, "value", {
        get() { return this._value; },
        set(v) {
            if (id === "set-display-monitor") {
                const match = this.children.some(c => String(c.value) === String(v));
                this._value = match ? String(v) : "";
            } else {
                this._value = String(v);
            }
        },
    });
    return el;
}

function createAdminHarness(options) {
    const ids = [
        "toast-container", "now-playing-label", "now-playing-state",
        "btn-play", "btn-pause", "btn-skip", "btn-stop",
        "sys-version", "sys-uptime", "nav-version",
        "playlist-list", "playlist-count", "video-select",
        "btn-add-video", "btn-add-all-videos",
        "prices-updated", "price-warn-badge", "prices-currency-label", "btn-refresh-prices",
        "set-ticker-enabled", "set-currency", "set-update-interval",
        "set-chart-frequency", "set-chart-duration", "set-image-duration",
        "set-media-muted", "set-display-monitor", "set-auto-start",
        "chart-metals-table", "mode-static", "mode-marquee",
        "interval-val", "freq-val", "dur-val", "imgdur-val",
        "btn-identify-monitors", "btn-save-settings", "btn-launch-display", "log-box",
    ];
    const elements = {};
    ids.forEach(id => { elements[id] = makeElement(id); });
    elements["mode-static"].value = "static";
    const pricesBody = makeElement("prices-tbody");
    const posts = [];

    const pending = [];
    function respond(body) {
        return new Promise(resolve => {
            pending.push(() => resolve({ ok: true, status: 200, json: () => Promise.resolve(body) }));
        });
    }

    const sandbox = {
        console: { log() {}, warn() {}, error() {} },
        setTimeout: () => 0,
        clearTimeout: () => {},
        setInterval: () => 0,
        clearInterval: () => {},
        Date,
        Math,
        Number,
        JSON,
        Set,
        Array,
        Object,
        RegExp,
        isFinite,
        isNaN,
        parseInt,
        document: {
            getElementById: id => elements[id] || null,
            querySelector: sel => sel === "#prices-table tbody" ? pricesBody : elements["mode-static"],
            createElement: tag => makeElement(tag),
        },
        fetch(url, init) {
            if (init && init.method === "POST") {
                posts.push({ url, body: init.body ? JSON.parse(init.body) : null });
                return respond({ status: "ok" });
            }
            if (url.startsWith("/api/prices")) return respond(options.prices || { prices: [], failures: 0 });
            if (url.startsWith("/api/settings")) return respond(options.settings || { currency: "CAD" });
            if (url.startsWith("/api/monitors")) return respond(options.monitors || []);
            if (url.startsWith("/api/playlist")) return respond(options.playlist || []);
            if (url.startsWith("/api/videos")) return respond([]);
            if (url.startsWith("/api/logs")) return respond([]);
            if (url.startsWith("/api/status")) return respond({ state: "playing", uptime: 12, version: "2.0.0" });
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

    return { elements, pricesBody, posts, sandbox, flush };
}

async function testNegativePriceAndCurrencyFormatting() {
    const h = createAdminHarness({
        settings: { currency: "EUR" },
        prices: {
            failures: 0,
            prices: [
                {
                    metal: "GC=F",
                    name: "Gold",
                    price_cad: 3600.0,
                    price_usd: 2600.0,
                    price_eur: 2400.5,
                    change_dollar: -20.0,
                    change_usd: -15.0,
                    change_eur: -12.5,
                    change_percent: -0.52,
                    fetched_at: "2026-12-15 06:00:00",
                },
                {
                    metal: "SI=F",
                    name: "Silver",
                    price_cad: 42.0,
                    price_usd: 30.0,
                    price_eur: null,
                    change_eur: null,
                    change_percent: 1.2,
                    fetched_at: "2026-12-15T06:05:00Z",
                },
            ],
        },
    });
    await h.flush();

    const helpers = h.sandbox.__adminHelpers;
    assert.strictEqual(helpers.fmtChange(-12.5, "CAD"), "-$12.50");
    assert.strictEqual(helpers.fmtChange(-12.5, "EUR"), "-\u20AC12.50");
    assert.strictEqual(helpers.fmtChange(5.25, "USD"), "+$5.25");
    assert.strictEqual(helpers.fmtPrice(null, "EUR"), "\u2014");
    assert.strictEqual(helpers.fmtPct(-0.52), "-0.52%");

    assert.strictEqual(h.elements["prices-currency-label"].textContent, "EUR");
    assert.ok(h.pricesBody.innerHTML.includes("-\u20AC12.50"), "negative EUR change must be -€12.50");
    assert.ok(!h.pricesBody.innerHTML.includes("\u20AC-12.50"), "must never format as €-12.50");
    assert.ok(h.pricesBody.innerHTML.includes("\u2014"), "null EUR price must show em-dash");

    const updated = h.elements["prices-updated"].textContent;
    assert.ok(updated.startsWith("Last updated: "));
    assert.ok(!updated.includes("Invalid"));
    assert.notStrictEqual(updated, "Last updated: 2026-12-15T06:05:00Z");
}

async function testXssEscapingAcrossMonitorsPlaylistAndPrices() {
    const payload = '<img src=x onerror="alert(1)">';
    const h = createAdminHarness({
        settings: { currency: "CAD", display_monitor: "0" },
        monitors: [
            { index: 0, name: payload, width: 1920, height: 1080, is_primary: true },
        ],
        playlist: [
            { id: 1, filename: payload + ".mp4", type: "video", enabled: 1 },
        ],
        prices: {
            failures: 0,
            prices: [
                { metal: "GC=F", name: payload, price_cad: 3500, change_dollar: 10, change_percent: 0.3, fetched_at: "2026-12-15T06:00:00Z" },
            ],
        },
    });
    await h.flush();

    assert.strictEqual(h.elements["set-display-monitor"].children.length, 1);
    assert.ok(h.elements["set-display-monitor"].children[0].textContent.includes("[Primary]"));
    assert.strictEqual(h.elements["set-display-monitor"].innerHTML, "");

    assert.ok(!h.elements["playlist-list"].innerHTML.includes("<img"));
    assert.ok(h.elements["playlist-list"].innerHTML.includes("&lt;img"));
    assert.ok(!h.pricesBody.innerHTML.includes("<img"));
    assert.ok(h.pricesBody.innerHTML.includes("&lt;img"));
}

async function testSaveSettingsPreservesDisconnectedSavedMonitorOnSingleMonitorSetup() {
    const h = createAdminHarness({
        settings: { currency: "USD", display_monitor: "1" },
        monitors: [
            { index: 0, name: "Counter Screen", width: 1920, height: 1080, is_primary: true },
        ],
    });
    await h.flush();

    const sel = h.elements["set-display-monitor"];
    assert.strictEqual(sel.value, "1", "saved monitor index 1 must stay selected via preserved disconnected option");
    assert.ok(sel.children.some(opt => opt.value === "1" && opt.textContent.includes("disconnected")));

    h.elements["btn-save-settings"].dispatch("click");
    await h.flush();

    const savePost = h.posts.find(p => p.url === "/api/settings");
    assert.ok(savePost, "Save Settings must POST to /api/settings");
    assert.strictEqual(savePost.body.display_monitor, "1",
        "Save Settings must submit valid integer monitor index, never empty string");
}

async function main() {
    const tests = [
        ["negative price, currency header, and local UTC formatting", testNegativePriceAndCurrencyFormatting],
        ["XSS escaping across monitors, playlist, and prices", testXssEscapingAcrossMonitorsPlaylistAndPrices],
        ["save settings preserves disconnected monitor on single-monitor setup", testSaveSettingsPreservesDisconnectedSavedMonitorOnSingleMonitorSetup],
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
