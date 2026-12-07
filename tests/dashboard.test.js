const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const PortfolioManager = require('../goldrain-dev/portfolio.js');
const { PriceUpdater, PriceDataService } = require('../goldrain-dev/price-service.js');

const root = path.join(__dirname, '..');
const html = fs.readFileSync(path.join(root, 'goldrain-dev/dashboard.html'), 'utf8');
const staticHtml = html.replace(/<script\b[^>]*>[\s\S]*?<\/script>/gi, '');
const scripts = [...html.matchAll(/<script>([\s\S]*?)<\/script>/g)].map(match => match[1]);
const removedIncomeIds = ['cumulativeInterest', 'priceGainLoss', 'retainedCouponCash', 'incomeDetails',
    'incomeAsOf', 'incomeMarketAsOf', 'costAdjustmentNote', 'incomeStatusMessage'];
const removedIncomeNotes = /平台留存票息|收益计算截至|行情时间|尚未分配|到期统一结算|资料待补充|票息尚待核对到账|从您的建仓日起|已剔除建仓/;
const { portfolios } = JSON.parse(fs.readFileSync(path.join(__dirname, 'fixtures/investor-portfolios.json'), 'utf8'));

test('a redeemed position displays retained cash instead of a new bond valuation', () => {
    const scenario = JSON.parse(fs.readFileSync(path.join(__dirname, 'fixtures/bond-return-cases.json'))).cases
        .find(item => item.name.endsWith('on 2027-06-26'));
    const sub = '00000000-0000-4000-8000-000000000001';
    const investor = { sub, data: { userId: sub, holdings: { BOND: scenario.holding } } };
    const { context, element } = dashboard(investor);
    context.updatePortfolioSummary({ isin: 'XS3099012406', midPrice: 90, timestamp: '2027-06-26T00:00:00Z' }, scenario.asOf);
    assert.equal(element('navValue').textContent, '$114,850.00');
    assert.equal(element('incomeStatusMessage'), null);
});
const AS_OF = '2026-12-06';
// Keep quote generation, contractual income and the real rolling-history filter
// on the same synthetic date, regardless of when a fresh clone runs its tests.
const SystemDate = Date;
const syntheticNow = SystemDate.parse(AS_OF + 'T12:00:00Z');
global.Date = class extends SystemDate {
    constructor(...args) { super(...(args.length ? args : [syntheticNow])); }
    static now() { return syntheticNow; }
};
test.after(() => { global.Date = SystemDate; });

function dashboard(investor = portfolios[0]) {
    const elements = new Map();
    const createNode = tag => ({
        tag, textContent: '', innerHTML: '', style: {}, className: '', children: [],
        appendChild(child) { this.children.push(child); },
        value: '', disabled: false, classList: { contains: () => true },
        addEventListener() {}, focus() {}
    });
    for (const match of staticHtml.matchAll(/<([a-z][\w:-]*)\b([^<>]*\bid="([^"]+)"[^<>]*)>([^<]*)/gi)) {
        const node = createNode(match[1]);
        node.textContent = match[4].trim();
        const display = match[2].match(/\bstyle="[^"]*\bdisplay\s*:\s*([^;"\s]+)/i);
        if (display) node.style.display = display[1];
        elements.set(match[3], node);
    }
    const element = id => elements.get(id) || null;
    const manager = new PortfolioManager({});
    manager.userId = investor.sub;
    manager.portfolio = investor.data;
    const summarize = manager.getPortfolioSummary.bind(manager);
    manager.getPortfolioSummary = (price, accrued, asOf = AS_OF, timestamp) => summarize(price, accrued, asOf, timestamp);
    const messages = [];
    const context = vm.createContext({
        manager, PriceDataService, Intl, Date, URL, AbortSignal, setTimeout() {}, console: { log() {}, warn() {}, error() {} },
        document: { getElementById: element, createElement: createNode, addEventListener() {} },
        awsServices: { getUserSession: async () => ({
            getIdToken: () => ({ payload: { sub: investor.sub }, getJwtToken: () => 'session-id-token' })
        }) }
    });
    for (const script of scripts) vm.runInContext(script, context);
    vm.runInContext('portfolioManager = manager', context);
    context.appendMessage = (role, message, sources, webSearch) => messages.push({ role, message, sources, webSearch });
    context.appendTypingIndicator = context.removeTypingIndicator = () => {};
    return { context, element, manager, messages, createNode };
}

test('dashboard renders each investor actual cost, face value, and personal NAV', () => {
    for (const investor of portfolios) {
        const { context, element } = dashboard(investor);
        context.updatePortfolioSummary({
            isin: PriceDataService.resolveBondInstrument(investor.data.holdings.BOND).isin,
            midPrice: 100, midYTM: 8, accruedInterest: '2'
        });
        const holding = investor.data.holdings.BOND;
        assert.equal(element('investmentCost').textContent, context.formatCurrency(holding.actualTradeAmount));
        assert.equal(element('nominalPrincipal').textContent, context.formatCurrency(holding.nominalPrincipal));
        const is2028 = holding.isin === 'XS3099012406';
        const interest = holding.nominalPrincipal * (is2028 ? 0.0528 : 11.8 * 87 / 360 / 100);
        const retained = is2028 ? 0 : Math.round(holding.nominalPrincipal * 0.059 * 100) / 100;
        assert.equal(element('navValue').textContent,
            context.formatCurrency(Number((holding.nominalPrincipal + interest + retained).toFixed(2))));
        for (const id of removedIncomeIds) assert.equal(element(id), null, id);
        assert.notEqual(element('purchaseDate').textContent, '—');
        assert.equal(element('emptyPortfolioMessage').style.display, 'none');
    }
});

test('missing prices and empty holdings clear previous investor performance', async () => {
    const { context, element, manager } = dashboard();
    context.updatePortfolioSummary({ midPrice: 100, midYTM: 8, accruedInterest: '2' });
    context.updatePortfolioSummary(null);
    assert.equal(element('navValue').textContent, '—');
    assert.equal(element('totalReturn').textContent, '—');
    context.updatePortfolioSummary({ midPrice: 100, midYTM: 0, accruedInterest: '2' });
    assert.equal(element('yieldToMaturity').textContent, '0.000%');
    manager.portfolio = { userId: manager.userId, holdings: {} };
    context.updatePortfolioSummary({ midPrice: 100, midYTM: 0, accruedInterest: '2' });
    assert.equal(element('investmentCost').textContent, '—');
    assert.equal(element('emptyPortfolioMessage').style.display, 'block');
    assert.equal(element('yieldToMaturity').textContent, '—');
    vm.runInContext('priceService = {}', context);
    await context.loadBondDataTable();
    assert.match(element('bondDataTable').innerHTML, /累计收益归因/);
    assert.deepEqual(attributionRows(element), { '累计利息': '—', '价格浮动盈亏': '—', '累计收益': '—' });
    assert.doesNotMatch(element('bondDataTable').innerHTML, /暂无持仓|income-note/);
});

test('the 2028 investor displays the correct identity and never values the holding with a 2029 quote', () => {
    const investor = portfolios.find(item => item.data.holdings.BOND.isin === 'XS3099012406');
    assert.ok(investor);
    const { context, element } = dashboard(investor);
    context.updatePortfolioSummary({ isin: 'XS3298830434', midPrice: 89, midYTM: 18 });
    assert.equal(element('bondIdentity').textContent, 'FUTLAN 11.88 06/26/28');
    assert.equal(element('bondIsin').textContent, 'ISIN：XS3099012406');
    assert.equal(element('navValue').textContent, '—');
    assert.equal(element('yieldToMaturity').textContent, '—');
    context.updatePortfolioSummary({ isin: 'XS3099012406', midPrice: 96, midYTM: 12, accruedInterest: 1 });
    assert.equal(element('navValue').textContent,
        context.formatCurrency(investor.data.holdings.BOND.nominalPrincipal * 1.0128));
    assert.equal(element('bondPriceDisplay').textContent, '96.000');
});

async function renderAttribution(context, quote = null, asOf = AS_OF) {
    selectSyntheticService(context, { getLatestBondPrice: async () => quote });
    await context.loadBondDataTable(asOf);
}

function attributionRows(element) {
    return Object.fromEntries([...element('bondDataTable').innerHTML.matchAll(
        /<div\b[^>]*class="income-attribution-row"[^>]*>([\s\S]*?)<\/div>/g
    )].map(match => [...match[1].matchAll(/<span\b[^>]*>([\s\S]*?)<\/span>/g)].map(span => span[1].trim())));
}

test('four top cards keep the total while the attribution panel binds each accounting component', async () => {
    const { context, element, manager } = dashboard(syntheticInvestor());
    let argumentsUsed;
    manager.getPortfolioSummary = (...args) => {
        argumentsUsed = args;
        return {
            totalValue: 105450, totalGainLoss: 5450, totalGainLossPercent: 5.45,
            cumulativeInterest: 7500, priceGainLoss: -2000, costAdjustment: -50,
            retainedCouponCash: 5900, incomeStatus: 'available', asOf: AS_OF
        };
    };
    const quote = { isin: 'XS3298830434', midPrice: 98, midYTM: 13,
        accruedInterest: 999, timestamp: '2026-12-06T05:00:00Z' };
    await renderAttribution(context, quote);
    assert.deepEqual(argumentsUsed, [98, 0, AS_OF, '2026-12-06T05:00:00Z']);
    assert.equal(element('totalReturn').textContent, '+$5,450.00');
    assert.deepEqual(attributionRows(element), {
        '累计利息': '+$7,500.00', '价格浮动盈亏': '-$2,000.00', '成本调整': '-$50.00', '累计收益': '+$5,450.00'
    });
    assert.doesNotMatch(element('bondDataTable').innerHTML, removedIncomeNotes);
    for (const id of removedIncomeIds) assert.equal(element(id), null, id);
});

test('attribution keeps calculable interest without turning missing price-dependent values into zero', async () => {
    const { context, element } = dashboard(syntheticInvestor('XS3099012406'));
    await renderAttribution(context);
    const rows = attributionRows(element);
    assert.equal(rows['累计利息'], '+$891.00');
    assert.equal(rows['价格浮动盈亏'], '—');
    assert.equal(rows['累计收益'], '—');
    for (const id of ['navValue', 'totalReturn', 'bondPriceDisplay']) {
        assert.equal(element(id).textContent, '—');
    }
    assert.doesNotMatch(element('bondDataTable').innerHTML, removedIncomeNotes);
});

test('missing income setup and an overdue unconfirmed coupon stay unknown without explanatory notes', async () => {
    const investor = syntheticInvestor('XS3099012406');
    delete investor.data.holdings.BOND.incomeAccounting;
    const missing = dashboard(investor);
    const quote = { isin: 'XS3099012406', midPrice: 100, midYTM: 12 };
    await renderAttribution(missing.context, quote);
    assert.equal(attributionRows(missing.element)['累计利息'], '—');
    assert.equal(attributionRows(missing.element)['累计收益'], '—');
    assert.equal(missing.element('totalReturn').textContent, '—');
    assert.equal(missing.element('bondPriceDisplay').textContent, '100.000');
    assert.doesNotMatch(missing.element('bondDataTable').innerHTML, removedIncomeNotes);

    const overdue = dashboard(syntheticInvestor('XS3099012406'));
    await renderAttribution(overdue.context, quote, '2026-12-28');
    assert.equal(attributionRows(overdue.element)['累计利息'], '—');
    assert.equal(attributionRows(overdue.element)['累计收益'], '—');
    assert.equal(overdue.element('totalReturn').textContent, '—');
    assert.doesNotMatch(overdue.element('bondDataTable').innerHTML, removedIncomeNotes);
});

test('receiving a retained coupon does not reset the holding-period interest in attribution', async () => {
    const { context, element } = dashboard(syntheticInvestor());
    const quote = { isin: 'XS3298830434', midPrice: 100, midYTM: 12 };
    await renderAttribution(context, quote, '2026-09-08');
    assert.equal(attributionRows(element)['累计利息'], '+$3,703.89');
    await renderAttribution(context, quote, '2026-09-09');
    assert.equal(attributionRows(element)['累计利息'], '+$3,736.67');
});

test('the actual HTML has four top cards, no deleted income nodes or notes, and stacked mobile position rows', () => {
    const stats = staticHtml.slice(staticHtml.indexOf('<div class="portfolio-stats">'), staticHtml.indexOf('<dl class="investor-position"'));
    assert.equal((stats.match(/class="stat-card(?:\s[^"]*)?"/g) || []).length, 4);
    assert.deepEqual([...stats.matchAll(/id="(navValue|totalReturn|bondPriceDisplay|yieldToMaturity)"/g)].map(match => match[1]),
        ['navValue', 'totalReturn', 'bondPriceDisplay', 'yieldToMaturity']);
    for (const id of removedIncomeIds) assert.doesNotMatch(staticHtml, new RegExp(`\\bid="${id}"`), id);
    assert.doesNotMatch(staticHtml, removedIncomeNotes);
    assert.match(html, /\.investor-position\s*\{\s*flex-direction:\s*column/);
    assert.doesNotMatch(html, /Today's Performance|Today's P&amp;L|today\.accruedInterest\s*-\s*yesterday\.accruedInterest/);
});

test('chat sends the current session token and never a selectable investor ID', async () => {
    const { context, element } = dashboard();
    let request;
    context.fetch = async (url, options) => {
        request = options;
        return { ok: true, json: async () => ({ answer: 'Your own holdings.' }) };
    };
    element('chatbot-input').value = '我的持仓是多少？';
    await context.sendChatMessage();
    assert.equal(request.headers.Authorization, 'session-id-token');
    assert.deepEqual(JSON.parse(request.body), { message: '我的持仓是多少？', asyncResearch: true });
});

test('chat cannot run against a portfolio left from a different login or a failed load', async () => {
    for (const loaded of [true, false]) {
        const { context, element, manager, messages } = dashboard();
        if (loaded) manager.userId = 'different-account';
        else manager.portfolio = null;
        let called = false;
        context.fetch = async () => { called = true; };
        element('chatbot-input').value = '我的持仓是多少？';
        await context.sendChatMessage();
        assert.equal(called, false);
        assert.match(messages.at(-1).message, /重新加载页面/);
    }
});

test('manual refresh waits until the personal portfolio display finishes updating', async () => {
    const updater = new PriceUpdater({ updatePortfolioPrices: async () => ({ BOND: 100 }) }, {});
    const order = [];
    updater.setOnPriceUpdate(async () => { await Promise.resolve(); order.push('display'); });
    await updater.updateNow();
    order.push('done');
    assert.deepEqual(order, ['display', 'done']);
});

test('bond metrics are based on each investor personal face value', () => {
    const service = new PriceDataService({});
    const metrics = portfolios.map(({ data }) => service.calculateBondMetrics(
        { midPrice: 100, midYield: 8 }, data.holdings
    ));
    portfolios.forEach(({ data }, index) => {
        assert.equal(metrics[index].totalBondValue, data.holdings.BOND.nominalPrincipal);
    });
});

test('news references render real source links and distinguish publication from retrieval dates', () => {
    const { context, createNode } = dashboard();
    const bubble = createNode('div');
    context.appendResearchMetadata(bubble, [{
        id: '1', title: '地产债新闻', url: 'https://old.97caijing.com/article/123',
        publishedAt: '2026-12-01T10:00:00Z'
    }], { status: 'ok', asOf: '2026-12-03T10:00:00Z' });
    const item = bubble.children[0].children[1].children[0];
    assert.equal(item.children[0].href, 'https://old.97caijing.com/article/123');
    assert.equal(item.children[0].textContent, '[1] 地产债新闻');
    assert.equal(item.children[0].rel, 'noopener noreferrer');
    assert.match(item.children[1].textContent, /发布时间/);
    assert.match(bubble.children[1].textContent, /检索时间/);
});

test('source metadata cannot introduce script links, credential URLs, or executable title markup', () => {
    const { context, createNode } = dashboard();
    const bubble = createNode('div');
    context.appendResearchMetadata(bubble, [
        { url: 'javascript:alert(1)' }, { url: 'data:text/html,evil' },
        { url: 'https://user:password@example.com/article' },
        { url: 'https://example.com/article', title: '<img src=x onerror=alert(1)>', publishedAt: 'invalid' }
    ], null);
    const items = bubble.children[0].children[1].children;
    assert.equal(items.length, 1);
    assert.equal(items[0].children[0].innerHTML, '');
    assert.equal(items[0].children[0].textContent, '<img src=x onerror=alert(1)>');
    assert.equal(items[0].children[1].textContent, '发布时间未提供');
});

test('unavailable searches and empty results show different limitations without claiming no news exists', () => {
    const { context, createNode } = dashboard();
    for (const status of ['disabled', 'unavailable', 'timeout', 'empty', 'partial']) {
        const bubble = createNode('div');
        context.appendResearchMetadata(bubble, [], { status });
        assert.equal(bubble.children.length, 1);
        assert.notEqual(bubble.children[0].textContent, '');
        assert.doesNotMatch(bubble.children[0].textContent, /没有新闻|不存在新闻/);
    }
    const legacyBubble = createNode('div');
    context.appendResearchMetadata(legacyBubble, undefined, undefined);
    assert.equal(legacyBubble.children.length, 0);
});

test('reference rendering is bounded and accepts malformed source arrays safely', () => {
    const { context, createNode } = dashboard();
    const bubble = createNode('div');
    context.appendResearchMetadata(bubble, Array.from({ length: 30 }, (_, index) => ({
        id: String(index + 1), title: 'Article', url: `https://example.com/${index}`
    })), null);
    assert.equal(bubble.children[0].children[1].children.length, 10);
    context.appendResearchMetadata(createNode('div'), 'invalid', null);
    context.appendResearchMetadata(createNode('div'), [null, {}, { url: 123 }], null);
});

test('chat response forwards source metadata to the displayed assistant message', async () => {
    const { context, element, messages } = dashboard();
    const sources = [{ id: '1', title: '新闻', url: 'https://example.com/news' }];
    const webSearch = { status: 'ok', asOf: '2026-12-03T12:00:00Z' };
    context.fetch = async () => ({ ok: true, json: async () => ({ answer: '近期消息[1]', sources, webSearch }) });
    element('chatbot-input').value = '最新地产债消息？';
    await context.sendChatMessage();
    assert.equal(messages.at(-1).message, '近期消息[1]');
    assert.deepEqual(messages.at(-1).sources, sources);
    assert.deepEqual(messages.at(-1).webSearch, webSearch);
});

test('answer citations link only to real safe sources while preserving escaped answer text', () => {
    const { context } = dashboard();
    const rendered = context.formatChatAnswerHtml('<script>evil</script> 消息[W1]，未知[W2]，恶意[W3]', [
        { id: 'W1', url: 'https://example.com/news?a=1&b=2' },
        { id: 'W3', url: 'javascript:evil()' }
    ]);
    assert.match(rendered, /&lt;script&gt;evil&lt;\/script&gt;/);
    assert.match(rendered, /href="https:\/\/example.com\/news\?a=1&amp;b=2"/);
    assert.match(rendered, />\[W1\]<\/a>/);
    assert.equal((rendered.match(/<a /g) || []).length, 1);
    assert.match(rendered, /未知\[W2\]/);
});

test('background research is polled through authenticated requests until a cited answer is ready', async () => {
    const { context, element, messages } = dashboard();
    context.setTimeout = callback => callback();
    const requests = [];
    const sources = [{ id: 'W1', title: '新闻', url: 'https://example.com/news' }];
    const responses = [
        { status: 202, jobToken: 'signed-first', retryAfter: 2 },
        { status: 202, jobToken: 'signed-second', retryAfter: 2 },
        { status: 200, answer: '已核实的新闻[W1]', sources, webSearch: { status: 'ok' } }
    ];
    context.fetch = async (url, options) => {
        requests.push(options);
        const data = responses.shift();
        return { ok: true, status: data.status, json: async () => data };
    };
    element('chatbot-input').value = '房地产行业最近有什么新闻？';
    await context.sendChatMessage();
    assert.equal(requests.length, 3);
    assert.equal(requests[1].headers.Authorization, 'session-id-token');
    assert.deepEqual(JSON.parse(requests[1].body), {
        action: 'poll', jobToken: 'signed-first', message: '房地产行业最近有什么新闻？'
    });
    assert.equal(JSON.parse(requests[2].body).jobToken, 'signed-second');
    assert.equal(messages.filter(message => message.role === 'bot').length, 1);
    assert.equal(messages.at(-1).message, '已核实的新闻[W1]');
    assert.deepEqual(messages.at(-1).sources, sources);
    assert.equal(element('chatbot-send').disabled, false);
});

test('slow public research may exceed one gateway request while the page keeps waiting', async () => {
    const { context, element, messages } = dashboard();
    let now = 0;
    context.Date = class extends Date { static now() { return now; } };
    context.setTimeout = (callback, delay) => { now += delay; callback(); };
    let calls = 0;
    context.fetch = async () => {
        calls++;
        const data = calls < 20 ? { jobToken: 'signed-job', retryAfter: 2 } : { answer: '后台检索完成' };
        return { ok: true, status: calls < 20 ? 202 : 200, json: async () => data };
    };
    element('chatbot-input').value = '最新行业新闻';
    await context.sendChatMessage();
    assert.ok(now > 30000);
    assert.equal(messages.at(-1).message, '后台检索完成');
});

test('polling stops at the overall deadline instead of restarting expensive searches', async () => {
    const { context, element, messages } = dashboard();
    let now = 0;
    context.Date = class extends Date { static now() { return now; } };
    context.setTimeout = (callback, delay) => { now += delay; callback(); };
    let calls = 0;
    context.fetch = async () => {
        calls++;
        return { ok: true, status: 202, json: async () => ({ jobToken: 'signed-job', retryAfter: 2 }) };
    };
    element('chatbot-input').value = '最新新闻';
    await context.sendChatMessage();
    assert.equal(now, 180000);
    assert.ok(calls <= 91);
    assert.match(messages.at(-1).message, /仍未完成/);
    assert.equal(element('chatbot-send').disabled, false);
});

test('account changes while waiting stop polling and suppress the previous account answer', async () => {
    const { context, element, manager, messages } = dashboard();
    let calls = 0;
    context.setTimeout = callback => { manager.userId = 'new-account'; callback(); };
    context.fetch = async () => {
        calls++;
        return { ok: true, status: 202, json: async () => ({ jobToken: 'old-account-job' }) };
    };
    element('chatbot-input').value = '最新新闻';
    await context.sendChatMessage();
    assert.equal(calls, 1);
    assert.match(messages.at(-1).message, /重新加载页面/);
});

test('repeated submit while research is running does not create another job', async () => {
    const { context, element } = dashboard();
    let resolveFetch;
    let calls = 0;
    context.fetch = () => { calls++; return new Promise(resolve => { resolveFetch = resolve; }); };
    element('chatbot-input').value = '最新新闻';
    const pending = context.sendChatMessage();
    await new Promise(resolve => setImmediate(resolve));
    element('chatbot-input').value = '重复问题';
    await context.sendChatMessage();
    assert.equal(calls, 1);
    resolveFetch({ ok: true, status: 200, json: async () => ({ answer: '完成' }) });
    await pending;
});

test('the overall deadline also aborts a stalled response body', async () => {
    const { context } = dashboard();
    context.fetch = async (url, options) => ({
        ok: true, status: 202,
        json: () => new Promise((resolve, reject) => {
            options.signal.addEventListener('abort', () => reject(new Error('body aborted')), { once: true });
        })
    });
    const session = { getIdToken: () => ({ getJwtToken: () => 'token' }) };
    const stalled = context.fetchChatPayload({ message: 'public news' }, session, Date.now() + 10);
    await Promise.all([
        assert.rejects(stalled, /仍未完成|等待过久/),
        new Promise(resolve => setTimeout(resolve, 25))
    ]);
});

test('the public frontend bond identity matches the corrected 2029 instrument', () => {
    const { AWS_CONFIG } = require('../goldrain-dev/aws-config.js');
    assert.equal(AWS_CONFIG.bond.symbol, 'FTLNHD 11.8 03/09/29');
    assert.equal(AWS_CONFIG.bond.isin, 'XS3298830434');
    assert.equal(AWS_CONFIG.bond.maturityDate, '2029-03-09');
    assert.match(html, /FTLNHD 11\.8 03\/09\/29/);
    assert.doesNotMatch(html, /FTLNHD 11\.88 09\/30\/27/);
});

function syntheticInvestor(isin = 'XS3298830434', amount = 100000) {
    const sub = isin === 'XS3099012406'
        ? '00000000-0000-4000-8000-000000000002' : '00000000-0000-4000-8000-000000000001';
    return { sub, data: {
        userId: sub, watchlist: [], holdings: { BOND: {
            isin, nominalPrincipal: amount, actualTradeAmount: amount, avgCost: 100,
            purchaseDate: isin === 'XS3099012406' ? '2026-11-09T00:00:00Z' : '2026-05-15T00:00:00Z',
            incomeAccounting: {
                version: 1, distributionPolicy: 'retain_until_exit',
                purchaseAccruedInterestPer100: isin === 'XS3099012406' ? 4.389 : 11.8 * 66 / 360,
                openingInterestSource: 'contractual_30_360', paymentsConfirmedThrough: AS_OF,
                confirmationSource: 'operator_confirmed_schedule',
                couponPayments: isin === 'XS3099012406' ? [] : [{
                    id: isin + ':2026-09-09', scheduledDate: '2026-09-09', receivedDate: '2026-09-09',
                    amountPer100: 5.9, status: 'received', retained: true
                }]
            }
        } }
    } };
}

function syntheticQuote(isin, price, daysAgo = 0, ytm = 12) {
    return {
        isin, timestamp: new Date(Date.now() - daysAgo * 86400000).toISOString(),
        价格_中间价: String(price), 应付利息: '1', '到期收益率(YTM)_中间价': String(ytm)
    };
}

function selectSyntheticService(context, service) {
    context.selectedService = service;
    vm.runInContext('priceService = selectedService', context);
}

function syntheticChart(prices = []) {
    return {
        data: { labels: prices.map(() => 'previous quote'), datasets: [{ data: prices.slice() }] },
        updates: 0,
        update() { this.updates++; }
    };
}

test('instrument-switch regression: a replaced service cannot overwrite the current summary with its late quote', async () => {
    const investor = syntheticInvestor();
    const { context, element } = dashboard(investor);
    let finishOldQuote;
    const oldService = new PriceDataService({ getObject: () => new Promise(resolve => { finishOldQuote = resolve; }) },
        investor.data.holdings.BOND);
    selectSyntheticService(context, oldService);
    const oldLoad = context.loadPortfolioData();

    // Keep the same account and holding: the service instance itself must invalidate the old request.
    const newService = new PriceDataService({ getObject: async () => [syntheticQuote('XS3298830434', 96)] },
        investor.data.holdings.BOND);
    selectSyntheticService(context, newService);
    await context.loadPortfolioData();
    const currentNav = element('navValue').textContent;
    assert.equal(currentNav, context.formatCurrency(104751.67));

    finishOldQuote([syntheticQuote('XS3298830434', 89)]);
    await oldLoad;
    assert.equal(element('navValue').textContent, currentNav);
    assert.equal(element('bondPriceDisplay').textContent, '96.000');
});

test('instrument-switch regression: the old account history cannot overwrite the new instrument chart or yields', async () => {
    const investor = syntheticInvestor();
    const { context, manager } = dashboard(investor);
    let finishOldHistory;
    selectSyntheticService(context, new PriceDataService({
        getObject: () => new Promise(resolve => { finishOldHistory = resolve; })
    }, investor.data.holdings.BOND));
    context.visibleChart = syntheticChart([89]);
    vm.runInContext('priceChart = visibleChart', context);
    const oldLoad = context.updatePriceChart();

    const next = syntheticInvestor('XS3099012406', 300000);
    manager.userId = next.sub;
    manager.portfolio = next.data;
    manager.initializationVersion++;
    selectSyntheticService(context, new PriceDataService({ getObject: async () => [
        syntheticQuote('XS3099012406', 96, 1), syntheticQuote('XS3099012406', 97)
    ] }, next.data.holdings.BOND));
    context.visibleChart = syntheticChart();
    vm.runInContext('priceChart = visibleChart', context);
    await context.updatePriceChart();
    const currentLabels = Array.from(context.visibleChart.data.labels);

    finishOldHistory([
        syntheticQuote('XS3298830434', 89, 1, 18), syntheticQuote('XS3298830434', 90, 0, 18)
    ]);
    await oldLoad;
    assert.deepEqual(Array.from(context.visibleChart.data.datasets[0].data), [96, 97]);
    assert.deepEqual(Array.from(context.visibleChart.data.labels), currentLabels);
    assert.equal(vm.runInContext('JSON.stringify(ytmData)', context), '[12,12]');
    assert.equal(context.visibleChart.updates, 1);
});

test('instrument-switch regression: old account attribution cannot replace the new account performance', async () => {
    const investor = syntheticInvestor();
    const { context, element, manager } = dashboard(investor);
    let finishOldHistory;
    selectSyntheticService(context, new PriceDataService({
        getObject: () => new Promise(resolve => { finishOldHistory = resolve; })
    }, investor.data.holdings.BOND));
    const oldLoad = context.loadBondDataTable();

    const next = syntheticInvestor('XS3099012406', 300000);
    manager.userId = next.sub;
    manager.portfolio = next.data;
    manager.initializationVersion++;
    selectSyntheticService(context, new PriceDataService({ getObject: async () => [
        syntheticQuote('XS3099012406', 96, 1), syntheticQuote('XS3099012406', 97)
    ] }, next.data.holdings.BOND));
    await context.loadBondDataTable();
    const currentPanel = element('bondDataTable').innerHTML;
    assert.match(currentPanel, /累计收益归因/);
    assert.match(currentPanel, /-\$9,000\.00/);

    finishOldHistory([
        syntheticQuote('XS3298830434', 89, 1), syntheticQuote('XS3298830434', 90)
    ]);
    await oldLoad;
    assert.equal(element('bondDataTable').innerHTML, currentPanel);
    assert.doesNotMatch(element('bondDataTable').innerHTML, /\+\$1,000/);
});

test('instrument-switch regression: an empty new history clears previous chart labels, prices and yields', async () => {
    const investor = syntheticInvestor('XS3099012406', 300000);
    const { context } = dashboard(investor);
    selectSyntheticService(context, new PriceDataService({ getObject: async () => [] }, investor.data.holdings.BOND));
    context.visibleChart = syntheticChart([89, 90]);
    context.visibleChart.data.datasets.push({ data: [88, 89] });
    vm.runInContext('priceChart = visibleChart; ytmData = [18, 19]', context);

    await context.updatePriceChart();
    assert.deepEqual(Array.from(context.visibleChart.data.labels), []);
    for (const dataset of context.visibleChart.data.datasets) assert.deepEqual(Array.from(dataset.data), []);
    assert.equal(vm.runInContext('JSON.stringify(ytmData)', context), '[]');
    assert.equal(context.visibleChart.updates, 1);
});

test('one current quote renders cumulative attribution without retaining old daily attribution', async () => {
    const investor = syntheticInvestor('XS3099012406', 300000);
    const { context, element } = dashboard(investor);
    selectSyntheticService(context, new PriceDataService({
        getObject: async () => [syntheticQuote('XS3099012406', 96)]
    }, investor.data.holdings.BOND));
    element('bondDataTable').innerHTML = '<div>previous account +$1,000</div>';

    await context.loadBondDataTable();
    assert.match(element('bondDataTable').innerHTML, /累计收益归因/);
    assert.match(element('bondDataTable').innerHTML, /价格浮动盈亏/);
    assert.doesNotMatch(element('bondDataTable').innerHTML, /previous account|\+\$1,000/);
});
