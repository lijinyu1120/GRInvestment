// Portfolio Management System
// Handles user portfolio data, stock holdings, and transactions

class PortfolioManager {
    constructor(awsServices) {
        this.awsServices = awsServices;
        this.userId = null;
        this.portfolio = null;
        this.transactions = [];
        this.initializationVersion = 0;
    }

    // Initialize portfolio manager with user ID
    async initialize() {
        const version = ++this.initializationVersion;
        // Clear the previous account before authentication or any network request can fail.
        this.userId = null;
        this.portfolio = null;
        this.transactions = [];
        try {
            const user = await this.awsServices.getAuthenticatedUser();
            if (version !== this.initializationVersion) throw new Error('The signed-in account changed. Please reload your portfolio.');
            this.userId = user.sub;
            await this.loadPortfolio();
            await this.loadTransactions();
        } catch (error) {
            console.error('❌ Failed to initialize portfolio manager:', error);
            throw error;
        }
    }

    // Portfolio Data Structure - Simplified for bond-only portfolio
    createEmptyPortfolio() {
        return {
            userId: this.userId,
            createdAt: new Date().toISOString(),
            updatedAt: new Date().toISOString(),
            holdings: {},
            watchlist: [],
            settings: {
                currency: 'USD',
                theme: 'dark',
                notifications: true
            }
        };
    }

    // Bond Holding Data Structure - Simplified to store only essential data
    createBondHolding(shares, avgCost, purchaseDate) {
        return {
            shares: parseFloat(shares),
            avgCost: parseFloat(avgCost),
            purchaseDate: purchaseDate || new Date().toISOString()
        };
    }

    // Calculate dynamic values based on current bond price
    calculateHoldingValues(holding, currentPrice, symbol = 'BOND', name = '企业债券基金', accruedInterest = 0, asOf = null, marketTimestamp = null) {
        const nominalPrincipal = Number(holding.nominalPrincipal);
        const totalCost = Number(holding.actualTradeAmount);
        const hasPrice = currentPrice !== null && currentPrice !== undefined;
        const price = hasPrice ? Number(currentPrice) : null;
        const interest = Number(accruedInterest);
        if (hasPrice && (currentPrice === '' || !Number.isFinite(price) || price < 0)) {
            throw new Error('Invalid bond price');
        }
        if (!Number.isFinite(interest)) throw new Error('Invalid accrued interest');

        // Contract accrual starts at this account's purchase date. Scraped accrued
        // interest is deliberately not used as lifetime income or retained cash.
        const income = BondReturns.calculate(holding, currentPrice, asOf, marketTimestamp);
        const currentValue = income.currentValue;
        const gainLoss = income.totalGainLoss;
        const gainLossPercent = income.totalGainLossPercent;
        const round = value => value === null ? null : Number(value.toFixed(2));

        return {
            symbol: symbol,
            name: name,
            nominalPrincipal,
            actualTradeAmount: totalCost,
            avgCost: holding.avgCost,
            purchaseDate: holding.purchaseDate,
            currentPrice: price,
            accruedInterest: income.currentAccruedInterestPer100,
            totalCost: round(totalCost),
            currentValue: round(currentValue),
            gainLoss: round(gainLoss),
            gainLossPercent: round(gainLossPercent),
            lastUpdated: new Date().toISOString(),
            ...income
        };
    }

    // Transaction Data Structure
    createTransaction(type, symbol, shares, price, date = null) {
        return {
            id: this.generateTransactionId(),
            type: type, // 'buy', 'sell', 'dividend'
            symbol: symbol.toUpperCase(),
            shares: parseFloat(shares),
            price: parseFloat(price),
            total: parseFloat((shares * price).toFixed(2)),
            date: date || new Date().toISOString(),
            createdAt: new Date().toISOString()
        };
    }

    // Generate unique transaction ID
    generateTransactionId() {
        return Date.now().toString(36) + Math.random().toString(36).substr(2);
    }

    // Load portfolio from S3
    async loadPortfolio() {
        this.portfolio = null;
        this.transactions = [];
        const userId = this.userId;
        const version = this.initializationVersion;
        if (typeof userId !== 'string' || !/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(userId)) {
            throw new Error('Invalid Cognito sub. Please sign in again.');
        }
        const portfolioKey = this.awsServices.getUserPortfolioKey(userId);
        const portfolioData = await this.awsServices.getObject(portfolioKey);
        if (!portfolioData) {
            throw new Error('No portfolio is available for your account. Please contact your investment manager.');
        }
        this.validatePortfolio(portfolioData, userId);
        if (this.userId !== userId || version !== this.initializationVersion) {
            throw new Error('The signed-in account changed. Please reload your portfolio.');
        }
        this.portfolio = { ...portfolioData, watchlist: portfolioData.watchlist || [] };
    }

    validatePortfolio(portfolio, userId) {
        const isRecord = value => value !== null && typeof value === 'object' && !Array.isArray(value);
        if (!isRecord(portfolio) || !isRecord(portfolio.holdings)) {
            throw new Error('Invalid portfolio data format');
        }
        // Existing records use a historical region prefix; both forms identify the same User Pool sub.
        if (portfolio.userId !== userId && portfolio.userId !== `us-east-1:${userId}`) {
            throw new Error('The portfolio does not belong to the signed-in account.');
        }
        if (portfolio.watchlist !== undefined && !Array.isArray(portfolio.watchlist)) {
            throw new Error('Invalid portfolio watchlist');
        }
        for (const holding of Object.values(portfolio.holdings)) {
            if (!isRecord(holding) || !['nominalPrincipal', 'actualTradeAmount'].every(field =>
                typeof holding[field] === 'number' && Number.isFinite(holding[field]) && holding[field] >= 0
            )) {
                throw new Error('Invalid portfolio holding: nominalPrincipal and actualTradeAmount are required.');
            }
        }
    }

    // Load transactions from S3
    async loadTransactions() {
        const userId = this.userId;
        const version = this.initializationVersion;
        try {
            const transactionsKey = this.awsServices.getUserTransactionsKey(userId);
            const transactionsData = await this.awsServices.getObject(transactionsKey);
            if (userId === this.userId && version === this.initializationVersion) {
                this.transactions = transactionsData || [];
            }
        } catch (error) {
            console.error('Failed to load transactions:', error);
            if (userId === this.userId && version === this.initializationVersion) this.transactions = [];
        }
    }

    // Save portfolio to S3
    async savePortfolio() {
        try {
            this.portfolio.updatedAt = new Date().toISOString();
            const portfolioKey = this.awsServices.getUserPortfolioKey(this.userId);
            await this.awsServices.putObject(portfolioKey, this.portfolio);
        } catch (error) {
            console.error('Failed to save portfolio:', error);
            throw error;
        }
    }

    // Save transactions to S3
    async saveTransactions() {
        try {
            const transactionsKey = this.awsServices.getUserTransactionsKey(this.userId);
            await this.awsServices.putObject(transactionsKey, this.transactions);
        } catch (error) {
            console.error('Failed to save transactions:', error);
            throw error;
        }
    }

    // Add bond to portfolio (buy transaction)
    async buyStock(symbol, name, shares, price, date = null) {
        try {
            const transaction = this.createTransaction('buy', symbol, shares, price, date);
            
            // Add transaction
            this.transactions.push(transaction);
            
            // Update portfolio holdings
            if (this.portfolio.holdings[symbol]) {
                // Update existing holding
                const holding = this.portfolio.holdings[symbol];
                const totalShares = holding.shares + shares;
                const totalCost = (holding.shares * holding.avgCost) + (shares * price);
                const newAvgCost = totalCost / totalShares;
                
                this.portfolio.holdings[symbol] = this.createBondHolding(
                    totalShares,
                    newAvgCost,
                    holding.purchaseDate
                );
            } else {
                // Create new holding
                this.portfolio.holdings[symbol] = this.createBondHolding(shares, price, date);
            }
            
            // Save changes
            await this.saveTransactions();
            await this.savePortfolio();
            
            return transaction;
        } catch (error) {
            console.error('Failed to buy stock:', error);
            throw error;
        }
    }

    // Remove bond from portfolio (sell transaction)
    async sellStock(symbol, shares, price, date = null) {
        try {
            if (!this.portfolio.holdings[symbol]) {
                throw new Error(`No holdings found for ${symbol}`);
            }
            
            const holding = this.portfolio.holdings[symbol];
            if (holding.shares < shares) {
                throw new Error(`Insufficient shares. You own ${holding.shares} shares of ${symbol}`);
            }
            
            const transaction = this.createTransaction('sell', symbol, shares, price, date);
            
            // Add transaction
            this.transactions.push(transaction);
            
            // Update portfolio holdings
            const remainingShares = holding.shares - shares;
            if (remainingShares > 0) {
                // Update existing holding
                this.portfolio.holdings[symbol] = this.createBondHolding(
                    remainingShares,
                    holding.avgCost,
                    holding.purchaseDate
                );
            } else {
                // Remove holding completely
                delete this.portfolio.holdings[symbol];
            }
            
            // Save changes
            await this.saveTransactions();
            await this.savePortfolio();
            
            return transaction;
        } catch (error) {
            console.error('Failed to sell stock:', error);
            throw error;
        }
    }

    // Update bond prices - no longer saves calculated values to portfolio
    async updateStockPrices(priceUpdates) {
        // This method is kept for compatibility but doesn't save calculated values
        // Values are calculated dynamically when needed
        console.log('Bond prices updated:', priceUpdates);
    }

    // Add stock to watchlist
    async addToWatchlist(symbol, name) {
        if (!this.portfolio.watchlist.some(item => item.symbol === symbol)) {
            this.portfolio.watchlist.push({
                symbol: symbol.toUpperCase(),
                name: name,
                addedAt: new Date().toISOString()
            });
            await this.savePortfolio();
        }
    }

    // Remove stock from watchlist
    async removeFromWatchlist(symbol) {
        this.portfolio.watchlist = this.portfolio.watchlist.filter(
            item => item.symbol !== symbol.toUpperCase()
        );
        await this.savePortfolio();
    }

    // Get portfolio summary with dynamic calculation
    getPortfolioSummary(currentBondPrice = null, accruedInterest = 0, asOf = null, marketTimestamp = null) {
        const holdings = this.getHoldingsArray(currentBondPrice, accruedInterest, asOf, marketTimestamp);
        const totalCost = holdings.reduce((sum, holding) => sum + holding.totalCost, 0);
        const totalValue = holdings.some(holding => holding.currentValue === null)
            ? null : holdings.reduce((sum, holding) => sum + holding.currentValue, 0);
        const totalGainLoss = totalValue === null ? null : totalValue - totalCost;
        const totalGainLossPercent = totalGainLoss === null ? null : (totalCost > 0 ? (totalGainLoss / totalCost) * 100 : 0);
        const round = value => value === null ? null : Number(value.toFixed(2));
        
        return {
            totalValue: round(totalValue),
            totalCost: round(totalCost),
            totalGainLoss: round(totalGainLoss),
            totalGainLossPercent: round(totalGainLossPercent),
            holdingsCount: holdings.length,
            watchlistCount: (this.portfolio.watchlist || []).length,
            cumulativeInterest: sumIncome('cumulativeInterest'),
            priceGainLoss: sumIncome('priceGainLoss'),
            costAdjustment: sumIncome('costAdjustment'),
            retainedCouponCash: sumIncome('retainedCouponCash'),
            incomeStatus: holdings.find(holding => holding.status !== 'available')?.status || 'available',
            incomeReasons: [...new Set(holdings.flatMap(holding => holding.reasons))],
            asOf: holdings[0]?.asOf || BondReturns.date(asOf || new Date()),
            paymentsConfirmedThrough: holdings[0]?.paymentsConfirmedThrough || null,
            pendingCouponDates: [...new Set(holdings.flatMap(holding => holding.pendingCouponDates))].sort()
        };

        function sumIncome(field) {
            return holdings.some(holding => holding[field] === null) ? null
                : round(holdings.reduce((sum, holding) => sum + holding[field], 0));
        }
    }

    // Get holdings array with dynamic calculation
    getHoldingsArray(currentBondPrice = null, accruedInterest = 0, asOf = null, marketTimestamp = null) {
        if (!this.portfolio) throw new Error('No portfolio is loaded');
        return Object.entries(this.portfolio.holdings).map(([symbol, holding]) =>
            this.calculateHoldingValues(holding, currentBondPrice, symbol || 'BOND', '企业债券基金', accruedInterest, asOf, marketTimestamp)
        ).sort((a, b) => (b.currentValue || 0) - (a.currentValue || 0));
    }

    // Get transactions array
    getTransactionsArray(limit = null) {
        const sorted = this.transactions.sort((a, b) => 
            new Date(b.date) - new Date(a.date)
        );
        return limit ? sorted.slice(0, limit) : sorted;
    }

    // Get transactions for specific symbol
    getTransactionsBySymbol(symbol) {
        return this.transactions.filter(t => t.symbol === symbol.toUpperCase())
            .sort((a, b) => new Date(b.date) - new Date(a.date));
    }

    // Update portfolio settings
    async updateSettings(settings) {
        this.portfolio.settings = { ...this.portfolio.settings, ...settings };
        await this.savePortfolio();
    }

    // Export portfolio data
    exportPortfolioData() {
        return {
            portfolio: this.portfolio,
            transactions: this.transactions,
            exportedAt: new Date().toISOString()
        };
    }

    // Get portfolio performance metrics
    getPerformanceMetrics(currentBondPrice = null, accruedInterest = 0) {
        const holdings = this.getHoldingsArray(currentBondPrice, accruedInterest);
        const summary = this.getPortfolioSummary(currentBondPrice, accruedInterest);
        
        return {
            totalValue: summary.totalValue,
            totalCost: summary.totalCost,
            totalGainLoss: summary.totalGainLoss,
            totalGainLossPercent: summary.totalGainLossPercent,
            topPerformers: holdings.slice(0, 5).map(h => ({
                symbol: h.symbol,
                gainLossPercent: h.gainLossPercent
            })),
            worstPerformers: holdings.sort((a, b) =>
                a.gainLossPercent - b.gainLossPercent
            ).slice(0, 5).map(h => ({
                symbol: h.symbol,
                gainLossPercent: h.gainLossPercent
            }))
        };
    }
}

// Pure cash-flow calculation; kept in this existing asset so a new public S3
// permission is unnecessary. Python parity is checked against shared fixtures.
class BondReturns {
    static terms = {
        XS3298830434: { isin: 'XS3298830434', couponRate: 11.8, interestStartDate: '2026-03-09', firstCouponDate: '2026-09-09', maturityDate: '2029-03-09', couponMonths: [3, 9], couponDay: 9 },
        XS3099012406: { isin: 'XS3099012406', couponRate: 11.88, interestStartDate: '2025-06-26', firstCouponDate: '2025-12-26', maturityDate: '2028-06-26', couponMonths: [6, 12], couponDay: 26 }
    };

    static money(value) {
        return Math.sign(value) * Math.floor(Math.abs(value) * 100 + 0.5 + 1e-8) / 100;
    }

    static number(value) {
        if ((typeof value !== 'number' && typeof value !== 'string') || String(value).trim() === '') throw new Error('invalid_number');
        const number = Number(value);
        if (!Number.isFinite(number)) throw new Error('invalid_number');
        return number;
    }

    static date(value) {
        if (value instanceof Date) value = value.toISOString();
        if (typeof value !== 'string' || !/^\d{4}-\d{2}-\d{2}(?:$|T)/.test(value)) throw new Error('invalid_date');
        const day = value.slice(0, 10);
        const parsed = new Date(day + 'T00:00:00Z');
        const timestamp = value.length > 10 && !/(?:Z|[+-]\d{2}:\d{2})$/i.test(value) ? value + 'Z' : value;
        if (!Number.isFinite(parsed.getTime()) || parsed.toISOString().slice(0, 10) !== day
            || value.length > 10 && !Number.isFinite(Date.parse(timestamp))) throw new Error('invalid_date');
        return value.length === 10 ? day : new Date(timestamp).toISOString().slice(0, 10);
    }

    static resolve(holding) {
        const identity = ['isin', 'symbol', 'issuer', 'couponRate', 'maturityDate', 'name'];
        const isin = identity.some(key => Object.prototype.hasOwnProperty.call(holding, key))
            ? String(holding.isin || '').trim().toUpperCase() : 'XS3298830434';
        const terms = this.terms[isin];
        if (!terms) throw new Error('unsupported_bond');
        const expected = isin === 'XS3298830434'
            ? { symbol: 'FTLNHD 11.8 03/09/29', issuer: 'New Metro Global Limited' }
            : { symbol: 'FUTLAN 11.88 06/26/28', issuer: 'SEAZEN GROUP LTD' };
        for (const key of ['symbol', 'issuer']) {
            if (holding[key] !== undefined && String(holding[key]).trim().replace(/\s+/g, ' ').toUpperCase() !== expected[key].toUpperCase()) throw new Error('conflicting_bond');
        }
        if (holding.couponRate !== undefined && this.number(holding.couponRate) !== terms.couponRate
            || holding.maturityDate !== undefined && holding.maturityDate !== terms.maturityDate) throw new Error('conflicting_bond');
        return terms;
    }

    static schedule(terms) {
        const dates = [];
        for (let year = Number(terms.firstCouponDate.slice(0, 4)); year <= Number(terms.maturityDate.slice(0, 4)); year++) {
            for (const month of terms.couponMonths) {
                const date = `${year}-${String(month).padStart(2, '0')}-${String(terms.couponDay).padStart(2, '0')}`;
                if (date >= terms.firstCouponDate && date <= terms.maturityDate) dates.push(date);
            }
        }
        return dates;
    }

    static days360(start, end) {
        const [y1, m1, rawD1] = start.split('-').map(Number);
        const [y2, m2, rawD2] = end.split('-').map(Number);
        const d1 = Math.min(rawD1, 30);
        const d2 = d1 === 30 && rawD2 === 31 ? 30 : rawD2;
        return (y2 - y1) * 360 + (m2 - m1) * 30 + d2 - d1;
    }

    static accrued(terms, day) {
        if (day < terms.interestStartDate || day >= terms.maturityDate) return 0;
        const start = [terms.interestStartDate, ...this.schedule(terms)].filter(date => date <= day).at(-1);
        return terms.couponRate * this.days360(start, day) / 360;
    }

    static calculate(holding, currentPrice = null, asOf = null, marketTimestamp = null) {
        const result = {
            status: 'invalid', reasons: [], asOf: null, purchaseDate: null,
            currentAccruedInterestPer100: null, purchaseAccruedInterestPer100: null,
            currentAccruedInterestAmount: null, purchaseAccruedInterestAmount: null,
            retainedCouponCash: null, cumulativeInterest: null, priceGainLoss: null,
            costAdjustment: null, currentValue: null, totalGainLoss: null,
            totalGainLossPercent: null, paymentsConfirmedThrough: null, pendingCouponDates: []
        };
        try {
            const day = this.date(asOf === null || asOf === undefined ? new Date() : asOf);
            result.asOf = day;
            const purchase = this.date(holding.purchaseDate);
            result.purchaseDate = purchase;
            const terms = this.resolve(holding);
            const nominal = this.number(holding.nominalPrincipal);
            const cost = this.number(holding.actualTradeAmount);
            const buyPrice = this.number(holding.avgCost);
            if (nominal <= 0 || cost < 0 || buyPrice < 0 || purchase < terms.interestStartDate
                || purchase >= terms.maturityDate || day < purchase) throw new Error('invalid_position');
            Object.assign(result, { asOf: day, purchaseDate: purchase });
            let price = currentPrice === null || currentPrice === undefined ? null : this.number(currentPrice);
            if (price !== null && price < 0) throw new Error('invalid_price');
            if (marketTimestamp && this.date(marketTimestamp.replace(' ', 'T')) > day) price = null;
            const accounting = holding.incomeAccounting;
            if (accounting === null || accounting === undefined) return { ...result, status: 'unconfigured', reasons: ['income_accounting_missing'] };
            if (accounting.version !== 1 || accounting.distributionPolicy !== 'retain_until_exit'
                || accounting.openingInterestSource !== 'contractual_30_360'
                || accounting.confirmationSource !== 'operator_confirmed_schedule'
                || !Array.isArray(accounting.couponPayments)) throw new Error('invalid_accounting');
            const through = this.date(accounting.paymentsConfirmedThrough);
            result.paymentsConfirmedThrough = through;
            const opening = this.number(accounting.purchaseAccruedInterestPer100);
            if (opening < 0 || Math.abs(opening - this.accrued(terms, purchase)) > 1e-8) throw new Error('opening_interest_mismatch');
            const schedule = this.schedule(terms);
            const redemption = accounting.redemption;
            let exit = null;
            let exitReceived = false;
            if (redemption) {
                if (redemption.status !== 'received') throw new Error('invalid_redemption');
                const date = this.date(redemption.date);
                const received = this.date(redemption.receivedDate);
                const principal = this.number(redemption.principalPer100);
                const interest = this.number(redemption.interestPer100);
                if (date <= purchase || date > terms.maturityDate || received < date || principal < 0 || interest < 0) throw new Error('invalid_redemption');
                if (date <= day) {
                    exit = { date, principal, interest };
                    exitReceived = received <= day && received <= through;
                }
            }
            let cash = 0;
            const seen = new Set();
            const receivedDates = new Set();
            for (const payment of accounting.couponPayments) {
                const scheduled = this.date(payment.scheduledDate);
                const amount = this.number(payment.amountPer100);
                if (payment.id !== `${terms.isin}:${scheduled}` || seen.has(scheduled)
                    || !schedule.includes(scheduled) || scheduled <= purchase
                    || !['received', 'scheduled', 'pending'].includes(payment.status) || payment.retained !== true
                    || Math.abs(amount - terms.couponRate / 2) > 1e-8) throw new Error('invalid_coupon_payment');
                seen.add(scheduled);
                if (payment.status !== 'received') continue;
                const received = this.date(payment.receivedDate);
                if (received < scheduled) throw new Error('invalid_coupon_payment');
                if (exit && scheduled > exit.date) throw new Error('coupon_after_redemption');
                if (exit && scheduled === exit.date && exit.interest > 0) throw new Error('duplicate_redemption_interest');
                if (received <= day && received <= through) {
                    cash += this.money(nominal * amount / 100);
                    receivedDates.add(scheduled);
                }
            }
            result.retainedCouponCash = this.money(cash);
            const end = exit ? exit.date : day < terms.maturityDate ? day : terms.maturityDate;
            const ai = exit ? 0 : this.accrued(terms, end);
            const openingAmount = nominal * opening / 100;
            const currentAmount = nominal * ai / 100;
            Object.assign(result, {
                currentAccruedInterestPer100: ai, purchaseAccruedInterestPer100: opening,
                currentAccruedInterestAmount: this.money(currentAmount), purchaseAccruedInterestAmount: this.money(openingAmount)
            });
            const due = schedule.filter(date => date > purchase && date <= end
                && !(exit && date === exit.date && exit.interest > 0));
            result.pendingCouponDates = due.filter(date => !receivedDates.has(date));
            const rawAdjustment = nominal * buyPrice / 100 + openingAmount - cost;
            result.costAdjustment = this.money(rawAdjustment);
            if (price !== null) result.priceGainLoss = this.money(nominal * (price - buyPrice) / 100);
            const redemptionInterest = exitReceived ? this.money(nominal * exit.interest / 100) : 0;
            if (!result.pendingCouponDates.length && !(exit && !exitReceived)) {
                result.cumulativeInterest = this.money(cash + redemptionInterest + currentAmount - openingAmount);
            }
            if ((day >= terms.maturityDate || exit) && !exitReceived) return { ...result, status: 'redemption_confirmation_required', reasons: ['redemption_not_confirmed'] };
            if (result.pendingCouponDates.length) return { ...result, status: 'pending_coupon_confirmation', reasons: ['coupon_receipt_not_confirmed'] };
            result.status = 'available';
            if (exitReceived) {
                result.priceGainLoss = this.money(nominal * (exit.principal - buyPrice) / 100);
                result.currentValue = this.money(cash + redemptionInterest + this.money(nominal * exit.principal / 100));
                result.reasons.push('redeemed_cash_replaces_bond_market_value');
            } else if (price !== null) {
                result.currentValue = this.money(nominal * price / 100 + currentAmount + cash);
            } else {
                result.reasons.push('market_price_unavailable');
            }
            if (result.currentValue !== null) {
                result.totalGainLoss = this.money(result.currentValue - cost);
                result.totalGainLossPercent = cost > 0 ? this.money(result.totalGainLoss / cost * 100) : null;
                // Reconcile independently rounded displayed components to total.
                result.costAdjustment = this.money(result.totalGainLoss - result.cumulativeInterest - result.priceGainLoss);
            }
            return result;
        } catch (error) {
            // Error text is fixed code from this pure module, never source data.
            const allowed = new Set(['invalid_number', 'invalid_date', 'unsupported_bond', 'conflicting_bond', 'invalid_position', 'invalid_price', 'invalid_accounting', 'opening_interest_mismatch', 'invalid_redemption', 'invalid_coupon_payment', 'coupon_after_redemption', 'duplicate_redemption_interest']);
            return { ...result, status: 'invalid', reasons: [allowed.has(error.message) ? error.message : 'invalid_accounting'],
                retainedCouponCash: null, cumulativeInterest: null, priceGainLoss: null, costAdjustment: null,
                currentValue: null, totalGainLoss: null, totalGainLossPercent: null };
        }
    }
}

// Export for use in other files
if (typeof module !== 'undefined' && module.exports) {
    module.exports = PortfolioManager;
    module.exports.BondReturns = BondReturns;
} else if (typeof window !== 'undefined') {
    window.PortfolioManager = PortfolioManager;
    window.BondReturns = BondReturns;
}
