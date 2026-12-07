const test = require('node:test');
const assert = require('node:assert/strict');
const { PriceDataService } = require('../goldrain-dev/price-service.js');

const newHolding = { isin: 'XS3099012406' };
const quote = (isin, price) => ({ ...(isin === undefined ? {} : { isin }),
    timestamp: '2026-12-04T12:00:00Z', 价格_中间价: String(price), 应付利息: '1' });

test('each supported bond reads its own price history and returns its ISIN', async () => {
    for (const [holding, isin, key, price] of [
        [{ nominalPrincipal: 100 }, 'XS3298830434', 'bond_values_093027.json', 89],
        [newHolding, 'XS3099012406', 'bond_values_062628.json', 96]
    ]) {
        const requests = [];
        const service = new PriceDataService({ getObject: async requested => {
            requests.push(requested);
            return [quote(isin, price)];
        } }, holding);
        const latest = await service.getLatestBondPrice();
        assert.deepEqual(requests, [key]);
        assert.equal(latest.isin, isin);
        assert.equal(latest.midPrice, price);
    }
});

test('the 2028 bond cannot consume untagged legacy prices, another ISIN, or mixed history', async () => {
    for (const rows of [[quote(undefined, 89)], [quote('XS3298830434', 89)],
        [quote('XS3099012406', 96), quote('XS3298830434', 89)]]) {
        const requests = [];
        const service = new PriceDataService({ getObject: async key => { requests.push(key); return rows; } }, newHolding);
        assert.equal(await service.getLatestBondPrice(), null);
        assert.deepEqual(requests, ['bond_values_062628.json']);
        assert.equal(service.lastBondData, null);
    }
});

test('legacy 2029 history remains readable, while an explicitly different ISIN is refused', async () => {
    const service = new PriceDataService({ getObject: async () => [quote(undefined, 89)] });
    assert.equal((await service.getLatestBondPrice()).midPrice, 89);
    service.awsServices.getObject = async () => [quote('XS3099012406', 96)];
    assert.equal(await service.getLatestBondPrice(), null);
    service.awsServices.getObject = async () => [quote(null, 89)];
    assert.equal(await service.getLatestBondPrice(), null);
});

test('legacy UTC capture times and ISO timestamps sort consistently and produce portable history dates', async () => {
    const rows = [
        { ...quote(undefined, 88), timestamp: '2026-12-03 12:00:00' },
        { ...quote('XS3298830434', 89), timestamp: '2026-12-04T12:00:00Z' }
    ];
    const service = new PriceDataService({ getObject: async () => rows });
    assert.equal((await service.getLatestBondPrice()).midPrice, 89);
    assert.equal(PriceDataService.timestampMillis('2026-12-03 12:00:00'), Date.parse('2026-12-03T12:00:00Z'));
    const history = await service.getBondPriceHistory(100000);
    assert.deepEqual(history.map(item => item.timestamp), ['2026-12-03T12:00:00.000Z', '2026-12-04T12:00:00.000Z']);
});

test('unknown or conflicting instrument metadata cannot select a price key', () => {
    for (const holding of [{ isin: '../private/portfolio.json' }, { isin: null }, { isin: '' }, { symbol: 'Unknown bond' },
        { isin: 'XS3099012406', symbol: 'FTLNHD 11.8 03/09/29' },
        { isin: 'XS3099012406', couponRate: 11.8 }]) {
        assert.throws(() => new PriceDataService({}, holding), /Unsupported|Conflicting/);
    }
});

test('switching instruments clears cached quotes and refuses an old in-flight response', async () => {
    let finish;
    const service = new PriceDataService({ getObject: () => new Promise(resolve => { finish = resolve; }) });
    const pending = service.getLatestBondPrice();
    service.setBondHolding(newHolding);
    finish([quote('XS3298830434', 89)]);
    assert.equal(await pending, null);
    assert.equal(service.lastBondData, null);
    service.awsServices.getObject = async () => [quote('XS3099012406', 96)];
    assert.equal((await service.getPrice('BOND')).currentPrice, 96);
    assert.equal(service.bondDataKey, 'bond_values_062628.json');
    assert.throws(() => service.setBondHolding({ isin: 'unknown' }), /Unsupported/);
    assert.equal(service.priceCache.size, 0);
    assert.equal(service.instrument, null);
});
