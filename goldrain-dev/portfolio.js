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
    calculateHoldingValues(holding, currentPrice, symbol = 'BOND', name = '企业债券基金', accruedInterest = 0) {
        const nominalPrincipal = Number(holding.nominalPrincipal);
        const totalCost = Number(holding.actualTradeAmount);
        const hasPrice = currentPrice !== null && currentPrice !== undefined;
        const price = hasPrice ? Number(currentPrice) : null;
        const interest = Number(accruedInterest);
        if (hasPrice && (currentPrice === '' || !Number.isFinite(price) || price < 0)) {
            throw new Error('Invalid bond price');
        }
        if (!Number.isFinite(interest)) throw new Error('Invalid accrued interest');

        // Bond prices and accrued interest are quoted per $100 face value.
        // The legacy shares field in the source files is deliberately not used.
        const currentValue = hasPrice ? nominalPrincipal * (price + interest) / 100 : null;
        const gainLoss = currentValue === null ? null : currentValue - totalCost;
        const gainLossPercent = gainLoss === null ? null : (totalCost > 0 ? (gainLoss / totalCost) * 100 : 0);
        const round = value => value === null ? null : Number(value.toFixed(2));

        return {
            symbol: symbol,
            name: name,
            nominalPrincipal,
            actualTradeAmount: totalCost,
            avgCost: holding.avgCost,
            purchaseDate: holding.purchaseDate,
            currentPrice: price,
            accruedInterest: interest,
            totalCost: round(totalCost),
            currentValue: round(currentValue),
            gainLoss: round(gainLoss),
            gainLossPercent: round(gainLossPercent),
            lastUpdated: new Date().toISOString()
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
    getPortfolioSummary(currentBondPrice = null, accruedInterest = 0) {
        const holdings = this.getHoldingsArray(currentBondPrice, accruedInterest);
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
            watchlistCount: (this.portfolio.watchlist || []).length
        };
    }

    // Get holdings array with dynamic calculation
    getHoldingsArray(currentBondPrice = null, accruedInterest = 0) {
        if (!this.portfolio) throw new Error('No portfolio is loaded');
        return Object.entries(this.portfolio.holdings).map(([symbol, holding]) =>
            this.calculateHoldingValues(holding, currentBondPrice, symbol || 'BOND', '企业债券基金', accruedInterest)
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

// Export for use in other files
if (typeof module !== 'undefined' && module.exports) {
    module.exports = PortfolioManager;
} else if (typeof window !== 'undefined') {
    window.PortfolioManager = PortfolioManager;
}
