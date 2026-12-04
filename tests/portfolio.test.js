const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const PortfolioManager = require('../goldrain-dev/portfolio.js');
const { AWSServices } = require('../goldrain-dev/aws-config.js');

const portfolioDirectory = path.join(__dirname, '../goldrain-dev/portfolios');
const investorIds = fs.readdirSync(portfolioDirectory, { withFileTypes: true })
    .filter(entry => entry.isDirectory()).map(entry => entry.name).sort();
const fixtures = new Map(investorIds.map(sub => [sub, JSON.parse(fs.readFileSync(
    path.join(portfolioDirectory, sub, 'portfolio.json'), 'utf8'
))]));
const clone = value => JSON.parse(JSON.stringify(value));

function servicesFor(sub, data = fixtures.get(sub)) {
    const requests = [];
    const writes = [];
    return {
        requests,
        writes,
        async getAuthenticatedUser() { return { sub, email: 'investor@example.com' }; },
        getUserPortfolioKey(userId) { return `portfolios/${userId}/portfolio.json`; },
        getUserTransactionsKey(userId) { return `portfolios/${userId}/transactions.json`; },
        async getObject(key) {
            requests.push(key);
            return key.endsWith('/portfolio.json') ? clone(data) : [];
        },
        async putObject(...args) { writes.push(args); }
    };
}

test('all five authenticated investors load only the portfolio for their Cognito sub', async () => {
    assert.equal(investorIds.length, 5);
    for (const sub of investorIds) {
        const services = servicesFor(sub);
        const manager = new PortfolioManager(services);
        await manager.initialize();
        assert.equal(manager.userId, sub);
        assert.deepEqual(services.requests, [
            `portfolios/${sub}/portfolio.json`, `portfolios/${sub}/transactions.json`
        ]);
        assert.deepEqual(manager.portfolio.holdings, fixtures.get(sub).holdings);
        assert.equal(services.writes.length, 0);
    }
});

test('AWS account identity comes from the valid session ID token sub', async () => {
    const aws = new AWSServices();
    const sub = investorIds[0];
    aws.getUserSession = async () => ({ getIdToken: () => ({ payload: { sub, email: 'investor@example.com' } }) });
    assert.deepEqual(await aws.getAuthenticatedUser(), { sub, email: 'investor@example.com' });
    aws.getUserSession = async () => { throw new Error('Invalid session'); };
    await assert.rejects(aws.getAuthenticatedUser(), /Invalid session/);
});

test('missing or malformed session sub cannot become a portfolio path', async () => {
    for (const sub of [undefined, '', '../other-investor', 'investor@example.com']) {
        const aws = new AWSServices();
        aws.getUserSession = async () => ({ getIdToken: () => ({ payload: { sub } }) });
        await assert.rejects(aws.getAuthenticatedUser(), /Invalid Cognito sub/);
        const services = servicesFor(sub, null);
        const manager = new PortfolioManager(services);
        await assert.rejects(manager.initialize(), /Invalid Cognito sub/);
        assert.deepEqual(services.requests, []);
        assert.equal(manager.portfolio, null);
    }
});

test('portfolio userId must match the signed-in sub, including the historical region prefix', async () => {
    const sub = investorIds[0];
    for (const userId of [sub, `us-east-1:${sub}`]) {
        const portfolio = clone(fixtures.get(sub));
        portfolio.userId = userId;
        const manager = new PortfolioManager(servicesFor(sub, portfolio));
        await manager.initialize();
        assert.equal(manager.portfolio.userId, userId);
    }
    const portfolio = clone(fixtures.get(sub));
    portfolio.userId = investorIds[1];
    const services = servicesFor(sub, portfolio);
    const manager = new PortfolioManager(services);
    await assert.rejects(manager.initialize(), /does not belong/);
    assert.equal(manager.portfolio, null);
    assert.equal(services.requests.length, 1);
    assert.equal(services.writes.length, 0);
});

test('missing and failed S3 reads do not create or write an empty portfolio', async () => {
    const sub = investorIds[0];
    for (const failure of [null, new Error('S3 AccessDenied')]) {
        const services = servicesFor(sub, null);
        if (failure) services.getObject = async () => { throw failure; };
        const manager = new PortfolioManager(services);
        await assert.rejects(manager.initialize(), failure ? /AccessDenied/ : /No portfolio/);
        assert.equal(manager.portfolio, null);
        assert.deepEqual(manager.transactions, []);
        assert.equal(services.writes.length, 0);
    }
});

test('switching accounts clears the previous portfolio even when authentication or the next load fails', async () => {
    const first = investorIds[0];
    const services = servicesFor(first);
    const manager = new PortfolioManager(services);
    await manager.initialize();
    manager.transactions = [{ id: 'old-account-transaction' }];
    services.getAuthenticatedUser = async () => { throw new Error('Session expired'); };
    await assert.rejects(manager.initialize(), /Session expired/);
    assert.equal(manager.userId, null);
    assert.equal(manager.portfolio, null);
    assert.deepEqual(manager.transactions, []);

    services.getAuthenticatedUser = async () => ({ sub: first });
    await manager.initialize();
    const second = investorIds[1];
    services.getAuthenticatedUser = async () => ({ sub: second });
    services.getObject = async () => null;
    await assert.rejects(manager.initialize(), /No portfolio/);
    assert.equal(manager.userId, second);
    assert.equal(manager.portfolio, null);
    assert.deepEqual(manager.transactions, []);
});

test('malformed holdings fail while an explicitly empty portfolio is valid', async () => {
    const sub = investorIds[0];
    for (const holdings of [null, [], { BOND: {} }, { BOND: { nominalPrincipal: 100, actualTradeAmount: -1 } }]) {
        const portfolio = { ...clone(fixtures.get(sub)), holdings };
        await assert.rejects(new PortfolioManager(servicesFor(sub, portfolio)).initialize(), /Invalid portfolio/);
    }
    const manager = new PortfolioManager(servicesFor(sub, { userId: sub, holdings: {} }));
    await manager.initialize();
    assert.deepEqual(manager.getHoldingsArray(), []);
    assert.deepEqual(manager.getPortfolioSummary(), {
        totalValue: 0, totalCost: 0, totalGainLoss: 0, totalGainLossPercent: 0,
        holdingsCount: 0, watchlistCount: 0
    });
    assert.equal(manager.createEmptyPortfolio().settings.currency, 'USD');
});

test('an in-flight request from the old account cannot restore its portfolio after a switch', async () => {
    const first = investorIds[0];
    const second = investorIds[1];
    const services = servicesFor(first);
    let resolveOldRequest;
    let notifyOldRequest;
    const oldRequestStarted = new Promise(resolve => { notifyOldRequest = resolve; });
    services.getObject = async key => {
        if (key === `portfolios/${first}/portfolio.json`) {
            notifyOldRequest();
            return new Promise(resolve => { resolveOldRequest = resolve; });
        }
        return key.endsWith('/portfolio.json') ? clone(fixtures.get(second)) : [];
    };
    const manager = new PortfolioManager(services);
    const oldInitialization = manager.initialize();
    const oldFailure = assert.rejects(oldInitialization, /account changed/);
    await oldRequestStarted;
    services.getAuthenticatedUser = async () => ({ sub: second });
    await manager.initialize();
    resolveOldRequest(clone(fixtures.get(first)));
    await oldFailure;
    assert.equal(manager.userId, second);
    assert.deepEqual(manager.portfolio.holdings, fixtures.get(second).holdings);
});

test('$300k and $100k investors have threefold values despite identical legacy shares', async () => {
    const byCost = investorIds.map(sub => ({ sub, portfolio: fixtures.get(sub) }));
    const small = byCost.find(item => item.portfolio.holdings.BOND.actualTradeAmount === 100000);
    const large = byCost.find(item => item.portfolio.holdings.BOND.actualTradeAmount === 300000);
    assert.ok(small && large);
    assert.equal(small.portfolio.holdings.BOND.shares, large.portfolio.holdings.BOND.shares);
    const summaries = [];
    for (const { sub } of [small, large]) {
        const manager = new PortfolioManager(servicesFor(sub));
        await manager.initialize();
        const holding = manager.getHoldingsArray(100, 2)[0];
        const summary = manager.getPortfolioSummary(100, 2);
        assert.equal(holding.currentValue, Number((holding.nominalPrincipal * 1.02).toFixed(2)));
        assert.equal(holding.currentValue, summary.totalValue);
        assert.equal(holding.totalCost, summary.totalCost);
        assert.equal(holding.gainLoss, summary.totalGainLoss);
        summaries.push(summary);
    }
    assert.equal(summaries[1].totalCost, summaries[0].totalCost * 3);
    assert.ok(Math.abs(summaries[1].totalValue - summaries[0].totalValue * 3) < 0.02);
    assert.ok(Math.abs(summaries[1].totalGainLoss - summaries[0].totalGainLoss * 3) < 0.02);
});

test('missing market price keeps investment cost but leaves market values unavailable', async () => {
    const manager = new PortfolioManager(servicesFor(investorIds[0]));
    await manager.initialize();
    const holding = manager.getHoldingsArray()[0];
    const summary = manager.getPortfolioSummary();
    assert.equal(summary.totalCost, manager.portfolio.holdings.BOND.actualTradeAmount);
    for (const value of [holding.currentValue, holding.gainLoss, holding.gainLossPercent,
        summary.totalValue, summary.totalGainLoss, summary.totalGainLossPercent]) assert.equal(value, null);
    assert.equal(manager.getPortfolioSummary(0).totalValue, 0);
});
