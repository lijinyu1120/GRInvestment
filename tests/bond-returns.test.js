const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { spawnSync } = require('node:child_process');
const { BondReturns } = require('../goldrain-dev/portfolio.js');

const root = path.resolve(__dirname, '..');
const { cases } = JSON.parse(fs.readFileSync(path.join(__dirname, 'fixtures/bond-return-cases.json'), 'utf8'));
const python = spawnSync('python3', ['-c', `
import json,sys
from ai_chatbot_lambda.bond_returns import calculate_bond_returns
cases=json.load(sys.stdin)
results=[calculate_bond_returns(case['holding'],case['currentPrice'],
    market_timestamp=case.get('marketTimestamp'),as_of=case['asOf']) for case in cases]
json.dump(results,sys.stdout,allow_nan=False)
`], { cwd: root, input: JSON.stringify(cases), encoding: 'utf8', timeout: 10000, maxBuffer: 4 * 1024 * 1024 });

assert.equal(python.status, 0, `The one public-fixture Python batch failed: ${python.stderr}`);
const pythonResults = JSON.parse(python.stdout);
assert.equal(pythonResults.length, cases.length);
const javascriptResults = cases.map(fixture => BondReturns.calculate(fixture.holding, fixture.currentPrice,
    fixture.asOf, fixture.marketTimestamp));

const moneyFields = ['retainedCouponCash', 'cumulativeInterest', 'priceGainLoss', 'costAdjustment',
    'currentValue', 'totalGainLoss', 'totalGainLossPercent'];
const accruedFields = ['currentAccruedInterestPer100', 'purchaseAccruedInterestPer100'];
const validMetadataFields = ['asOf', 'purchaseDate', 'currentAccruedInterestAmount',
    'purchaseAccruedInterestAmount', 'paymentsConfirmedThrough', 'pendingCouponDates'];

function equalValue(actual, expected, field, context) {
    if (accruedFields.includes(field) && typeof expected === 'number') {
        assert.ok(typeof actual === 'number' && Math.abs(actual - expected) <= 1e-8,
            `${context}: ${field}: expected ${expected}, received ${actual}`);
    } else if (typeof expected === 'number') {
        // Financial cents must agree exactly; signed zero has the same value.
        assert.ok(actual === expected, `${context}: ${field}: expected ${expected}, received ${actual}`);
    } else {
        assert.deepEqual(actual, expected, `${context}: ${field}`);
    }
}

for (const [index, fixture] of cases.entries()) {
    test(`hand-calculated bond returns: ${fixture.name}`, () => {
        for (const [language, result] of [['JavaScript', javascriptResults[index]], ['Python', pythonResults[index]]]) {
            for (const [field, expected] of Object.entries(fixture.expected)) {
                equalValue(result[field], expected, field, language);
            }
            if (result.totalGainLoss !== null) {
                const cents = field => Math.round(result[field] * 100);
                assert.equal(cents('cumulativeInterest') + cents('priceGainLoss') + cents('costAdjustment'),
                    cents('totalGainLoss'), `${language}: displayed components must reconcile to total return`);
            }
        }
    });

    test(`JavaScript/Python bond accounting parity: ${fixture.name}`, () => {
        const js = javascriptResults[index];
        const py = pythonResults[index];
        equalValue(js.status, py.status, 'status', fixture.name);
        for (const field of moneyFields) equalValue(js[field], py[field], field, fixture.name);
        // Invalid inputs may produce different fixed diagnostic codes; no money
        // is allowed to escape as a valid result. Valid results must also agree
        // on every public date, receipt cutoff and quoted interest unit.
        if (js.status !== 'invalid') {
            for (const field of [...accruedFields, ...validMetadataFields]) {
                equalValue(js[field], py[field], field, fixture.name);
            }
        }
    });
}

test('the retained coupon transfers continuously across the payment boundary', () => {
    const before = javascriptResults[cases.findIndex(item => item.name.startsWith('2029 day before coupon'))];
    const after = javascriptResults[cases.findIndex(item => item.name.startsWith('2029 coupon date'))];
    assert.equal(after.retainedCouponCash - before.retainedCouponCash, 5900);
    assert.equal(Math.round((after.cumulativeInterest - before.cumulativeInterest) * 100), 3278);
    assert.ok(after.totalGainLoss > before.totalGainLoss);
});

test('confirmed early redemption has no later bond accrual or duplicate market value', () => {
    const redemption = javascriptResults[cases.findIndex(item => item.name.endsWith('on 2027-06-26'))];
    const later = javascriptResults[cases.findIndex(item => item.name.endsWith('on 2027-07-30'))];
    assert.equal(redemption.currentValue, 114850);
    for (const field of moneyFields) equalValue(later[field], redemption[field], field, 'after redemption');
});
