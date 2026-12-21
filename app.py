from flask import Flask, render_template, request, jsonify, session, redirect, url_for, send_file
from functools import wraps
from datetime import datetime
import requests as req_lib
import os, json, io, concurrent.futures

app = Flask(__name__, static_folder='static', static_url_path='/static')
app.config['SECRET_KEY'] = os.environ.get('SECRET_KEY', 'dev-secret-key-change-in-prod')
DASHBOARD_PASSWORD = os.environ.get('DASHBOARD_PASSWORD', '')
DATABASE_URL = os.environ.get('DATABASE_URL', '')

# ── Database ─────────────────────────────────────────────────────
if DATABASE_URL:
    import pg8000, pg8000.dbapi, ssl as ssl_mod
    if DATABASE_URL.startswith('postgres://'):
        DATABASE_URL = DATABASE_URL.replace('postgres://', 'postgresql://', 1)
    _u = DATABASE_URL.replace('postgresql://', '')
    if '?' in _u: _u = _u.split('?')[0]
    _ui, _hi = _u.split('@', 1)
    _user, _pw = _ui.split(':', 1)
    _hp, _db = _hi.split('/', 1) if '/' in _hi else (_hi, 'postgres')
    _host, _port = (_hp.rsplit(':', 1)[0], int(_hp.rsplit(':', 1)[1])) if ':' in _hp else (_hp, 6543)

    def _ssl():
        ctx = ssl_mod.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl_mod.CERT_NONE
        return ctx

    def get_db():
        conn = pg8000.dbapi.connect(
            host=_host, port=_port, database=_db,
            user=_user, password=_pw, ssl_context=_ssl())
        conn.autocommit = True
        return conn

    def q(conn, sql, params=()):
        """Run SELECT, return list of dicts."""
        sql = sql.replace('?', '%s')
        cur = conn.cursor()
        if params:
            cur.execute(sql, list(params))
        else:
            cur.execute(sql)
        cols = [d[0] for d in cur.description] if cur.description else []
        rows = cur.fetchall() or []
        cur.close()
        return [dict(zip(cols, r)) for r in rows]

    def run(conn, sql, params=()):
        """Run INSERT/UPDATE/DELETE."""
        sql = sql.replace('?', '%s')
        cur = conn.cursor()
        if params:
            cur.execute(sql, list(params))
        else:
            cur.execute(sql)
        cur.close()

    def lastid(conn):
        cur = conn.cursor()
        cur.execute('SELECT lastval()')
        val = cur.fetchone()[0]
        cur.close()
        return val

    def close_db(conn):
        try: conn.close()
        except: pass

    def run_ddl(conn, sql):
        cur = conn.cursor()
        cur.execute(sql)
        cur.close()

    PG = True

else:
    import sqlite3
    _dbdir = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'instance')
    os.makedirs(_dbdir, exist_ok=True)
    _dbpath = os.path.join(_dbdir, 'family_finance.db')

    def get_db():
        c = sqlite3.connect(_dbpath)
        c.row_factory = sqlite3.Row
        return c

    def q(conn, sql, params=()):
        return [dict(r) for r in conn.execute(sql, params).fetchall()]

    def run(conn, sql, params=()):
        conn.execute(sql, params)
        conn.commit()

    def lastid(conn):
        return conn.execute('SELECT last_insert_rowid()').fetchone()[0]

    def close_db(conn):
        conn.close()

    def run_ddl(conn, sql):
        conn.execute(sql)
        conn.commit()

    PG = False

TBL = 'transactions' if PG else '"transaction"'
ID_TYPE = 'SERIAL PRIMARY KEY' if PG else 'INTEGER PRIMARY KEY AUTOINCREMENT'

def init_db():
    try:
        conn = get_db()
        for sql in [
            f'CREATE TABLE IF NOT EXISTS {TBL} (id {ID_TYPE}, year INT NOT NULL, month INT NOT NULL, type TEXT NOT NULL, description TEXT NOT NULL, amount REAL NOT NULL)',
            f'CREATE TABLE IF NOT EXISTS asset_snapshot (id {ID_TYPE}, year INT NOT NULL, month INT NOT NULL, account_name TEXT NOT NULL, account_type TEXT NOT NULL, balance REAL NOT NULL)',
            f'CREATE TABLE IF NOT EXISTS mortgage_entry (id {ID_TYPE}, year INT NOT NULL, month INT NOT NULL, remaining_balance REAL NOT NULL)',
            f'CREATE TABLE IF NOT EXISTS stock_holding (id {ID_TYPE}, symbol TEXT NOT NULL, purchase_price REAL NOT NULL, quantity REAL NOT NULL, purchase_date TEXT DEFAULT \'\', notes TEXT DEFAULT \'\')',
            f'CREATE TABLE IF NOT EXISTS daughter_investment (id {ID_TYPE}, year INT NOT NULL, month INT NOT NULL, ils_invested REAL NOT NULL, usd_ils_rate REAL NOT NULL, ivv_price_usd REAL NOT NULL, shares_purchased REAL NOT NULL, cumulative_shares REAL NOT NULL)',
            f'CREATE TABLE IF NOT EXISTS ivv_actual_purchase (id {ID_TYPE}, purchase_date TEXT NOT NULL, shares REAL NOT NULL, price_usd REAL NOT NULL)',
            f'CREATE TABLE IF NOT EXISTS stock_trade (id {ID_TYPE}, symbol TEXT NOT NULL, trade_date TEXT NOT NULL, shares REAL NOT NULL, sell_price REAL NOT NULL, cost_basis REAL NOT NULL, notes TEXT DEFAULT \'\')',
        ]:
            run_ddl(conn, sql)
        for ddl in [
            "ALTER TABLE daughter_investment ADD COLUMN child TEXT DEFAULT 'romi'",
            "ALTER TABLE ivv_actual_purchase ADD COLUMN child TEXT DEFAULT 'romi'",
        ]:
            try: run_ddl(conn, ddl)
            except Exception: pass  # column already exists
        try:
            run_ddl(conn, 'CREATE UNIQUE INDEX IF NOT EXISTS idx_daughter_child_year_month ON daughter_investment (child, year, month)')
        except Exception as e:
            print(f'WARNING: daughter unique index not created (duplicate months may exist): {e}')
        close_db(conn)
        print('Database initialized successfully')
    except Exception as e:
        print(f'WARNING: Database init failed: {e}')
        print('App will start but DB operations may fail')

init_db()

CHILDREN = {
    'romi': {'name': 'Romi', 'start': '2024-01'},
    'agam': {'name': 'Agam', 'start': '2026-10'},
}
def _child(value):
    return value if value in CHILDREN else 'romi'

@app.errorhandler(Exception)
def handle_error(e):
    import traceback
    return jsonify({'error': str(e), 'trace': traceback.format_exc()}), 500

# ── Auth ──────────────────────────────────────────────────────────
def auth_required(f):
    @wraps(f)
    def dec(*a, **kw):
        if DASHBOARD_PASSWORD and not session.get('authenticated'):
            return redirect(url_for('login')) if not request.is_json else (jsonify({'error':'Unauthorized'}), 401)
        return f(*a, **kw)
    return dec

@app.route('/login', methods=['GET','POST'])
def login():
    err = None
    if request.method == 'POST':
        if request.form.get('password') == DASHBOARD_PASSWORD:
            session['authenticated'] = True; return redirect(url_for('index'))
        err = 'Incorrect password'
    return render_template('login.html', error=err)

@app.route('/logout')
def logout(): session.clear(); return redirect(url_for('login'))

@app.route('/health')
def health(): return jsonify({'status':'ok','db':'pg' if PG else 'sqlite','version':'v3','routes_count': len(list(app.url_map.iter_rules()))})

@app.route('/api/ping')
def ping(): return jsonify({'pong': True, 'stock_routes': [str(r) for r in app.url_map.iter_rules() if 'stock' in str(r)]})

@app.route('/api/debug-stocks')
@auth_required
def debug_stocks():
    conn = get_db()
    all_rows = q(conn, 'SELECT * FROM stock_holding')
    distinct = q(conn, 'SELECT DISTINCT symbol FROM stock_holding')
    close_db(conn)
    return jsonify({'all': all_rows, 'distinct_symbols': distinct, 'count': len(all_rows)})

def debug_yahoo(symbol):
    import traceback
    headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)',
        'Accept': 'application/json, text/plain, */*',
        'Accept-Language': 'en-US,en;q=0.9',
        'Origin': 'https://finance.yahoo.com',
        'Referer': 'https://finance.yahoo.com/quote/' + symbol,
    }
    result = {}
    for host in ['query1', 'query2']:
        try:
            url = f'https://{host}.finance.yahoo.com/v8/finance/chart/{symbol.upper()}?interval=1d&range=5d'
            resp = req_lib.get(url, timeout=10, headers=headers)
            result[host] = {
                'status': resp.status_code,
                'meta': resp.json()['chart']['result'][0]['meta'],
                'closes': [c for c in resp.json()['chart']['result'][0]['indicators']['quote'][0].get('close',[]) if c is not None][-3:]
            }
        except Exception as e:
            result[host] = {'error': str(e), 'trace': traceback.format_exc()}
    return jsonify(result)

# ── Pages ─────────────────────────────────────────────────────────
@app.route('/')
@auth_required
def index(): return render_template('index.html')

@app.route('/income-spending')
@auth_required
def income_spending(): return render_template('income_spending.html')

@app.route('/assets')
@auth_required
def assets(): return render_template('assets.html')

@app.route('/mortgage')
@auth_required
def mortgage(): return render_template('mortgage.html')

@app.route('/stocks')
@auth_required
def stocks(): return render_template('stocks.html')

@app.route('/expense-tracker')
@auth_required
def expense_tracker(): return render_template('expense_tracker.html')

@app.route('/daughter-savings')
@app.route('/daughter-savings/<child>')
@auth_required
def daughter_savings(child='romi'):
    child = _child(child)
    return render_template('daughter_savings.html', child=child,
                           child_name=CHILDREN[child]['name'],
                           start_month=CHILDREN[child]['start'])

# ── Transactions ──────────────────────────────────────────────────
@app.route('/api/transactions', methods=['GET'])
@auth_required
def get_transactions():
    yr = request.args.get('year', type=int)
    mo = request.args.get('month', type=int)
    sql = f'SELECT * FROM {TBL} WHERE 1=1'
    p = []
    if yr:  sql += ' AND year=?';  p.append(yr)
    if mo:  sql += ' AND month=?'; p.append(mo)
    sql += ' ORDER BY type, id'
    conn = get_db(); r = q(conn, sql, p); close_db(conn); return jsonify(r)

@app.route('/api/transactions', methods=['POST'])
@auth_required
def add_transaction():
    d = request.json; conn = get_db()
    run(conn, f'INSERT INTO {TBL} (year,month,type,description,amount) VALUES (?,?,?,?,?)',
        (d['year'], d['month'], d['type'], d['description'], float(d['amount'])))
    close_db(conn); return jsonify({'status':'ok'})

@app.route('/api/transactions/<int:tid>', methods=['PUT'])
@auth_required
def update_transaction(tid):
    d = request.json; conn = get_db()
    run(conn, f'UPDATE {TBL} SET description=?,amount=?,type=? WHERE id=?',
        (d.get('description'), float(d.get('amount', 0)), d.get('type'), tid))
    close_db(conn); return jsonify({'status':'ok'})

@app.route('/api/transactions/<int:tid>', methods=['DELETE'])
@auth_required
def delete_transaction(tid):
    conn = get_db(); run(conn, f'DELETE FROM {TBL} WHERE id=?', (tid,)); close_db(conn)
    return jsonify({'status':'ok'})

@app.route('/api/transactions/summary', methods=['GET'])
@auth_required
def transactions_summary():
    conn = get_db(); rows = q(conn, f'SELECT * FROM {TBL}'); close_db(conn)
    s = {}
    for r in rows:
        k = f"{r['year']}-{r['month']:02d}"
        if k not in s: s[k] = {'salary':0,'other_income':0,'expenses':0}
        if r['type']=='income_salary': s[k]['salary']+=r['amount']
        elif r['type']=='income_other': s[k]['other_income']+=r['amount']
        else: s[k]['expenses']+=r['amount']
    return jsonify(s)

# ── Assets ────────────────────────────────────────────────────────
@app.route('/api/assets', methods=['GET'])
@auth_required
def get_assets():
    yr = request.args.get('year', type=int); mo = request.args.get('month', type=int)
    sql = 'SELECT * FROM asset_snapshot WHERE 1=1'; p = []
    if yr: sql+=' AND year=?'; p.append(yr)
    if mo: sql+=' AND month=?'; p.append(mo)
    conn = get_db(); r = q(conn, sql, p); close_db(conn); return jsonify(r)

@app.route('/api/assets', methods=['POST'])
@auth_required
def add_asset():
    d = request.json; conn = get_db()
    ex = q(conn, 'SELECT id FROM asset_snapshot WHERE year=? AND month=? AND account_name=?',
           (d['year'], d['month'], d['account_name']))
    if ex:
        run(conn, 'UPDATE asset_snapshot SET balance=?,account_type=? WHERE id=?',
            (float(d['balance']), d['account_type'], ex[0]['id']))
    else:
        run(conn, 'INSERT INTO asset_snapshot (year,month,account_name,account_type,balance) VALUES (?,?,?,?,?)',
            (d['year'], d['month'], d['account_name'], d['account_type'], float(d['balance'])))
    close_db(conn); return jsonify({'status':'ok'})

@app.route('/api/assets/add-account', methods=['POST'])
@auth_required
def add_account_to_months():
    """Add a new account to the current month and all future months that have data."""
    d = request.json
    name = d['account_name']; atype = d['account_type']
    from_year = d['year']; from_month = d['month']
    conn = get_db()
    # Find all months >= from_month that already have asset data
    all_months = q(conn, 'SELECT DISTINCT year, month FROM asset_snapshot ORDER BY year, month')
    added = 0
    for m in all_months:
        if (m['year'], m['month']) >= (from_year, from_month):
            ex = q(conn, 'SELECT id FROM asset_snapshot WHERE year=? AND month=? AND account_name=?',
                   (m['year'], m['month'], name))
            if not ex:
                run(conn, 'INSERT INTO asset_snapshot (year,month,account_name,account_type,balance) VALUES (?,?,?,?,?)',
                    (m['year'], m['month'], name, atype, 0))
                added += 1
    # Also add for current month if no data exists yet
    ex = q(conn, 'SELECT id FROM asset_snapshot WHERE year=? AND month=? AND account_name=?',
           (from_year, from_month, name))
    if not ex:
        run(conn, 'INSERT INTO asset_snapshot (year,month,account_name,account_type,balance) VALUES (?,?,?,?,?)',
            (from_year, from_month, name, atype, 0))
        added += 1
    close_db(conn)
    return jsonify({'status':'ok', 'added_to_months': added})

@app.route('/api/assets/<int:aid>', methods=['DELETE'])
@auth_required
def delete_asset(aid):
    conn = get_db(); run(conn, 'DELETE FROM asset_snapshot WHERE id=?', (aid,)); close_db(conn)
    return jsonify({'status':'ok'})

@app.route('/api/assets/history', methods=['GET'])
@auth_required
def assets_history():
    conn = get_db(); rows = q(conn, 'SELECT * FROM asset_snapshot ORDER BY year,month'); close_db(conn)
    h = {}
    for r in rows:
        k = f"{r['year']}-{r['month']:02d}"
        if k not in h: h[k] = {}
        h[k][r['account_name']] = r['balance']
    return jsonify(h)

# ── Mortgage ──────────────────────────────────────────────────────
@app.route('/api/mortgage', methods=['GET'])
@auth_required
def get_mortgage():
    conn = get_db(); r = q(conn, 'SELECT * FROM mortgage_entry ORDER BY year,month'); close_db(conn)
    return jsonify(r)

@app.route('/api/mortgage', methods=['POST'])
@auth_required
def add_mortgage():
    d = request.json; conn = get_db()
    ex = q(conn, 'SELECT id FROM mortgage_entry WHERE year=? AND month=?', (d['year'], d['month']))
    if ex:
        run(conn, 'UPDATE mortgage_entry SET remaining_balance=? WHERE id=?',
            (float(d['remaining_balance']), ex[0]['id']))
    else:
        run(conn, 'INSERT INTO mortgage_entry (year,month,remaining_balance) VALUES (?,?,?)',
            (d['year'], d['month'], float(d['remaining_balance'])))
    close_db(conn); return jsonify({'status':'ok'})

@app.route('/api/mortgage/<int:mid>', methods=['DELETE'])
@auth_required
def delete_mortgage(mid):
    conn = get_db(); run(conn, 'DELETE FROM mortgage_entry WHERE id=?', (mid,)); close_db(conn)
    return jsonify({'status':'ok'})

# ── Stocks ────────────────────────────────────────────────────────
@app.route('/api/stocks', methods=['GET'])
@auth_required
def get_stocks():
    conn = get_db(); r = q(conn, 'SELECT * FROM stock_holding'); close_db(conn); return jsonify(r)

@app.route('/api/stocks', methods=['POST'])
@auth_required
def add_stock():
    d = request.json
    sym = d['symbol'].upper().strip()
    new_qty = float(d['quantity'])
    new_price = float(d['purchase_price'])
    conn = get_db()
    
    run(conn, 'INSERT INTO stock_holding (symbol,purchase_price,quantity,purchase_date,notes) VALUES (?,?,?,?,?)',
        (sym, new_price, new_qty, d.get('purchase_date',''), d.get('notes','')))
    
    close_db(conn)
    return jsonify({'status':'ok'})

@app.route('/api/stocks/details', methods=['GET'])
@auth_required
def stock_details():
    """Fetch price, previous close, and market cap using concurrent threads."""
    conn = get_db()
    rows = q(conn, 'SELECT DISTINCT symbol FROM stock_holding UNION SELECT DISTINCT symbol FROM stock_trade')
    close_db(conn)
    
    res = {}
    headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)',
        'Accept': 'application/json'
    }
    symbols = [r['symbol'] for r in rows if r['symbol']]

    def fetch_detail(sym):
        try:
            url = f'https://query1.finance.yahoo.com/v8/finance/chart/{sym}?interval=1d&range=2d'
            data = req_lib.get(url, timeout=5, headers=headers).json()['chart']['result'][0]
            meta = data['meta']
            price = meta.get('regularMarketPrice', 0)
            prev = meta.get('chartPreviousClose', price)
            cap = meta.get('marketCap', 0) 
            return sym, {'price': price, 'prev': prev, 'mktcap': cap}
        except Exception:
            return sym, {'price': 0, 'prev': 0, 'mktcap': 0}

    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as executor:
        for sym, data in executor.map(fetch_detail, symbols):
            res[sym] = data
            
    return jsonify(res)

def _yahoo(sym):
    """Fetch current price for a symbol from Yahoo Finance."""
    sym = sym.strip().upper()
    if not sym:
        raise Exception('Empty symbol')
    headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)',
        'Accept': 'application/json, text/plain, */*',
        'Accept-Language': 'en-US,en;q=0.9',
        'Origin': 'https://finance.yahoo.com',
        'Referer': 'https://finance.yahoo.com/quote/' + sym,
    }
    last_err = None
    for host in ['query1', 'query2']:
        try:
            url = f'https://{host}.finance.yahoo.com/v8/finance/chart/{sym}?interval=1d&range=5d'
            resp = req_lib.get(url, timeout=10, headers=headers)
            data = resp.json()
            rd = data['chart']['result'][0]
            closes = [c for c in rd['indicators']['quote'][0].get('close', []) if c is not None]
            if closes:
                return float(closes[-1])
            meta = rd['meta']
            price = meta.get('regularMarketPrice') or meta.get('chartPreviousClose') or meta.get('previousClose')
            if price:
                return float(price)
        except Exception as e:
            last_err = e
            continue
    raise Exception(f'No price for {sym}: {last_err}')

@app.route('/api/stocks/prices', methods=['GET'])
@auth_required
def stock_prices_list():
    conn = get_db()
    rows = q(conn, 'SELECT DISTINCT symbol FROM stock_holding')
    close_db(conn)
    
    prices = {}
    symbols = [r['symbol'].strip().upper() for r in rows if r.get('symbol')]
    
    def fetch(sym):
        try: return sym, _yahoo(sym)
        except Exception: return sym, None
        
    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as executor:
        for sym, price in executor.map(fetch, symbols):
            prices[sym] = price
            
    return jsonify(prices)

@app.route('/api/stock-prices', methods=['GET'])
@auth_required
def stock_prices_alt():
    conn = get_db()
    rows = q(conn, 'SELECT DISTINCT symbol FROM stock_holding')
    close_db(conn)
    
    prices = {}
    errors = {}
    symbols = [r['symbol'].strip().upper() for r in rows if r.get('symbol')]
    
    def fetch(sym):
        try: return sym, _yahoo(sym), None
        except Exception as e: return sym, None, str(e)

    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as executor:
        for sym, price, err in executor.map(fetch, symbols):
            prices[sym] = price
            if err: errors[sym] = err
            
    return jsonify({'prices': prices, 'errors': errors})

@app.route('/api/stock-price/<path:symbol>', methods=['GET'])
@auth_required
def stock_price_single(symbol):
    try: return jsonify({'symbol':symbol.upper(),'price':_yahoo(symbol.upper())})
    except Exception as e: return jsonify({'symbol':symbol.upper(),'price':None,'error':str(e)})

@app.route('/api/stocks/<int:sid>', methods=['PUT'])
@auth_required
def update_stock(sid):
    d = request.json; conn = get_db()
    run(conn, 'UPDATE stock_holding SET symbol=?,purchase_price=?,quantity=?,purchase_date=?,notes=? WHERE id=?',
        (d.get('symbol','').upper(), float(d.get('purchase_price',0)),
         float(d.get('quantity',0)), d.get('purchase_date',''), d.get('notes',''), sid))
    close_db(conn); return jsonify({'status':'ok'})

@app.route('/api/stocks/<int:sid>', methods=['DELETE'])
@auth_required
def delete_stock(sid):
    conn = get_db(); run(conn, 'DELETE FROM stock_holding WHERE id=?', (sid,)); close_db(conn)
    return jsonify({'status':'ok'})

@app.route('/api/stocks/history', methods=['GET'])
@auth_required
def get_stock_history():
    """Return daily closing prices for all held symbols from earliest purchase date to today."""
    from datetime import date as dt, timedelta
    headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)',
        'Accept': 'application/json',
        'Referer': 'https://finance.yahoo.com',
    }
    conn = get_db()
    holdings = q(conn, 'SELECT symbol, quantity, purchase_price, purchase_date FROM stock_holding')
    close_db(conn)

    # Find earliest purchase date
    dates_with_data = [h['purchase_date'] for h in holdings if h['purchase_date']]
    if not dates_with_data:
        return jsonify({'dates': [], 'series': {}})

    start_date = min(dates_with_data)
    epoch = dt(1970, 1, 1)
    start_dt = dt.fromisoformat(start_date)
    p1 = int((start_dt - epoch).days) * 86400
    p2 = int((dt.today() - epoch).days) * 86400 + 86400

    # Fetch daily history for each unique symbol (+ SPY as portfolio benchmark)
    symbols = list(set(h['symbol'] for h in holdings if h['symbol']))
    if 'SPY' not in symbols:
        symbols.append('SPY')
    series = {}
    for sym in symbols:
        for host in ['query1', 'query2']:
            try:
                url = f'https://{host}.finance.yahoo.com/v8/finance/chart/{sym}?interval=1d&period1={p1}&period2={p2}'
                resp = req_lib.get(url, timeout=15, headers=headers)
                data = resp.json()['chart']['result'][0]
                timestamps = data.get('timestamp', [])
                closes = data['indicators']['quote'][0].get('close', [])
                day_prices = {}
                for ts, close in zip(timestamps, closes):
                    if close is not None:
                        day = dt.fromtimestamp(ts).strftime('%Y-%m-%d')
                        day_prices[day] = round(close, 4)
                if day_prices:
                    series[sym] = day_prices
                    break
            except Exception:
                continue

    return jsonify({'series': series, 'holdings': holdings})

# ── Stock Trades (realized sells) ────────────────────────────────
@app.route('/api/stock-trades', methods=['GET'])
@auth_required
def get_stock_trades():
    conn = get_db()
    r = q(conn, 'SELECT * FROM stock_trade ORDER BY trade_date DESC')
    close_db(conn)
    return jsonify(r)

@app.route('/api/stock-trades', methods=['POST'])
@auth_required
def add_stock_trade():
    d = request.json
    sym = d['symbol'].upper().strip()
    shares_to_sell = float(d['shares'])
    sell_price = float(d['sell_price'])
    conn = get_db()
    
    cost_basis = float(d.get('cost_basis', 0))
    if not cost_basis:
        # STRICT FIFO COST BASIS CALCULATION
        buys = q(conn, 'SELECT purchase_price, quantity FROM stock_holding WHERE symbol=? ORDER BY purchase_date ASC', (sym,))
        sells = q(conn, 'SELECT shares FROM stock_trade WHERE symbol=?', (sym,))
        
        already_sold = sum(float(s['shares']) for s in sells)
        cost_sum = 0
        shares_left = shares_to_sell
        
        for b in buys:
            q_buy = float(b['quantity'])
            p_buy = float(b['purchase_price'])
            
            # Deduct previously sold shares from this lot
            if already_sold >= q_buy:
                already_sold -= q_buy
                continue
            else:
                q_buy -= already_sold
                already_sold = 0
            
            # Calculate cost basis strictly out of the oldest remaining active shares
            if shares_left >= q_buy:
                cost_sum += (q_buy * p_buy)
                shares_left -= q_buy
            else:
                cost_sum += (shares_left * p_buy)
                shares_left = 0
                break
                
        cost_basis = (cost_sum / shares_to_sell) if shares_to_sell > 0 else 0

    run(conn, 'INSERT INTO stock_trade (symbol,trade_date,shares,sell_price,cost_basis,notes) VALUES (?,?,?,?,?,?)',
        (sym, d['trade_date'], shares_to_sell, sell_price, cost_basis, d.get('notes', '')))
    close_db(conn)
    return jsonify({'status': 'ok', 'cost_basis_used': cost_basis})

@app.route('/api/stock-trades/<int:tid>', methods=['DELETE'])
@auth_required
def delete_stock_trade(tid):
    conn = get_db()
    run(conn, 'DELETE FROM stock_trade WHERE id=?', (tid,))
    close_db(conn)
    return jsonify({'status': 'ok'})

@app.route('/api/stocks/ytd', methods=['GET'])
@auth_required
def get_stocks_ytd():
    """Return YTD performance and True Money-Weighted Return (XIRR)."""
    from datetime import date as dt, datetime
    today = dt.today()
    jan1 = dt(today.year, 1, 1)
    epoch = dt(1970, 1, 1)
    p1 = int((jan1 - epoch).days) * 86400
    p2 = int((today - epoch).days) * 86400 + 86400

    headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)',
        'Accept': 'application/json',
        'Referer': 'https://finance.yahoo.com',
    }

    def ytd_pct(sym):
        for host in ['query1', 'query2']:
            try:
                url = f'https://{host}.finance.yahoo.com/v8/finance/chart/{sym}?interval=1d&period1={p1}&period2={p2}'
                data = req_lib.get(url, timeout=10, headers=headers).json()['chart']['result'][0]
                closes = [c for c in data['indicators']['quote'][0].get('close', []) if c is not None]
                if len(closes) >= 2:
                    return round((closes[-1] - closes[0]) / closes[0] * 100, 2)
            except Exception:
                continue
        return None

    # Benchmark YTD
    sp500_ytd = ytd_pct('SPY')

    # Pull all historical data
    conn = get_db()
    holdings = q(conn, 'SELECT symbol, quantity, purchase_price, purchase_date FROM stock_holding')
    trades = q(conn, 'SELECT symbol, shares, sell_price, trade_date, cost_basis FROM stock_trade')
    close_db(conn)

    symbols = list(set([h['symbol'] for h in holdings] + [t['symbol'] for t in trades]))
    sym_ytd = {}
    sym_price = {}
    
    # Fetch current prices concurrently for speed
    def fetch_meta(sym):
        try:
            url = f'https://query1.finance.yahoo.com/v8/finance/chart/{sym}?interval=1d&range=1d'
            data = req_lib.get(url, timeout=5, headers=headers).json()['chart']['result'][0]
            closes = [c for c in data['indicators']['quote'][0].get('close', []) if c is not None]
            price = closes[-1] if closes else data['meta'].get('regularMarketPrice', 0)
            return sym, price
        except Exception:
            return sym, 0

    with concurrent.futures.ThreadPoolExecutor(max_workers=10) as executor:
        for sym, price in executor.map(fetch_meta, symbols):
            sym_price[sym] = price

    for sym in list(set(h['symbol'] for h in holdings)):
        sym_ytd[sym] = ytd_pct(sym)

    # 1. Weighted Portfolio YTD
    total_val = sum((sym_price.get(h['symbol'], 0) or float(h['purchase_price'])) * float(h['quantity']) for h in holdings)
    portfolio_ytd = None
    if total_val > 0:
        weighted = sum(((sym_price.get(h['symbol'], 0) or float(h['purchase_price'])) * float(h['quantity']) / total_val) * (sym_ytd.get(h['symbol']) or 0) for h in holdings)
        portfolio_ytd = round(weighted, 2)

    # 2. XIRR (Money-Weighted Return) Engine
    cash_flows = []
    
    def safe_date(d_str):
        try: return datetime.strptime(d_str, '%Y-%m-%d').date()
        except Exception: return jan1
        
    # Outflows (Historical Purchases)
    for h in holdings:
        val = float(h['purchase_price']) * float(h['quantity'])
        if val > 0:
            cash_flows.append((safe_date(h['purchase_date']), -val))
            
    # Inflows (Realized Sales)
    realized_pnl = 0
    realized_cost = 0
    for t in trades:
        val = float(t['sell_price']) * float(t['shares'])
        if val > 0:
            cash_flows.append((safe_date(t['trade_date']), val))
        if safe_date(t['trade_date']).year == today.year:
            realized_pnl += (float(t['sell_price']) - float(t['cost_basis'])) * float(t['shares'])
            realized_cost += float(t['cost_basis']) * float(t['shares'])
            
    # Inflow (Unrealized Current Value of Portfolio)
    if total_val > 0:
        cash_flows.append((today, total_val))

    # Calculate XIRR using the Secant Method
    portfolio_xirr = 0.0
    if cash_flows:
        cash_flows.sort(key=lambda x: x[0])
        d0 = cash_flows[0][0]
        amounts = [cf[1] for cf in cash_flows]
        
        # We can only calculate XIRR if there is at least one negative and one positive cash flow
        if min(amounts) < 0 and max(amounts) > 0:
            def npv(rate):
                if rate <= -1.0: return float('inf')
                return sum(cf / (1.0 + rate)**((d - d0).days / 365.25) for d, cf in cash_flows)
            r0, r1 = 0.0, 0.1
            for _ in range(50):
                npv0 = npv(r0)
                npv1 = npv(r1)
                if abs(npv1) < 1e-4:
                    portfolio_xirr = round(r1 * 100, 2)
                    break
                if npv1 == npv0: break
                try:
                    r2 = r1 - npv1 * (r1 - r0) / (npv1 - npv0)
                except ZeroDivisionError:
                    break
                r0, r1 = r1, r2

    return jsonify({
        'portfolio_ytd': portfolio_ytd,
        'portfolio_xirr': portfolio_xirr,
        'sp500_ytd': sp500_ytd,
        'beating': (portfolio_ytd is not None and sp500_ytd is not None and portfolio_ytd > sp500_ytd),
        'diff': round(portfolio_ytd - sp500_ytd, 2) if portfolio_ytd is not None and sp500_ytd is not None else None,
        'year': today.year,
        'per_symbol': {sym: sym_ytd.get(sym) for sym in sym_ytd},
        'realized_pnl': round(realized_pnl, 2),
        'realized_cost': round(realized_cost, 2),
        'realized_trades_ytd': len([t for t in trades if safe_date(t['trade_date']).year == today.year])
    })


def _close_on_or_before(chart_result, target_date):
    """Close on target_date, or the last trading day before it (never after)."""
    from datetime import date as _dt, timedelta as _td
    ts = chart_result.get('timestamp') or []
    closes = chart_result['indicators']['quote'][0].get('close', [])
    best = None
    for t, c in zip(ts, closes):
        if c is None:
            continue
        d = _dt(1970, 1, 1) + _td(seconds=t)
        if d <= target_date:
            best = c
    return best

# ── Daughter/Romi ─────────────────────────────────────────────────
@app.route('/api/daughter', methods=['GET'])
@auth_required
def get_daughter():
    child = _child(request.args.get('child'))
    conn = get_db(); r = q(conn, 'SELECT * FROM daughter_investment WHERE child=? ORDER BY year,month', (child,)); close_db(conn)
    return jsonify(r)

@app.route('/api/daughter', methods=['POST'])
@auth_required
def add_daughter_entry():
    d = request.json
    child = _child(d.get('child'))
    ils = float(d.get('ils_invested',300)); rate = float(d['usd_ils_rate']); ivv = float(d['ivv_price_usd'])
    shares = (ils/rate)/ivv
    conn = get_db()
    rows = q(conn, 'SELECT * FROM daughter_investment WHERE child=? ORDER BY year,month', (child,))
    if any((r['year'], r['month']) == (d['year'], d['month']) for r in rows):
        close_db(conn)
        return jsonify({'error': f"Entry already exists for {d['year']}-{int(d['month']):02d}"}), 409
    prior = 0.0
    for r in rows:
        if (r['year'],r['month']) < (d['year'],d['month']): prior = r['cumulative_shares']
    cumulative = round(prior+shares, 6)
    run(conn, 'INSERT INTO daughter_investment (child,year,month,ils_invested,usd_ils_rate,ivv_price_usd,shares_purchased,cumulative_shares) VALUES (?,?,?,?,?,?,?,?)',
        (child,d['year'],d['month'],ils,rate,ivv,round(shares,6),cumulative))
    close_db(conn); _recompute_daughter(child); return jsonify({'status':'ok'})

@app.route('/api/daughter/fetch-prices', methods=['GET'])
@auth_required
def fetch_ivv_prices():
    import calendar; from datetime import date as dt
    headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)',
        'Accept': 'application/json, text/plain, */*',
        'Accept-Language': 'en-US,en;q=0.9',
        'Origin': 'https://finance.yahoo.com',
        'Referer': 'https://finance.yahoo.com',
    }
    yr = request.args.get('year', type=int)
    mo = request.args.get('month', type=int)
    if yr and mo:
        td = min(15, calendar.monthrange(yr, mo)[1])
        target = dt(yr, mo, td); epoch = dt(1970, 1, 1)
        p1 = int((target - epoch).days) * 86400 - 10 * 86400
        p2 = int((target - epoch).days) * 86400 + 2 * 86400
        ivv_urls = [
            f'https://query1.finance.yahoo.com/v8/finance/chart/IVV?interval=1d&period1={p1}&period2={p2}',
            f'https://query2.finance.yahoo.com/v8/finance/chart/IVV?interval=1d&period1={p1}&period2={p2}',
            'https://query1.finance.yahoo.com/v8/finance/chart/IVV?interval=1d&range=1mo',
        ]
        ils_urls = [
            f'https://query1.finance.yahoo.com/v8/finance/chart/USDILS=X?interval=1d&period1={p1}&period2={p2}',
            f'https://query2.finance.yahoo.com/v8/finance/chart/USDILS=X?interval=1d&period1={p1}&period2={p2}',
        ]
    else:
        ivv_urls = [
            'https://query1.finance.yahoo.com/v8/finance/chart/IVV?interval=1d&range=5d',
            'https://query2.finance.yahoo.com/v8/finance/chart/IVV?interval=1d&range=5d',
        ]
        ils_urls = [
            'https://query1.finance.yahoo.com/v8/finance/chart/USDILS=X?interval=1d&range=5d',
            'https://query2.finance.yahoo.com/v8/finance/chart/USDILS=X?interval=1d&range=5d',
        ]

    def fp(urls):
        last_err = None
        for url in urls:
            try:
                rd = req_lib.get(url, timeout=10, headers=headers).json()['chart']['result'][0]
                if yr and mo:
                    price = _close_on_or_before(rd, target)
                    if price: return price
                    continue
                closes = [c for c in rd['indicators']['quote'][0].get('close', []) if c is not None]
                if closes: return closes[-1]
                meta = rd['meta']
                price = (meta.get('regularMarketPrice') or meta.get('chartPreviousClose') or meta.get('previousClose'))
                if price: return price
            except Exception as e:
                last_err = e
        raise last_err or Exception('No price found')

    result = {}
    try: result['ivv_price'] = fp(ivv_urls)
    except Exception as e: result['ivv_price'] = None; result['ivv_error'] = str(e)

    try: result['usd_ils_rate'] = fp(ils_urls)
    except: result['usd_ils_rate'] = None

    # Fallback to open.er-api.com (today's rate) only for current/no month,
    # never as a substitute for a historical month's rate.
    from datetime import date as _today
    _is_current = (not yr) or (yr == _today.today().year and mo == _today.today().month)
    if not result.get('usd_ils_rate') and _is_current:
        try: result['usd_ils_rate'] = req_lib.get('https://open.er-api.com/v6/latest/USD', timeout=10).json()['rates']['ILS']
        except: result['usd_ils_rate'] = None

    return jsonify(result)

@app.route('/api/daughter/<int:did>', methods=['DELETE'])
@auth_required
def delete_daughter(did):
    conn = get_db()
    rows = q(conn, 'SELECT child FROM daughter_investment WHERE id=?', (did,))
    run(conn, 'DELETE FROM daughter_investment WHERE id=?',(did,)); close_db(conn)
    _recompute_daughter(_child(rows[0]['child']) if rows else 'romi'); return jsonify({'status':'ok'})

def _recompute_daughter(child='romi'):
    conn = get_db(); rows = q(conn,'SELECT id,shares_purchased FROM daughter_investment WHERE child=? ORDER BY year,month', (child,))
    c = 0.0
    for r in rows:
        c += r['shares_purchased']
        run(conn,'UPDATE daughter_investment SET cumulative_shares=? WHERE id=?',(round(c,6),r['id']))
    close_db(conn)

# ── Auto-accumulation: fill missing months up to today ────────────
@app.route('/api/daughter/auto-accumulate', methods=['POST'])
@auth_required
def auto_accumulate():
    """Auto-fill any months from start_year/month up to today (15th) that are missing."""
    import calendar
    from datetime import date as dt, datetime as dtime
    today = dt.today()
    d = request.json or {}
    start_year  = int(d.get('start_year',  2024))
    start_month = int(d.get('start_month', 1))
    ils_per_month = float(d.get('ils_per_month', 300))
    child = _child(d.get('child'))

    conn = get_db()
    existing = q(conn, 'SELECT year, month FROM daughter_investment WHERE child=?', (child,))
    existing_set = {(r['year'], r['month']) for r in existing}
    close_db(conn)

    headers = {
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64)',
        'Accept': 'application/json',
        'Referer': 'https://finance.yahoo.com',
    }

    added = []
    errors = []
    year, month = start_year, start_month
    epoch = dt(1970, 1, 1)

    while (year, month) <= (today.year, today.month):
        # Only process if past the 15th (data should be available)
        cutoff = dt(year, month, 15)
        if today < cutoff:
            break
        if (year, month) not in existing_set:
            # Fetch IVV price around the 15th
            td = min(15, calendar.monthrange(year, month)[1])
            target = dt(year, month, td)
            p1 = int((target - epoch).days) * 86400 - 10 * 86400
            p2 = int((target - epoch).days) * 86400 + 2 * 86400
            ivv_price = None; rate = None
            for host in ['query1', 'query2']:
                try:
                    url = f'https://{host}.finance.yahoo.com/v8/finance/chart/IVV?interval=1d&period1={p1}&period2={p2}'
                    rd = req_lib.get(url, timeout=10, headers=headers).json()['chart']['result'][0]
                    _p = _close_on_or_before(rd, target)
                    ivv_price = float(_p) if _p else 0
                    if ivv_price: break
                except: continue
            for host in ['query1', 'query2']:
                try:
                    url = f'https://{host}.finance.yahoo.com/v8/finance/chart/USDILS=X?interval=1d&period1={p1}&period2={p2}'
                    rd = req_lib.get(url, timeout=10, headers=headers).json()['chart']['result'][0]
                    _p = _close_on_or_before(rd, target)
                    rate = float(_p) if _p else 0
                    if rate: break
                except: continue
            if not rate and (year, month) == (today.year, today.month):
                try: rate = float(req_lib.get('https://open.er-api.com/v6/latest/USD', timeout=8).json()['rates']['ILS'])
                except: pass
            if ivv_price and rate and ivv_price > 0 and rate > 0:
                shares = round((ils_per_month / rate) / ivv_price, 6)
                conn2 = get_db()
                existing2 = q(conn2, 'SELECT * FROM daughter_investment WHERE child=? ORDER BY year,month', (child,))
                prior = 0.0
                for r in existing2:
                    if (r['year'], r['month']) < (year, month): prior = r['cumulative_shares']
                cumulative = round(prior + shares, 6)
                run(conn2, 'INSERT INTO daughter_investment (child,year,month,ils_invested,usd_ils_rate,ivv_price_usd,shares_purchased,cumulative_shares) VALUES (?,?,?,?,?,?,?,?)',
                    (child, year, month, ils_per_month, rate, ivv_price, shares, cumulative))
                close_db(conn2)
                existing_set.add((year, month))
                added.append(f'{year}-{month:02d}')
            else:
                errors.append(f'{year}-{month:02d}: ivv={ivv_price} rate={rate}')
        # Next month
        month += 1
        if month > 12: month = 1; year += 1

    _recompute_daughter(child)
    return jsonify({'added': added, 'errors': errors, 'total_added': len(added)})

# ── IVV Actual Purchases ───────────────────────────────────────────
@app.route('/api/ivv-purchases', methods=['GET'])
@auth_required
def get_ivv_purchases():
    child = _child(request.args.get('child'))
    conn = get_db()
    r = q(conn, 'SELECT * FROM ivv_actual_purchase WHERE child=? ORDER BY purchase_date DESC', (child,))
    close_db(conn)
    return jsonify(r)

@app.route('/api/ivv-purchases', methods=['POST'])
@auth_required
def add_ivv_purchase():
    d = request.json; conn = get_db()
    run(conn, 'INSERT INTO ivv_actual_purchase (child,purchase_date,shares,price_usd) VALUES (?,?,?,?)',
        (_child(d.get('child')), d['purchase_date'], float(d['shares']), float(d['price_usd'])))
    close_db(conn)
    return jsonify({'status':'ok'})

@app.route('/api/ivv-purchases/<int:pid>', methods=['DELETE'])
@auth_required
def delete_ivv_purchase(pid):
    conn = get_db()
    run(conn, 'DELETE FROM ivv_actual_purchase WHERE id=?', (pid,))
    close_db(conn)
    return jsonify({'status':'ok'})

# ── Export / Import ───────────────────────────────────────────────
@app.route('/api/export', methods=['GET'])
@auth_required
def export_data():
    conn = get_db()
    data = {
        'exported_at': datetime.utcnow().isoformat(),
        'transactions': q(conn, f'SELECT year,month,type,description,amount FROM {TBL}'),
        'assets':       q(conn, 'SELECT year,month,account_name,account_type,balance FROM asset_snapshot'),
        'mortgage':     q(conn, 'SELECT year,month,remaining_balance FROM mortgage_entry'),
        'stocks':       q(conn, 'SELECT symbol,purchase_price,quantity,purchase_date,notes FROM stock_holding'),
        'daughter':     q(conn, 'SELECT child,year,month,ils_invested,usd_ils_rate,ivv_price_usd,shares_purchased,cumulative_shares FROM daughter_investment ORDER BY child,year,month'),
        'ivv_purchases': q(conn, 'SELECT child,purchase_date,shares,price_usd FROM ivv_actual_purchase ORDER BY child,purchase_date'),
    }
    close_db(conn)
    buf = io.BytesIO(json.dumps(data,indent=2).encode('utf-8')); buf.seek(0)
    return send_file(buf, mimetype='application/json', as_attachment=True,
                     download_name=f"family_finance_backup_{datetime.utcnow().strftime('%Y%m%d_%H%M%S')}.json")

@app.route('/api/import', methods=['POST'])
@auth_required
def import_data():
    if 'file' not in request.files: return jsonify({'error':'No file'}),400
    try: data = json.load(request.files['file'])
    except Exception as e: return jsonify({'error':str(e)}),400
    conn = get_db(); counts = {}
    for r in data.get('transactions',[]):
        run(conn, f'INSERT INTO {TBL} (year,month,type,description,amount) VALUES (?,?,?,?,?)',
            (r['year'],r['month'],r['type'],r['description'],r['amount']))
    counts['transactions'] = len(data.get('transactions',[]))
    for r in data.get('assets',[]):
        run(conn, 'INSERT INTO asset_snapshot (year,month,account_name,account_type,balance) VALUES (?,?,?,?,?)',
            (r['year'],r['month'],r['account_name'],r['account_type'],r['balance']))
    counts['assets'] = len(data.get('assets',[]))
    for r in data.get('mortgage',[]):
        run(conn, 'INSERT INTO mortgage_entry (year,month,remaining_balance) VALUES (?,?,?)',
            (r['year'],r['month'],r['remaining_balance']))
    counts['mortgage'] = len(data.get('mortgage',[]))
    for r in data.get('stocks',[]):
        run(conn, 'INSERT INTO stock_holding (symbol,purchase_price,quantity,purchase_date,notes) VALUES (?,?,?,?,?)',
            (r['symbol'],r['purchase_price'],r['quantity'],r.get('purchase_date',''),r.get('notes','')))
    counts['stocks'] = len(data.get('stocks',[]))
    _existing = {(r.get('child') or 'romi', r['year'], r['month']) for r in q(conn, 'SELECT child,year,month FROM daughter_investment')}
    _added = 0
    for r in data.get('daughter',[]):
        if (_child(r.get('child')), r['year'], r['month']) in _existing:
            continue
        run(conn, 'INSERT INTO daughter_investment (child,year,month,ils_invested,usd_ils_rate,ivv_price_usd,shares_purchased,cumulative_shares) VALUES (?,?,?,?,?,?,?,?)',
            (_child(r.get('child')),r['year'],r['month'],r['ils_invested'],r['usd_ils_rate'],r['ivv_price_usd'],r['shares_purchased'],r['cumulative_shares']))
        _added += 1
    counts['daughter'] = _added
    for r in data.get('ivv_purchases',[]):
        run(conn, 'INSERT INTO ivv_actual_purchase (child,purchase_date,shares,price_usd) VALUES (?,?,?,?)',
            (_child(r.get('child')),r['purchase_date'],r['shares'],r['price_usd']))
    counts['ivv_purchases'] = len(data.get('ivv_purchases',[]))
    close_db(conn); return jsonify({'status':'ok','imported':counts})

@app.route('/api/debug-prices', methods=['GET'])
@auth_required
def debug_prices():
    h={'User-Agent':'Mozilla/5.0','Referer':'https://finance.yahoo.com'}; r={'db':'pg' if PG else 'sqlite'}
    try:
        rd=req_lib.get('https://query1.finance.yahoo.com/v8/finance/chart/IVV?interval=1d&range=5d',timeout=10,headers=h).json()['chart']['result'][0]
        r['ivv_meta']=rd['meta']; r['ivv_closes']=[c for c in rd['indicators']['quote'][0].get('close',[]) if c][-5:]
    except Exception as e: r['ivv_error']=str(e)
    try: r['usd_ils']=req_lib.get('https://open.er-api.com/v6/latest/USD',timeout=10).json()['rates'].get('ILS')
    except Exception as e: r['usd_ils_error']=str(e)
    return jsonify(r)

if __name__=='__main__': app.run(debug=True,port=5000)
