import sqlite3
import pandas as pd
import os
from datetime import datetime, timedelta

base_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
DB_NAME = os.path.join(base_dir, 'payroll_audit.db')

def get_db():
    conn = sqlite3.connect(DB_NAME)
    conn.row_factory = sqlite3.Row
    return conn

def setup_database():
    """Initializes all tables including V2 timesheets and Schedule."""
    conn = get_db()
    
    # 1. Master Paystubs (Added pay_period_num)
    conn.execute('''CREATE TABLE IF NOT EXISTS paystubs (
        id INTEGER PRIMARY KEY AUTOINCREMENT, pay_date TEXT UNIQUE, period_ending TEXT,
        net_pay REAL, gross_pay REAL, total_deductions REAL, agency TEXT, remarks TEXT, file_source TEXT,
        pay_period_num INTEGER
    )''')
    
    # SAFE MIGRATION: Add the column to existing databases if it doesn't exist
    try:
        conn.execute("ALTER TABLE paystubs ADD COLUMN pay_period_num INTEGER")
    except sqlite3.OperationalError:
        pass # Column already exists, safe to ignore
    
    # 2. Schedule (Year Aware)
    conn.execute('''CREATE TABLE IF NOT EXISTS user_schedule (
        year INTEGER NOT NULL,
        day_of_week INTEGER NOT NULL, 
        start_time TEXT, 
        end_time TEXT, 
        is_workday BOOLEAN,
        PRIMARY KEY (year, day_of_week)
    )''')
    
    if pd.read_sql("SELECT count(*) as c FROM user_schedule", conn).iloc[0]['c'] == 0:
        current_year = datetime.now().year
        for i in range(7):
            is_work = i < 5 
            conn.execute("INSERT INTO user_schedule VALUES (?, ?, ?, ?, ?)", 
                         (current_year, i, "07:00" if is_work else None, "15:00" if is_work else None, is_work))

    # 3. Timesheet V2 (Start/End Times)
    conn.execute('''CREATE TABLE IF NOT EXISTS timesheet_entry_v2 (
        period_ending TEXT, day_date TEXT, start_time TEXT, end_time TEXT,
        leave_type TEXT, ojti_hours REAL DEFAULT 0, cic_hours REAL DEFAULT 0,
        UNIQUE(period_ending, day_date)
    )''')

    # 4. Manual Shutdown Reconciliation Overrides
    conn.execute('''CREATE TABLE IF NOT EXISTS shutdown_reconciliations (
        episode_start TEXT PRIMARY KEY,
        ended_period_ending TEXT NOT NULL,
        reconciled_at TEXT NOT NULL
    )''')
    conn.commit()
    conn.close()

# --- NEW: Helper to get schedule for a specific year ---
def get_user_schedule(year=None):
    if year is None: year = datetime.now().year
    conn = get_db()
    df = pd.read_sql("SELECT * FROM user_schedule WHERE year = ?", conn, params=(year,))
    conn.close()
    
    # If no schedule exists for this year, return a blank template
    if df.empty:
        data = []
        for i in range(7):
            data.append({
                'year': year, 'day_of_week': i, 
                'start_time': None, 'end_time': None, 'is_workday': 0
            })
        return pd.DataFrame(data)
    return df

def save_user_schedule(df, year):
    """Saves schedule for a specific year. Deletes old entries for that year first."""
    conn = get_db()
    c = conn.cursor()
    
    # Clear existing entries for THIS year to avoid primary key conflicts on update
    c.execute("DELETE FROM user_schedule WHERE year = ?", (year,))
    
    for _, row in df.iterrows():
        s = row['start_time']
        e = row['end_time']
        
        # --- FIX: Handle Lists returned by Streamlit Editor ---
        if isinstance(s, list): 
            s = s[0] if len(s) > 0 else None
        if isinstance(e, list): 
            e = e[0] if len(e) > 0 else None
        # ----------------------------------------------------

        # Clean inputs
        if s == "" or pd.isna(s): s = None
        if e == "" or pd.isna(e): e = None
        
        is_workday = 1 if s is not None else 0
        
        # Insert new row
        c.execute("INSERT INTO user_schedule (year, day_of_week, start_time, end_time, is_workday) VALUES (?, ?, ?, ?, ?)", 
                  (year, row['day_of_week'], s, e, is_workday))
                  
    conn.commit()
    conn.close()
    
def get_paystubs_meta():
    conn = get_db()
    df = pd.read_sql("SELECT id, pay_date, period_ending, net_pay, gross_pay, file_source FROM paystubs ORDER BY pay_date DESC", conn)
    conn.close()
    return df

def get_full_paystub_data(stub_id):
    conn = get_db()
    stub = dict(conn.execute("SELECT * FROM paystubs WHERE id = ?", (stub_id,)).fetchone())
    earnings = pd.read_sql("SELECT * FROM earnings WHERE paystub_id = ?", conn, params=(stub_id,))
    deductions = pd.read_sql("SELECT * FROM deductions WHERE paystub_id = ?", conn, params=(stub_id,))
    leave = pd.read_sql("SELECT * FROM leave_balances WHERE paystub_id = ?", conn, params=(stub_id,))
    prev_leave_advanced = None
    prev_row = conn.execute(
        "SELECT id FROM paystubs WHERE period_ending < ? ORDER BY period_ending DESC LIMIT 1",
        (stub['period_ending'],)
    ).fetchone()
    if prev_row:
        prev_leave_rows = conn.execute(
            "SELECT * FROM leave_balances WHERE paystub_id = ?",
            (prev_row['id'],)
        ).fetchall()
        prev_leave_advanced = {
            r['type']: (r['advanced'] if 'advanced' in r.keys() and r['advanced'] is not None else 0.0)
            for r in prev_leave_rows
        }
    conn.close()
    return {
        'stub': stub,
        'earnings': earnings,
        'deductions': deductions,
        'leave': leave,
        'prev_leave_advanced': prev_leave_advanced
    }

def get_pay_period_dates(period_ending_str):
    end_date = datetime.strptime(period_ending_str, "%Y-%m-%d")
    dates = []
    start_date = end_date - timedelta(days=13)
    for i in range(14):
        d = start_date + timedelta(days=i)
        dates.append(d.strftime("%Y-%m-%d"))
    return dates

def load_timesheet_v2(period_ending):
    conn = get_db()
    
    # 1. Determine Year from period_ending
    pe_date = datetime.strptime(period_ending, "%Y-%m-%d")
    target_year = pe_date.year
    
    # 2. Fetch specific schedule for that year
    defaults = pd.read_sql("SELECT * FROM user_schedule WHERE year = ?", conn, params=(target_year,)).set_index('day_of_week')
    
    saved = pd.read_sql("SELECT * FROM timesheet_entry_v2 WHERE period_ending = ?", conn, params=(period_ending,))
    conn.close()
    
    dates = get_pay_period_dates(period_ending)
    data = []
    
    for d in dates:
        dt = datetime.strptime(d, "%Y-%m-%d")
        day_idx = dt.weekday()
        
        row = saved[saved['day_date'] == d] if not saved.empty else pd.DataFrame()
        
        if not row.empty:
            # RETURN STRINGS directly from DB
            r = row.iloc[0]
            data.append({
                "Date": d,
                "Start": r['start_time'], 
                "End": r['end_time'],     
                "Leave_Type": r['leave_type'],
                "OJTI": r['ojti_hours'],
                "CIC": r['cic_hours']
            })
        else:
            # Check if we have a default schedule for this year
            def_row = defaults.loc[day_idx] if day_idx in defaults.index else None
            
            if def_row is not None and def_row['is_workday']:
                data.append({
                    "Date": d, 
                    "Start": def_row['start_time'], 
                    "End": def_row['end_time'], 
                    "Leave_Type": None,
                    "OJTI": 0.0, 
                    "CIC": 0.0
                })
            else:
                data.append({
                    "Date": d, "Start": None, "End": None, 
                    "Leave_Type": None, "OJTI": 0.0, "CIC": 0.0
                })
                
    return pd.DataFrame(data)

def save_timesheet_v2(period_ending, df):
    conn = get_db()
    c = conn.cursor()
    for _, row in df.iterrows():
        s_str = row['Start']
        e_str = row['End']
        
        # Clean up empty strings -> None for DB
        if not s_str: s_str = None
        if not e_str: e_str = None
        
        # Clean Leave_Type
        l_type = row['Leave_Type']
        if isinstance(l_type, list): 
            l_type = l_type[0] if l_type else None
        if pd.isna(l_type) or l_type == "": 
            l_type = None
        
        c.execute("""
            INSERT INTO timesheet_entry_v2 (period_ending, day_date, start_time, end_time, leave_type, ojti_hours, cic_hours)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(period_ending, day_date) DO UPDATE SET
            start_time=excluded.start_time, end_time=excluded.end_time,
            leave_type=excluded.leave_type, ojti_hours=excluded.ojti_hours, cic_hours=excluded.cic_hours
        """, (period_ending, row['Date'], s_str, e_str, l_type, row['OJTI'], row['CIC']))
    conn.commit()
    conn.close()

def _pick_active_regular_rate(earnings_df):
    """Picks the current-period Regular rate, ignoring zero-current retro/clawback rows when possible."""
    if earnings_df.empty:
        return 0.0
    reg_rows = earnings_df[
        earnings_df['type'].str.contains('Regular', case=False, na=False) & (earnings_df['rate'] > 0)
    ]
    if reg_rows.empty:
        return 0.0
    active_rows = reg_rows[
        (reg_rows['amount_current'].fillna(0.0) > 0) | (reg_rows['hours_current'].fillna(0.0) > 0)
    ]
    if not active_rows.empty:
        return float(active_rows['rate'].max())
    return float(reg_rows['rate'].max())

def get_reference_data(current_stub_id):
    """Finds best available rates/deductions (History Fallback Logic for Shutdowns)."""
    conn = get_db()
    if current_stub_id is not None and int(current_stub_id) > 0:
        curr_earnings = pd.read_sql("SELECT * FROM earnings WHERE paystub_id = ?", conn, params=(int(current_stub_id),))
        base_rate = _pick_active_regular_rate(curr_earnings)

        if base_rate > 0:
            deductions = pd.read_sql("SELECT * FROM deductions WHERE paystub_id = ?", conn, params=(int(current_stub_id),))
            conn.close()
            return base_rate, deductions, curr_earnings

        stub_row = conn.execute("SELECT period_ending FROM paystubs WHERE id = ?", (int(current_stub_id),)).fetchone()
        if stub_row:
            pe = stub_row['period_ending']
            prev_good = pd.read_sql("""
                SELECT p.id AS paystub_id
                FROM paystubs p
                WHERE p.period_ending < ?
                  AND EXISTS (
                      SELECT 1 FROM earnings e
                      WHERE e.paystub_id = p.id AND e.type LIKE '%Regular%' AND e.rate > 0
                  )
                ORDER BY p.period_ending DESC, p.id DESC
                LIMIT 1
            """, conn, params=(pe,))
            next_good = pd.read_sql("""
                SELECT p.id AS paystub_id
                FROM paystubs p
                WHERE p.period_ending > ?
                  AND EXISTS (
                      SELECT 1 FROM earnings e
                      WHERE e.paystub_id = p.id AND e.type LIKE '%Regular%' AND e.rate > 0
                  )
                ORDER BY p.period_ending ASC, p.id ASC
                LIMIT 1
            """, conn, params=(pe,))

            prev_id = int(prev_good.iloc[0]['paystub_id']) if not prev_good.empty else None
            next_id = int(next_good.iloc[0]['paystub_id']) if not next_good.empty else None

            prev_earn = pd.read_sql("SELECT * FROM earnings WHERE paystub_id = ?", conn, params=(prev_id,)) if prev_id else pd.DataFrame()
            next_earn = pd.read_sql("SELECT * FROM earnings WHERE paystub_id = ?", conn, params=(next_id,)) if next_id else pd.DataFrame()
            prev_rate = _pick_active_regular_rate(prev_earn) if not prev_earn.empty else 0.0
            next_rate = _pick_active_regular_rate(next_earn) if not next_earn.empty else 0.0

            # If the recovery stub immediately after a $0 shutdown check has the same base rate,
            # use its earnings/deductions so new-FY CIP active during the shutdown is captured.
            if prev_id and next_id and abs(next_rate - prev_rate) < 0.01 and next_rate > 0:
                chosen_id, chosen_earn, chosen_rate = next_id, next_earn, next_rate
            elif prev_id and prev_rate > 0:
                chosen_id, chosen_earn, chosen_rate = prev_id, prev_earn, prev_rate
            elif next_id and next_rate > 0:
                chosen_id, chosen_earn, chosen_rate = next_id, next_earn, next_rate
            else:
                chosen_id, chosen_earn, chosen_rate = None, pd.DataFrame(), 0.0

            if chosen_id:
                chosen_ded = pd.read_sql("SELECT * FROM deductions WHERE paystub_id = ?", conn, params=(chosen_id,))
                conn.close()
                return chosen_rate, chosen_ded, chosen_earn

    last_good = pd.read_sql("""
        SELECT p.id AS paystub_id
        FROM paystubs p
        WHERE EXISTS (
            SELECT 1 FROM earnings e
            WHERE e.paystub_id = p.id AND e.type LIKE '%Regular%' AND e.rate > 0
        )
        ORDER BY p.period_ending DESC, p.id DESC
        LIMIT 1
    """, conn)
    if not last_good.empty:
        ref_id = int(last_good.iloc[0]['paystub_id'])
        ref_ded = pd.read_sql("SELECT * FROM deductions WHERE paystub_id = ?", conn, params=(ref_id,))
        ref_earn = pd.read_sql("SELECT * FROM earnings WHERE paystub_id = ?", conn, params=(ref_id,))
        ref_rate = _pick_active_regular_rate(ref_earn)
        conn.close()
        return ref_rate, ref_ded, ref_earn

    conn.close()
    return 0.0, pd.DataFrame(), pd.DataFrame()

def has_saved_timesheet(period_ending):
    """Returns True if the user has explicitly saved a timesheet for this period."""
    conn = get_db()
    c = conn.cursor()
    c.execute("SELECT count(*) FROM timesheet_entry_v2 WHERE period_ending = ?", (period_ending,))
    count = c.fetchone()[0]
    conn.close()
    return count > 0

def get_all_line_items():
    """Fetches all earnings and deductions history normalized by pay_date."""
    conn = get_db()
    
    # Fetch Earnings (Added period_ending, pay_period_num, and adjusted fields)
    sql_earn = """
        SELECT p.pay_date, p.period_ending, p.pay_period_num, e.type,
               e.amount_current, e.amount_adjusted, e.hours_current, e.hours_adjusted, e.rate 
        FROM earnings e 
        JOIN paystubs p ON e.paystub_id = p.id 
        ORDER BY p.pay_date
    """
    df_earn = pd.read_sql(sql_earn, conn)
    
    # Fetch Deductions
    sql_ded = """
        SELECT p.pay_date, p.period_ending, p.pay_period_num, d.type,
               d.amount_current, d.amount_adjusted 
        FROM deductions d 
        JOIN paystubs p ON d.paystub_id = p.id 
        ORDER BY p.pay_date
    """
    df_ded = pd.read_sql(sql_ded, conn)
    
    conn.close()
    return df_earn, df_ded

def get_earnings_for_paystub(stub_id):
    """Fetches earnings rows strictly belonging to a single paystub (no fallback)."""
    conn = get_db()
    df = pd.read_sql("SELECT * FROM earnings WHERE paystub_id = ?", conn, params=(int(stub_id),))
    conn.close()
    return df

def get_reconciled_shutdowns():
    """Returns {episode_start: ended_period_ending} for manually reconciled shutdown episodes."""
    conn = get_db()
    try:
        tbl = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='shutdown_reconciliations'"
        ).fetchone()
        if not tbl:
            return {}
        rows = conn.execute(
            "SELECT episode_start, ended_period_ending FROM shutdown_reconciliations"
        ).fetchall()
        return {r['episode_start']: r['ended_period_ending'] for r in rows}
    finally:
        conn.close()

def mark_shutdown_reconciled(episode_start, ended_period_ending):
    """Persists a manual reconciliation cutoff for a shutdown episode."""
    setup_database()
    conn = get_db()
    try:
        conn.execute(
            """
            INSERT INTO shutdown_reconciliations (episode_start, ended_period_ending, reconciled_at)
            VALUES (?, ?, ?)
            ON CONFLICT(episode_start) DO UPDATE SET
                ended_period_ending = excluded.ended_period_ending,
                reconciled_at = excluded.reconciled_at
            """,
            (episode_start, ended_period_ending, datetime.now().isoformat())
        )
        conn.commit()
    finally:
        conn.close()

def unmark_shutdown_reconciled(episode_start):
    """Removes a manual reconciliation override so an episode can be re-evaluated automatically."""
    conn = get_db()
    try:
        tbl = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='shutdown_reconciliations'"
        ).fetchone()
        if tbl:
            conn.execute("DELETE FROM shutdown_reconciliations WHERE episode_start = ?", (episode_start,))
            conn.commit()
    finally:
        conn.close()

def get_shutdown_stub_signals():
    """Returns chronological paystubs with aggregated shutdown detection signals in one query."""
    setup_database()
    conn = get_db()
    try:
        sql = """
            SELECT
                p.id,
                p.pay_date,
                p.period_ending,
                p.net_pay,
                p.gross_pay,
                p.total_deductions,
                p.agency,
                p.remarks,
                p.file_source,
                p.pay_period_num,
                COALESCE((
                    SELECT SUM(COALESCE(e.hours_current, 0.0))
                    FROM earnings e
                    WHERE e.paystub_id = p.id
                      AND e.type IN ('Regular', 'Change of Station', 'Admin', 'Holiday Leave', 'Time Off Award')
                ), 0.0) AS base_hrs,
                COALESCE((
                    SELECT SUM(COALESCE(l.used_current, 0.0))
                    FROM leave_balances l
                    WHERE l.paystub_id = p.id
                      AND (LOWER(l.type) LIKE '%lwop%' OR LOWER(l.type) LIKE '%without pay%')
                ), 0.0) AS lwop_hrs,
                COALESCE((
                    SELECT COUNT(*)
                    FROM timesheet_entry_v2 t
                    WHERE t.period_ending = p.period_ending
                      AND LOWER(COALESCE(t.leave_type, '')) = 'lwop'
                ), 0) AS ts_lwop_days,
                COALESCE((
                    SELECT SUM(COALESCE(l.used_current, 0.0))
                    FROM leave_balances l
                    WHERE l.paystub_id = p.id
                      AND (LOWER(l.type) LIKE '%shutdown%' OR LOWER(l.type) LIKE '%shutdn%' OR LOWER(l.type) LIKE '%furlough%')
                ), 0.0) AS shutdown_leave_hrs,
                COALESCE((
                    SELECT SUM(ABS(COALESCE(e.hours_adjusted, 0.0)) + ABS(COALESCE(e.hours_current, 0.0)))
                    FROM earnings e
                    WHERE e.paystub_id = p.id
                      AND (LOWER(e.type) LIKE '%shutdn%' OR LOWER(e.type) LIKE '%shutdown%')
                ), 0.0) AS shutdown_retro_hrs,
                COALESCE((
                    SELECT SUM(ABS(COALESCE(e.amount_adjusted, 0.0)) + ABS(COALESCE(e.amount_current, 0.0)))
                    FROM earnings e
                    WHERE e.paystub_id = p.id
                      AND (LOWER(e.type) LIKE '%shutdn%' OR LOWER(e.type) LIKE '%shutdown%')
                ), 0.0) AS shutdown_retro_amt,
                EXISTS (
                    SELECT 1 FROM timesheet_entry_v2 t
                    WHERE t.period_ending = p.period_ending
                ) AS has_saved_ts,
                EXISTS (
                    SELECT 1 FROM user_schedule u
                    WHERE u.year = CAST(SUBSTR(p.period_ending, 1, 4) AS INTEGER)
                      AND u.is_workday = 1
                ) AS has_year_sched
            FROM paystubs p
            ORDER BY p.period_ending ASC, p.id ASC
        """
        return pd.read_sql(sql, conn)
    finally:
        conn.close()
