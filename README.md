# Stock Analyzer

A personal web app for tracking stocks I'm interested in from a value investing perspective.

## Current features

**Price & returns**
- Last Price, Change %, 6 Month Return, 1 Year Return

**Financials (auto-refreshed daily / monthly)**
- Revenue TTM, Earnings TTM, Net Profit Margin
- Free Cash Flow TTM, Cash Conversion Ratio
- P/FCF, P/E, ROIC (Return on Invested Capital)
- Revenue Growth (3yr CAGR), Earnings Growth (3yr CAGR)

**Analyst data**
- EPS Growth (1yr analyst consensus)
- 12 Month Price Target, Upside/Downside %
- Analyst Consensus Rating

**Manual inputs** (click any cell to edit, saved permanently)
- Buffett Buy Price and the date it was calculated
- AS Bear Case (Alphaspread bear case value)
- Chance of 10x

**Calculated automatically**
- Gap from Buffett Buy Price — `(buffett_buy_price - price) / price`: positive = stock is below buy price (green), negative = above (red)
- Gap from AS Bear Case — `(as_bear_case - price) / price`: positive = stock is below bear case (green), negative = above (red)
- P/FCF (Market Cap ÷ FCF)

**Home page** (`/`)
- Mission statement and ticker search box
- Top 6 gainers and top 6 losers for the day — cards showing price, change %, analyst target, Buffett buy price (6 columns on desktop, 2×3 on tablet, 3×2 on mobile)
- Watchlist preview: top 15 stocks by biggest discount to analyst price target — 9 columns (Ticker, Price, Change %, P/FCF, Analyst Target, Gap to Target, Gap to Buffett, Gap to AS Bear Case, Score)
- Preview table sortable by any column
- All data served from Supabase cache — loads instantly

**Watchlist** (`/watchlist`)
- The same 9 columns as the home-page preview (Ticker, Price, Change %, P/FCF, Analyst Target, Gap to Target, Gap to Buffett, Gap to AS Bear, Score) — but for **all** tickers
- Default sort: alphabetical by ticker
- Sort by any column — click header to sort ascending, click again for descending
- Column headers float (stay pinned under the nav bar) while scrolling
- Click any ticker to open its stock detail page
- Add ticker: enter a symbol and click Add. The request is **synchronous** — the server inserts the ticker and scrapes all its data (daily + fundamentals, including Score) *before* responding, so a loading overlay ("Loading data for TICKER…", up to ~10s) stays on screen the whole time and the page only reloads once the data is ready (it never refreshes to empty values). The ticker also appears in Raw Data, since both read the same table.
- Remove a ticker: click the trash icon to the left of its symbol (with a confirm). Because Watchlist and Raw Data share one table, it's deleted from both.
- Served from the Supabase cache — loads instantly

**Raw Data** (`/raw-data`)
- The full ~30-column table — everything scraped and calculated per ticker
- Default sort: alphabetical by ticker
- Sort by any column — click header to sort ascending, click again for descending
- Ticker column and header row stay frozen when scrolling
- Refresh All button — re-scrapes all tickers, prioritising the stalest fundamentals first
  - Runs in the background — page loads instantly from cache, reload to see progress
  - Each ticker runs daily + fundamentals together so rows become fully complete as they finish (~3 rows every 15 seconds)
  - Scores and all new columns update automatically with each refresh
  - Fundamentals refresh automatically if older than 30 days
- Per-ticker refresh button (↻)
- Add and remove tickers
- Prices and price-driven fields (P/E, upside, score, etc.) auto-refresh when you open any list page — but only during US market hours (Mon–Fri 9:30–16:00 ET) and only if the cached value is >60 min old. Outside market hours you see the last close. The refresh runs in the background, so it never slows page load.
- Click any ticker to open a stock detail page
- Columns include: Price, Change %, 6M/1Y Return, Mkt Cap, Revenue, Earnings, Net Margin, FCF, Cash Conv., P/FCF, P/E, ROIC, Rev Growth, Earn Growth, EPS Growth, Price Target, Upside %, Analyst Rating, Buffett Buy Price, Gap from Buffett, AS Bear Case, Gap from AS Bear, Chance of 10x, FCF Yield, FCF Growth (3yr), LT Debt/FCF, Shares CAGR (3yr), Div Yield, Div Growth, 5Y Return, Score, Insider Buys, Insider $ (M)

**Stock detail page** (click any ticker or use Analyze Stock)
- **Business quality:** ROIC
- **Growth:** Revenue Growth, Net Income Growth, FCF Growth (all 3yr CAGR)
- **Risk & shareholder treatment:** LT Debt / 5yr avg FCF, Shares Outstanding CAGR (3yr)
- **Valuation:** FCF Yield, P/E, PEG (computed dynamically from P/E ÷ EPS growth), Dividend Yield, Dividend Growth CAGR, Buffett Buy Price, AS Bear Case
- **DCF intrinsic value:** Bear, Base, and Bull case tiles — each shows intrinsic value per share, % upside vs current price, and the assumptions used (g / d / tg)
- **Wall Street view:** Analyst Rating, 12M Price Target (with % upside), 5Y Return with CAGR, Insider Buying (6mo) — # of distinct insider buyers (main) + total $ bought (sub), green when buys ≥ threshold or $ ≥ threshold
- **Investment Score** (x/20) shown in the header — passes/fails each criterion against your thresholds (one criterion per scored tile)
- Search any ticker directly (not just your watchlist)
- Metrics highlighted green/red based on configurable thresholds
- All dollar values formatted with comma separators

**Navigation menu**
- Watchlist: the 9-column table of all tickers (`/watchlist`)
- Analyze: search any ticker directly from the nav bar without going through the watchlist (search box shows NVDA as the example ticker)
- Settings → Financial Thresholds: set your own green/red thresholds for the detail-page metrics (includes Analyst Target Upside, plus Insider Buys and Insider $ which turn the Insider Buying tile green)
- Settings → DCF Settings: configure discount rate, Stage 1 length, Stage 1 growth rate, and terminal growth rate for each of the 3 DCF scenarios
- Settings → Raw Data: the full ~30-column table (`/raw-data`)
- Settings → Raw Data → Upload CSV: bulk-add tickers or update Buffett Buy Price, BPP Date, and AS Bear Case from a CSV file (shown nested under Raw Data in the menu)

**Theme**
- Navy/Gold dark theme defined in `static/StockAnalyzerTheme.css`
- Color palette:
  - Page background: `#0F1B2D` (deep navy)
  - Cards / table background: `#1A2B45` (medium navy)
  - Hover / selected rows: `#243A5C` (lighter navy)
  - Body text: `#F1F5F9` (near white)
  - Labels / muted text: `#94A3B8` (slate grey)
  - Gains / good metrics: `#34D399` (green)
  - Losses / bad metrics: `#F87171` (red)
  - Buttons / highlights: `#D4A64A` (gold)
  - Borders: `#2C4166`
- CSS variables are defined under `:root {}` so the whole palette can be swapped by editing one file

## Branches & deployment

| Branch | Render service | Status |
|--------|---------------|--------|
| `main` | [stock-watchlist-ir68.onrender.com](https://stock-watchlist-ir68.onrender.com) | Active — Render auto-deploys on push |

`main` is the only branch. The old `stock-analysis-scraper` branch was merged into `main` and deleted (both on GitHub and locally) — all its work lives in `main`.

## Tech stack

- **Backend:** Python + Flask
- **Data:** stockanalysis.com (HTML scraping + internal JSON API); OpenInsider (HTTP scrape) for insider purchases
- **Database:** Supabase (Postgres) — caches scraped data, stores manual inputs
- **Frontend:** Jinja2 templates + vanilla JS
- **Hosting:** Render (auto-deploys from `main` on GitHub)

*Built as a learning project using Python, Flask, and Supabase.*
