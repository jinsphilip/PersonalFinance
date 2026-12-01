import os
import sys
import uuid
from datetime import date, timedelta

from flask import Flask, request, jsonify, render_template, session, redirect, send_file
from models import (
    db, MutualFund, Stock, BankAccount, Loan, ChitFund, FixedDeposit,
    CreditGiven, Income, Expense, Transfer,
    Account, Transaction, AccountTypeMaster, TransactionCategoryMaster, StagedTransaction,
    NetWorthSnapshot, AnalysisReport,
)
import prices
import services
import ingestion
import analysis
import ai_sandbox

# When packaged as a standalone executable (PyInstaller), bundled files live in a
# temporary extraction dir exposed as sys._MEIPASS, while the database must be stored
# in a persistent, writable location next to the executable.
FROZEN = getattr(sys, 'frozen', False)
if FROZEN:
    BUNDLE_DIR = sys._MEIPASS                       # read-only: templates + static
    APP_DIR = os.path.dirname(sys.executable)       # writable: finance.db lives here
    app = Flask(
        __name__,
        template_folder=os.path.join(BUNDLE_DIR, 'templates'),
        static_folder=os.path.join(BUNDLE_DIR, 'static'),
    )
    db_path = os.path.join(APP_DIR, 'finance.db')
    app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///' + db_path
    IS_SQLITE = True
elif os.environ.get('DATABASE_URL'):
    # Hosted Postgres (e.g. Neon on Render's free tier). Durable, no local file.
    app = Flask(__name__)
    import re as _re
    # Force the psycopg2 driver explicitly. A bare postgresql:// lets SQLAlchemy
    # pick a default DBAPI that may be psycopg v3 (not installed) -> ImportError.
    _url = _re.sub(r'^postgres(ql)?(\+[a-z0-9]+)?://',
                   'postgresql+psycopg2://', os.environ['DATABASE_URL'], count=1)
    app.config['SQLALCHEMY_DATABASE_URI'] = _url
    db_path = None
    IS_SQLITE = False
else:
    app = Flask(__name__)
    IS_SQLITE = True
    # Pin to ONE explicit absolute file so the DB can never silently move between
    # the project root and instance/ across Flask-SQLAlchemy versions (which is
    # what caused a fresh/empty DB to be read while real data sat in the other
    # file). Prefer an existing finance.db; default to instance/finance.db.
    _BASE = os.path.dirname(os.path.abspath(__file__))
    _inst = os.path.join(_BASE, 'instance', 'finance.db')
    _root = os.path.join(_BASE, 'finance.db')
    # Tests / CI set FINTRACKER_DB to a throwaway file so they never touch real data.
    _override = os.environ.get('FINTRACKER_DB')
    if _override:
        db_path = _override
    elif os.path.exists(_inst):
        db_path = _inst
    elif os.path.exists(_root):
        db_path = _root
    else:
        os.makedirs(os.path.join(_BASE, 'instance'), exist_ok=True)
        db_path = _inst
    app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite:///' + db_path

app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
if IS_SQLITE:
    # Wait up to 30s for a busy lock instead of failing immediately (sqlite default 5s).
    app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {'connect_args': {'timeout': 30}}
else:
    # Neon/managed Postgres drops idle connections; pre-ping avoids stale-conn errors.
    app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {'pool_pre_ping': True}
db.init_app(app)


# ─── Authentication (session login) ──────────────────────────────────────────
# A password gate for exposing the app beyond localhost (e.g. via a tunnel).
# It is OFF by default so local desktop use is frictionless: set the env var
# FINTRACKER_PASSWORD to turn it on. The session secret is persisted so logins
# survive restarts.
_WRITABLE_DIR = APP_DIR if 'APP_DIR' in dir() else os.path.dirname(os.path.abspath(__file__))


def _load_or_create_secret():
    path = os.path.join(_WRITABLE_DIR, '.flask_secret')
    try:
        with open(path) as fh:
            key = fh.read().strip()
            if key:
                return key
    except OSError:
        pass
    import secrets as _secrets
    key = _secrets.token_hex(32)
    try:
        with open(path, 'w') as fh:
            fh.write(key)
    except OSError:
        pass
    return key


_PW_PLACEHOLDER = 'choose-a-strong-password'


def _read_text_any_encoding(path):
    """Read a text file, tolerating UTF-8 (with/without BOM), UTF-16, or latin-1
    (editors save .bat/.txt in various encodings). Returns '' if unreadable."""
    try:
        with open(path, 'rb') as fh:
            raw = fh.read()
    except OSError:
        return ''
    for enc in ('utf-8-sig', 'utf-16', 'latin-1'):
        try:
            return raw.decode(enc)
        except (UnicodeError, LookupError):
            continue
    return raw.decode('utf-8', errors='ignore')


def _clean_pw(val):
    val = (val or '').strip().strip('"').strip()
    return '' if not val or val == _PW_PLACEHOLDER else val


def _password_from_txt():
    """Simplest option: a plain password.txt whose entire content is the password."""
    return _clean_pw(_read_text_any_encoding(os.path.join(_WRITABLE_DIR, 'password.txt')))


def _password_from_bat():
    """Read FINTRACKER_PASSWORD out of set_api_key.bat (any encoding)."""
    import re
    text = _read_text_any_encoding(os.path.join(_WRITABLE_DIR, 'set_api_key.bat'))
    m = re.search(r'FINTRACKER_PASSWORD\s*=\s*"?([^"\r\n]+)"?', text, re.IGNORECASE)
    return _clean_pw(m.group(1)) if m else ''


def _resolve_password():
    """Login password from (in order): env var, password.txt, set_api_key.bat.
    Works regardless of how the app is launched."""
    return (os.environ.get('FINTRACKER_PASSWORD'
    '') or _password_from_txt()
            or _password_from_bat())


def _load_env_from_bat(names):
    """For each var not already in the environment, read `set "NAME=value"` out of
    set_api_key.bat and put it in os.environ. So API keys work regardless of how
    the app is launched (bare `python app.py`, run.bat, etc.), same as the login
    password. Ignores blank/placeholder values."""
    import re
    text = _read_text_any_encoding(os.path.join(_WRITABLE_DIR, 'set_api_key.bat'))
    if not text:
        return
    for name in names:
        if os.environ.get(name):
            continue
        m = re.search(re.escape(name) + r'\s*=\s*"?([^"\r\n]+)"?', text, re.IGNORECASE)
        if not m:
            continue
        val = m.group(1).strip().strip('"').strip()
        if val and 'your-' not in val.lower() and 'your_key' not in val.lower() and val != 'sk-ant-your-key-here':
            os.environ[name] = val


_load_env_from_bat(['ANTHROPIC_API_KEY', 'DAYTONA_API_KEY', 'NGROK_DOMAIN', 'AI_MODEL'])

app.secret_key = os.environ.get('FINTRACKER_SECRET') or _load_or_create_secret()
app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(days=30)
APP_PASSWORD = _resolve_password()


def _is_local_request():
    """True only for genuine localhost access with no proxy/tunnel in front.
    Tunnels (ngrok/cloudflared) reach a non-loopback Host and add X-Forwarded-*
    headers, so this also defeats a spoofed `Host: localhost`."""
    host = (request.host or '').split(':')[0].lower()
    if host not in ('localhost', '127.0.0.1', '::1', '[::1]'):
        return False
    if request.headers.get('X-Forwarded-For') or request.headers.get('X-Forwarded-Host'):
        return False
    return True


@app.before_request
def _require_login():
    if not APP_PASSWORD:
        # No password configured: allow localhost (desktop), but FAIL CLOSED for
        # anything arriving over a tunnel / from another host, so a forgotten
        # password can never expose data publicly.
        if _is_local_request():
            return
        return (
            '<h2>Remote access is disabled</h2><p>This app is running without a '
            'login password, so it only serves the local machine. To use it over '
            'a tunnel or your network, set <code>FINTRACKER_PASSWORD</code> and '
            'restart.</p>', 403
        )
    if request.endpoint == 'static' or request.path.startswith('/login'):
        return
    if session.get('authed'):
        return
    if request.path.startswith('/api/'):
        return jsonify({'error': 'unauthorized'}), 401
    return redirect('/login')


# Every new SQLite connection: enable WAL (readers don't block the writer) and a
# generous busy timeout, so the price-refresh write can't collide with the
# browser's concurrent reads and raise "database is locked". Registered on the
# Engine class so it applies without needing an app context at import time.
from sqlalchemy import event
from sqlalchemy.engine import Engine


@event.listens_for(Engine, 'connect')
def _sqlite_pragmas(dbapi_connection, _record):
    import sqlite3
    if isinstance(dbapi_connection, sqlite3.Connection):
        cur = dbapi_connection.cursor()
        cur.execute('PRAGMA journal_mode=WAL')
        cur.execute('PRAGMA busy_timeout=30000')
        cur.close()


app.config['SEND_FILE_MAX_AGE_DEFAULT'] = 0   # let asset-version query control caching


def _asset_version():
    """Max mtime of the CSS/JS so their ?v= changes when they change → browsers
    fetch the new file automatically (no hard-refresh needed, esp. on mobile)."""
    base = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'static')
    latest = 0
    for name in ('style.css', 'app.js'):
        try:
            latest = max(latest, int(os.path.getmtime(os.path.join(base, name))))
        except OSError:
            pass
    return latest


@app.context_processor
def _inject_asset_v():
    return {'asset_v': _asset_version()}


@app.after_request
def _no_cache_api(response):
    """Stop the browser from serving stale JSON after a mutation (e.g. a loan
    prepayment): the dashboard/loans GETs must always hit the server."""
    if request.path.startswith('/api/'):
        response.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate'
        response.headers['Pragma'] = 'no-cache'
        response.headers['Expires'] = '0'
    return response


# ─── Legacy → ledger migration ──────────────────────────────────────────────

# Old expense category labels → new ledger category codes.
_LEGACY_EXPENSE_MAP = {
    'Food': 'EXPENSE_FOOD', 'Transport': 'EXPENSE_TRANSPORT', 'Shopping': 'EXPENSE_SHOPPING',
    'Health': 'EXPENSE_HEALTH', 'Entertainment': 'EXPENSE_ENTERTAINMENT',
    'Utilities': 'EXPENSE_UTILITIES', 'Rent': 'EXPENSE_RENT', 'Education': 'EXPENSE_EDUCATION',
    'Fuel': 'EXPENSE_FUEL', 'Chit Contribution': 'CHIT_INSTALLMENT', 'EMI': 'EMI',
    'Other': 'EXPENSE_OTHER',
}


def ensure_legacy_columns():
    """Add columns introduced after a table first shipped.

    db.create_all() creates missing tables but never alters existing ones, so a
    pre-existing finance.db keeps its old `credits` / `chit_funds` schema. The
    ORM then selects columns (account_id, …) that aren't there yet and crashes.
    Patch them in with raw SQL — guarded by PRAGMA — before any ORM query runs.
    """
    patches = {
        'credits': [('account_id', 'INTEGER')],
        'chit_funds': [('account_id', 'INTEGER')],
        'stocks': [('currency', "VARCHAR(8) DEFAULT 'INR'"), ('fx_rate', 'FLOAT DEFAULT 1.0'),
                   ('purchase_date', 'VARCHAR(20)'), ('prev_close', 'FLOAT'), ('tags', 'VARCHAR(255)'),
                   ('week52_high', 'FLOAT'), ('week52_low', 'FLOAT')],
        'mutual_funds': [
            ('is_sip', 'BOOLEAN DEFAULT 0'), ('sip_amount', 'FLOAT DEFAULT 0'),
            ('sip_day', 'INTEGER'), ('sip_frequency', "VARCHAR(15) DEFAULT 'monthly'"),
            ('sip_start_date', 'VARCHAR(20)'), ('sip_status', "VARCHAR(15) DEFAULT 'active'"),
            ('sip_account_id', 'INTEGER'),
        ],
        'loans': [('advance_amount', 'FLOAT DEFAULT 0')],
        'bank_accounts': [('account_subtype', "VARCHAR(20) DEFAULT 'bank'")],
        'expenses': [('account_name', 'VARCHAR(100)')],
        'transfers': [('from_account_name', 'VARCHAR(100)'),
                      ('to_account_name', 'VARCHAR(100)')],
    }
    with db.engine.connect() as conn:
        for table, cols in patches.items():
            existing = [r[1] for r in conn.execute(db.text(f"PRAGMA table_info({table})")).fetchall()]
            if not existing:
                continue  # table doesn't exist on this DB — create_all handles it
            for name, decl in cols:
                if name not in existing:
                    conn.execute(db.text(f"ALTER TABLE {table} ADD COLUMN {name} {decl}"))
        conn.commit()


def migrate_legacy_if_needed():
    """One-time move of pre-ledger cash data into accounts + transactions.

    Runs only when the ledger is empty but legacy bank accounts exist. Existing
    BankAccount balances already net out their expenses/transfers, so historical
    transactions are recorded WITHOUT re-applying balance effects (no double count).
    """
    if Account.query.first() is not None:
        return  # ledger already populated (fresh seed or prior migration)
    if BankAccount.query.first() is None:
        return  # nothing legacy to migrate

    services.seed_masters()

    # Banks / wallets → accounts, keeping an old-id → new-account map.
    id_map = {}
    for b in BankAccount.query.all():
        is_wallet = (b.account_subtype or '').lower() == 'wallet' or (b.account_type or '').lower() == 'wallet'
        subtype = 'wallet' if is_wallet else 'bank'
        acct = Account(
            name=b.bank_name,
            account_type_code='WALLET' if subtype == 'wallet' else 'BANK',
            current_balance=b.balance or 0,
            subtype=subtype,
            meta=b.account_number or '',
        )
        db.session.add(acct)
        db.session.flush()
        id_map[b.id] = acct.id

    def _hist(**kw):
        """Insert a historical transaction without touching balances."""
        db.session.add(Transaction(status='posted', source='manual', **kw))

    for e in Expense.query.all():
        _hist(
            from_account_id=id_map.get(e.account_id),
            amount=e.amount or 0,
            category_code=_LEGACY_EXPENSE_MAP.get(e.category, 'EXPENSE_OTHER'),
            transaction_date=e.date, description=e.description or '',
        )
    for t in Transfer.query.all():
        _hist(
            from_account_id=id_map.get(t.from_account_id),
            to_account_id=id_map.get(t.to_account_id),
            amount=t.amount or 0, category_code='TRANSFER',
            transaction_date=t.date, description=t.notes or '',
        )
    for i in Income.query.all():
        cat = 'SALARY' if i.income_type == 'salary' else ('DIVIDEND' if i.income_type == 'dividend' else 'OTHER_INCOME')
        _hist(
            amount=i.amount or 0, category_code=cat,
            transaction_date=i.date,
            description=i.description or i.employer or i.stock_name or '',
        )

    # Friendly loans → LOAN_ASSET accounts holding the outstanding receivable.
    for c in CreditGiven.query.all():
        outstanding = (c.amount or 0) if c.status == 'outstanding' else 0
        acct = Account(
            name=f'Loan · {c.person_name}', account_type_code='LOAN_ASSET',
            current_balance=outstanding, subtype='loan_asset', meta=c.person_name,
        )
        db.session.add(acct)
        db.session.flush()
        c.account_id = acct.id

    # Chits → linked CHIT accounts holding accumulated contributions.
    for ch in ChitFund.query.all():
        acct = Account(
            name=ch.chit_name, account_type_code='CHIT',
            current_balance=0, subtype='chit', meta=ch.organizer or '',
            is_liability=(ch.auction_status == 'auctioned'),
        )
        db.session.add(acct)
        db.session.flush()
        ch.account_id = acct.id

    db.session.commit()


def _backup_db(keep=10):
    """Snapshot the DB into backups/ on every startup, keeping the newest `keep`.
    A consistent copy via the sqlite backup API (handles WAL). Best-effort."""
    try:
        if not os.path.exists(db_path) or os.path.getsize(db_path) == 0:
            return
        import sqlite3 as _sq, glob as _glob, shutil as _shutil
        from datetime import datetime as _dt
        bdir = os.path.join(os.path.dirname(db_path) or '.', 'backups')
        os.makedirs(bdir, exist_ok=True)
        dest = os.path.join(bdir, 'finance-' + _dt.now().strftime('%Y%m%d-%H%M%S') + '.db')
        src = _sq.connect(db_path)
        dst = _sq.connect(dest)
        with dst:
            src.backup(dst)
        src.close(); dst.close()
        for old in sorted(_glob.glob(os.path.join(bdir, 'finance-*.db')))[:-keep]:
            try:
                os.remove(old)
            except OSError:
                pass
    except Exception:
        pass   # never let a backup failure stop the app


if not APP_PASSWORD:
    print('[warn] No FINTRACKER_PASSWORD set — remote/tunnel access is blocked; '
          'localhost only. Set it to enable login + remote access.')

with app.app_context():
    if IS_SQLITE:
        _backup_db()              # snapshot current data before doing anything
    db.create_all()
    if IS_SQLITE:
        ensure_legacy_columns()   # patch new columns onto pre-existing SQLite tables
    services.seed_masters()
    migrate_legacy_if_needed()


# ─── Page routes ───────────────────────────────────────────────────────────────

@app.route('/')
def dashboard():
    return render_template('dashboard.html')

@app.route('/mutual-funds')
def mutual_funds_page():
    return render_template('mutual_funds.html')

@app.route('/stocks')
def stocks_page():
    return render_template('stocks.html')

@app.route('/admin')
def admin_page():
    return render_template('admin.html', is_sqlite=IS_SQLITE)


@app.route('/admin/db/download')
def admin_db_download():
    """Download a WAL-consistent copy of the live SQLite database (backup).
    Not applicable on Postgres — use your Postgres provider's backups there."""
    if not IS_SQLITE:
        return jsonify({'error': 'Download is for SQLite only. On Postgres use '
                                 'your provider (e.g. Neon) backups/branching.'}), 400
    import sqlite3 as _sq, tempfile as _tf
    if not os.path.exists(db_path):
        return jsonify({'error': 'no database yet'}), 404
    fd, tmp = _tf.mkstemp(suffix='.db', dir=os.path.dirname(db_path) or None)
    os.close(fd)
    src = _sq.connect(db_path); dst = _sq.connect(tmp)
    with dst:
        src.backup(dst)
    src.close(); dst.close()
    fname = 'finance-' + date.today().isoformat() + '.db'
    return send_file(tmp, as_attachment=True, download_name=fname,
                     mimetype='application/x-sqlite3')


def _import_sqlite_into_active_db(src_path):
    """Copy every row from a FinTracker SQLite file into the CURRENTLY active
    database (SQLite or Postgres). Clears existing rows first, inserts parents
    before children (FK-safe), keeps only columns the current schema has, and
    resets Postgres id sequences afterwards. Returns a per-table count dict."""
    from sqlalchemy import create_engine, inspect as _inspect, select as _select, Table, MetaData
    # The *_master tables are reference data the app seeds itself on startup — never
    # import them (a legacy/odd file can carry bad rows). User data references their
    # codes, which already exist from seed_masters().
    MASTERS = {'account_types_master', 'transaction_categories_master'}
    src = create_engine('sqlite:///' + src_path)
    src_insp = _inspect(src)
    src_tables = set(src_insp.get_table_names())
    tables = [t for t in db.metadata.sorted_tables if t.name not in MASTERS]  # parents first
    counts = {}
    tgt = db.engine
    try:
        with tgt.begin() as t, src.connect() as s:
            for tbl in reversed(tables):            # clear children first
                t.execute(tbl.delete())
            for tbl in tables:                      # insert parents first
                if tbl.name not in src_tables:
                    continue
                src_cols = {c['name'] for c in src_insp.get_columns(tbl.name)}
                shared = [c.name for c in tbl.columns if c.name in src_cols]  # match by name
                if not shared:
                    continue
                src_tbl = Table(tbl.name, MetaData(), autoload_with=src)
                sel = _select(*[src_tbl.c[name] for name in shared])
                rows = [dict(zip(shared, r)) for r in s.execute(sel).all()]
                if rows:
                    try:
                        t.execute(tbl.insert(), rows)
                    except Exception as e:
                        raise RuntimeError(f"table '{tbl.name}': {e}") from e
                    counts[tbl.name] = len(rows)
        if tgt.dialect.name == 'postgresql':        # bump SERIAL sequences past copied ids
            from sqlalchemy import text as _text
            with tgt.begin() as t:
                for tbl in tables:
                    pk = list(tbl.primary_key.columns)
                    if len(pk) == 1 and str(pk[0].type).upper().startswith(('INT', 'BIG')):
                        col = pk[0].name
                        try:
                            t.execute(_text(
                                f"SELECT setval(pg_get_serial_sequence('{tbl.name}', '{col}'), "
                                f"COALESCE((SELECT MAX({col}) FROM {tbl.name}), 1))"))
                        except Exception:
                            pass
    finally:
        src.dispose()
    return counts


@app.route('/admin/db/upload', methods=['POST'])
def admin_db_upload():
    """Import a FinTracker SQLite file into the live database (SQLite or Postgres),
    replacing all current data. Used to move your PC's finance.db to a hosted DB."""
    import sqlite3 as _sq, tempfile as _tf
    f = request.files.get('dbfile')
    if not f or not f.filename:
        return jsonify({'error': 'no file uploaded'}), 400
    fd, incoming = _tf.mkstemp(suffix='.db')
    os.close(fd)
    f.save(incoming)
    try:
        con = _sq.connect(incoming)
        tables = {r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        con.close()
        if 'stocks' not in tables:
            return jsonify({'error': 'not a FinTracker database (no stocks table)'}), 400
        counts = _import_sqlite_into_active_db(incoming)
        total = sum(counts.values())
        return jsonify({'ok': True, 'message': f'Imported {total} rows across '
                        f'{len(counts)} tables.', 'counts': counts})
    except Exception as e:
        return jsonify({'error': 'Import failed: ' + str(e)[:200]}), 400
    finally:
        try: os.remove(incoming)
        except OSError: pass


@app.route('/bank-accounts')
@app.route('/accounts')
def accounts_page():
    return render_template('accounts.html')

@app.route('/loans')
def loans_page():
    return render_template('loans.html')

@app.route('/chit-funds')
def chit_funds_page():
    return render_template('chit_funds.html')

@app.route('/fixed-deposits')
def fixed_deposits_page():
    return render_template('fixed_deposits.html')

@app.route('/credits')
def credits_page():
    return render_template('credits.html')

@app.route('/transactions')
@app.route('/income')
@app.route('/expenses')
@app.route('/transfers')
def transactions_page():
    return render_template('transactions.html')

@app.route('/login', methods=['GET', 'POST'])
def login():
    if not APP_PASSWORD:
        return redirect('/')            # auth disabled
    error = ''
    if request.method == 'POST':
        if request.form.get('password') == APP_PASSWORD:
            session.permanent = True
            session['authed'] = True
            return redirect('/')
        error = 'Incorrect password'
    return render_template('login.html', error=error)


@app.route('/logout')
def logout():
    session.clear()
    return redirect('/login')


@app.route('/analysis')
def analysis_page():
    return render_template('analysis.html')

@app.route('/ai-analyst')
def ai_analyst_page():
    return render_template('ai_analyst.html')

@app.route('/backtest')
def backtest_page():
    return render_template('backtest.html')

@app.route('/import')
def import_page():
    return render_template('import.html')


# ─── Master reference ──────────────────────────────────────────────────────────

@app.route('/api/account-types')
def api_account_types():
    return jsonify([t.to_dict() for t in AccountTypeMaster.query.filter_by(is_active=True).all()])

@app.route('/api/categories')
def api_categories():
    return jsonify([c.to_dict() for c in TransactionCategoryMaster.query.all()])


# ─── Dashboard API ─────────────────────────────────────────────────────────────

@app.route('/api/dashboard')
def api_dashboard():
    # Ledger accounts split into assets vs liabilities (chit flips post-auction).
    asset_accounts = 0.0
    liability_accounts = 0.0
    for a in Account.query.filter(Account.account_type_code != 'EXTERNAL').all():
        bal = float(a.current_balance or 0)
        if a.is_liability:
            liability_accounts += bal
        else:
            asset_accounts += bal

    mf_total = sum(f.units * f.current_nav for f in MutualFund.query.all())
    # Convert each holding to INR via its fx_rate (1 for INR-quoted stocks).
    stock_total = sum(s.quantity * s.current_price * (s.fx_rate or 1.0) for s in Stock.query.all())
    fd_total = sum(f.principal_amount for f in FixedDeposit.query.all())
    loan_total = sum(l.outstanding_amount for l in Loan.query.all())

    total_assets = asset_accounts + mf_total + stock_total + fd_total
    total_liabilities = loan_total + liability_accounts
    net_worth = total_assets - total_liabilities

    # Portfolio XIRR (money-weighted) over holdings that carry a start date:
    # each cost is an outflow at its start date; today's value is the inflow.
    import returns
    xirr_flows, dated_current = [], 0.0
    for f in MutualFund.query.all():
        inv = f.units * f.avg_nav
        if f.investment_date and inv > 0:
            xirr_flows.append((f.investment_date, -inv))
            dated_current += f.units * f.current_nav
    for s in Stock.query.all():
        fx = s.fx_rate or 1.0
        inv = s.quantity * s.avg_price * fx
        if s.purchase_date and inv > 0:
            xirr_flows.append((s.purchase_date, -inv))
            dated_current += s.quantity * s.current_price * fx
    portfolio_xirr = None
    if xirr_flows and dated_current > 0:
        xirr_flows.append((date.today().isoformat(), dated_current))
        r = returns.xirr(xirr_flows)
        portfolio_xirr = round(r * 100, 2) if r is not None else None

    # Recent income = latest INFLOW transactions.
    recent_income = [t.to_dict() for t in (
        Transaction.query.join(TransactionCategoryMaster)
        .filter(TransactionCategoryMaster.direction == 'INFLOW', Transaction.status == 'posted')
        .order_by(Transaction.transaction_date.desc()).limit(5).all()
    )]

    # This-month spending by category, from OUTFLOW transactions.
    this_month = date.today().strftime('%Y-%m')
    outflows = (
        Transaction.query.join(TransactionCategoryMaster)
        .filter(TransactionCategoryMaster.direction == 'OUTFLOW',
                Transaction.status == 'posted',
                Transaction.transaction_date.startswith(this_month)).all()
    )
    monthly_expenses = sum(float(t.amount) for t in outflows)
    expense_by_category = {}
    for t in outflows:
        label = t.category.display_name if t.category else t.category_code
        expense_by_category[label] = round(expense_by_category.get(label, 0) + float(t.amount), 2)

    # Recurring monthly commitments: loan EMIs, active SIPs, chit contributions.
    emi_items = [{'type': 'EMI', 'name': f"{l.lender} ({l.loan_type})",
                  'amount': (l.emi_amount or 0) + (l.advance_amount or 0), 'due': l.next_due_date}
                 for l in Loan.query.all() if (l.emi_amount or 0) + (l.advance_amount or 0) > 0]
    sip_items = [{'type': 'SIP', 'name': f.fund_name,
                  'amount': f._monthly_sip(), 'due': f._next_sip_date()}
                 for f in MutualFund.query.all() if f._monthly_sip() > 0]
    chit_items = [{'type': 'Chit', 'name': c.chit_name,
                   'amount': c.monthly_contribution, 'due': None}
                  for c in ChitFund.query.all()
                  if c.monthly_contribution and c.auction_status != 'completed']
    emi_total = round(sum(i['amount'] for i in emi_items), 2)
    sip_total = round(sum(i['amount'] for i in sip_items), 2)
    chit_total = round(sum(i['amount'] for i in chit_items), 2)

    # Capture / refresh today's net-worth snapshot for the trend chart.
    today_str = date.today().isoformat()
    snap = NetWorthSnapshot.query.filter_by(date=today_str).first()
    if not snap:
        snap = NetWorthSnapshot(date=today_str)
        db.session.add(snap)
    snap.net_worth = round(net_worth, 2)
    snap.total_assets = round(total_assets, 2)
    snap.total_liabilities = round(total_liabilities, 2)
    db.session.commit()

    return jsonify({
        'portfolio_xirr': portfolio_xirr,
        'net_worth': round(net_worth, 2),
        'total_assets': round(total_assets, 2),
        'total_liabilities': round(total_liabilities, 2),
        'breakdown': {
            'Cash & Wallets': round(sum(float(a.current_balance or 0) for a in
                Account.query.filter(Account.account_type_code.in_(['BANK', 'WALLET'])).all()), 2),
            'Trading Cash': round(sum(float(a.current_balance or 0) for a in
                Account.query.filter_by(account_type_code='DEMAT').all()), 2),
            'Mutual Funds': round(mf_total, 2),
            'Stocks': round(stock_total, 2),
            'Fixed Deposits': round(fd_total, 2),
            'Loans Given': round(sum(float(a.current_balance or 0) for a in
                Account.query.filter_by(account_type_code='LOAN_ASSET').all()), 2),
        },
        'recent_income': recent_income,
        'monthly_expenses': round(monthly_expenses, 2),
        'expense_by_category': expense_by_category,
        'monthly_commitments': {
            'emi': emi_total, 'sip': sip_total, 'chit': chit_total,
            'total': round(emi_total + sip_total + chit_total, 2),
            'items': sorted(emi_items + sip_items + chit_items,
                            key=lambda i: i['amount'], reverse=True),
        },
    })


@app.route('/api/networth-history')
def api_networth_history():
    """Daily net-worth snapshots for the trend chart, oldest first."""
    snaps = NetWorthSnapshot.query.order_by(NetWorthSnapshot.date).all()
    return jsonify([s.to_dict() for s in snaps])


# ─── Accounts (unified ledger accounts) ─────────────────────────────────────────

_SUBTYPE_TO_TYPE = {'bank': 'BANK', 'wallet': 'WALLET', 'demat': 'DEMAT'}


@app.route('/api/accounts', methods=['GET', 'POST'])
@app.route('/api/bank-accounts', methods=['GET', 'POST'])   # back-compat alias
def api_accounts():
    if request.method == 'GET':
        accts = Account.query.filter(Account.account_type_code != 'EXTERNAL').all()
        return jsonify([a.to_dict() for a in accts])
    data = request.json
    subtype = data.get('subtype', 'bank')
    type_code = data.get('account_type_code') or _SUBTYPE_TO_TYPE.get(subtype, 'BANK')
    a = Account(
        name=data.get('name') or data.get('bank_name'),
        account_type_code=type_code,
        current_balance=float(data.get('current_balance', data.get('balance', 0)) or 0),
        subtype=subtype,
        meta=data.get('meta', data.get('account_number', '')),
    )
    db.session.add(a)
    db.session.commit()
    return jsonify(a.to_dict()), 201


@app.route('/api/accounts/<int:id>', methods=['PUT', 'DELETE'])
@app.route('/api/bank-accounts/<int:id>', methods=['PUT', 'DELETE'])
def api_account(id):
    a = Account.query.get_or_404(id)
    if request.method == 'DELETE':
        db.session.delete(a)
        db.session.commit()
        return jsonify({'message': 'Deleted'})
    data = request.json
    a.name = data.get('name', data.get('bank_name', a.name))
    if 'account_type_code' in data:
        a.account_type_code = data['account_type_code']
    if 'subtype' in data:
        a.subtype = data['subtype']
        # Only remap the cash-account family (bank/wallet/demat); leave CHIT/LOAN_ASSET.
        if a.account_type_code in ('BANK', 'WALLET', 'DEMAT'):
            a.account_type_code = _SUBTYPE_TO_TYPE.get(data['subtype'], 'BANK')
    if 'current_balance' in data or 'balance' in data:
        a.current_balance = float(data.get('current_balance', data.get('balance', a.current_balance)))
    a.meta = data.get('meta', data.get('account_number', a.meta))
    db.session.commit()
    return jsonify(a.to_dict())


@app.route('/api/accounts/<int:id>/pnl', methods=['POST'])
def api_account_pnl(id):
    """Record realised trading P&L on a demat account: gain credits it, loss
    debits it. Posts a TRADING_GAIN/TRADING_LOSS transaction so it shows in
    history and the balance updates atomically."""
    a = Account.query.get_or_404(id)
    data = request.json
    amount = float(data['amount'])
    kind = (data.get('kind') or 'gain').lower()
    when = data.get('date') or date.today().isoformat()
    note = data.get('note', '') or f"Option trading {kind}"
    if kind == 'loss':
        txn = services.post_transaction(
            from_account_id=a.id, to_account_id=None, amount=amount,
            category_code='TRADING_LOSS', transaction_date=when, description=note)
    else:
        txn = services.post_transaction(
            from_account_id=None, to_account_id=a.id, amount=amount,
            category_code='TRADING_GAIN', transaction_date=when, description=note)
    return jsonify({'account': db.session.get(Account, a.id).to_dict(),
                    'transaction': txn.to_dict()}), 201


# ─── Transactions (the ledger) ──────────────────────────────────────────────────

@app.route('/api/transactions', methods=['GET', 'POST'])
def api_transactions():
    if request.method == 'GET':
        q = Transaction.query.filter_by(status='posted')
        direction = request.args.get('direction')
        if direction:
            q = q.join(TransactionCategoryMaster).filter(TransactionCategoryMaster.direction == direction)
        txns = q.order_by(Transaction.transaction_date.desc(), Transaction.id.desc()).all()
        return jsonify([t.to_dict() for t in txns])

    data = request.json
    txn = services.post_transaction(
        from_account_id=int(data['from_account_id']) if data.get('from_account_id') else None,
        to_account_id=int(data['to_account_id']) if data.get('to_account_id') else None,
        amount=float(data['amount']),
        category_code=data['category_code'],
        transaction_date=data['transaction_date'],
        description=data.get('description', ''),
    )
    return jsonify(txn.to_dict()), 201


@app.route('/api/transactions/<int:id>', methods=['PUT', 'DELETE'])
def api_transaction(id):
    txn = Transaction.query.get_or_404(id)
    if request.method == 'DELETE':
        services.reverse_transaction(txn)
        return jsonify({'message': 'Deleted'})
    # Edit = reverse old effect, then re-post with new values.
    data = request.json
    services.reverse_transaction(txn, delete=True, commit=False)
    new = services.post_transaction(
        from_account_id=int(data['from_account_id']) if data.get('from_account_id') else None,
        to_account_id=int(data['to_account_id']) if data.get('to_account_id') else None,
        amount=float(data['amount']),
        category_code=data['category_code'],
        transaction_date=data['transaction_date'],
        description=data.get('description', ''),
    )
    return jsonify(new.to_dict())


# ─── Mutual Funds ──────────────────────────────────────────────────────────────

def _apply_sip_fields(mf, data):
    """Persist SIP metadata from a request body onto a MutualFund."""
    is_sip = data.get('is_sip')
    mf.is_sip = is_sip in (True, 'true', 'on', 1, '1') if is_sip is not None else bool(mf.is_sip)
    if mf.is_sip:
        mf.sip_amount = float(data.get('sip_amount') or mf.sip_amount or 0)
        mf.sip_day = int(data['sip_day']) if data.get('sip_day') else mf.sip_day
        mf.sip_frequency = data.get('sip_frequency') or mf.sip_frequency or 'monthly'
        mf.sip_start_date = data.get('sip_start_date', mf.sip_start_date)
        mf.sip_status = data.get('sip_status') or mf.sip_status or 'active'
        if data.get('sip_account_id'):
            mf.sip_account_id = int(data['sip_account_id'])


@app.route('/api/mutual-funds', methods=['GET', 'POST'])
def api_mutual_funds():
    if request.method == 'GET':
        return jsonify([f.to_dict() for f in MutualFund.query.all()])
    data = request.json
    mf = MutualFund(
        platform=data['platform'], fund_name=data['fund_name'],
        folio_number=data.get('folio_number', ''), units=float(data['units']),
        avg_nav=float(data['avg_nav']), current_nav=float(data['current_nav']),
        investment_date=data.get('investment_date', ''), scheme_code=data.get('scheme_code', ''),
        last_updated=data.get('last_updated', ''),
    )
    _apply_sip_fields(mf, data)
    db.session.add(mf)
    db.session.commit()
    return jsonify(mf.to_dict()), 201


@app.route('/api/mutual-funds/<int:id>', methods=['PUT', 'DELETE'])
def api_mutual_fund(id):
    mf = MutualFund.query.get_or_404(id)
    if request.method == 'DELETE':
        db.session.delete(mf)
        db.session.commit()
        return jsonify({'message': 'Deleted'})
    data = request.json
    mf.platform = data.get('platform', mf.platform)
    mf.fund_name = data.get('fund_name', mf.fund_name)
    mf.folio_number = data.get('folio_number', mf.folio_number)
    mf.units = float(data.get('units', mf.units))
    mf.avg_nav = float(data.get('avg_nav', mf.avg_nav))
    mf.current_nav = float(data.get('current_nav', mf.current_nav))
    mf.investment_date = data.get('investment_date', mf.investment_date)
    mf.scheme_code = data.get('scheme_code', mf.scheme_code)
    _apply_sip_fields(mf, data)
    db.session.commit()
    return jsonify(mf.to_dict())


def _invest_in_fund(mf, amount, nav, account_id, when):
    """Buy `amount` worth of units at `nav`, updating units + weighted avg NAV,
    and debit the paying account. Shared by /invest and /buy."""
    units_bought = amount / nav
    new_invested = mf.units * mf.avg_nav + amount
    mf.units = mf.units + units_bought
    mf.avg_nav = new_invested / mf.units if mf.units else nav
    if not mf.current_nav:
        mf.current_nav = nav
    acct = None
    if account_id:
        acct = Account.query.get_or_404(int(account_id))
        services.post_transaction(
            from_account_id=acct.id, to_account_id=None, amount=amount,
            category_code='MF_INVESTMENT', transaction_date=when,
            description=f'Invest · {mf.fund_name}', commit=False,
        )
    return acct


@app.route('/api/mutual-funds/<int:id>/history')
def api_mf_history(id):
    """NAV history for the in-app chart, plus avg/current NAV for the buy line."""
    mf = MutualFund.query.get_or_404(id)
    points = prices.fetch_mf_history(mf.scheme_code) if mf.scheme_code else []
    return jsonify({
        'fund_name': mf.fund_name, 'scheme_code': mf.scheme_code,
        'avg_nav': mf.avg_nav, 'current_nav': mf.current_nav,
        'points': points,
    })


@app.route('/api/mutual-funds/<int:id>/invest', methods=['POST'])
def api_mutual_fund_invest(id):
    """Invest money from a bank account into this fund (SIP installment or lump sum)."""
    mf = MutualFund.query.get_or_404(id)
    data = request.json
    amount = float(data['amount'])
    nav = float(data.get('nav') or mf.current_nav or 0)
    if amount <= 0 or nav <= 0:
        return jsonify({'error': 'amount and NAV must be positive'}), 400
    acct = _invest_in_fund(mf, amount, nav, data.get('account_id'), data.get('date') or date.today().isoformat())
    db.session.commit()
    return jsonify({'fund': mf.to_dict(),
                    'account': acct.to_dict() if acct else None}), 201


@app.route('/api/mutual-funds/buy', methods=['POST'])
def api_mutual_funds_buy():
    """Buy into a fund from the Transactions screen. Existing fund (fund_id) →
    average up; otherwise create a new fund under the given platform, then invest."""
    data = request.json
    amount = float(data['amount'])
    if data.get('fund_id'):
        mf = MutualFund.query.get_or_404(int(data['fund_id']))
        nav = float(data.get('nav') or mf.current_nav or 0)
    else:
        nav = float(data.get('nav') or data.get('avg_nav') or 0)
        if not data.get('platform') or not data.get('fund_name'):
            return jsonify({'error': 'platform and fund_name required for a new fund'}), 400
        mf = MutualFund(
            platform=data['platform'], fund_name=data['fund_name'],
            folio_number=data.get('folio_number', ''), units=0,
            avg_nav=nav, current_nav=nav, scheme_code=data.get('scheme_code', ''),
            investment_date=data.get('date', ''),
        )
        db.session.add(mf)
        db.session.flush()
    if amount <= 0 or nav <= 0:
        return jsonify({'error': 'amount and NAV must be positive'}), 400
    acct = _invest_in_fund(mf, amount, nav, data.get('account_id'), data.get('date') or date.today().isoformat())
    db.session.commit()
    return jsonify({'fund': mf.to_dict(), 'account': acct.to_dict() if acct else None}), 201


# ─── AI portfolio analysis ───────────────────────────────────────────────────

@app.route('/api/analysis', methods=['GET'])
def api_analysis_list():
    reports = AnalysisReport.query.order_by(AnalysisReport.id.desc()).all()
    return jsonify([r.to_dict() for r in reports])


@app.route('/api/analysis/<int:id>', methods=['GET'])
def api_analysis_get(id):
    r = AnalysisReport.query.get_or_404(id)
    return jsonify(r.to_dict(include_html=True))


@app.route('/api/analysis/run', methods=['POST'])
def api_analysis_run():
    data = request.json or {}
    try:
        report = analysis.run_portfolio_analysis(overlap_text=data.get('overlap_text', ''))
    except analysis.AnalysisError as e:
        return jsonify({'error': str(e)}), 400
    return jsonify(report.to_dict(include_html=True)), 201


# ─── AI Analyst (Claude writes code, Daytona runs it) ─────────────────────────

@app.route('/api/ai/ask', methods=['POST'])
def api_ai_ask():
    data = request.json or {}
    try:
        report = ai_sandbox.run_query(data.get('question', ''))
    except ai_sandbox.SandboxError as e:
        return jsonify({'error': str(e)}), 400
    return jsonify(report.to_dict(include_html=True)), 201


@app.route('/api/ai/backtest', methods=['POST'])
def api_ai_backtest():
    data = request.json or {}
    try:
        report = ai_sandbox.run_query(data.get('scenario', ''), mode='backtest')
    except ai_sandbox.SandboxError as e:
        return jsonify({'error': str(e)}), 400
    return jsonify(report.to_dict(include_html=True)), 201


# ─── Stocks ────────────────────────────────────────────────────────────────────

def _norm_tags(raw):
    """Normalise a tags input (list or comma string) to a clean comma string."""
    if isinstance(raw, list):
        parts = raw
    else:
        parts = (raw or '').split(',')
    seen, out = set(), []
    for p in parts:
        t = str(p).strip()
        if t and t.lower() not in seen:
            seen.add(t.lower())
            out.append(t)
    return ', '.join(out)


@app.route('/api/stocks/search')
def api_stocks_search():
    """Ticker autocomplete: ?q=... -> matching equities (symbol/name/exchange)."""
    return jsonify(prices.search_symbols(request.args.get('q', '')))


@app.route('/api/stocks', methods=['GET', 'POST'])
def api_stocks():
    if request.method == 'GET':
        return jsonify([s.to_dict() for s in Stock.query.all()])
    data = request.json
    currency = (data.get('currency') or 'INR').upper()
    demat = (data['demat_account'] or '').strip()
    ticker = (data['ticker'] or '').strip().upper()
    add_qty = int(data['quantity'])
    add_price = float(data['avg_price'])

    # If this (demat, ticker) already exists, average the buy price and add the
    # quantity into that holding instead of creating a duplicate row.
    existing = Stock.query.filter(
        Stock.demat_account == demat,
        db.func.upper(Stock.ticker) == ticker,
    ).first()
    if existing:
        total = existing.quantity + add_qty
        if total > 0:
            existing.avg_price = (existing.quantity * existing.avg_price + add_qty * add_price) / total
        existing.quantity = total
        # Refresh current price / metadata from the new entry where provided.
        if data.get('current_price'):
            existing.current_price = float(data['current_price'])
        if data.get('sector'):
            existing.sector = data['sector']
        if data.get('purchase_date'):
            existing.purchase_date = data['purchase_date']
        if 'tags' in data:
            existing.tags = _norm_tags(data.get('tags'))
        db.session.commit()
        return jsonify({**existing.to_dict(), 'merged': True}), 200

    # Resolve fx: explicit value > live lookup for non-INR > 1.0 fallback.
    if data.get('fx_rate'):
        fx_rate = float(data['fx_rate'])
    elif currency != 'INR':
        fx_rate = prices.fetch_fx_rate(currency, 'INR') or 1.0
    else:
        fx_rate = 1.0
    s = Stock(
        demat_account=demat, company_name=data['company_name'],
        ticker=ticker, quantity=add_qty,
        avg_price=add_price, current_price=float(data['current_price']),
        sector=data.get('sector', ''), exchange=data.get('exchange', 'NSE'),
        last_updated=data.get('last_updated', ''),
        currency=currency, fx_rate=fx_rate,
        purchase_date=data.get('purchase_date', ''),
        tags=_norm_tags(data.get('tags')),
    )
    db.session.add(s)
    db.session.commit()
    return jsonify(s.to_dict()), 201


@app.route('/api/stocks/buy', methods=['POST'])
def api_stocks_buy():
    """Buy a stock from the Transactions screen. If (demat, ticker) already
    exists, average up (qty + weighted avg price); otherwise create the holding
    under that demat. Debits the paying account by qty*price (in INR)."""
    data = request.json
    demat = data['demat_account'].strip()
    ticker = data['ticker'].strip().upper()
    qty = int(data['quantity'])
    price = float(data['price'])
    if qty <= 0 or price <= 0:
        return jsonify({'error': 'quantity and price must be positive'}), 400
    currency = (data.get('currency') or 'INR').upper()

    existing = Stock.query.filter_by(demat_account=demat, ticker=ticker).first()
    if existing:
        total = existing.quantity + qty
        existing.avg_price = (existing.quantity * existing.avg_price + qty * price) / total
        existing.quantity = total
        if not existing.current_price:
            existing.current_price = price
        stock = existing
    else:
        if data.get('fx_rate'):
            fx_rate = float(data['fx_rate'])
        elif currency != 'INR':
            fx_rate = prices.fetch_fx_rate(currency, 'INR') or 1.0
        else:
            fx_rate = 1.0
        stock = Stock(
            demat_account=demat, company_name=data.get('company_name') or ticker,
            ticker=ticker, quantity=qty, avg_price=price, current_price=price,
            sector=data.get('sector', ''), exchange=data.get('exchange', 'NSE'),
            currency=currency, fx_rate=fx_rate,
        )
        db.session.add(stock)
        db.session.flush()

    acct = None
    if data.get('account_id'):
        acct = Account.query.get_or_404(int(data['account_id']))
        amount_inr = qty * price * (stock.fx_rate or 1.0)
        services.post_transaction(
            from_account_id=acct.id, to_account_id=None, amount=amount_inr,
            category_code='STOCK_PURCHASE', transaction_date=data.get('date') or date.today().isoformat(),
            description=f'Buy {qty} {ticker} @ {ccy_prefix(currency)}{price}', commit=False,
        )
    db.session.commit()
    return jsonify({'stock': stock.to_dict(), 'account': acct.to_dict() if acct else None}), 201


def ccy_prefix(currency):
    return '$' if (currency or 'INR').upper() == 'USD' else '₹'


def _get_or_create_demat_account(name):
    """The DEMAT (broker) account named `name`, created if it doesn't exist."""
    name = (name or 'Broker').strip()
    acct = Account.query.filter(
        Account.account_type_code == 'DEMAT',
        db.func.lower(Account.name) == name.lower(),
    ).first()
    if not acct:
        acct = Account(name=name, account_type_code='DEMAT',
                       current_balance=0, subtype='chart')
        db.session.add(acct)
        db.session.flush()
    return acct


@app.route('/api/stocks/sell', methods=['POST'])
def api_stocks_sell():
    """Sell part/all of a holding (double-entry): reduce quantity and credit the
    sale proceeds into a bank/demat account. Cost basis (avg) is unchanged on a
    partial sell; a full sell removes the holding. Reports realized gain/loss."""
    data = request.json
    stock = Stock.query.get_or_404(int(data['stock_id']))
    qty = int(data['quantity'])
    price = float(data['price'])
    if qty <= 0 or qty > stock.quantity:
        return jsonify({'error': f'quantity must be 1..{stock.quantity}'}), 400
    if price <= 0:
        return jsonify({'error': 'price must be positive'}), 400

    fx = stock.fx_rate or 1.0
    proceeds_inr = qty * price * fx
    realized_inr = (price - stock.avg_price) * qty * fx
    ticker, currency, demat = stock.ticker, stock.currency, stock.demat_account

    stock.quantity -= qty
    stock_dict = stock.to_dict() if stock.quantity > 0 else None
    if stock.quantity <= 0:
        db.session.delete(stock)

    # Proceeds credit an explicit account if given, else the matching broker
    # (DEMAT) account named after the demat — created on the fly if needed.
    if data.get('account_id'):
        acct = Account.query.get_or_404(int(data['account_id']))
    else:
        acct = _get_or_create_demat_account(demat)
    services.post_transaction(
        from_account_id=None, to_account_id=acct.id, amount=proceeds_inr,
        category_code='STOCK_SELL', transaction_date=data.get('date') or date.today().isoformat(),
        description=f'Sell {qty} {ticker} @ {ccy_prefix(currency)}{price}', commit=False,
    )
    db.session.commit()
    return jsonify({
        'stock': stock_dict,
        'account': db.session.get(Account, acct.id).to_dict() if acct else None,
        'realized': round(realized_inr, 2),
    }), 201


@app.route('/api/stocks/<int:id>/history')
def api_stock_history(id):
    """OHLC price history for the in-app chart, plus the holding's avg/current
    price so the frontend can draw the buy-price line."""
    s = Stock.query.get_or_404(id)
    rng = request.args.get('range', '1y')
    candles, currency = prices.fetch_stock_history(s.ticker, s.exchange, rng=rng)
    return jsonify({
        'ticker': s.ticker, 'exchange': s.exchange,
        'symbol': f'{s.exchange}:{s.ticker}',
        'currency': currency or s.currency or 'INR',
        'avg_price': s.avg_price, 'current_price': s.current_price,
        'candles': candles,
    })


@app.route('/api/stocks/<int:id>', methods=['PUT', 'DELETE'])
def api_stock(id):
    s = Stock.query.get_or_404(id)
    if request.method == 'DELETE':
        db.session.delete(s)
        db.session.commit()
        return jsonify({'message': 'Deleted'})
    data = request.json
    s.demat_account = data.get('demat_account', s.demat_account)
    s.company_name = data.get('company_name', s.company_name)
    s.ticker = data.get('ticker', s.ticker)
    s.quantity = int(data.get('quantity', s.quantity))
    s.avg_price = float(data.get('avg_price', s.avg_price))
    s.current_price = float(data.get('current_price', s.current_price))
    s.sector = data.get('sector', s.sector)
    s.exchange = data.get('exchange', s.exchange)
    if 'purchase_date' in data:
        s.purchase_date = data.get('purchase_date') or s.purchase_date
    if 'currency' in data:
        s.currency = (data.get('currency') or 'INR').upper()
        if s.currency == 'INR':
            s.fx_rate = 1.0
    if 'fx_rate' in data:
        s.fx_rate = float(data.get('fx_rate') or s.fx_rate or 1.0)
    if 'tags' in data:
        s.tags = _norm_tags(data.get('tags'))
    db.session.commit()
    return jsonify(s.to_dict())


# ─── Loans ─────────────────────────────────────────────────────────────────────

@app.route('/api/loans', methods=['GET', 'POST'])
def api_loans():
    if request.method == 'GET':
        return jsonify([l.to_dict() for l in Loan.query.all()])
    data = request.json
    l = Loan(
        loan_type=data['loan_type'], lender=data['lender'],
        principal_amount=float(data['principal_amount']),
        outstanding_amount=float(data['outstanding_amount']),
        interest_rate=float(data['interest_rate']), emi_amount=float(data['emi_amount']),
        advance_amount=float(data.get('advance_amount') or 0),
        tenure_months=int(data['tenure_months']), start_date=data.get('start_date', ''),
        next_due_date=data.get('next_due_date', ''),
    )
    db.session.add(l)
    db.session.commit()
    return jsonify(l.to_dict()), 201


@app.route('/api/loans/<int:id>', methods=['PUT', 'DELETE'])
def api_loan(id):
    l = Loan.query.get_or_404(id)
    if request.method == 'DELETE':
        db.session.delete(l)
        db.session.commit()
        return jsonify({'message': 'Deleted'})
    data = request.json
    l.loan_type = data.get('loan_type', l.loan_type)
    l.lender = data.get('lender', l.lender)
    l.principal_amount = float(data.get('principal_amount', l.principal_amount))
    l.outstanding_amount = float(data.get('outstanding_amount', l.outstanding_amount))
    l.interest_rate = float(data.get('interest_rate', l.interest_rate))
    l.emi_amount = float(data.get('emi_amount', l.emi_amount))
    l.advance_amount = float(data.get('advance_amount', l.advance_amount or 0) or 0)
    l.tenure_months = int(data.get('tenure_months', l.tenure_months))
    l.start_date = data.get('start_date', l.start_date)
    l.next_due_date = data.get('next_due_date', l.next_due_date)
    db.session.commit()
    return jsonify(l.to_dict())


@app.route('/api/loans/<int:id>/prepay', methods=['POST'])
def api_loan_prepay(id):
    """Make an extra principal payment: debit a bank account through the ledger
    and reduce the loan's outstanding. Net worth stays flat (cash down, debt down)."""
    l = Loan.query.get_or_404(id)
    data = request.json or {}
    try:
        amount = float(data.get('amount') or 0)
    except (TypeError, ValueError):
        return jsonify({'error': 'invalid amount'}), 400
    if amount <= 0:
        return jsonify({'error': 'amount must be > 0'}), 400
    if amount > l.outstanding_amount + 1e-6:
        return jsonify({'error': 'amount exceeds outstanding balance'}), 400

    account_id = data.get('account_id')
    when = data.get('date') or date.today().isoformat()
    if account_id:
        services.post_transaction(
            from_account_id=int(account_id), to_account_id=None,
            amount=amount, category_code='LOAN_PREPAYMENT',
            transaction_date=when,
            description=f'Prepayment · {l.lender} ({l.loan_type})',
            commit=False,
        )
    l.outstanding_amount = round(l.outstanding_amount - amount, 2)
    db.session.commit()
    acct = Account.query.get(int(account_id)) if account_id else None
    return jsonify({'loan': l.to_dict(), 'account': acct.to_dict() if acct else None})


# ─── Chit Funds ────────────────────────────────────────────────────────────────

@app.route('/api/chit-funds', methods=['GET', 'POST'])
def api_chit_funds():
    if request.method == 'GET':
        return jsonify([c.to_dict() for c in ChitFund.query.all()])
    data = request.json
    c = ChitFund(
        chit_name=data['chit_name'], total_value=float(data['total_value']),
        monthly_contribution=float(data['monthly_contribution']),
        tenure_months=int(data['tenure_months']), start_date=data.get('start_date', ''),
        auction_status=data.get('auction_status', 'pending'),
        auction_amount=float(data.get('auction_amount', 0)),
        auction_date=data.get('auction_date', ''), organizer=data.get('organizer', ''),
    )
    # Every chit gets a linked CHIT ledger account to hold its running balance.
    acct = Account(
        name=c.chit_name, account_type_code='CHIT', current_balance=0,
        subtype='chit', meta=c.organizer or '',
        is_liability=(c.auction_status == 'auctioned'),
    )
    db.session.add(acct)
    db.session.flush()
    c.account_id = acct.id
    db.session.add(c)
    db.session.commit()
    return jsonify(c.to_dict()), 201


@app.route('/api/chit-funds/<int:id>', methods=['PUT', 'DELETE'])
def api_chit_fund(id):
    c = ChitFund.query.get_or_404(id)
    if request.method == 'DELETE':
        if c.account_id:
            acct = db.session.get(Account, c.account_id)
            if acct:
                db.session.delete(acct)
        db.session.delete(c)
        db.session.commit()
        return jsonify({'message': 'Deleted'})
    data = request.json
    c.chit_name = data.get('chit_name', c.chit_name)
    c.total_value = float(data.get('total_value', c.total_value))
    c.monthly_contribution = float(data.get('monthly_contribution', c.monthly_contribution))
    c.tenure_months = int(data.get('tenure_months', c.tenure_months))
    c.start_date = data.get('start_date', c.start_date)
    c.organizer = data.get('organizer', c.organizer)
    db.session.commit()
    return jsonify(c.to_dict())


@app.route('/api/chit-funds/<int:id>/auction', methods=['POST'])
def api_chit_auction(id):
    """Record the auction event: chit account → bank, flip chit to a liability."""
    c = ChitFund.query.get_or_404(id)
    if not c.account_id:
        return jsonify({'error': 'Chit has no linked ledger account'}), 400
    data = request.json
    txn = services.record_chit_auction(
        c, to_account_id=int(data['to_account_id']),
        amount=float(data['amount']),
        date=data.get('date') or date.today().isoformat(),
    )
    return jsonify({'chit': c.to_dict(), 'transaction': txn.to_dict()}), 201


# ─── Fixed Deposits ────────────────────────────────────────────────────────────

@app.route('/api/fixed-deposits', methods=['GET', 'POST'])
def api_fixed_deposits():
    if request.method == 'GET':
        return jsonify([f.to_dict() for f in FixedDeposit.query.all()])
    data = request.json
    f = FixedDeposit(
        bank_name=data['bank_name'], account_number=data.get('account_number', ''),
        principal_amount=float(data['principal_amount']), interest_rate=float(data['interest_rate']),
        start_date=data.get('start_date', ''), maturity_date=data.get('maturity_date', ''),
        maturity_amount=float(data.get('maturity_amount') or 0),  # auto-computed from rate+dates
        fd_type=data.get('fd_type', 'cumulative'),
    )
    db.session.add(f)
    db.session.commit()
    return jsonify(f.to_dict()), 201


@app.route('/api/fixed-deposits/<int:id>', methods=['PUT', 'DELETE'])
def api_fixed_deposit(id):
    f = FixedDeposit.query.get_or_404(id)
    if request.method == 'DELETE':
        db.session.delete(f)
        db.session.commit()
        return jsonify({'message': 'Deleted'})
    data = request.json
    f.bank_name = data.get('bank_name', f.bank_name)
    f.account_number = data.get('account_number', f.account_number)
    f.principal_amount = float(data.get('principal_amount', f.principal_amount))
    f.interest_rate = float(data.get('interest_rate', f.interest_rate))
    f.start_date = data.get('start_date', f.start_date)
    f.maturity_date = data.get('maturity_date', f.maturity_date)
    f.maturity_amount = float(data.get('maturity_amount', f.maturity_amount))
    f.fd_type = data.get('fd_type', f.fd_type)
    db.session.commit()
    return jsonify(f.to_dict())


# ─── Credits Given (friendly-loan asset book) ───────────────────────────────────

@app.route('/api/credits', methods=['GET', 'POST'])
def api_credits():
    if request.method == 'GET':
        return jsonify([c.to_dict() for c in CreditGiven.query.all()])
    data = request.json
    c = CreditGiven(
        person_name=data['person_name'], amount=float(data['amount']),
        date_given=data.get('date_given', ''), notes=data.get('notes', ''),
        status='outstanding',
    )
    db.session.add(c)
    db.session.flush()
    # Open a LOAN_ASSET receivable; deduct from the funding bank account if given.
    from_id = int(data['from_account_id']) if data.get('from_account_id') else None
    if from_id:
        services.open_loan_asset(c, from_account_id=from_id, amount=c.amount,
                                 date=c.date_given or date.today().isoformat())
    else:
        acct = Account(name=f'Loan · {c.person_name}', account_type_code='LOAN_ASSET',
                       current_balance=c.amount, subtype='loan_asset', meta=c.person_name)
        db.session.add(acct)
        db.session.flush()
        c.account_id = acct.id
        db.session.commit()
    return jsonify(c.to_dict()), 201


@app.route('/api/credits/<int:id>', methods=['PUT', 'DELETE'])
def api_credit(id):
    c = CreditGiven.query.get_or_404(id)
    if request.method == 'DELETE':
        if c.account_id:
            acct = db.session.get(Account, c.account_id)
            if acct:
                db.session.delete(acct)
        db.session.delete(c)
        db.session.commit()
        return jsonify({'message': 'Deleted'})
    data = request.json
    c.person_name = data.get('person_name', c.person_name)
    c.date_given = data.get('date_given', c.date_given)
    c.notes = data.get('notes', c.notes)
    db.session.commit()
    return jsonify(c.to_dict())


@app.route('/api/credits/<int:id>/recover', methods=['POST'])
def api_credit_recover(id):
    """Friend repays part/all: LOAN_ASSET → bank; closes the credit at zero."""
    c = CreditGiven.query.get_or_404(id)
    if not c.account_id:
        return jsonify({'error': 'Credit has no linked ledger account'}), 400
    data = request.json
    txn = services.record_loan_recovery(
        c, to_account_id=int(data['to_account_id']), amount=float(data['amount']),
        date=data.get('date') or date.today().isoformat(),
    )
    return jsonify({'credit': c.to_dict(), 'transaction': txn.to_dict()}), 201


# ─── Live Price Refresh ────────────────────────────────────────────────────────

def _xls_sheet_name(name, used):
    """Excel sheet names: <=31 chars, none of []:*?/\\, and unique."""
    clean = ''.join(c for c in str(name) if c not in '[]:*?/\\') or 'Sheet'
    clean = clean[:31]
    base, i = clean, 1
    while clean in used:
        suffix = f'~{i}'
        clean = base[:31 - len(suffix)] + suffix
        i += 1
    used.add(clean)
    return clean


def _export_rows(stocks, total_cur=0):
    """(name, qty, buy, current, invested, current_total, weight_fraction) tuples.
    weight = holding current value / total portfolio current value."""
    out = []
    for s in stocks:
        d = s.to_dict()
        w = (d['current_value'] / total_cur) if total_cur else 0
        out.append((d['company_name'], s.quantity or 0, d['avg_price'], d['current_price'],
                    d['invested_value'], d['current_value'], w))
    return out


def _consolidate_rows(stocks, total_cur=0):
    """Aggregate by ticker: total qty, weighted-avg buy price, summed inv/current,
    and portfolio weight (current value / total current value)."""
    agg = {}
    for s in stocks:
        d = s.to_dict()
        g = agg.setdefault(d['ticker'], {'name': d['company_name'], 'qa': 0.0, 'qty': 0.0,
                                         'ltp': d['current_price'], 'inv': 0.0, 'cur': 0.0})
        g['qty'] += s.quantity or 0
        g['qa'] += (s.quantity or 0) * (d['avg_price'] or 0)
        if d['current_price']:
            g['ltp'] = d['current_price']
        g['inv'] += d['invested_value']
        g['cur'] += d['current_value']
    rows = []
    for g in agg.values():
        buy = g['qa'] / g['qty'] if g['qty'] else 0
        w = (g['cur'] / total_cur) if total_cur else 0
        rows.append((g['name'], g['qty'], buy, g['ltp'], g['inv'], g['cur'], w))
    return rows


def _holdings_xlsx(head, sheets, fname, extra_formats=None):
    """Build a multi-sheet holdings workbook and return it as a Flask Response.

    `head` is the header list — the 8 standard columns, optionally followed by
    extra column labels. `sheets` is a list of (sheet_name, data_rows) where
    each data row is (name, qty, buy, cur_price, invested, current_total) plus
    one trailing value per extra column. `extra_formats` gives each extra
    column's format ('money' default or 'percent'; percent values are fractions).
    Sheet 1 is the consolidated one.
    """
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from openpyxl.utils import get_column_letter
    head_font = Font(bold=True, color='FFFFFF')
    head_fill = PatternFill('solid', fgColor='2563EB')
    tot_font = Font(bold=True)
    money = '#,##0.00'
    n_extra = max(0, len(head) - 8)
    fmts = (extra_formats or []) + ['money'] * n_extra

    def _round_extra(e, i):
        if not isinstance(e, (int, float)):
            return e
        return round(e, 4) if fmts[i] == 'percent' else round(e, 2)

    def write_sheet(ws, data_rows):
        ws.append(head)
        for c in ws[1]:
            c.font = head_font; c.fill = head_fill; c.alignment = Alignment(horizontal='center')
        t_qty = t_inv = t_cur = 0.0
        t_extra = [0.0] * n_extra
        for row in data_rows:
            name, qty, buy, cur_price, inv, cur = row[:6]
            extras = list(row[6:6 + n_extra])
            pl = cur - inv
            pct = (pl / inv * 100) if inv else 0
            ws.append([name, round(qty, 4), round(buy, 4), round(cur_price, 4), round(inv, 2),
                       round(cur, 2), round(pl, 2), round(pct, 2) / 100]
                      + [_round_extra(e, i) for i, e in enumerate(extras)])
            t_qty += qty; t_inv += inv; t_cur += cur
            for i, e in enumerate(extras):
                if isinstance(e, (int, float)):
                    t_extra[i] += e
        t_pl = t_cur - t_inv
        t_pct = (t_pl / t_inv) if t_inv else 0
        ws.append(['TOTAL', round(t_qty, 4), None, None, round(t_inv, 2), round(t_cur, 2), round(t_pl, 2), round(t_pct, 4)]
                  + [_round_extra(e, i) for i, e in enumerate(t_extra)])
        for c in ws[ws.max_row]:
            c.font = tot_font
        for row in ws.iter_rows(min_row=2, max_row=ws.max_row):
            for col in [3, 4, 5, 6, 7]:
                row[col - 1].number_format = money
            row[7].number_format = '0.00%'
            for i in range(n_extra):
                row[8 + i].number_format = '0.00%' if fmts[i] == 'percent' else money
        widths = [30, 12, 12, 14, 16, 16, 14, 16] + [16] * n_extra
        for i, w in enumerate(widths):
            ws.column_dimensions[get_column_letter(i + 1)].width = w

    wb = Workbook()
    used = set()
    first = True
    for name, rows in sheets:
        ws = wb.active if first else wb.create_sheet()
        ws.title = _xls_sheet_name(name, used)
        write_sheet(ws, rows)
        first = False

    import io as _io
    from flask import Response
    buf = _io.BytesIO(); wb.save(buf); buf.seek(0)
    return Response(buf.getvalue(),
                    mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                    headers={'Content-Disposition': f'attachment; filename={fname}'})


@app.route('/api/stocks/export', methods=['POST'])
def api_stocks_export():
    """Export selected stocks to a multi-sheet .xlsx: one sheet per broker plus
    a Consolidated sheet. Body: {"ids": [...]}. Empty/omitted ids exports all."""
    try:
        import openpyxl  # noqa: F401
    except ImportError:
        return jsonify({'error': 'Excel export needs openpyxl. Run: pip install openpyxl'}), 500

    ids = (request.get_json(silent=True) or {}).get('ids') or []
    q = Stock.query.filter(Stock.id.in_(ids)) if ids else Stock.query
    stocks = q.all()
    if not stocks:
        return jsonify({'error': 'No stocks to export'}), 400

    total_cur = sum(s.to_dict()['current_value'] for s in stocks)
    HEAD = ['Name', 'Qty', 'Buy Price', 'Current Price', 'Invested Total', 'Current Total', 'P&L', '% Profit & Loss', 'Weight']
    sheets = [('Consolidated', _consolidate_rows(stocks, total_cur))]
    for acc in sorted({s.demat_account for s in stocks}):
        sheets.append((acc, _export_rows([s for s in stocks if s.demat_account == acc], total_cur)))
    return _holdings_xlsx(HEAD, sheets, f'stocks_selected_{date.today().isoformat()}.xlsx',
                          extra_formats=['percent'])


def _mf_export_rows(funds):
    """(fund, units, avg_nav, current_nav, invested, current, sip_monthly) tuples.
    sip_monthly is the SIP amount normalised to a monthly figure (0 if not a SIP)."""
    out = []
    for f in funds:
        d = f.to_dict()
        out.append((d['fund_name'], d['units'], d['avg_nav'], d['current_nav'],
                    d['invested_value'], d['current_value'], d.get('monthly_sip') or 0))
    return out


def _mf_consolidate_rows(funds):
    """Aggregate by fund name: total units, weighted-avg NAV, summed inv/current/SIP."""
    agg = {}
    for f in funds:
        d = f.to_dict()
        g = agg.setdefault(d['fund_name'], {'units': 0.0, 'ua': 0.0, 'nav': d['current_nav'],
                                            'inv': 0.0, 'cur': 0.0, 'sip': 0.0})
        g['units'] += d['units'] or 0
        g['ua'] += (d['units'] or 0) * (d['avg_nav'] or 0)
        if d['current_nav']:
            g['nav'] = d['current_nav']
        g['inv'] += d['invested_value']
        g['cur'] += d['current_value']
        g['sip'] += d.get('monthly_sip') or 0
    rows = []
    for name, g in agg.items():
        avg_nav = g['ua'] / g['units'] if g['units'] else 0
        rows.append((name, g['units'], avg_nav, g['nav'], g['inv'], g['cur'], g['sip']))
    return rows


@app.route('/api/mutual-funds/export', methods=['POST'])
def api_mf_export():
    """Export selected mutual funds to a multi-sheet .xlsx: one sheet per
    platform plus a Consolidated sheet. Body: {"ids": [...]}; empty = all."""
    try:
        import openpyxl  # noqa: F401
    except ImportError:
        return jsonify({'error': 'Excel export needs openpyxl. Run: pip install openpyxl'}), 500

    ids = (request.get_json(silent=True) or {}).get('ids') or []
    q = MutualFund.query.filter(MutualFund.id.in_(ids)) if ids else MutualFund.query
    funds = q.all()
    if not funds:
        return jsonify({'error': 'No mutual funds to export'}), 400

    HEAD = ['Fund', 'Units', 'Avg NAV', 'Current NAV', 'Invested Total', 'Current Total', 'P&L', '% Profit & Loss', 'SIP (monthly)']
    sheets = [('Consolidated', _mf_consolidate_rows(funds))]
    for plat in sorted({f.platform for f in funds}):
        sheets.append((plat, _mf_export_rows([f for f in funds if f.platform == plat])))
    return _holdings_xlsx(HEAD, sheets, f'mutual_funds_selected_{date.today().isoformat()}.xlsx')


@app.route('/api/refresh-prices', methods=['POST'])
def api_refresh_prices():
    """Refresh prices. `scope` (query or JSON) = 'stocks', 'funds', or 'all'
    (default) so the Stocks and Mutual Funds pages can refresh independently."""
    scope = (request.args.get('scope') or (request.get_json(silent=True) or {}).get('scope') or 'all').lower()
    do_funds = scope in ('all', 'funds')
    do_stocks = scope in ('all', 'stocks')
    today = date.today().isoformat()
    updated_mf = 0
    updated_stocks = 0
    failed = []

    funds = [f for f in MutualFund.query.all() if f.scheme_code] if do_funds else []
    if funds:
        try:
            nav_map = prices.fetch_amfi_navs()
        except Exception:
            nav_map = {}
            failed.append('AMFI NAV feed unreachable')
        for f in funds:
            nav = nav_map.get(str(f.scheme_code).strip())
            if nav is not None:
                f.current_nav = nav
                f.last_updated = today
                updated_mf += 1
            else:
                failed.append(f'{f.fund_name} (scheme {f.scheme_code})')

    # Optional market filter so the client can refresh only the market that's
    # currently open (IN = NSE/BSE, US = NYSE/NASDAQ). Empty = all stocks.
    stocks_to_refresh = []
    if do_stocks:
        stocks_to_refresh = Stock.query.all()
        market = (request.args.get('market') or '').upper()
        if market == 'IN':
            stocks_to_refresh = [s for s in stocks_to_refresh if (s.exchange or 'NSE').upper() in ('NSE', 'BSE')]
        elif market == 'US':
            stocks_to_refresh = [s for s in stocks_to_refresh
                                 if (s.exchange or '').upper() in ('NYSE', 'NASDAQ', 'NMS', 'NYQ', 'US', 'AMEX', 'ARCA')]

    # Fetch every quote concurrently — one slow/timing-out ticker no longer
    # stalls the whole refresh (was a sequential loop of blocking HTTP calls).
    quotes = prices.fetch_stock_prices_bulk(stocks_to_refresh)
    fx_cache = {'INR': 1.0}   # currency → INR rate, fetched at most once per refresh
    for s in stocks_to_refresh:
        price, currency, prev_close, wk_hi, wk_lo = quotes.get(id(s), (None, None, None, None, None))
        if price is not None:
            s.current_price = price
            if prev_close is not None:
                s.prev_close = prev_close
            if wk_hi is not None:
                s.week52_high = wk_hi
            if wk_lo is not None:
                s.week52_low = wk_lo
            s.last_updated = today
            cur = (currency or s.currency or 'INR').upper()
            s.currency = cur
            if cur not in fx_cache:
                fx_cache[cur] = prices.fetch_fx_rate(cur, 'INR')
            rate = fx_cache.get(cur)
            if rate:
                s.fx_rate = rate
            elif cur != 'INR' and not s.fx_rate:
                failed.append(f'{cur}→INR rate unavailable')
            updated_stocks += 1
        else:
            failed.append(f'{s.ticker} ({s.exchange})')

    db.session.commit()
    from datetime import datetime as _dt
    return jsonify({'updated_mf': updated_mf, 'updated_stocks': updated_stocks,
                    'failed': failed, 'refreshed_at': _dt.now().isoformat(timespec='seconds')})


# ─── Statement Ingestion ───────────────────────────────────────────────────────

@app.route('/api/ingest/upload', methods=['POST'])
def api_ingest_upload():
    """Parse an uploaded PDF into staged rows for review. Nothing posts yet."""
    f = request.files.get('file')
    if not f:
        return jsonify({'error': 'No file uploaded'}), 400
    default_account = request.form.get('account_id')
    default_account = int(default_account) if default_account else None

    rows = ingestion.parse_statement(f)
    batch_id = uuid.uuid4().hex[:12]
    for r in rows:
        db.session.add(StagedTransaction(
            batch_id=batch_id, raw_text=r['raw_text'], parsed_date=r['parsed_date'],
            parsed_amount=r['parsed_amount'], direction=r['direction'],
            suggested_category=r['suggested_category'], suggested_account_id=default_account,
            status='pending',
        ))
    db.session.commit()
    return jsonify({'batch_id': batch_id, 'count': len(rows),
                    'rows': [s.to_dict() for s in StagedTransaction.query.filter_by(batch_id=batch_id).all()]})


@app.route('/api/ingest/staged')
def api_ingest_staged():
    rows = StagedTransaction.query.filter_by(status='pending').order_by(StagedTransaction.id).all()
    return jsonify([s.to_dict() for s in rows])


@app.route('/api/ingest/approve', methods=['POST'])
def api_ingest_approve():
    """Post selected staged rows to the ledger. Each row may carry overrides."""
    data = request.json
    posted = 0
    for item in data.get('rows', []):
        staged = db.session.get(StagedTransaction, int(item['id']))
        if not staged or staged.status != 'pending':
            continue
        category = item.get('category_code') or staged.suggested_category
        account_id = item.get('account_id') or staged.suggested_account_id
        direction = item.get('direction') or staged.direction
        if not account_id or not category:
            continue
        from_id = account_id if direction == 'OUTFLOW' else None
        to_id = account_id if direction == 'INFLOW' else None
        # TRANSFER staged rows need both sides supplied via overrides.
        if direction == 'TRANSFER':
            from_id = item.get('from_account_id')
            to_id = item.get('to_account_id')
        services.post_transaction(
            from_account_id=int(from_id) if from_id else None,
            to_account_id=int(to_id) if to_id else None,
            amount=float(item.get('amount', staged.parsed_amount)),
            category_code=category,
            transaction_date=item.get('date') or staged.parsed_date or date.today().isoformat(),
            description=staged.raw_text[:120], source='ingested', commit=False,
        )
        staged.status = 'approved'
        posted += 1
    db.session.commit()
    return jsonify({'posted': posted})


@app.route('/api/ingest/reject', methods=['POST'])
def api_ingest_reject():
    data = request.json
    ids = [int(i) for i in data.get('ids', [])]
    for sid in ids:
        staged = db.session.get(StagedTransaction, sid)
        if staged and staged.status == 'pending':
            staged.status = 'rejected'
    db.session.commit()
    return jsonify({'rejected': len(ids)})


if __name__ == '__main__':
    if FROZEN:
        import threading
        import webbrowser
        with app.app_context():
            db.create_all()
        threading.Timer(1.5, lambda: webbrowser.open('http://localhost:5000')).start()
        app.run(host='127.0.0.1', port=5000, debug=False)
    else:
        # Bind 0.0.0.0 and honour $PORT so cloud hosts (Render, etc.) can route to
        # the app. Debug off when a PORT is provided (production). gunicorn is the
        # real production entrypoint; this just removes the localhost footgun.
        port = int(os.environ.get('PORT', 5000))
        app.run(host='0.0.0.0', port=port, debug='PORT' not in os.environ)
