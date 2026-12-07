const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const frontend = path.join(__dirname, '../goldrain-dev');
const dashboardHtml = fs.readFileSync(path.join(frontend, 'dashboard.html'), 'utf8');
const NOW = Date.parse('2026-12-06T12:00:00Z');
const SUB = '00000000-0000-4000-8000-000000000001';
const EMAIL = 'synthetic-investor@example.test';

// These values are synthetic: purchase full cost = 96.55 clean + 4.389 AI.
// On Dec 6: interest 891, price P&L -550, total 341, account value 101280.
function syntheticPortfolio() {
    return {
        userId: SUB, watchlist: [], settings: { currency: 'USD' },
        holdings: { BOND: {
            isin: 'XS3099012406', nominalPrincipal: 100000,
            actualTradeAmount: 100939, avgCost: 96.55, purchaseDate: '2026-11-09',
            incomeAccounting: {
                version: 1, distributionPolicy: 'retain_until_exit',
                purchaseAccruedInterestPer100: 4.389,
                openingInterestSource: 'contractual_30_360',
                paymentsConfirmedThrough: '2026-12-06',
                confirmationSource: 'operator_confirmed_schedule', couponPayments: []
            }
        } }
    };
}

function startupPage({ authenticated = true, portfolioFailure = false, html = dashboardHtml } = {}) {
    const elements = new Map();
    const listeners = new Map();
    const intervals = new Map();
    const charts = [];
    const calls = { initialize: 0, credentials: [], objects: [], network: 0 };
    let timerId = 0;
    function createNode(tag) {
        const classes = new Set();
        return {
            tagName: tag.toUpperCase(), textContent: '', innerHTML: '', style: {}, children: [],
            value: '', disabled: false, scrollHeight: 0,
            appendChild(child) { this.children.push(child); },
            addEventListener() {}, focus() {},
            getContext(type) { assert.equal(type, '2d'); return { canvas: this }; },
            classList: {
                contains: name => classes.has(name),
                toggle(name) { if (classes.has(name)) classes.delete(name); else classes.add(name); }
            }
        };
    }
    // Seed real IDs and inline visibility from the HTML, rather than manufacturing
    // missing elements when production code asks for them.
    const documentHtml = html.replace(/<script\b[^>]*>[\s\S]*?<\/script>/gi, '');
    for (const match of documentHtml.matchAll(/<([a-z][\w:-]*)\b([^<>]*\bid="([^"]+)"[^<>]*)>([^<]*)/gi)) {
        const node = createNode(match[1]);
        node.textContent = match[4].trim();
        const display = match[2].match(/\bstyle="[^"]*\bdisplay\s*:\s*([^;"\s]+)/i);
        if (display) node.style.display = display[1];
        elements.set(match[3], node);
    }
    const document = {
        readyState: 'loading', getElementById: id => elements.get(id) || null,
        createElement: createNode,
        addEventListener(type, listener) {
            if (!listeners.has(type)) listeners.set(type, []);
            listeners.get(type).push(listener);
        }
    };
    class FixedDate extends Date {
        constructor(...args) { super(...(args.length ? args : [NOW])); }
        static now() { return NOW; }
    }
    class SyntheticAWSServices {
        async initialize() { calls.initialize++; }
        async isAuthenticated() { return authenticated; }
        async getAuthenticatedUser() { return { sub: SUB, email: EMAIL }; }
        async getUserSession() {
            return { getIdToken: () => ({ getJwtToken: () => 'synthetic-token-never-sent' }) };
        }
        async updateCredentials(token) { calls.credentials.push(token); }
        getUserPortfolioKey(sub) { return `portfolios/${sub}/portfolio.json`; }
        getUserTransactionsKey(sub) { return `portfolios/${sub}/transactions.json`; }
        async getObject(key) {
            calls.objects.push(key);
            if (key === `portfolios/${SUB}/portfolio.json`) {
                if (portfolioFailure) throw new Error('Synthetic portfolio unavailable');
                return syntheticPortfolio();
            }
            if (key === `portfolios/${SUB}/transactions.json`) return [];
            assert.equal(key, 'bond_values_062628.json', 'startup must select the held bond feed');
            return ['2026-12-05T06:00:00Z', '2026-12-06T06:00:00Z'].map(timestamp => ({
                isin: 'XS3099012406', timestamp, '价格_中间价': '96',
                '到期收益率(YTM)_中间价': '12', '应付利息': '99'
            }));
        }
    }
    class FakeChart {
        constructor(ctx, config) {
            this.canvas = ctx.canvas;
            this.data = config.data;
            this.updates = 0;
            charts.push(this);
        }
        update() { this.updates++; }
    }
    const location = { href: 'dashboard.html' };
    const context = vm.createContext({
        document, window: { location }, Date: FixedDate, Intl, URL,
        AWSServices: SyntheticAWSServices, Chart: FakeChart,
        console: { log() {}, warn() {}, error() {} },
        alert(message) { throw new Error(`Unexpected startup alert: ${message}`); },
        fetch() { calls.network++; throw new Error('Network is forbidden in the startup test'); },
        setInterval(callback, delay) { const id = ++timerId; intervals.set(id, { callback, delay }); return id; },
        clearInterval(id) { intervals.delete(id); },
        setTimeout() { return ++timerId; }, clearTimeout() {}
    });
    // Follow the page's real script order. AWS is replaced at its boundary;
    // PortfolioManager, BondReturns, PriceDataService and PriceUpdater are real.
    for (const script of html.matchAll(/<script\b([^>]*)>([\s\S]*?)<\/script>/gi)) {
        const src = script[1].match(/\bsrc="([^"]+)"/i)?.[1];
        if (src === 'aws-config.js') {
            vm.runInContext('const awsServices = new AWSServices();', context);
        } else if (src === 'portfolio.js' || src === 'price-service.js') {
            vm.runInContext(fs.readFileSync(path.join(frontend, src), 'utf8'), context, { filename: src });
        } else if (!src) {
            vm.runInContext(script[2], context, { filename: 'dashboard-inline.js' });
        }
    }
    return {
        element: id => elements.get(id) || null, calls, charts, intervals, location, listeners,
        async dispatchDOMContentLoaded() {
            document.readyState = 'interactive';
            for (const callback of listeners.get('DOMContentLoaded') || []) {
                await callback.call(document, { type: 'DOMContentLoaded', target: document });
            }
            document.readyState = 'complete';
        }
    };
}

function assertStartupComplete(page) {
    assert.equal(page.element('loadingMessage').style.display, 'none', 'startup must dismiss loading');
    assert.equal(page.element('mainContent').style.display, 'block', 'startup must reveal the dashboard');
    assert.equal(page.element('userEmail').textContent, EMAIL);
}

test('DOMContentLoaded automatically loads four top cards and the cumulative attribution rows', async () => {
    const page = startupPage();
    assert.equal(page.calls.initialize, 0, 'startup waits for the DOM event');
    assert.equal(page.listeners.get('DOMContentLoaded')?.length, 1, 'register exactly one startup callback');
    await page.dispatchDOMContentLoaded();
    assertStartupComplete(page);
    assert.equal(page.calls.initialize, 1);
    assert.deepEqual(page.calls.credentials, ['synthetic-token-never-sent']);
    assert.deepEqual(page.calls.objects.slice(0, 2), [
        `portfolios/${SUB}/portfolio.json`, `portfolios/${SUB}/transactions.json`
    ]);
    for (const [id, expected] of Object.entries({
        navValue: '$101,280.00', totalReturn: '+$341.00',
        bondPriceDisplay: '96.000', yieldToMaturity: '12.000%'
    })) assert.equal(page.element(id).textContent, expected, id);
    for (const id of ['cumulativeInterest', 'priceGainLoss', 'retainedCouponCash', 'incomeDetails',
        'incomeAsOf', 'incomeMarketAsOf', 'costAdjustmentNote', 'incomeStatusMessage']) {
        assert.equal(page.element(id), null, `${id} must not be manufactured by the DOM stub`);
    }
    const attribution = page.element('bondDataTable').innerHTML;
    assert.match(attribution, /累计收益归因/);
    const rows = Object.fromEntries([...attribution.matchAll(
        /<div\b[^>]*class="income-attribution-row"[^>]*>([\s\S]*?)<\/div>/g
    )].map(match => [...match[1].matchAll(/<span\b[^>]*>([\s\S]*?)<\/span>/g)].map(span => span[1].trim())));
    assert.deepEqual(rows, { '累计利息': '+$891.00', '价格浮动盈亏': '-$550.00', '累计收益': '+$341.00' });
    assert.doesNotMatch(attribution, /income-note|平台留存票息|收益计算截至|行情时间|尚未分配|到期统一结算|资料待补充|从您的建仓日起/);
    assert.equal(page.charts.length, 1);
    assert.deepEqual(Array.from(page.charts[0].data.datasets[0].data), [96, 96]);
    assert.ok(page.charts[0].updates > 0, 'startup populates the chart');
    assert.equal(page.intervals.size, 1, 'startup enables the real price updater');
    assert.equal([...page.intervals.values()][0].delay, 300000);
    assert.equal(page.calls.network, 0);
});

test('an initialization failure reached from DOMContentLoaded replaces loading with the error state', async () => {
    const page = startupPage({ portfolioFailure: true });
    await page.dispatchDOMContentLoaded();
    assert.equal(page.element('loadingMessage').style.display, 'none');
    assert.equal(page.element('mainContent').style.display, 'none');
    assert.equal(page.element('portfolioError').style.display, 'block');
    assert.match(page.element('portfolioErrorMessage').textContent, /重新加载页面/);
    assert.equal(page.charts.length, 0);
    assert.equal(page.intervals.size, 0);
    assert.equal(page.calls.network, 0);
});

test('DOMContentLoaded redirects an unauthenticated visitor before reading holdings', async () => {
    const page = startupPage({ authenticated: false });
    await page.dispatchDOMContentLoaded();
    assert.equal(page.location.href, 'login.html');
    assert.equal(page.calls.initialize, 1);
    assert.deepEqual(page.calls.credentials, []);
    assert.deepEqual(page.calls.objects, []);
    assert.equal(page.element('mainContent').style.display, 'none');
    assert.equal(page.intervals.size, 0);
    assert.equal(page.calls.network, 0);
});

test('the startup oracle catches the original missing-DOMContentLoaded regression', async () => {
    const missingEntry = dashboardHtml.replace(
        /document\.addEventListener\(\s*(['"])DOMContentLoaded\1\s*,\s*initializeApp\s*\)\s*;/g, ''
    );
    assert.notEqual(missingEntry, dashboardHtml, 'the negative control removes the actual startup registration');
    const page = startupPage({ html: missingEntry });
    await page.dispatchDOMContentLoaded();
    assert.equal(page.calls.initialize, 0);
    assert.throws(() => assertStartupComplete(page), /startup must dismiss loading/);
});
