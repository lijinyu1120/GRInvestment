const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { AWSServices } = require('../goldrain-dev/aws-config.js');
const PortfolioManager = require('../goldrain-dev/portfolio.js');

const scenario = JSON.parse(fs.readFileSync(path.join(__dirname, 'fixtures/bond-return-cases.json'))).cases[0];
const sub = '00000000-0000-4000-8000-000000000001';
const portfolioKey = `portfolios/${sub}/portfolio.json`;
const transactionsKey = `portfolios/${sub}/transactions.json`;
const portfolio = { userId: sub, holdings: { BOND: scenario.holding }, watchlist: [] };

test('private S3 reads request a noncached response and preserve the full income ledger', async () => {
    const services = new AWSServices();
    const requests = [];
    services.s3 = { getObject(params, callback) {
        requests.push(params);
        callback(null, { Body: Buffer.from(JSON.stringify(portfolio)) });
    } };
    const loaded = await services.getObject(portfolioKey);
    assert.deepEqual(loaded.holdings.BOND.incomeAccounting, scenario.holding.incomeAccounting);
    assert.equal(requests.length, 1);
    assert.equal(requests[0].Key, portfolioKey);
    assert.equal(requests[0].ResponseCacheControl, 'no-store, max-age=0');
});

test('loading through the actual S3 adapter bypasses an older cached portfolio schema', async () => {
    const services = new AWSServices();
    services.getAuthenticatedUser = async () => ({ sub });
    const stale = JSON.parse(JSON.stringify(portfolio));
    delete stale.holdings.BOND.incomeAccounting;
    const requests = [];
    services.s3 = { getObject(params, callback) {
        requests.push(params);
        let data;
        if (params.Key === portfolioKey) {
            data = params.ResponseCacheControl === 'no-store, max-age=0' ? portfolio : stale;
        } else if (params.Key === transactionsKey) {
            data = [];
        } else {
            throw new Error('Unexpected investor object');
        }
        callback(null, { Body: JSON.stringify(data) });
    } };
    const manager = new PortfolioManager(services);
    await manager.initialize();
    const summary = manager.getPortfolioSummary(96, 0, '2026-12-06');
    assert.deepEqual(requests.map(request => request.Key), [portfolioKey, transactionsKey]);
    assert.ok(requests.every(request => request.ResponseCacheControl === 'no-store, max-age=0'));
    assert.equal(summary.incomeStatus, 'available');
    assert.equal(summary.cumulativeInterest, 891);
    assert.equal(summary.priceGainLoss, -550);
    assert.equal(summary.totalGainLoss, 341);
});

test('public market histories keep their regular cache behavior', async () => {
    const services = new AWSServices();
    const history = [{ isin: 'XS3099012406', '价格_中间价': 96 }];
    const requests = [];
    services.s3 = { getObject(params, callback) {
        requests.push(params);
        callback(null, { Body: JSON.stringify(history) });
    } };
    assert.deepEqual(await services.getObject('bond_values_062628.json'), history);
    assert.equal(requests[0].Key, 'bond_values_062628.json');
    assert.equal(Object.hasOwn(requests[0], 'ResponseCacheControl'), false);
});
