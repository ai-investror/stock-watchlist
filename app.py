from flask import Flask, render_template, request, redirect, url_for, jsonify
import csv, io
from supabase import create_client
from bs4 import BeautifulSoup
from concurrent.futures import ThreadPoolExecutor
from dotenv import load_dotenv
from datetime import datetime, date, timezone, time, timedelta
from zoneinfo import ZoneInfo
import requests
import re
import os
import threading

load_dotenv()

app = Flask(__name__)
supabase = create_client(os.environ['SUPABASE_URL'], os.environ['SUPABASE_KEY'])

@app.template_filter('money')
def money_filter(value):
    try:
        return f"${float(value):,.2f}"
    except (TypeError, ValueError):
        return '—'

@app.template_filter('numfmt')
def numfmt_filter(value):
    try:
        return f"{float(value):,.3f}"
    except (TypeError, ValueError):
        return '—'

SA_BASE = 'https://stockanalysis.com/stocks'
SA_API  = 'https://stockanalysis.com/api/symbol/s'
HEADERS = {
    'User-Agent': 'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 '
                  '(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
}
FUNDAMENTAL_REFRESH_DAYS = 30

THRESHOLD_DEFS = [
    {'key': 'roic',        'label': 'ROIC',                     'default': 15, 'unit': '%', 'direction': 'min'},
    {'key': 'rev_growth',  'label': 'Revenue Growth (3yr)',      'default': 5,  'unit': '%', 'direction': 'min'},
    {'key': 'earn_growth', 'label': 'Net Income Growth (3yr)',   'default': 5,  'unit': '%', 'direction': 'min'},
    {'key': 'fcf_growth',  'label': 'FCF Growth (3yr)',          'default': 0,  'unit': '%', 'direction': 'min'},
    {'key': 'lt_liab_fcf', 'label': 'LT Debt / 5yr avg FCF',    'default': 5,  'unit': 'x', 'direction': 'max'},
    {'key': 'shares_cagr', 'label': 'Shares Outstanding CAGR',  'default': 0,  'unit': '%', 'direction': 'max'},
    {'key': 'fcf_yield',   'label': 'FCF Yield',                 'default': 4,  'unit': '%', 'direction': 'min'},
    {'key': 'pe',          'label': 'P/E',                       'default': 25, 'unit': 'x', 'direction': 'max'},
    {'key': 'peg',         'label': 'PEG',                       'default': 1,  'unit': 'x', 'direction': 'max'},
    {'key': 'div_yield',   'label': 'Dividend Yield',            'default': 0,  'unit': '%', 'direction': 'min'},
    {'key': 'div_growth',  'label': 'Dividend Growth',           'default': 0,  'unit': '%', 'direction': 'min'},
    {'key': 'return_5y',   'label': '5Y Return',                 'default': 0,  'unit': '%', 'direction': 'min'},
    {'key': 'upside_pct',  'label': 'Analyst Target Upside',     'default': 10, 'unit': '%',  'direction': 'min'},
    {'key': 'insider_buys',  'label': 'Insider Buys (6mo)',      'default': 2,  'unit': '',   'direction': 'min'},
    {'key': 'insider_usd_m', 'label': 'Insider $ Bought (6mo)',  'default': 1,  'unit': '$M', 'direction': 'min'},
]


# ── Number helpers ────────────────────────────────────────────────────────────

def safe_round(val, decimals=2):
    try:
        return round(float(val), decimals) if val is not None else None
    except Exception:
        return None

def m_float(s):
    """Parse a millions-denominated string to a plain float (stays in millions)."""
    if not s or str(s).strip() in ('-', ''):
        return None
    try:
        return float(str(s).replace(',', '').strip())
    except Exception:
        return None

def m_to_b(s):
    """Parse a millions-denominated string and convert to billions for storage."""
    f = m_float(s)
    return f / 1000 if f is not None else None

def parse_bm(s):
    """Parse a B/M/T-suffixed overview string to billions.
    '11.28B-28%' → 11.28,  '596.52M' → 0.597,  '3.3T' → 3300"""
    if not s or str(s).strip() in ('-', 'n/a', ''):
        return None
    try:
        m = re.match(r'^(-?[\d.]+)([BMKT]?)', str(s).strip().replace(',', ''))
        if not m:
            return None
        val, suffix = float(m.group(1)), m.group(2)
        if suffix == 'T': return val * 1000
        if suffix == 'B': return val
        if suffix == 'M': return val / 1000
        if suffix == 'K': return val / 1_000_000
        return val
    except Exception:
        return None

def parse_pct(s):
    """'8.2%' → 8.2,  '-1.27%' → -1.27,  'Pro' → None"""
    if not s or str(s).strip() in ('-', 'Pro', ''):
        return None
    try:
        return float(str(s).replace('%', '').replace('+', '').strip())
    except Exception:
        return None

def parse_float(s):
    if not s or str(s).strip() in ('-', 'n/a', ''):
        return None
    try:
        return float(str(s).replace(',', '').strip())
    except Exception:
        return None


# ── HTTP helpers ──────────────────────────────────────────────────────────────

def sa_fetch(url):
    try:
        r = requests.get(url, headers=HEADERS, timeout=12)
        if r.status_code == 200:
            return BeautifulSoup(r.text, 'html.parser')
        print(f"HTTP {r.status_code}: {url}")
    except Exception as e:
        print(f"Fetch error {url}: {e}")
    return None

def sa_api(url):
    try:
        r = requests.get(url, headers=HEADERS, timeout=12)
        if r.status_code == 200:
            j = r.json()
            return j.get('data') if isinstance(j, dict) else j
    except Exception as e:
        print(f"API error {url}: {e}")
    return None

# OpenInsider has no API and broken HTTPS — fetch the per-ticker page over plain HTTP.
OPENINSIDER_BASE = 'http://openinsider.com'

def scrape_insider(ticker, months=6):
    """(# distinct insiders buying, total $ bought) over the trailing window,
    from OpenInsider purchases. Returns (None, None) on any failure."""
    try:
        r = requests.get(f'{OPENINSIDER_BASE}/{ticker}', headers=HEADERS, timeout=12)
        if r.status_code != 200:
            return None, None
        table = BeautifulSoup(r.text, 'html.parser').find('table', class_='tinytable')
        body = table.find('tbody') if table else None
        if not body:
            return None, None
        cutoff = datetime.now() - timedelta(days=months * 30)
        buyers, total_usd = set(), 0.0
        for tr in body.find_all('tr'):
            cells = [td.get_text(strip=True) for td in tr.find_all('td')]
            if len(cells) < 12:
                continue
            trade_date, insider, ttype, value = cells[2], cells[4], cells[6], cells[11]
            if not ttype.startswith('P'):          # Purchases only
                continue
            try:
                if datetime.strptime(trade_date, '%Y-%m-%d') < cutoff:
                    continue
            except ValueError:
                continue
            buyers.add(insider)
            total_usd += abs(float(re.sub(r'[^0-9.\-]', '', value) or 0))
        return len(buyers), round(total_usd, 2)
    except Exception as e:
        print(f"Insider error {ticker}: {e}")
        return None, None

def build_insider_tile(row, thresholds):
    """Shape cached insider values + green flag for display (buys >= T or $ >= T)."""
    buyers = row.get('insider_buyers')
    usd = row.get('insider_buy_usd')
    usd_m = (usd / 1e6) if usd is not None else None
    has_data = buyers is not None or usd is not None
    green = has_data and ((buyers or 0) >= thresholds.get('insider_buys', 2)
                          or (usd_m or 0) >= thresholds.get('insider_usd_m', 1))
    return {'buyers': buyers, 'usd_m': usd_m, 'green': green, 'has_data': has_data}


# ── Table parsing ─────────────────────────────────────────────────────────────

def parse_kv(soup):
    """Parse all tables as flat key→value pairs, no header row skipped.
    Used for the overview page where Market Cap is the very first row."""
    result = {}
    for table in soup.find_all('table'):
        for row in table.find_all('tr'):
            cols = row.find_all(['th', 'td'])
            if len(cols) >= 2:
                result[cols[0].get_text(strip=True)] = cols[1].get_text(strip=True)
    return result

def parse_tables(soup):
    """Return list of (header_list, row_dict) for every <table> on the page."""
    result = []
    for table in soup.find_all('table'):
        rows = table.find_all('tr')
        header, data, first = [], {}, True
        for row in rows:
            cols = row.find_all(['th', 'td'])
            if not cols:
                continue
            if first:
                header = [c.get_text(strip=True) for c in cols]
                first = False
                continue
            label = cols[0].get_text(strip=True)
            data[label] = [c.get_text(strip=True) for c in cols[1:]]
        result.append((header, data))
    return result

def tbl_row(tables, key):
    """Exact key lookup across all tables — returns the values list."""
    for _, data in tables:
        if key in data:
            return data[key]
    return None

def tbl_val(tables, key, col=0):
    """Return a single cell value (default first column) from an exact-match row."""
    r = tbl_row(tables, key)
    return r[col] if r and len(r) > col else None

def find_data_row(tables, prefix):
    """Find the value row for a metric like 'Revenue', skipping pure-percent rows.
    StockAnalysis merges the label with its sub-label, e.g. 'RevenueRevenue Growth',
    so we match by prefix and exclude rows whose first value is a percentage."""
    for _, data in tables:
        for k, v in data.items():
            if k.startswith(prefix) and v and not v[0].endswith('%'):
                return v
    return None


# ── Staleness checks ──────────────────────────────────────────────────────────

# Daily prices auto-refresh only during US market hours (Mon-Fri 9:30-16:00 ET),
# and only when the cached value is older than this many minutes.
ET = ZoneInfo('America/New_York')
MARKET_OPEN = time(9, 30)
MARKET_CLOSE = time(16, 0)
DAILY_MAX_AGE_MIN = 60

def _daily_stale(updated_iso, now_et):
    if not updated_iso:
        return True  # never fetched → refresh anytime
    if now_et.weekday() > 4:            # Sat/Sun
        return False
    if not (MARKET_OPEN <= now_et.time() < MARKET_CLOSE):
        return False                    # outside 9:30-16:00 ET
    try:
        u = datetime.fromisoformat(updated_iso.replace('Z', '+00:00'))
    except Exception:
        return True
    age_min = (now_et - u).total_seconds() / 60
    return age_min > DAILY_MAX_AGE_MIN

def is_stale_daily(item):
    return _daily_stale(item.get('daily_updated_at'), datetime.now(ET))

def is_stale_fundamentals(item):
    updated = item.get('fundamentals_updated_at')
    if not updated:
        return True
    try:
        days_old = (date.today() - datetime.fromisoformat(updated.replace('Z', '+00:00')).date()).days
        return days_old > FUNDAMENTAL_REFRESH_DAYS
    except Exception:
        return True

def load_watchlist():
    return supabase.table('watchlist').select('*').execute().data


# ── Daily refresh ─────────────────────────────────────────────────────────────
# Fetches: price, change%, mkt cap, PE, analyst rating, price target, 6M/1Y returns

def refresh_daily(item, thresholds=None, dcf_settings=None):
    ticker = item['ticker']
    try:
        soup = sa_fetch(f'{SA_BASE}/{ticker.lower()}/')
        if not soup:
            return

        # Company name from page title: "Domino's Pizza (DPZ) Stock..."
        company_name = ticker
        title_tag = soup.find('title')
        if title_tag:
            m = re.match(r'^(.+?)\s*\(', title_tag.get_text())
            if m:
                company_name = m.group(1).strip()

        # Current price — large bold div unique to the price display
        price = None
        price_tag = soup.find('div', class_=lambda c: c and 'text-4xl' in c and 'font-bold' in c)
        if price_tag:
            try:
                price = float(price_tag.get_text(strip=True).replace(',', ''))
            except Exception:
                pass

        # Change % — "(+1.23%)" or "(-1.23%)" sits near the price element
        change_pct = None
        if price_tag and price_tag.parent:
            for sib in price_tag.parent.find_all(['span', 'div']):
                m = re.search(r'\(([+-]?[\d.]+)%\)', sib.get_text(strip=True))
                if m:
                    change_pct = safe_round(float(m.group(1)), 2)
                    break

        # Overview stats — parse_kv reads every row including Market Cap (first row)
        kv = parse_kv(soup)

        mkt_cap        = safe_round(parse_bm(kv.get('Market Cap')), 3)
        pe             = safe_round(parse_float(kv.get('PE Ratio')), 1)
        analyst_rating = kv.get('Analysts')

        # Price target: "380.64 (+11.6%)" → price_target=380.64, upside_pct=11.6
        price_target = upside_pct = None
        pt_str = kv.get('Price Target') or ''
        m = re.match(r'\$?([\d,.]+)\s*\(([+-][\d.]+)%\)', pt_str)
        if m:
            price_target = safe_round(float(m.group(1).replace(',', '')), 2)
            upside_pct   = safe_round(float(m.group(2)), 1)

        # Dividend yield from overview
        div_yield = None
        div_str = kv.get('Dividend') or ''
        m2 = re.search(r'\(([\d.]+)%\)', div_str)
        if m2:
            div_yield = safe_round(float(m2.group(1)), 2)
        elif div_str:
            div_yield = safe_round(parse_pct(div_str), 2)

        # History: 6M, 1Y, and 5Y returns (all from same 5Y monthly API call)
        return_6m = return_1y = return_5y = return_5y_cagr = None
        hist = sa_api(f'{SA_API}/{ticker}/history?range=5Y&period=Monthly')
        if hist and len(hist) >= 2:
            c0, c_old = hist[0].get('c'), hist[-1].get('c')
            if c0 and c_old and c_old > 0:
                return_5y = safe_round((c0 - c_old) / c_old * 100, 1)
                n_years = len(hist) / 12
                return_5y_cagr = safe_round(((c0 / c_old) ** (1 / n_years) - 1) * 100, 1)
            if len(hist) >= 13:
                c6, c12 = hist[6].get('c'), hist[12].get('c')
                if c0 and c6:
                    return_6m = safe_round((c0 - c6) / c6 * 100, 1)
                if c0 and c12:
                    return_1y = safe_round((c0 - c12) / c12 * 100, 1)

        # FCF yield — recomputed with fresh mkt_cap + cached FCF
        fcf_val = item.get('fcf')
        fcf_yield = safe_round((fcf_val / mkt_cap) * 100, 1) if (fcf_val and mkt_cap and mkt_cap > 0) else None

        # PEG — computed dynamically from daily PE + cached EPS growth
        eps_g = item.get('eps_growth_1yr')
        peg = safe_round(pe / eps_g, 2) if (pe and eps_g and eps_g > 0) else None

        # Investment score from combined current state
        combined = dict(item)
        combined.update({
            'price': price, 'pe': pe, 'mkt_cap': mkt_cap,
            'analyst_rating': analyst_rating, 'upside_pct': upside_pct,
            'div_yield': div_yield, 'return_5y': return_5y,
            'fcf_yield': fcf_yield, 'peg': peg,
        })
        if thresholds is None:
            thresholds = load_thresholds()
        if dcf_settings is None:
            dcf_settings = load_dcf_settings()
        colors = compute_metric_colors(combined, thresholds)
        manual = {
            'buffett_buy_price': combined.get('buffett_buy_price'),
            'as_bear_case':      combined.get('as_bear_case'),
        }
        dcfs = {
            case: calc_dcf(
                fcf_val, mkt_cap, price,
                dcf_settings[case]['discount'], dcf_settings[case]['stage1_years'],
                dcf_settings[case]['stage1_growth'], dcf_settings[case]['terminal_growth'],
            )
            for case in DCF_CASES
        }
        insider_green = build_insider_tile(combined, thresholds)['green']
        score_passed, score_total = compute_investment_score(colors, combined, manual, dcfs, insider_green)

        supabase.table('watchlist').update({
            'company_name':    company_name,
            'price':           price,
            'change_pct':      change_pct,
            'mkt_cap':         mkt_cap,
            'pe':              pe,
            'price_target':    price_target,
            'upside_pct':      upside_pct,
            'analyst_rating':  analyst_rating,
            'div_yield':       div_yield,
            'return_6m':       return_6m,
            'return_1y':       return_1y,
            'return_5y':       return_5y,
            'return_5y_cagr':  return_5y_cagr,
            'fcf_yield':       fcf_yield,
            'score_passed':    score_passed,
            'score_total':     score_total,
            'daily_updated_at': datetime.now(timezone.utc).isoformat(),
        }).eq('ticker', ticker).execute()
        print(f"Daily OK: {ticker} score={score_passed}/{score_total}")
    except Exception as e:
        print(f"Daily error {ticker}: {e}")


# ── Monthly refresh ───────────────────────────────────────────────────────────
# Fetches: revenue, net income, FCF, ROIC, growth rates, EPS analyst estimate

def refresh_fundamentals(item):
    ticker = item['ticker']
    try:
        data = {
            'revenue': None, 'net_income': None, 'net_margin': None,
            'fcf': None, 'cash_conversion': None, 'roic': None,
            'rev_growth_3yr': None, 'earn_growth_3yr': None, 'eps_growth_1yr': None,
            'fcf_growth_3yr': None, 'shares_cagr_3yr': None, 'lt_liab_to_fcf': None,
            'div_growth_10yr': None, 'div_growth_years': None, 'fcf_yield': None,
        }

        def fetch_income():
            soup = sa_fetch(f'{SA_BASE}/{ticker.lower()}/financials/')
            if not soup:
                return
            tables = parse_tables(soup)
            rev_row = find_data_row(tables, 'Revenue')
            ni_row  = find_data_row(tables, 'Net Income')
            oi_row  = find_data_row(tables, 'Operating Income')
            if rev_row:
                data['revenue'] = safe_round(m_to_b(rev_row[0]), 3)
                if len(rev_row) >= 5:
                    r_new, r_old = m_float(rev_row[1]), m_float(rev_row[4])
                    if r_new and r_old and r_old > 0:
                        data['rev_growth_3yr'] = safe_round(((r_new / r_old) ** (1/3) - 1) * 100, 1)
            if ni_row:
                data['net_income'] = safe_round(m_to_b(ni_row[0]), 3)
                if len(ni_row) >= 5:
                    e_new, e_old = m_float(ni_row[1]), m_float(ni_row[4])
                    if e_new and e_old and e_old > 0 and e_new > 0:
                        data['earn_growth_3yr'] = safe_round(((e_new / e_old) ** (1/3) - 1) * 100, 1)
            if oi_row:
                data['_oi_m'] = m_float(oi_row[0])

        def fetch_cashflow():
            soup = sa_fetch(f'{SA_BASE}/{ticker.lower()}/financials/cash-flow-statement/')
            if not soup:
                return
            tables = parse_tables(soup)
            fcf_row = tbl_row(tables, 'Free Cash Flow')
            tax_row = tbl_row(tables, 'Cash Income Tax Paid')
            if fcf_row:
                data['fcf'] = safe_round(m_to_b(fcf_row[0]), 3)
                if len(fcf_row) >= 5:
                    f_new, f_old = m_float(fcf_row[1]), m_float(fcf_row[4])
                    if f_new and f_old and f_old > 0 and f_new > 0:
                        data['fcf_growth_3yr'] = safe_round(((f_new / f_old) ** (1/3) - 1) * 100, 1)
                fcf_vals = [m_float(fcf_row[i]) for i in range(1, min(6, len(fcf_row)))]
                valid_fcf = [v for v in fcf_vals if v is not None]
                if valid_fcf:
                    data['_fcf_5yr_avg_m'] = sum(valid_fcf) / len(valid_fcf)
            if tax_row:
                for v in tax_row:
                    f = m_float(v)
                    if f is not None:
                        data['_tax_m'] = f
                        break

        def fetch_balance():
            soup = sa_fetch(f'{SA_BASE}/{ticker.lower()}/financials/balance-sheet/')
            if not soup:
                return
            tables = parse_tables(soup)
            data['_debt_m']   = m_float(tbl_val(tables, 'Total Debt'))
            data['_equity_m'] = m_float(tbl_val(tables, "Shareholders' Equity"))
            data['_cash_m']   = m_float(tbl_val(tables, 'Cash & Equivalents'))
            lt_liab = m_float(tbl_val(tables, 'Long-Term Debt'))
            if lt_liab is not None:
                data['_lt_liab_m'] = lt_liab
            shares_row = None
            for label in ('Total Common Shares Outstanding', 'Filing Date Shares Outstanding',
                          'Shares Outstanding', 'Common Shares Outstanding'):
                shares_row = tbl_row(tables, label)
                if shares_row:
                    break
            if shares_row and len(shares_row) >= 4:
                s_new = m_float(shares_row[0])
                s_old = m_float(shares_row[3])
                if s_new and s_old and s_old > 0:
                    data['shares_cagr_3yr'] = safe_round(((s_new / s_old) ** (1/3) - 1) * 100, 1)

        def fetch_forecast():
            soup = sa_fetch(f'{SA_BASE}/{ticker.lower()}/forecast/')
            if not soup:
                return
            tables = parse_tables(soup)
            for header, tbl_data in tables:
                if header and header[0] == 'EPS Growth':
                    avg = tbl_data.get('Avg', [])
                    if avg:
                        data['eps_growth_1yr'] = safe_round(parse_pct(avg[0]), 1)
                    break

        def fetch_dividends():
            soup = sa_fetch(f'{SA_BASE}/{ticker.lower()}/dividend/')
            if not soup:
                return
            tables = parse_tables(soup)
            for header, tbl_data in tables:
                if not header or 'CashAmount' not in header:
                    continue
                cash_idx = header.index('CashAmount') - 1
                annual = {}
                for date_str, vals in tbl_data.items():
                    yr_m = re.search(r'\b(20\d{2})\b', date_str)
                    if yr_m and len(vals) > cash_idx:
                        yr = int(yr_m.group(1))
                        amt = parse_float(str(vals[cash_idx]).replace('$', ''))
                        if amt:
                            annual[yr] = annual.get(yr, 0) + amt
                if len(annual) < 2:
                    break
                years = sorted(annual.keys(), reverse=True)
                recent_yr, old_yr = years[0], years[-1]
                n = recent_yr - old_yr
                if annual[recent_yr] and annual[old_yr] and annual[old_yr] > 0 and n > 0:
                    data['div_growth_10yr'] = safe_round(((annual[recent_yr] / annual[old_yr]) ** (1/n) - 1) * 100, 1)
                    data['div_growth_years'] = n
                break

        with ThreadPoolExecutor(max_workers=5) as ex:
            for f in [fetch_income, fetch_cashflow, fetch_balance, fetch_forecast, fetch_dividends]:
                ex.submit(f)

        # Net margin
        if data['revenue'] and data['net_income'] and data['revenue'] > 0:
            data['net_margin'] = safe_round((data['net_income'] / data['revenue']) * 100, 1)

        # Cash conversion
        if data['fcf'] and data['net_income'] and data['net_income'] != 0:
            data['cash_conversion'] = safe_round((data['fcf'] / data['net_income']) * 100, 1)

        # ROIC
        oi  = data.pop('_oi_m', None)
        tax = data.pop('_tax_m', None)
        ni  = data['net_income']
        debt, equity, cash = data.pop('_debt_m', None), data.pop('_equity_m', None), data.pop('_cash_m', None)
        if all(x is not None for x in [oi, tax, ni, debt, equity, cash]):
            ni_m     = ni * 1000
            denom    = ni_m + tax
            tax_rate = min(max(tax / denom, 0), 0.5) if denom > 0 else 0.21
            nopat    = oi * (1 - tax_rate)
            ic       = debt + equity - cash
            if ic != 0:
                data['roic'] = safe_round((nopat / ic) * 100, 1)

        # LT Debt / 5yr avg FCF
        lt_liab = data.pop('_lt_liab_m', None)
        fcf_avg = data.pop('_fcf_5yr_avg_m', None)
        if lt_liab is not None and fcf_avg and fcf_avg > 0:
            data['lt_liab_to_fcf'] = safe_round(lt_liab / fcf_avg, 1)

        # FCF yield — computed with cached mkt_cap (fresh value arrives on next daily refresh)
        mkt_cap_val = item.get('mkt_cap')
        if data.get('fcf') and mkt_cap_val and mkt_cap_val > 0:
            data['fcf_yield'] = safe_round((data['fcf'] / mkt_cap_val) * 100, 1)

        buyers, buy_usd = scrape_insider(ticker)
        data['insider_buyers']  = buyers
        data['insider_buy_usd'] = buy_usd

        data['fundamentals_updated_at'] = datetime.now(timezone.utc).isoformat()
        supabase.table('watchlist').update(data).eq('ticker', ticker).execute()
        print(f"Fundamentals OK: {ticker}")
    except Exception as e:
        print(f"Fundamentals error {ticker}: {e}")


# ── DCF helpers ───────────────────────────────────────────────────────────────

DCF_CASES = ['bear', 'base', 'bull']
DCF_FIELDS = [
    {'key': 'discount',        'label': 'Discount Rate',        'default': 10, 'unit': '%'},
    {'key': 'stage1_years',    'label': 'Stage 1 Length',       'default': 5,  'unit': 'yrs'},
    {'key': 'stage1_growth',   'label': 'Stage 1 Growth Rate',  'default': 10, 'unit': '%'},
    {'key': 'terminal_growth', 'label': 'Terminal Growth Rate', 'default': 3,  'unit': '%'},
]

def load_dcf_settings():
    rows = supabase.table('settings').select('key,value').execute().data
    stored = {r['key']: r['value'] for r in rows}
    result = {}
    for case in DCF_CASES:
        result[case] = {}
        for f in DCF_FIELDS:
            raw = stored.get(f"dcf_{case}_{f['key']}")
            try:
                result[case][f['key']] = float(raw) if raw is not None else float(f['default'])
            except (ValueError, TypeError):
                result[case][f['key']] = float(f['default'])
    return result

def calc_dcf(fcf, mkt_cap, price, discount, stage1_years, stage1_growth, terminal_growth):
    """Returns intrinsic value per share. fcf and mkt_cap in billions, price in dollars."""
    try:
        if not all([fcf, mkt_cap, price]) or fcf <= 0 or mkt_cap <= 0 or price <= 0:
            return None
        d  = discount / 100
        g1 = stage1_growth / 100
        gt = terminal_growth / 100
        if d <= gt:
            return None
        pv_stage1 = sum(
            fcf * (1 + g1) ** n / (1 + d) ** n
            for n in range(1, int(stage1_years) + 1)
        )
        fcf_end = fcf * (1 + g1) ** int(stage1_years)
        pv_terminal = (fcf_end * (1 + gt) / (d - gt)) / (1 + d) ** int(stage1_years)
        intrinsic_per_share = ((pv_stage1 + pv_terminal) / mkt_cap) * price
        return safe_round(intrinsic_per_share, 2)
    except Exception:
        return None


# ── Settings helpers ──────────────────────────────────────────────────────────

def load_thresholds():
    rows = supabase.table('settings').select('*').execute().data
    stored = {r['key']: r['value'] for r in rows}
    result = {}
    for t in THRESHOLD_DEFS:
        raw = stored.get(f"threshold_{t['key']}")
        try:
            result[t['key']] = float(raw) if raw is not None else float(t['default'])
        except (ValueError, TypeError):
            result[t['key']] = float(t['default'])
    return result

def compute_metric_colors(stock, thresholds):
    def mc(val, thresh, direction='min'):
        if val is None:
            return ''
        if direction == 'min':
            if val >= thresh: return 'up'
            if val < 0: return 'down'
            return ''
        else:
            return 'up' if val <= thresh else ''
    t = thresholds
    return {
        'roic':        mc(stock.get('roic'),            t.get('roic', 15)),
        'rev_growth':  mc(stock.get('rev_growth_3yr'),  t.get('rev_growth', 5)),
        'earn_growth': mc(stock.get('earn_growth_3yr'), t.get('earn_growth', 5)),
        'fcf_growth':  mc(stock.get('fcf_growth_3yr'),  t.get('fcf_growth', 0)),
        'lt_liab_fcf': mc(stock.get('lt_liab_to_fcf'),  t.get('lt_liab_fcf', 5), 'max'),
        'shares_cagr': mc(stock.get('shares_cagr_3yr'), t.get('shares_cagr', 0), 'max'),
        'fcf_yield':   mc(stock.get('fcf_yield'),       t.get('fcf_yield', 4)),
        'pe':          mc(stock.get('pe'),              t.get('pe', 25), 'max'),
        'peg':         mc(stock.get('peg'),             t.get('peg', 1),  'max'),
        'div_yield':   mc(stock.get('div_yield'),       t.get('div_yield', 0)),
        'div_growth':  mc(stock.get('div_growth_10yr'), t.get('div_growth', 0)),
        'return_5y':   mc(stock.get('return_5y'),       t.get('return_5y', 0)),
        'return_cagr': mc(stock.get('return_5y_cagr'),  t.get('return_5y', 0)),
        'upside_pct':  mc(stock.get('upside_pct'),      t.get('upside_pct', 10)),
    }


def compute_investment_score(colors, stock, manual, dcfs, insider_green=False):
    passed = 0
    total = 0
    price = stock.get('price')

    def check(result):
        nonlocal passed, total
        total += 1
        if result:
            passed += 1

    for key in ['roic', 'rev_growth', 'earn_growth', 'fcf_growth', 'lt_liab_fcf',
                'shares_cagr', 'fcf_yield', 'pe', 'peg', 'div_yield', 'div_growth',
                'upside_pct', 'return_5y']:
        check(colors.get(key) == 'up')

    bbp = manual.get('buffett_buy_price')
    check(bool(price and bbp and price < bbp))

    abc = manual.get('as_bear_case')
    check(bool(price and abc and price < abc))

    for case in ['bear', 'base', 'bull']:
        dcf_val = dcfs.get(case)
        check(bool(price and dcf_val and dcf_val > price))

    rating = stock.get('analyst_rating') or ''
    check('buy' in rating.lower())

    check(insider_green)

    return passed, total


# ── Detail page scraper ───────────────────────────────────────────────────────

def scrape_detail(ticker):
    ticker = ticker.upper()
    result = {
        'ticker': ticker, 'name': ticker,
        'price': None, 'mkt_cap': None,
        'roic': None,
        'rev_growth_3yr': None, 'earn_growth_3yr': None, 'fcf_growth_3yr': None,
        'lt_liab_to_fcf': None, 'shares_cagr_3yr': None,
        'fcf': None, 'fcf_yield': None,
        'pe': None, 'peg': None,
        'div_yield': None, 'div_growth_10yr': None, 'div_growth_years': None,
        'return_5y': None, 'return_5y_cagr': None,
        'analyst_rating': None, 'price_target': None, 'upside_pct': None,
    }

    def fetch_overview():
        soup = sa_fetch(f'{SA_BASE}/{ticker.lower()}/')
        if not soup:
            return
        title_tag = soup.find('title')
        if title_tag:
            m = re.match(r'^(.+?)\s*\(', title_tag.get_text())
            if m:
                result['name'] = m.group(1).strip()
        price_tag = soup.find('div', class_=lambda c: c and 'text-4xl' in c and 'font-bold' in c)
        if price_tag:
            try:
                result['price'] = float(price_tag.get_text(strip=True).replace(',', ''))
            except Exception:
                pass
        kv = parse_kv(soup)
        result['mkt_cap']        = safe_round(parse_bm(kv.get('Market Cap')), 3)
        result['pe']             = safe_round(parse_float(kv.get('PE Ratio')), 1)
        result['analyst_rating'] = kv.get('Analysts')
        pt_str = kv.get('Price Target') or ''
        m = re.match(r'\$?([\d,.]+)\s*\(([+-][\d.]+)%\)', pt_str)
        if m:
            result['price_target'] = safe_round(float(m.group(1).replace(',', '')), 2)
            result['upside_pct']   = safe_round(float(m.group(2)), 1)
        div_str = kv.get('Dividend') or ''
        m = re.search(r'\(([\d.]+)%\)', div_str)
        if m:
            result['div_yield'] = safe_round(float(m.group(1)), 2)
        else:
            result['div_yield'] = safe_round(parse_pct(div_str), 2)
        # Try PEG from overview KV (key name varies by site version)
        for peg_key in ('PEG Ratio', 'PEG'):
            v = parse_float(kv.get(peg_key))
            if v is not None:
                result['peg'] = safe_round(v, 2)
                break

    def fetch_income():
        soup = sa_fetch(f'{SA_BASE}/{ticker.lower()}/financials/')
        if not soup:
            return
        tables = parse_tables(soup)
        oi_row  = find_data_row(tables, 'Operating Income')
        ni_row  = find_data_row(tables, 'Net Income')
        rev_row = find_data_row(tables, 'Revenue')
        if oi_row:
            result['_oi_m'] = m_float(oi_row[0])
        if ni_row:
            result['_ni_m'] = m_float(ni_row[0])
            if len(ni_row) >= 5:
                e_new, e_old = m_float(ni_row[1]), m_float(ni_row[4])
                if e_new and e_old and e_old > 0 and e_new > 0:
                    result['earn_growth_3yr'] = safe_round(((e_new / e_old) ** (1/3) - 1) * 100, 1)
        if rev_row and len(rev_row) >= 5:
            r_new, r_old = m_float(rev_row[1]), m_float(rev_row[4])
            if r_new and r_old and r_old > 0:
                result['rev_growth_3yr'] = safe_round(((r_new / r_old) ** (1/3) - 1) * 100, 1)

    def fetch_cashflow():
        soup = sa_fetch(f'{SA_BASE}/{ticker.lower()}/financials/cash-flow-statement/')
        if not soup:
            return
        tables = parse_tables(soup)
        fcf_row = tbl_row(tables, 'Free Cash Flow')
        tax_row = tbl_row(tables, 'Cash Income Tax Paid')
        if fcf_row:
            result['fcf'] = safe_round(m_to_b(fcf_row[0]), 3)
            if len(fcf_row) >= 5:
                f_new, f_old = m_float(fcf_row[1]), m_float(fcf_row[4])
                if f_new and f_old and f_old > 0 and f_new > 0:
                    result['fcf_growth_3yr'] = safe_round(((f_new / f_old) ** (1/3) - 1) * 100, 1)
            fcf_vals = [m_float(fcf_row[i]) for i in range(1, min(6, len(fcf_row)))]
            valid_fcf = [v for v in fcf_vals if v is not None]
            if valid_fcf:
                result['_fcf_5yr_avg_m'] = sum(valid_fcf) / len(valid_fcf)
        if tax_row:
            for v in tax_row:
                f = m_float(v)
                if f is not None:
                    result['_tax_m'] = f
                    break

    def fetch_balance():
        soup = sa_fetch(f'{SA_BASE}/{ticker.lower()}/financials/balance-sheet/')
        if not soup:
            return
        tables = parse_tables(soup)
        result['_debt_m']   = m_float(tbl_val(tables, 'Total Debt'))
        result['_equity_m'] = m_float(tbl_val(tables, "Shareholders' Equity"))
        result['_cash_m']   = m_float(tbl_val(tables, 'Cash & Equivalents'))
        lt_liab = m_float(tbl_val(tables, 'Long-Term Debt'))
        if lt_liab is not None:
            result['_lt_liab_m'] = lt_liab
        shares_row = None
        for label in ('Total Common Shares Outstanding', 'Filing Date Shares Outstanding',
                      'Shares Outstanding', 'Common Shares Outstanding'):
            shares_row = tbl_row(tables, label)
            if shares_row:
                break
        if shares_row and len(shares_row) >= 4:
            s_new = m_float(shares_row[0])
            s_old = m_float(shares_row[3])
            if s_new and s_old and s_old > 0:
                result['shares_cagr_3yr'] = safe_round(((s_new / s_old) ** (1/3) - 1) * 100, 1)

    def fetch_ratios():
        # Backup source for PEG if overview didn't have it
        soup = sa_fetch(f'{SA_BASE}/{ticker.lower()}/financials/ratios/')
        if not soup:
            return
        tables = parse_tables(soup)
        if result.get('peg') is None:
            for label in ('PEG Ratio', 'P/E Growth', 'PEG'):
                row = tbl_row(tables, label)
                if row:
                    v = parse_float(row[0])
                    if v is not None:
                        result['peg'] = safe_round(v, 2)
                    break

    def fetch_history():
        hist = sa_api(f'{SA_API}/{ticker.lower()}/history?range=5Y&period=Monthly')
        if hist and len(hist) >= 2:
            c0, c_old = hist[0].get('c'), hist[-1].get('c')
            if c0 and c_old and c_old > 0:
                result['return_5y'] = safe_round((c0 - c_old) / c_old * 100, 1)
                n_years = len(hist) / 12
                result['return_5y_cagr'] = safe_round(((c0 / c_old) ** (1 / n_years) - 1) * 100, 1)

    def fetch_dividends():
        soup = sa_fetch(f'{SA_BASE}/{ticker.lower()}/dividend/')
        if not soup:
            return
        tables = parse_tables(soup)
        for header, data in tables:
            if not header or 'CashAmount' not in header:
                continue
            cash_idx = header.index('CashAmount') - 1
            annual = {}
            for date_str, vals in data.items():
                yr_m = re.search(r'\b(20\d{2})\b', date_str)
                if yr_m and len(vals) > cash_idx:
                    yr = int(yr_m.group(1))
                    amt = parse_float(str(vals[cash_idx]).replace('$', ''))
                    if amt:
                        annual[yr] = annual.get(yr, 0) + amt
            if len(annual) < 2:
                break
            years = sorted(annual.keys(), reverse=True)
            recent_yr, old_yr = years[0], years[-1]
            n = recent_yr - old_yr
            if annual[recent_yr] and annual[old_yr] and annual[old_yr] > 0 and n > 0:
                result['div_growth_10yr'] = safe_round(((annual[recent_yr] / annual[old_yr]) ** (1/n) - 1) * 100, 1)
                result['div_growth_years'] = n
            break

    with ThreadPoolExecutor(max_workers=7) as ex:
        for f in [fetch_overview, fetch_income, fetch_cashflow,
                  fetch_balance, fetch_ratios, fetch_history, fetch_dividends]:
            ex.submit(f)

    # ROIC
    oi, ni, tax = result.get('_oi_m'), result.get('_ni_m'), result.get('_tax_m')
    debt, equity, cash = result.get('_debt_m'), result.get('_equity_m'), result.get('_cash_m')
    if all(x is not None for x in [oi, ni, tax, debt, equity, cash]):
        denom    = ni + tax
        tax_rate = min(max(tax / denom, 0), 0.5) if denom > 0 else 0.21
        nopat    = oi * (1 - tax_rate)
        ic       = debt + equity - cash
        if ic != 0:
            result['roic'] = safe_round((nopat / ic) * 100, 1)

    # FCF Yield
    fcf, mkt_cap = result.get('fcf'), result.get('mkt_cap')
    if fcf and mkt_cap and mkt_cap > 0:
        result['fcf_yield'] = safe_round((fcf / mkt_cap) * 100, 1)

    # LT Debt / 5yr avg FCF
    lt_liab = result.get('_lt_liab_m')
    fcf_avg = result.get('_fcf_5yr_avg_m')
    if lt_liab is not None and fcf_avg and fcf_avg > 0:
        result['lt_liab_to_fcf'] = safe_round(lt_liab / fcf_avg, 1)

    for k in ['_oi_m', '_ni_m', '_tax_m', '_debt_m', '_equity_m', '_cash_m',
              '_lt_liab_m', '_fcf_5yr_avg_m']:
        result.pop(k, None)

    return result


# ── Flask routes ──────────────────────────────────────────────────────────────

def build_preview_row(item):
    """One row for the home preview / Watchlist table (shared 9-column shape)."""
    price             = item.get('price')
    mkt_cap           = item.get('mkt_cap')
    fcf               = item.get('fcf')
    buffett_buy_price = item.get('buffett_buy_price')
    as_bear_case      = item.get('as_bear_case')
    p_fcf = safe_round(mkt_cap / fcf, 1) if (mkt_cap and fcf and fcf > 0) else None
    gap_from_buffett = safe_round(
        ((buffett_buy_price - price) / price) * 100, 1
    ) if (price and price > 0 and buffett_buy_price and buffett_buy_price > 0) else None
    gap_from_as = safe_round(
        ((as_bear_case - price) / price) * 100, 1
    ) if (price and price > 0 and as_bear_case and as_bear_case > 0) else None
    return {
        'ticker':            item['ticker'],
        'price':             price,
        'change_pct':        item.get('change_pct'),
        'p_fcf':             p_fcf,
        'price_target':      item.get('price_target'),
        'upside_pct':        item.get('upside_pct'),
        'gap_from_buffett':  gap_from_buffett,
        'gap_from_as':       gap_from_as,
        'score_passed':      item.get('score_passed'),
        'score_total':       item.get('score_total'),
    }


def kick_stale_refresh(watchlist):
    """Fire background refreshes for any stale daily/fundamentals data.
    Called when a list page is opened; returns immediately (page serves cache)."""
    stale_daily = [x for x in watchlist if is_stale_daily(x)]
    if stale_daily:
        def _run_daily(items):
            thresholds = load_thresholds()
            dcf_settings = load_dcf_settings()
            def _do(item):
                refresh_daily(item, thresholds, dcf_settings)
            with ThreadPoolExecutor(max_workers=3) as ex:
                ex.map(_do, items)
        threading.Thread(target=_run_daily, args=(stale_daily,), daemon=True).start()

    stale_fund = [x for x in watchlist if is_stale_fundamentals(x)][:10]
    if stale_fund:
        def _run_fund(items):
            with ThreadPoolExecutor(max_workers=3) as ex:
                ex.map(refresh_fundamentals, items)
        threading.Thread(target=_run_fund, args=(stale_fund,), daemon=True).start()


@app.route('/')
def index():
    watchlist = load_watchlist()
    kick_stale_refresh(watchlist)

    movers = [
        {
            'ticker':            item['ticker'],
            'name':              item.get('company_name') or item['ticker'],
            'price':             item.get('price'),
            'change_pct':        item.get('change_pct'),
            'price_target':      item.get('price_target'),
            'buffett_buy_price': item.get('buffett_buy_price'),
        }
        for item in watchlist if item.get('change_pct') is not None
    ]
    movers.sort(key=lambda x: x['change_pct'], reverse=True)
    top_gainers = movers[:6]
    top_losers  = movers[-6:][::-1]

    preview = [build_preview_row(item) for item in watchlist
               if item.get('upside_pct') is not None]
    preview.sort(key=lambda x: x['upside_pct'], reverse=True)
    preview = preview[:15]

    return render_template('home.html', top_gainers=top_gainers, top_losers=top_losers, preview=preview)


@app.route('/raw-data')
def raw_data_page():
    watchlist = load_watchlist()
    kick_stale_refresh(watchlist)

    stocks = []
    for item in watchlist:
        price             = item.get('price')
        mkt_cap           = item.get('mkt_cap')
        fcf               = item.get('fcf')
        buffett_buy_price = item.get('buffett_buy_price')

        p_fcf = safe_round(mkt_cap / fcf, 1) if (mkt_cap and fcf and fcf > 0) else None
        gap_from_buffett = safe_round(
            ((buffett_buy_price - price) / price) * 100, 1
        ) if (price and price > 0 and buffett_buy_price and buffett_buy_price > 0) else None
        as_bear_case = item.get('as_bear_case')
        gap_from_as = safe_round(
            ((price - as_bear_case) / as_bear_case) * 100, 1
        ) if (price and as_bear_case and as_bear_case > 0) else None

        stocks.append({
            'ticker':           item['ticker'],
            'name':             item.get('company_name') or item['ticker'],
            'price':            price,
            'change_pct':       item.get('change_pct'),
            'return_6m':        item.get('return_6m'),
            'return_1y':        item.get('return_1y'),
            'mkt_cap':          mkt_cap,
            'revenue':          item.get('revenue'),
            'net_income':       item.get('net_income'),
            'net_margin':       item.get('net_margin'),
            'fcf':              fcf,
            'cash_conversion':  item.get('cash_conversion'),
            'p_fcf':            p_fcf,
            'pe':               item.get('pe'),
            'roic':             item.get('roic'),
            'rev_growth_3yr':   item.get('rev_growth_3yr'),
            'earn_growth_3yr':  item.get('earn_growth_3yr'),
            'eps_growth_1yr':   item.get('eps_growth_1yr'),
            'price_target':     item.get('price_target'),
            'upside_pct':       item.get('upside_pct'),
            'analyst_rating':   item.get('analyst_rating'),
            'buffett_buy_price':      buffett_buy_price,
            'buffett_buy_price_date': item.get('buffett_buy_price_date'),
            'gap_from_buffett': gap_from_buffett,
            'as_bear_case':     as_bear_case,
            'gap_from_as':      gap_from_as,
            'chance_of_10x':    item.get('chance_of_10x'),
            'fcf_growth_3yr':   item.get('fcf_growth_3yr'),
            'shares_cagr_3yr':  item.get('shares_cagr_3yr'),
            'lt_liab_to_fcf':   item.get('lt_liab_to_fcf'),
            'fcf_yield':        item.get('fcf_yield'),
            'div_yield':        item.get('div_yield'),
            'div_growth_10yr':  item.get('div_growth_10yr'),
            'div_growth_years': item.get('div_growth_years'),
            'return_5y':        item.get('return_5y'),
            'return_5y_cagr':   item.get('return_5y_cagr'),
            'score_passed':     item.get('score_passed'),
            'score_total':      item.get('score_total'),
            'insider_buyers':   item.get('insider_buyers'),
            'insider_buy_usd':  item.get('insider_buy_usd'),
        })

    stocks.sort(key=lambda x: x['ticker'])
    return render_template('index.html', stocks=stocks)


@app.route('/watchlist')
def watchlist_page():
    watchlist = load_watchlist()
    kick_stale_refresh(watchlist)
    rows = [build_preview_row(item) for item in watchlist]
    rows.sort(key=lambda x: x['ticker'])
    return render_template('watchlist.html', rows=rows)


@app.route('/watchlist/add', methods=['POST'])
def watchlist_add():
    ticker = request.form.get('ticker', '').upper().strip()
    if ticker:
        existing = supabase.table('watchlist').select('ticker').eq('ticker', ticker).execute()
        if not existing.data:
            supabase.table('watchlist').insert({'ticker': ticker}).execute()
        # Collect all data now so the ticker shows fully populated on refresh
        item = next((x for x in load_watchlist() if x['ticker'] == ticker), None)
        if item:
            refresh_daily(item)
            refresh_fundamentals(item)
    return redirect(url_for('watchlist_page'))


@app.route('/watchlist/delete/<ticker>')
def watchlist_delete(ticker):
    # Shared table, so this removes the ticker from Raw Data too.
    supabase.table('watchlist').delete().eq('ticker', ticker).execute()
    return redirect(url_for('watchlist_page'))


@app.route('/add', methods=['POST'])
def add():
    ticker = request.form.get('ticker', '').upper().strip()
    if ticker:
        existing = supabase.table('watchlist').select('ticker').eq('ticker', ticker).execute()
        if not existing.data:
            supabase.table('watchlist').insert({'ticker': ticker}).execute()
    return redirect(url_for('raw_data_page'))


@app.route('/delete/<ticker>')
def delete(ticker):
    supabase.table('watchlist').delete().eq('ticker', ticker).execute()
    return redirect(url_for('raw_data_page'))


@app.route('/update/<ticker>', methods=['POST'])
def update(ticker):
    data = request.get_json()
    update_data = {}
    for field in ('buffett_buy_price', 'as_bear_case', 'chance_of_10x'):
        if field in data:
            v = data[field]
            update_data[field] = float(v) if v != '' else None
    if 'buffett_buy_price_date' in data:
        v = data['buffett_buy_price_date']
        update_data['buffett_buy_price_date'] = v if v != '' else None
    supabase.table('watchlist').update(update_data).eq('ticker', ticker).execute()
    return jsonify({'ok': True})


@app.route('/upload', methods=['POST'])
def upload():
    file = request.files.get('file')
    if not file or not file.filename.endswith('.csv'):
        return 'Please upload a CSV file.', 400

    stream = io.StringIO(file.stream.read().decode('utf-8-sig'))
    reader = csv.DictReader(stream)

    # Map lowercase header → original header name (handles any casing in the sheet)
    headers = {h.strip().lower(): h.strip() for h in (reader.fieldnames or [])}
    col_ticker = headers.get('ticker')
    col_bbp    = headers.get('buffet buy price')
    col_date   = headers.get('bpp date')
    col_as     = headers.get('as bear case')

    if not col_ticker:
        return 'CSV must have a "Ticker" column.', 400

    existing = {row['ticker'] for row in supabase.table('watchlist').select('ticker').execute().data}

    for row in reader:
        ticker = row.get(col_ticker, '').strip().upper()
        if not ticker:
            continue

        update_data = {}
        if col_bbp:
            v = row.get(col_bbp, '').strip().replace('$', '').replace(',', '')
            if v:
                try:
                    update_data['buffett_buy_price'] = float(v)
                except ValueError:
                    pass
        if col_date:
            v = row.get(col_date, '').strip()
            if v:
                update_data['buffett_buy_price_date'] = v
        if col_as:
            v = row.get(col_as, '').strip().replace('$', '').replace(',', '')
            if v:
                try:
                    update_data['as_bear_case'] = float(v)
                except ValueError:
                    pass

        if ticker not in existing:
            supabase.table('watchlist').insert({'ticker': ticker, **update_data}).execute()
            existing.add(ticker)
        elif update_data:
            supabase.table('watchlist').update(update_data).eq('ticker', ticker).execute()

    return redirect(url_for('settings_upload', uploaded=1))


@app.route('/refresh-all', methods=['POST'])
def refresh_all():
    watchlist = load_watchlist()
    watchlist.sort(key=lambda x: x.get('fundamentals_updated_at') or '')
    t = load_thresholds()
    d = load_dcf_settings()
    def _run_all(items, thresholds, dcf_settings):
        print(f"Refresh All started: {len(items)} tickers")
        def refresh_full(item):
            refresh_daily(item, thresholds, dcf_settings)
            refresh_fundamentals(item)
        with ThreadPoolExecutor(max_workers=3) as ex:
            ex.map(refresh_full, items)
        print("Refresh All complete.")
    threading.Thread(target=_run_all, args=(watchlist, t, d), daemon=True).start()
    return redirect(url_for('raw_data_page'))


@app.route('/refresh/<ticker>', methods=['POST'])
def refresh_stock(ticker):
    watchlist = load_watchlist()
    item = next((x for x in watchlist if x['ticker'] == ticker), None)
    if item:
        refresh_daily(item)
        refresh_fundamentals(item)
    return redirect(url_for('raw_data_page'))


@app.route('/stock/<ticker>')
def stock_detail(ticker):
    data = scrape_detail(ticker.upper())
    thresholds = load_thresholds()
    colors = compute_metric_colors(data, thresholds)
    row = supabase.table('watchlist').select('buffett_buy_price,buffett_buy_price_date,as_bear_case,insider_buyers,insider_buy_usd').eq('ticker', ticker.upper()).execute()
    manual = row.data[0] if row.data else {}
    insider = build_insider_tile(manual, thresholds)
    dcf_settings = load_dcf_settings()
    dcfs = {
        case: calc_dcf(
            data.get('fcf'), data.get('mkt_cap'), data.get('price'),
            dcf_settings[case]['discount'],
            dcf_settings[case]['stage1_years'],
            dcf_settings[case]['stage1_growth'],
            dcf_settings[case]['terminal_growth'],
        )
        for case in DCF_CASES
    }
    score_passed, score_total = compute_investment_score(colors, data, manual, dcfs, insider['green'])
    return render_template('stock_detail.html', stock=data, colors=colors, manual=manual,
                           dcfs=dcfs, dcf_settings=dcf_settings, insider=insider,
                           score_passed=score_passed, score_total=score_total)


@app.route('/analyze')
def analyze():
    return render_template('analyze.html')


@app.route('/search')
def search():
    ticker = request.args.get('ticker', '').upper().strip()
    if ticker:
        return redirect(url_for('stock_detail', ticker=ticker))
    return redirect(url_for('raw_data_page'))


@app.route('/settings/thresholds', methods=['GET'])
def settings_thresholds():
    thresholds = load_thresholds()
    return render_template('settings_thresholds.html',
                           threshold_defs=THRESHOLD_DEFS,
                           thresholds=thresholds)


@app.route('/settings/thresholds', methods=['POST'])
def save_thresholds():
    for t in THRESHOLD_DEFS:
        val = request.form.get(t['key'], '').strip()
        if val:
            supabase.table('settings').upsert(
                {'key': f"threshold_{t['key']}", 'value': val}
            ).execute()
    return redirect(url_for('settings_thresholds', saved=1))


@app.route('/settings/upload')
def settings_upload():
    return render_template('settings_upload.html')


@app.route('/settings/dcf', methods=['GET'])
def settings_dcf():
    dcf_settings = load_dcf_settings()
    return render_template('settings_dcf.html', dcf_cases=DCF_CASES, dcf_fields=DCF_FIELDS, dcf_settings=dcf_settings)


@app.route('/settings/dcf', methods=['POST'])
def save_dcf_settings():
    for case in DCF_CASES:
        for f in DCF_FIELDS:
            val = request.form.get(f"{case}_{f['key']}", '').strip()
            if val:
                supabase.table('settings').upsert(
                    {'key': f"dcf_{case}_{f['key']}", 'value': val}
                ).execute()
    return redirect(url_for('settings_dcf', saved=1))


if __name__ == '__main__':
    app.run(debug=True)
