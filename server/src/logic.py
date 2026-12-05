import pandas as pd
import models
import math
import json
import os
from decimal import Decimal, ROUND_HALF_UP
from datetime import datetime, timedelta

def load_holidays():
    """Loads holidays from holidays.json located in the data directory."""
    base_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    json_path = os.path.join(base_dir, "data", "holidays.json")
    
    if os.path.exists(json_path):
        with open(json_path, 'r') as f:
            return json.load(f)
    return {}

# --- 1. Create a ledger to track missed government payments ---
def calc_recomp_rate_adjustment(earnings_df):
    """
    Returns net retroactive rate-repricing dollars (where net adjusted hours per earning type == 0,
    excluding Shutdown/Advance lines) so prior-period pay raises don't skew the Shutdown Ledger.
    """
    if earnings_df is None or earnings_df.empty or 'amount_adjusted' not in earnings_df.columns:
        return 0.0
    recomp_total = 0.0
    for e_type, grp in earnings_df.groupby('type', dropna=False):
        t_lower = str(e_type or "").lower()
        if any(k in t_lower for k in ("shutdn", "shutdown", "advance")):
            continue
        net_adj_amt = grp['amount_adjusted'].fillna(0.0).sum()
        if abs(net_adj_amt) < 0.001:
            continue
        net_adj_hrs = grp['hours_adjusted'].apply(ee_hmm_to_hours).sum() if 'hours_adjusted' in grp.columns else 0.0
        if abs(net_adj_hrs) < 0.001:
            recomp_total += net_adj_amt
    return round(recomp_total, 2)

SETTLED_TOLERANCE = 5.0

def _is_shortfall_stub(row, idx):
    shutdown_leave_hrs = float(row.get('shutdown_leave_hrs') or 0.0)
    gross_pay = float(row.get('gross_pay') or 0.0)
    base_hrs = float(row.get('base_hrs') or 0.0)
    lwop_hrs = float(row.get('lwop_hrs') or 0.0)
    ts_lwop_days = int(row.get('ts_lwop_days') or 0)

    if shutdown_leave_hrs > 0.01:
        return True
    if gross_pay <= 0.01:
        return True
    if idx > 0 and (base_hrs + lwop_hrs + (ts_lwop_days * 10.0)) < 79.9:
        return True
    return False

def _has_shutdown_retro(row):
    return float(row.get('shutdown_retro_hrs') or 0.0) > 0.001

def _effective_actual_gross(stub_gross, own_earn):
    if own_earn is not None and not own_earn.empty and 'type' in own_earn.columns:
        adv_mask = own_earn['type'].astype(str).str.lower().str.strip() == 'advance pay'
        adv_amt = (
            own_earn.loc[adv_mask, 'amount_current'].fillna(0.0).sum()
            + own_earn.loc[adv_mask, 'amount_adjusted'].fillna(0.0).sum()
        )
        total_earn = own_earn['amount_current'].fillna(0.0).sum() + own_earn['amount_adjusted'].fillna(0.0).sum()
        if adv_amt > 0 and abs(total_earn - float(stub_gross)) <= 0.02:
            return round(float(stub_gross) - adv_amt, 2)
    return round(float(stub_gross), 2)

def _format_episode_label(start_pe, end_pe):
    s_dt = datetime.strptime(start_pe, "%Y-%m-%d")
    e_dt = datetime.strptime(end_pe, "%Y-%m-%d")
    s_lbl = s_dt.strftime("%b %Y")
    e_lbl = e_dt.strftime("%b %Y")
    return s_lbl if s_lbl == e_lbl else f"{s_lbl} – {e_lbl}"

def _evaluate_shutdown_stub(stub_row, own_earn):
    pe = stub_row['period_ending']
    cur_rate, _, ref_earn = models.get_reference_data(int(stub_row['id']))
    pe_date = datetime.strptime(pe, "%Y-%m-%d")
    hist_sched = models.get_user_schedule(pe_date.year).set_index('day_of_week')

    ts_v2 = models.load_timesheet_v2(pe)
    bucket_rows = []
    for _, row in ts_v2.iterrows():
        s_raw = row['Start']
        e_raw = row['End']
        s_obj = pd.to_datetime(s_raw, format='%H:%M').time() if pd.notna(s_raw) and str(s_raw).strip() != "None" and str(s_raw).strip() != "" else None
        e_obj = pd.to_datetime(e_raw, format='%H:%M').time() if pd.notna(e_raw) and str(e_raw).strip() != "None" and str(e_raw).strip() != "" else None

        # --- THIS LINE DEFINES 'b' ---
        b = calculate_daily_breakdown(
            row['Date'], s_obj, e_obj, row['Leave_Type'],
            row['OJTI'], row['CIC'], hist_sched
        )
        bucket_rows.append(b)

    # Use the correct columns including Leave_Hrs
    cols = ["Regular", "Overtime", "Night", "Sunday", "Holiday", "Hol_Leave", "Leave_Hrs", "OJTI", "CIC"]
    buckets = pd.DataFrame(bucket_rows, columns=cols).fillna(0.0)

    exp_data = calculate_expected_pay(buckets, cur_rate, dict(stub_row), pd.DataFrame(), pd.DataFrame(), ref_earn)
    recomp_adj = calc_recomp_rate_adjustment(own_earn)
    return round(exp_data['stub']['gross_pay'] + recomp_adj, 2)

def detect_shutdown_episodes(stubs_signals_df=None, reconciled_map=None):
    """
    Detects discrete government shutdown episodes chronologically and reconciles each
    until all backpay is received (or the episode is manually marked reconciled).
    """
    if stubs_signals_df is None:
        stubs_signals_df = models.get_shutdown_stub_signals()
    if stubs_signals_df is None or stubs_signals_df.empty:
        return []
    if reconciled_map is None:
        reconciled_map = models.get_reconciled_shutdowns()

    rows_list = [row for _, row in stubs_signals_df.sort_values('period_ending', ascending=True).iterrows()]
    n = len(rows_list)
    episodes = []

    in_episode = False
    ep_start = None
    ep_rows = []
    running_balance = 0.0
    peak_owed = 0.0
    ep_has_sched = False
    last_shortfall = False

    def _finalize_episode(is_active, is_settled, settled_reason):
        ep_end = ep_rows[-1]['Period Ending']
        final_bal = round(running_balance, 2) if ep_has_sched else 0.0
        episodes.append({
            "episode_start": ep_start,
            "episode_end": ep_end,
            "label": _format_episode_label(ep_start, ep_end),
            "is_active": is_active,
            "is_settled": is_settled,
            "settled_reason": settled_reason,
            "can_mark_reconciled": bool(is_active and not last_shortfall),
            "balance": final_bal,
            "peak_owed": round(peak_owed, 2),
            "has_schedule_data": ep_has_sched,
            "ledger_df": pd.DataFrame(ep_rows),
        })

    for idx, stub_row in enumerate(rows_list):
        pe = stub_row['period_ending']
        is_shortfall = _is_shortfall_stub(stub_row, idx)

        if not in_episode:
            if not is_shortfall:
                continue
            in_episode = True
            ep_start = pe
            ep_rows = []
            running_balance = 0.0
            peak_owed = 0.0
            ep_has_sched = False

        has_saved_ts = bool(stub_row.get('has_saved_ts'))
        has_year_sched = bool(stub_row.get('has_year_sched'))
        own_earn = models.get_earnings_for_paystub(int(stub_row['id']))
        actual_gross = _effective_actual_gross(stub_row['gross_pay'], own_earn)

        if has_saved_ts or has_year_sched:
            ep_has_sched = True
            expected_gross = _evaluate_shutdown_stub(stub_row, own_earn)
            diff = round(actual_gross - expected_gross, 2)
            running_balance = round(running_balance + diff, 2)
            if running_balance < 0:
                peak_owed = max(peak_owed, abs(running_balance))

            suffix = "" if has_saved_ts else " (Std Sched Est.)"
            if diff < -1.0:
                status = f"🔴 Gov Owes You{suffix}"
            elif diff > 1.0:
                status = f"🟢 Backpay/Surplus{suffix}"
            else:
                status = f"✅ Balanced{suffix}"

            ep_rows.append({
                "Period Ending": pe,
                "Expected": expected_gross,
                "Actual": actual_gross,
                "Diff": diff,
                "Balance": running_balance,
                "Status": status,
            })
        else:
            status = "🔴 Shutdown Check (Pre-Tracker)" if is_shortfall else "🟢 Backpay/Adj (Pre-Tracker)"
            ep_rows.append({
                "Period Ending": pe,
                "Expected": None,
                "Actual": actual_gross,
                "Diff": None,
                "Balance": None,
                "Status": status,
            })

        last_shortfall = is_shortfall
        next_has_direct_shutdown = False
        if idx + 1 < n:
            nxt_row = rows_list[idx + 1]
            next_has_direct_shutdown = _is_shortfall_stub(nxt_row, idx + 1) or _has_shutdown_retro(nxt_row)

        manual_end = reconciled_map.get(ep_start)
        if manual_end and pe >= manual_end and not is_shortfall:
            _finalize_episode(is_active=False, is_settled=True, settled_reason="manual")
            in_episode = False
        elif not ep_has_sched:
            if not is_shortfall and not next_has_direct_shutdown:
                _finalize_episode(is_active=False, is_settled=True, settled_reason="historical_unscheduled")
                in_episode = False
        else:
            if not is_shortfall and not next_has_direct_shutdown and running_balance >= -SETTLED_TOLERANCE:
                _finalize_episode(is_active=False, is_settled=True, settled_reason="auto")
                in_episode = False

    if in_episode and ep_rows:
        _finalize_episode(is_active=True, is_settled=False, settled_reason=None)

    return episodes

def generate_shutdown_ledger(stubs_meta, ref_rate, ref_ded, ref_earn, std_sched_ignored):
    """Returns the ledger DataFrame for the active shutdown episode (or empty DataFrame if none)."""
    episodes = detect_shutdown_episodes()
    active_ep = next((ep for ep in reversed(episodes) if ep['is_active']), None)
    if active_ep is not None:
        return active_ep['ledger_df']
    return pd.DataFrame(columns=["Period Ending", "Expected", "Actual", "Diff", "Balance", "Status"])

# --- 2. Audit Math (Leave & Gross/Net) ---
def run_full_audit(data):
    stub = data['stub']
    flags = {}
    EXEMPT = ["Admin", "Change of Station Leave", "Time Off Award", "Gov Shutdown-Excepted"]
    
    # User Note: 8.50 means 8 hours 50 minutes for Leave
    def to_min(v): 
        if v is None or pd.isna(v): return 0
        sign = -1 if v < 0 else 1
        av = abs(float(v))
        h = int(av); m = round((av - h) * 100)
        return sign * ((h * 60) + m)
    def to_dot(m):
        sign = -1 if m < 0 else 1
        am = abs(m)
        return sign * ((am // 60) + ((am % 60) / 100.0))

    prev_adv_map = data.get('prev_leave_advanced')

    for _, row in data['leave'].iterrows():
        if row['type'] in EXEMPT: continue
        adv_val = row['advanced'] if 'advanced' in row.index and pd.notna(row['advanced']) else 0.0
        prev_adv_val = prev_adv_map.get(row['type'], 0.0) if isinstance(prev_adv_map, dict) else 0.0

        # If this is the earliest stub in the DB and it started already in leave debt, skip
        if prev_adv_map is None and to_min(row['balance_start']) == 0 and to_min(adv_val) > 0:
            continue

        s_min = to_min(row['balance_start']) - to_min(prev_adv_val)
        e_min = to_min(row['earned_current'])
        u_min = to_min(row['used_current'])
        end_act = to_min(row['balance_end']) - to_min(adv_val)
        
        calc = s_min + e_min - u_min
        if abs(calc - end_act) > 1:
            flags[f"leave_{row['type']}_end"] = f"Math Error: {to_dot(s_min):.2f} + {to_dot(e_min):.2f} - {to_dot(u_min):.2f} should be {to_dot(calc):.2f}, stub says {to_dot(end_act):.2f}"

    earn_df = data['earnings']
    calc_gross = earn_df['amount_current'].sum() + earn_df['amount_adjusted'].sum()
    adv_earn = 0.0
    if not earn_df.empty and 'type' in earn_df.columns:
        adv_mask = earn_df['type'].astype(str).str.lower().str.strip() == 'advance pay'
        adv_earn = (
            earn_df.loc[adv_mask, 'amount_current'].fillna(0.0).sum()
            + earn_df.loc[adv_mask, 'amount_adjusted'].fillna(0.0).sum()
        )

    # Employee Express lists interim shutdown 'Advance Pay' in Earnings either as a memo excluded
    # from Gross Pay (2025+) or included in Gross Pay and backed out of Net Pay outside Total Deductions (2019).
    gross_incl_adv = abs(calc_gross - stub['gross_pay']) <= 0.01
    gross_excl_adv = adv_earn > 0 and abs((calc_gross - adv_earn) - stub['gross_pay']) <= 0.01
    if not (gross_incl_adv or gross_excl_adv):
        flags['gross_pay'] = f"Sum ({calc_gross:,.2f}) != Gross ({stub['gross_pay']:,.2f})"

    net_std = abs((stub['gross_pay'] - stub['total_deductions']) - stub['net_pay']) <= 0.01
    net_adv = adv_earn > 0 and gross_incl_adv and abs((stub['gross_pay'] - stub['total_deductions'] - adv_earn) - stub['net_pay']) <= 0.01
    if not (net_std or net_adv):
        flags['net_pay'] = "Math Error: Gross - Ded != Net"
        
    return flags

# --- 3. Time Engine (V2) ---
def get_observed_holiday(date_obj, schedule_df):
    """
    Determines the 'In-Lieu-Of' date for a given holiday based on RDOs (ATC Slide Rule).
    schedule_df must be indexed by day_of_week (0=Mon, 6=Sun) with 'is_workday' bool.
    """
    wd = date_obj.weekday()
    
    # 1. If holiday falls on a Workday, that is the holiday.
    # Safety: Use .get() or try/except to handle missing schedule rows
    try:
        if schedule_df.loc[wd, 'is_workday']:
            return date_obj
    except (KeyError, IndexError):
        # Fallback if schedule is incomplete: assume standard M-F
        if wd < 5: return date_obj

    # 2. If holiday falls on RDO:
    # Rule: If Sunday (6), slide forward to next workday. 
    #       If any other day (usually Sat), slide back to previous workday.
    offset = 1
    direction = 1 if wd == 6 else -1
    
    # Safety breakout to prevent infinite loops if schedule is empty
    attempts = 0
    while attempts < 14:
        check_date = date_obj + timedelta(days=(offset * direction))
        try:
            if schedule_df.loc[check_date.weekday(), 'is_workday']:
                return check_date
        except (KeyError, IndexError):
            pass # Keep looking
            
        offset += 1
        attempts += 1
    
    return date_obj # Fallback

def calculate_daily_breakdown(date_str, act_start, act_end, leave_type, ojti, cic, std_sched_df):
    # --- SETUP ---
    dt_obj = datetime.strptime(date_str, "%Y-%m-%d")
    current_date = dt_obj.date()
    wd = dt_obj.weekday()
    
    # 1. Determine "Observed Holiday" using JSON loader
    all_holidays = load_holidays()
    year_str = str(dt_obj.year)
    year_holidays = all_holidays.get(year_str, [])
    
    is_observed_holiday = False
    for h_str in year_holidays:
        h_date = datetime.strptime(h_str, "%Y-%m-%d").date()
        obs_date = get_observed_holiday(h_date, std_sched_df)
        if obs_date == current_date:
            is_observed_holiday = True
            break

    # 2. Get Standard Expectation (Check if RDO or Workday)
    # Handle cases where std_sched_df might be missing this day (Year mismatch fallback)
    is_workday = False
    std_hours = 0.0
    
    if wd in std_sched_df.index:
        std_row = std_sched_df.loc[wd]
        is_workday = std_row['is_workday']
        
        if is_workday and std_row['start_time'] and std_row['end_time']:
            s_std = datetime.strptime(std_row['start_time'], "%H:%M")
            e_std = datetime.strptime(std_row['end_time'], "%H:%M")
            if e_std <= s_std: e_std += timedelta(days=1)
            std_hours = (e_std - s_std).total_seconds() / 3600.0

    # 3. Calculate Actual Worked Data
    worked_hours = 0.0
    night = 0.0
    final_sunday_premium = 0.0
    
    if act_start is not None and act_end is not None:
        if act_start == act_end:
            worked_hours = 0.0
        else:
            s_act = datetime.combine(current_date, act_start)
            e_act = datetime.combine(current_date, act_end)
            
            # --- INTELLIGENT SHIFT LOGIC (Mid-Shift Heuristic) ---
            if e_act < s_act:
                if s_act.hour >= 19:
                    s_act -= timedelta(days=1)
                else:
                    e_act += timedelta(days=1)
            
            worked_hours = (e_act - s_act).total_seconds() / 3600.0
            
            # --- DIFFERENTIALS ---
            # We track "Calendar Sunday" hours inside the loop for Overtime shifts
            calendar_sunday_hours = 0.0
            
            cursor = s_act
            while cursor < e_act:
                # 1. Night Diff
                if cursor.hour >= 18 or cursor.hour < 6: 
                    night += 0.25
                
                # 2. Calendar Sunday (Strict Accumulation)
                if cursor.weekday() == 6:
                    calendar_sunday_hours += 0.25

                cursor += timedelta(minutes=15)
            
            # --- SUNDAY PREMIUM DECISION LOGIC ---
            if is_workday:
                # REGULAR SHIFT -> Apply Touch Rule
                if s_act.weekday() == 6 or e_act.weekday() == 6:
                    final_sunday_premium = min(8.0, worked_hours)
            else:
                # OVERTIME SHIFT (RDO) -> Apply Calendar Rule
                final_sunday_premium = calendar_sunday_hours

    # 4. The Gap Analysis
    leave_hours_charged = 0.0
    hol_leave_hours = 0.0
    
    if is_workday:
        gap = max(0.0, std_hours - worked_hours)
        if gap > 0:
            if leave_type == "Holiday" or is_observed_holiday:
                hol_leave_hours = gap
            elif leave_type and leave_type != "None":
                leave_hours_charged = gap
            else:
                pass 
    
    # 5. Buckets
    reg = 0.0
    ot = 0.0
    
    if is_workday:
        reg = min(8.0, worked_hours)
        ot = max(0.0, worked_hours - 8.0)
    else:
        reg = 0.0
        ot = worked_hours

    # Holiday Worked Premium
    hol_worked_premium = 0.0
    if is_observed_holiday and worked_hours > 0:
        hol_worked_premium = min(8.0, worked_hours)

    return {
        "Regular": reg, 
        "Overtime": ot, 
        "Night": night, 
        "Sunday": final_sunday_premium,
        "Holiday": hol_worked_premium,
        "Hol_Leave": hol_leave_hours,
        "Leave_Hrs": leave_hours_charged,
        "Leave_Type": leave_type if leave_hours_charged > 0 else None,
        "OJTI": ojti, 
        "CIC": cic
    }

# --- 4. Paycheck Calculator (FLSA Weighted Average) ---
# Payroll System appears to use 4-Decimal Truncation in calculations
def truncate_hours(val):
    """Truncates to 4 decimal places to match legacy payroll systems."""
    return math.floor(val * 10000) / 10000.0

def ee_hmm_to_hours(val):
    """Converts Employee Express HH.MM float/string (e.g. 148.40 -> 148h 40m) or 'HH:MM' to decimal hours."""
    if val is None or pd.isna(val) or val == "":
        return 0.0
    if isinstance(val, str) and ":" in val:
        s = val.strip()
        sign = -1.0 if s.startswith("-") else 1.0
        parts = s.lstrip("+-").split(":")
        return sign * (float(parts[0]) + (float(parts[1]) / 60.0))
    fv = float(val)
    if fv == 0.0:
        return 0.0
    sign = -1.0 if fv < 0 else 1.0
    av = abs(fv)
    h = int(av + 1e-9)
    m = int(round((av - h) * 100))
    return sign * (h + (m / 60.0))

def fmt_hours(val):
    if not val or val < 0.001: return ""
    total_minutes = int(round(val * 60))
    h = total_minutes // 60
    m = total_minutes % 60
    return f"{h}:{m:02d}"

def gov_floor(val):
    """Floors to 2 decimal places (cuts off the partial penny) instead of rounding."""
    return math.floor(val * 100) / 100.0

def gov_round(val):
    """Standard OPM half-up rounding to 2 decimal places (fixes IEEE-754 105.94 * 0.25 = 26.485 -> 26.49)."""
    return float(Decimal(str(val)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
    
def calculate_expected_pay(buckets_df, base_rate, actual_meta, ref_deductions, actual_leave, ref_earnings):
    # 1. Truncate all buckets
    t_reg = truncate_hours(buckets_df['Regular'].sum())
    t_ot = truncate_hours(buckets_df['Overtime'].sum())
    t_night = truncate_hours(buckets_df['Night'].sum())
    t_sun = truncate_hours(buckets_df['Sunday'].sum())
    t_hol_work = truncate_hours(buckets_df['Holiday'].sum())
    t_leave_reg = truncate_hours(buckets_df.get('Leave_Hrs', pd.Series(0.0)).sum())    
    t_hol_leave = truncate_hours(buckets_df.get('Hol_Leave', pd.Series(0.0)).sum())
    t_ojti = truncate_hours(buckets_df['OJTI'].sum())
    t_cic = truncate_hours(buckets_df['CIC'].sum())

    # 2. Aggregate Regular Pay (Worked + Holiday Leave + Annual/Sick/Credit Leave)
    total_reg_hours = truncate_hours(t_reg + t_hol_leave + t_leave_reg)
    amt_reg_total = gov_round(total_reg_hours * base_rate)
    
    # 3. Base Amounts
    amt_true_ot = gov_round(t_ot * base_rate) if t_ot > 0 else 0.0
    
    # 4. Differentials
    dec_base = Decimal(str(base_rate))
    r_night = gov_round(dec_base * Decimal("0.10"))
    amt_night = gov_round(t_night * r_night)
    r_sun = gov_round(dec_base * Decimal("0.25"))
    amt_sun = gov_round(t_sun * r_sun)
    amt_hol = gov_round(t_hol_work * base_rate)
    
    # 5. OJTI/CIC Calculation
    r_ojti = gov_round(dec_base * Decimal("0.25"))
    amt_ojti = gov_floor(t_ojti * r_ojti) 
    
    r_cic = gov_round(dec_base * Decimal("0.10"))
    amt_cic = gov_floor(t_cic * r_cic)
    
    # 6. CIP Logic
    amt_cip = 0.0
    r_cip = 0.0
    if not ref_earnings.empty:
        cip_row = ref_earnings[ref_earnings['type'].str.contains('Controller Incentive', case=False, na=False)]
        reg_row = ref_earnings[ref_earnings['type'].str.contains('Regular', case=False, na=False)]
        if not cip_row.empty and not reg_row.empty:
            hist_cip = cip_row['amount_current'].fillna(0.0).sum()
            hist_reg = reg_row['amount_current'].fillna(0.0).sum()
            if hist_reg > 0 and hist_cip > 0:
                factor = hist_cip / hist_reg
                amt_cip = gov_round(amt_reg_total * factor)
                active_cip = cip_row[(cip_row['amount_current'].fillna(0.0) > 0) & (cip_row['rate'].fillna(0.0) > 0)]
                active_reg = reg_row[(reg_row['amount_current'].fillna(0.0) > 0) & (reg_row['rate'].fillna(0.0) > 0)]
                if not active_cip.empty and not active_reg.empty and abs(base_rate - float(active_reg['rate'].max())) < 0.01:
                    r_cip = float(active_cip['rate'].max())
                else:
                    r_cip = gov_floor(base_rate * factor)

    # 7. FLSA Calculation
    amt_flsa = 0.0
    r_flsa = 0.0
    if t_ot > 0:
        remun = amt_reg_total + amt_true_ot + amt_night + amt_sun + amt_hol + amt_cip + amt_ojti + amt_cic
        hrs = total_reg_hours + t_ot
        if hrs > 0:
            rrp = remun / hrs
            r_flsa = gov_round(rrp * 0.5)
            amt_flsa = gov_round(t_ot * r_flsa)

    # 8. Calculate Gross & Deductions
    gross = gov_round(amt_reg_total + amt_true_ot + amt_flsa + amt_night + amt_sun + amt_hol + amt_cip + amt_ojti + amt_cic)
    
    deduction_rows = []
    total_deducs = 0.0
    PERCENTAGE_BASED = ['Federal Tax', 'State Tax', 'OASDI', 'Medicare', 'FERS', 'TSP'] 
    ref_gross = ref_earnings['amount_current'].sum() if not ref_earnings.empty else 1.0
    
    if not ref_deductions.empty:
        for _, row in ref_deductions.iterrows():
            d_type = row['type']
            ref_amt = row['amount_current']
            ref_ytd = row.get('amount_ytd', 0.0)
            
            new_amt = ref_amt 
            is_variable = any(x in d_type for x in PERCENTAGE_BASED)
            if is_variable and ref_gross > 0:
                effective_rate = ref_amt / ref_gross
                new_amt = round(gross * effective_rate, 2)
            
            new_ytd = round(ref_ytd - ref_amt + new_amt, 2) if (ref_ytd is not None and ref_ytd > 0) else None

            deduction_rows.append({'type': d_type, 'amount_current': new_amt, 'amount_ytd': new_ytd, 'code': row.get('code', '')})
            total_deducs += new_amt

    d_df = pd.DataFrame(deduction_rows)
    total_deducs = gov_round(total_deducs)
    net = gov_round(gross - total_deducs)

    # 9. Build Earnings Rows
    def get_ref_ytd(type_name, new_current):
        if ref_earnings.empty: return new_current
        match = ref_earnings[ref_earnings['type'].str.contains(type_name, case=False, regex=False, na=False)]
        if not match.empty:
            r_ytd = match['amount_ytd'].max()
            r_curr = match['amount_current'].fillna(0.0).sum()
            if r_ytd is not None and pd.notna(r_ytd) and r_ytd > 0.01:
                return round(r_ytd - r_curr + new_current, 2)
        return None 

    rows = []
    items = []
    if total_reg_hours > 0: 
        items.append(("Regular", base_rate, total_reg_hours, amt_reg_total))
    if amt_cip: 
        items.append(("Controller Incentive Pay", r_cip, total_reg_hours, amt_cip))
    if t_ot:
        items.append(("FLSA Premium", r_flsa, t_ot, amt_flsa))
        items.append(("True Overtime", base_rate, t_ot, amt_true_ot))
    if t_night: 
        items.append(("Night Differential", r_night, t_night, amt_night))
    if t_sun: 
        items.append(("Sunday Premium", r_sun, t_sun, amt_sun))
    if t_hol_work: 
        items.append(("Holiday Worked", base_rate, t_hol_work, amt_hol))
    if t_ojti: 
        items.append(("OJTI", r_ojti, t_ojti, amt_ojti))
    if t_cic: 
        items.append(("CIC", r_cic, t_cic, amt_cic))
    
    for label, rate, hrs, amt in items:
        ytd = get_ref_ytd(label, amt)
        rows.append([label, rate, hrs, amt, ytd])
    
    e_df = pd.DataFrame(rows, columns=['type', 'rate', 'hours_current', 'amount_current', 'amount_ytd'])
    
    # Apply formatting (This fixes 72:00 vs 80:00 display)
    e_df['hours_current'] = e_df['hours_current'].apply(fmt_hours)

    # 10. Leave Recalc
    l_rows = []
    target_leaves = ['Annual', 'Sick', 'Credit']
    if not actual_leave.empty:
        for _, row in actual_leave.iterrows():
            if any(x in row['type'] for x in target_leaves):
                bal_start = row.get('balance_start', 0.0)
                earned = row.get('earned_current', 0.0)
                end = bal_start + earned
                l_rows.append({
                    'type': row['type'], 
                    'balance_start': bal_start,
                    'earned_current': earned, 
                    'used_current': 0.0, 
                    'advanced': 0.0,
                    'balance_end': end
                })
    l_df = pd.DataFrame(l_rows)

    stub = actual_meta.copy()
    # If actual_meta is a series/dict, we update it. If it's a DF row, handles similarly.
    stub['gross_pay'] = gross
    stub['net_pay'] = net
    stub['total_deductions'] = total_deducs
    stub['remarks'] = 'GENERATED V2\nWeighted Avg FLSA'
    
    return {'stub': stub, 'earnings': e_df, 'deductions': d_df, 'leave': l_df}
