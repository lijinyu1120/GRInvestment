const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const PortfolioManager = require('../goldrain-dev/portfolio.js');
const { PriceUpdater, PriceDataService } = require('../goldrain-dev/price-service.js');

const root = path.join(__dirname, '..');
const html = fs.readFileSync(path.join(root, 'goldrain-dev/dashboard.html'), 'utf8');
const scripts = [...html.matchAll(/<script>([\s\S]*?)<\/script>/g)].map(match => match[1]);
const portfolios = fs.readdirSync(path.join(root, 'goldrain-dev/portfolios'), { withFileTypes: true })
    .filter(entry => entry.isDirectory()).map(entry => entry.name).map(sub => ({
    sub,
    data: JSON.parse(fs.readFileSync(path.join(root, 'goldrain-dev/portfolios', sub, 'portfolio.json')))
}));

function dashboard(investor = portfolios[0]) {
    const elements = new Map();
    const createNode = tag => ({
        tag, textContent: '', innerHTML: '', style: {}, className: '', children: [],
        appendChild(child) { this.children.push(child); },
        value: '', disabled: false, classList: { contains: () => true },
        addEventListener() {}, focus() {}
    });
    const element = id => {
        if (!elements.has(id)) elements.set(id, createNode('div'));
        return elements.get(id);
    };
    const manager = new PortfolioManager({});
    manager.userId = investor.sub;
    manager.portfolio = investor.data;
    const messages = [];
    const context = vm.createContext({
        manager, Intl, Date, URL, AbortSignal, setTimeout() {}, console: { log() {}, warn() {}, error() {} },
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

test('dashboard renders all five investors actual cost, face value, and personal NAV', () => {
    for (const investor of portfolios) {
        const { context, element } = dashboard(investor);
        context.updatePortfolioSummary({ midPrice: 100, midYTM: 8, accruedInterest: '2' });
        const holding = investor.data.holdings.BOND;
        assert.equal(element('investmentCost').textContent, context.formatCurrency(holding.actualTradeAmount));
        assert.equal(element('nominalPrincipal').textContent, context.formatCurrency(holding.nominalPrincipal));
        assert.equal(element('navValue').textContent, context.formatCurrency(holding.nominalPrincipal * 1.02));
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
    manager.portfolio = { userId: manager.userId, holdings: {} };
    context.updatePortfolioSummary({ midPrice: 100, midYTM: 0, accruedInterest: '2' });
    assert.equal(element('investmentCost').textContent, '—');
    assert.equal(element('emptyPortfolioMessage').style.display, 'block');
    assert.equal(element('yieldToMaturity').textContent, '0.000%');
    vm.runInContext('priceService = {}', context);
    await context.loadBondDataTable();
    assert.match(element('bondDataTable').innerHTML, /暂无持仓/);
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

test('bond metrics scale with personal face value even when legacy shares are identical', () => {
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
