import streamlit as st
import pandas as pd
import os
import sys

# src to path so we can import models, logic, views normally
script_dir = os.path.dirname(os.path.abspath(__file__))
sys.path.append(os.path.join(script_dir, "src"))

import models
import logic
import views
import json
from datetime import datetime, timedelta, date
import socket
import subprocess
import sys
import time

def is_port_in_use(port):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        return s.connect_ex(('localhost', port)) == 0

# Check if Listener (Port 5000) is running. If not, launch it.
if not is_port_in_use(5000):
    # Determine the path to listener.py relative to this script
    script_dir = os.path.dirname(os.path.abspath(__file__))
    listener_path = os.path.join(script_dir, "listener.py")
    
    # Spawn the process in the background
    subprocess.Popen([sys.executable, listener_path])
    
    # Optional: Brief wait to let it spin up
    time.sleep(1)
# --------------------------------

def load_holidays_from_file(year):
    """Loads dates from holidays.json and zips them with standard names."""
    holiday_names = [
        "New Year's Day", "MLK Day", "Washington's Bday", "Memorial Day", 
        "Juneteenth", "Independence Day", "Labor Day", "Columbus Day", 
        "Veterans Day", "Thanksgiving", "Christmas"
    ]
    
    try:
        base_dir = os.path.dirname(script_dir) # Points to PayTracker root
        holidays_path = os.path.join(base_dir, "data", "holidays.json")
        with open(holidays_path, "r") as f:
            data = json.load(f)
            
        # Get dates for the specific year requested
        raw_dates = data.get(str(year), [])
        
        # Zip names with parsed date objects
        holidays_list = []
        for name, date_str in zip(holiday_names, raw_dates):
            # Parse YYYY-MM-DD string to date object
            d = datetime.strptime(date_str, "%Y-%m-%d").date()
            holidays_list.append((name, d))
            
        return holidays_list
        
    except Exception as e:
        print(f"Error loading holidays.json: {e}")
        return []

st.set_page_config(page_title="FAA PayTracker", layout="wide")
st.markdown(views.get_css(), unsafe_allow_html=True)
models.setup_database()

tab_audit, tab_graphs, tab_ytd, tab_facts, tab_ingest, tab_bid = st.tabs([
    "🧐 Audit & Time", 
    "📊 Statistics & Graphs", 
    "📅 YTD in detail", 
    "ℹ️ Basic Facts", 
    "📥 Ingestion", 
    "⚖️ Bid Calculator"
])

# --- TAB: AUDIT ---
with tab_audit:
    # ==========================
    # Shutdown Reconciliation
    # ==========================
    shutdown_episodes = logic.detect_shutdown_episodes()
    active_shutdown = next((ep for ep in reversed(shutdown_episodes) if ep['is_active']), None)

    # Only display Shutdown Reconciliation on Audit & Time during an active, unsettled shutdown
    if active_shutdown is not None:
        st.header(f"🏛️ Shutdown Reconciliation ({active_shutdown['label']})")

        with st.expander("View Cumulative Ledger", expanded=True):
            ledger_df = active_shutdown['ledger_df']
            current_balance = active_shutdown['balance']

            # Display Top-Level Metrics
            m1, m2 = st.columns([1, 3])
            with m1:
                if current_balance < -1.0:
                    st.error(f"⚠️ Gov Owes You\n# ${abs(current_balance):,.2f}")
                elif current_balance > 1.0:
                    st.success(f"💰 Overpaid/Bonus\n# ${current_balance:,.2f}")
                else:
                    st.info("✅ Settled\n# $0.00")

                if active_shutdown.get('can_mark_reconciled'):
                    if st.button(
                        "✅ Mark Shutdown Reconciled",
                        key=f"mark_reconciled_{active_shutdown['episode_start']}",
                        help="Regular pay has resumed. Click if you have verified your backpay and want to close this shutdown ledger."
                    ):
                        models.mark_shutdown_reconciled(
                            active_shutdown['episode_start'],
                            active_shutdown['episode_end']
                        )
                        st.rerun()

            with m2:
                # Simple style map for the dataframe
                def highlight_status(val):
                    if "Gov Owes" in str(val): return 'background-color: rgba(255, 75, 75, 0.25);'
                    if "Backpay" in str(val): return 'background-color: rgba(39, 174, 96, 0.25);'
                    return ''

                fmt_money_opt = lambda v: f"${v:,.2f}" if pd.notna(v) else "—"
                st.dataframe(
                    ledger_df.style.format({
                        "Expected": fmt_money_opt,
                        "Actual": fmt_money_opt,
                        "Diff": fmt_money_opt,
                        "Balance": fmt_money_opt
                    }).map(highlight_status, subset=['Status']),
                    width="stretch",
                    hide_index=True
                )
                if ledger_df['Status'].astype(str).str.contains("Std Sched Est.", regex=False).any():
                    st.caption("ℹ️ Rows marked **(Std Sched Est.)** use your Standard Schedule. Save actual shifts/OT below in Deep Dive Audit for exact backpay tracking.")

        st.divider()

    # ==========================
    # Begin Deep Dive Audit code
    # ==========================
    st.header("Deep Dive Audit")
    
    # 1. Fetch Stubs & Calculate Next Periods
    stubs = models.get_paystubs_meta()
    
    # --- LOGIC: Predict Future Periods (Projected #1 and #2) ---
    if not stubs.empty:
        # Sort history first to find the most recent real date
        stubs = stubs.sort_values('period_ending', ascending=False)
        last_pe_str = stubs.iloc[0]['period_ending']
        last_dt = datetime.strptime(last_pe_str, "%Y-%m-%d")
        
        future_rows = []
        for i in range(1, 3): # Generate +14 days (ID -1) and +28 days (ID -2)
            fut_dt = last_dt + timedelta(days=14 * i)
            fut_pe = fut_dt.strftime("%Y-%m-%d")
            future_rows.append({
                'id': -1 * i, 
                'pay_date': 'Pending', 
                'period_ending': fut_pe, 
                'net_pay': 0.0, 
                'gross_pay': 0.0, 
                'file_source': 'Projected'
            })
            
        future_df = pd.DataFrame(future_rows)
        stubs = pd.concat([future_df, stubs], ignore_index=True)
        
        # --- FIX: Sort FINAL dataframe by date descending ---
        # This ensures 2026 dates (ID -2) appear above 2025 dates (ID -1)
        stubs = stubs.sort_values('period_ending', ascending=False)

    if not stubs.empty:
        # Pre-calculate statuses
        status_map = {}
        status_map[-1] = "📅" 
        status_map[-2] = "🔮"
        
        for _, row in stubs.iterrows():
            sid = row['id']
            if sid < 0: continue  # Skip audit for projected
            d = models.get_full_paystub_data(sid)
            f = logic.run_full_audit(d)
            status_map[sid] = "🔴" if f else "✅"

        def fmt(rid): 
            # Look up the date for this specific ID in the dataframe
            row_meta = stubs[stubs['id']==rid].iloc[0]
            pe_str = row_meta['period_ending']
            
            if rid < 0:
                label = "Current" if rid == -1 else "Next"
                return f"{status_map.get(rid)} {label} (Projected): {pe_str}"
            
            r = stubs[stubs['id']==rid].iloc[0]
            icon = status_map.get(rid, "")
            return f"{icon} {r['period_ending']} (Net: ${r['net_pay']:,.2f})"

        sel_id = st.selectbox("Select Pay Period:", stubs['id'], format_func=fmt)

        # If the user switches the dropdown, clear the previous calculation
        if sel_id != st.session_state.get('last_viewed_id'):
            st.session_state['res'] = None
            st.session_state['last_viewed_id'] = sel_id
        
        # 2. Setup Context (Projected vs Actual)
        # We now dynamically grab 'pe' from the dataframe so it works for -1 OR -2
        selected_row = stubs[stubs['id'] == sel_id].iloc[0]
        pe = selected_row['period_ending']

        if sel_id < 0:
            # PROJECTED MODE (Handles both -1 and -2)
            act_data = None
            act_flags = {}
            st.info(f"You are editing a projected period ({pe}). We are using your last known pay rates for estimates.")
        else:
            # ACTUAL MODE
            act_data = models.get_full_paystub_data(sel_id)
            act_flags = logic.run_full_audit(act_data)
            # Ensure pe is consistent (though it should be same as lookup)
            pe = act_data['stub']['period_ending']

        # 3. V2 Editor
        with st.expander("📝 Edit Schedule (Actual Worked)", expanded=True):
            ts_v2 = models.load_timesheet_v2(pe)

            # --- HELPER FUNCTIONS ---
            def float_to_hhmm(val):
                try:
                    val = float(val)
                    if val <= 0: return ""
                    h = int(val)
                    m = int(round((val - h) * 60))
                    return f"{h}:{m:02d}"
                except (ValueError, TypeError): return ""

            def hhmm_to_float(val):
                if not val or val == "": return 0.0
                if isinstance(val, (int, float)): return float(val)
                if ":" in str(val):
                    parts = str(val).split(":")
                    return float(parts[0]) + (float(parts[1]) / 60.0)
                return 0.0
            # ------------------------

            # 1. SETUP: Fetch Schedule & Holidays Correctly FIRST
            pe_year = datetime.strptime(pe, "%Y-%m-%d").year
            std_sched = models.get_user_schedule(pe_year).set_index('day_of_week')
            
            # Load Holidays using the new JSON loader
            all_holidays = logic.load_holidays()
            # Flatten to simple list of strings ['2024-01-01', '2025-01-01', ...]
            flat_holidays = [h for sublist in all_holidays.values() for h in sublist]

            # 2. RESTORED: Auto-Run Logic (Updated for Year-Aware Schedule)
            if st.session_state.get('res') is None and models.has_saved_timesheet(pe):
                # A. Convert strings to floats for math
                temp_df = ts_v2.copy()
                temp_df['OJTI'] = temp_df['OJTI'].apply(hhmm_to_float)
                temp_df['CIC'] = temp_df['CIC'].apply(hhmm_to_float)

                # B. Fetch Dependencies
                ref_rate, ref_ded, ref_earn = models.get_reference_data(sel_id)

                # C. Run Bucket Logic (Using the std_sched we fetched at the TOP)
                bucket_rows = []
                for _, row in temp_df.iterrows():
                    s_obj = pd.to_datetime(row['Start'], format='%H:%M').time() if pd.notna(row['Start']) and str(row['Start']).strip() != "None" and str(row['Start']).strip() != "" else None
                    e_obj = pd.to_datetime(row['End'], format='%H:%M').time() if pd.notna(row['End']) and str(row['End']).strip() != "None" and str(row['End']).strip() != "" else None
                    
                    b = logic.calculate_daily_breakdown(
                        row['Date'], s_obj, e_obj, row['Leave_Type'], 
                        row['OJTI'], row['CIC'], std_sched
                    )
                    bucket_rows.append(b)
                buckets = pd.DataFrame(bucket_rows, columns=["Regular", "Overtime", "Night", "Sunday", "Holiday", "Hol_Leave", "Leave_Hrs", "OJTI", "CIC"])

                # D. Setup Metadata
                if act_data:
                    stub_meta = act_data['stub']
                    stub_leave = act_data['leave']
                else:
                    stub_meta = {
                        'agency': 'FAA', 'period_ending': pe, 'pay_date': 'Estimated',
                        'gross_pay': 0.0, 'net_pay': 0.0, 'total_deductions': 0.0,
                        'remarks': 'PROJECTED ESTIMATE'
                    }
                    stub_leave = pd.DataFrame()

                # E. Run & Save
                exp_data = logic.calculate_expected_pay(buckets, ref_rate, stub_meta, ref_ded, stub_leave, ref_earn)
                st.session_state['res'] = exp_data
                st.rerun()

            # 3. PREPARE DISPLAY DATA (Icons & Time Formatting)
            ts_v2['OJTI'] = ts_v2['OJTI'].apply(float_to_hhmm)
            ts_v2['CIC'] = ts_v2['CIC'].apply(float_to_hhmm)
            ts_v2['Display_Date'] = ts_v2['Date']
            
            for idx, row in ts_v2.iterrows():
                d_obj = datetime.strptime(row['Date'], "%Y-%m-%d").date()
                
                day_str = d_obj.strftime("%m-%d (%a)")
                ts_v2.at[idx, 'Display_Date'] = day_str
                
                # Check Holiday Logic
                is_obs = False
                for h in flat_holidays:
                    h_d = datetime.strptime(h, "%Y-%m-%d").date()
                    if logic.get_observed_holiday(h_d, std_sched) == d_obj:
                        is_obs = True
                        break
                
                if is_obs:
                    ts_v2.at[idx, 'Display_Date'] = f"{day_str} (HOLIDAY) 🎉"

            # 4. RENDER EDITOR
            time_regex = r"^$|^([0-1]?[0-9]|2[0-3]):[0-5][0-9]$"
            
            edited = st.data_editor(
                ts_v2, 
                num_rows="fixed", 
                hide_index=True,
                width="stretch",
                column_config={
                    "Date": None, 
                    "Display_Date": st.column_config.TextColumn("Date", disabled=True),
                    "Start": st.column_config.TextColumn("Act Start", validate=time_regex),
                    "End": st.column_config.TextColumn("Act End", validate=time_regex),
                    "Leave_Type": st.column_config.SelectboxColumn(
                        "Leave Type (if gap)", 
                        options=["Holiday", "Annual", "Sick", "Credit", "Comp", "LWOP"]
                    ),
                    "OJTI": st.column_config.TextColumn("OJTI (HH:MM)", validate=time_regex),
                    "CIC": st.column_config.TextColumn("CIC (HH:MM)", validate=time_regex)
                },
                column_order=["Display_Date", "Start", "End", "Leave_Type", "OJTI", "CIC"],
                key=f"editor_{sel_id}" 
            )
            
            # Restore raw date for saving
            edited['Date'] = ts_v2['Date']
            
            # 5. CALCULATION LOGIC (Manual Button)
            if st.button("💾 Calculate"):
                calc_df = edited.copy()
                calc_df['OJTI'] = calc_df['OJTI'].apply(hhmm_to_float)
                calc_df['CIC'] = calc_df['CIC'].apply(hhmm_to_float)

                models.save_timesheet_v2(pe, calc_df)
                
                bucket_rows = []
                for _, row in calc_df.iterrows():
                    s_obj = pd.to_datetime(row['Start'], format='%H:%M').time() if pd.notna(row['Start']) and str(row['Start']).strip() != "None" and str(row['Start']).strip() != "" else None
                    e_obj = pd.to_datetime(row['End'], format='%H:%M').time() if pd.notna(row['End']) and str(row['End']).strip() != "None" and str(row['End']).strip() != "" else None
                    
                    # Ensure 'b' is defined here as well
                    b = logic.calculate_daily_breakdown(
                        row['Date'], s_obj, e_obj, row['Leave_Type'], 
                        row['OJTI'], row['CIC'], std_sched
                    )
                    bucket_rows.append(b)
                
                # UPDATE THIS LINE to include Leave_Hrs
                buckets = pd.DataFrame(bucket_rows, columns=["Regular", "Overtime", "Night", "Sunday", "Holiday", "Hol_Leave", "Leave_Hrs", "OJTI", "CIC"])
                
                ref_rate, ref_ded, ref_earn = models.get_reference_data(sel_id)
                
                if act_data:
                    stub_meta = act_data['stub']
                    stub_leave = act_data['leave']
                else:
                    stub_meta = {
                        'agency': 'FAA', 'period_ending': pe, 'pay_date': 'Estimated',
                        'gross_pay': 0.0, 'net_pay': 0.0, 'total_deductions': 0.0,
                        'remarks': 'PROJECTED ESTIMATE'
                    }
                    stub_leave = pd.DataFrame()

                exp_data = logic.calculate_expected_pay(buckets, ref_rate, stub_meta, ref_ded, stub_leave, ref_earn)
                st.session_state['res'] = exp_data
                st.rerun()
            
        # 4. Render Results
        exp_data = st.session_state.get('res', None)
        
        # If Projected (any negative ID) and no calculation yet, run a default one
        if not exp_data and sel_id < 0:
             ref_rate, ref_ded, ref_earn = models.get_reference_data(sel_id)
             empty_buckets = pd.DataFrame(columns=["Regular", "Overtime", "Night", "Sunday", "Holiday", "Hol_Leave", "Leave_Hrs", "OJTI", "CIC"])
             
             dummy_stub = {
                'agency': 'Federal Aviation Administration',
                'period_ending': pe,
                'pay_date': 'Estimated',
                'gross_pay': 0.0, 'net_pay': 0.0, 'total_deductions': 0.0,
                'remarks': 'PROJECTED ESTIMATE'
             }
             
             exp_data = logic.calculate_expected_pay(empty_buckets, ref_rate, dummy_stub, ref_ded, pd.DataFrame(), ref_earn)

        c1, c2 = st.columns(2)
        with c1:
            st.markdown('<div class="comp-col comp-expected"><h3 style="background-color: #2e86c1;">🟦 Your Calculation</h3></div>', unsafe_allow_html=True)
            if exp_data:
                st.markdown(views.render_paystub_html(exp_data, mode="expected"), unsafe_allow_html=True)
        with c2:
            st.markdown('<div class="comp-col comp-actual"><h3 style="background-color: #27ae60;">🟩 Official Paystub</h3></div>', unsafe_allow_html=True)
            if act_data:
                st.markdown(views.render_paystub_html(act_data, act_flags, mode="actual"), unsafe_allow_html=True)
            else:
                st.markdown("""
                <div class="no-official-data">
                    <h3>No Official Data Yet</h3>
                    <p>This paystub has not been imported.</p>
                    <p>Once imported, your manual entries will be matched automatically.</p>
                </div>
                """, unsafe_allow_html=True)
    else:
        st.warning("No data found. Please run an ingestion scan first to seed the database.")

# --- TAB: BASIC FACTS (Schedule & Holidays) ---
with tab_facts:
    st.header("My Standard Schedule")
    
    # 1. Year Selector
    current_year = datetime.now().year
    selected_year = st.selectbox("Select Year", [current_year - 1, current_year, current_year + 1], index=1, key="ytd_year_select")
    
    st.info(f"Editing Schedule for {selected_year}. Enter times as HH:MM (e.g. 07:00). Leave empty for RDOs.")
    
    # 2. Fetch Schedule for Selected Year
    sched_df = models.get_user_schedule(selected_year)
    
    # [FIX] Create a copy for calculation BEFORE filtering columns for the UI
    calc_sched = sched_df.set_index('day_of_week')

    days_map = {0: "Monday", 1: "Tuesday", 2: "Wednesday", 3: "Thursday", 4: "Friday", 5: "Saturday", 6: "Sunday"}
    sched_df['Day'] = sched_df['day_of_week'].map(days_map)
    # Ensure correct column order for editor
    sched_df = sched_df[['Day', 'start_time', 'end_time', 'day_of_week']]
    
    # --- REGEX FIX: Allow Empty String (^$) OR Time Format ---
    time_regex = r"^$|^([0-1]?[0-9]|2[0-3]):[0-5][0-9]$"

    edited_sched = st.data_editor(
        sched_df,
        hide_index=True,
        width="stretch", 
        column_config={
            "day_of_week": None, 
            "Day": st.column_config.TextColumn(disabled=True),
            "start_time": st.column_config.TextColumn("Std Start", validate=time_regex),
            "end_time": st.column_config.TextColumn("Std End", validate=time_regex)
        },
        disabled=["Day"],
        key=f"sched_editor_{selected_year}"
    )
    
    if st.button(f"💾 Save {selected_year} Schedule"):
        models.save_user_schedule(edited_sched, selected_year)
        st.success(f"Standard schedule for {selected_year} updated!")
        st.rerun()

    st.divider()
    
    # --- HOLIDAY TABLES ---
    st.subheader(f"{selected_year} Holiday Schedule")
    
    holidays_list = load_holidays_from_file(selected_year)
    
    if holidays_list:
        data_actual = []
        data_mine = []

        for name, actual_date in holidays_list:
            # [FIX] Use logic.py sliding rule with the calc_sched we saved earlier
            observed_date = logic.get_observed_holiday(actual_date, calc_sched)
            is_adjusted = actual_date != observed_date
            
            # Format dates for display
            act_str = actual_date.strftime("%Y-%m-%d")
            act_day = actual_date.strftime("%A")
            obs_str = observed_date.strftime("%Y-%m-%d")
            obs_day = observed_date.strftime("%A")

            data_actual.append({"Holiday": name, "Date": act_str, "Day": act_day})
            data_mine.append({"Holiday": name, "Observed": obs_str, "Day": obs_day, "Adjusted": is_adjusted})

        df_actual = pd.DataFrame(data_actual)
        df_mine = pd.DataFrame(data_mine)

        # Columns for side-by-side layout
        h_col1, h_col2 = st.columns(2)
        
        # FIX: Calculate exact height to remove scrollbar (Rows + Header * 36px)
        t_height = (len(df_actual) + 1) * 36

        with h_col1:
            st.caption("**Actual Calendar**")
            st.dataframe(
                df_actual, 
                hide_index=True, 
                width='stretch',
                height=t_height
            )
            
        with h_col2:
            st.caption("**Mine (Observed)**")
            # Apply highlighting to 'Mine' table where date is adjusted
            def highlight_adj(row):
                return ['background-color: rgba(255, 193, 7, 0.25);' if row['Adjusted'] else '' for _ in row]
            
            st.dataframe(
                df_mine.style.apply(highlight_adj, axis=1), 
                hide_index=True, 
                width='stretch',
                column_config={"Adjusted": None}, # Hide the boolean helper column
                height=t_height
            )
    else:
        st.error(f"No holiday data found for {selected_year} in holidays.json")

with tab_graphs:
    st.header("📊 Pay Statistics")
    
    # 1. Fetch Granular Data
    df_earn, df_ded = models.get_all_line_items()
    
    if df_earn.empty:
        st.info("No earnings data found to graph.")
    else:
        # --- PRE-PROCESSING ---
        # Ensure dates are datetime objects for proper graphing
        df_earn['pay_date'] = pd.to_datetime(df_earn['pay_date'])
        df_ded['pay_date'] = pd.to_datetime(df_ded['pay_date'])

        # Convert Employee Express HH.MM hours to decimal hours and include Adjusted amounts
        df_earn['amount_adjusted'] = df_earn['amount_adjusted'].fillna(0.0) if 'amount_adjusted' in df_earn.columns else 0.0
        df_earn['amount_total'] = df_earn['amount_current'].fillna(0.0) + df_earn['amount_adjusted']
        df_earn['hours_float'] = df_earn['hours_current'].apply(logic.ee_hmm_to_hours)
        df_ded['amount_adjusted'] = df_ded['amount_adjusted'].fillna(0.0) if 'amount_adjusted' in df_ded.columns else 0.0
        df_ded['amount_total'] = df_ded['amount_current'].fillna(0.0) + df_ded['amount_adjusted']

        # ==========================================
        # SECTION 1: EARNINGS & OVERTIME MATH
        # ==========================================
        st.subheader("Earnings Analysis")

        # Pivot total cash paid per date (Current + Adjusted), while keeping current-only pivots for hourly OT rate math
        pivot_amt = df_earn.pivot_table(index='pay_date', columns='type', values='amount_total', aggfunc='sum').fillna(0)
        pivot_curr_amt = df_earn.pivot_table(index='pay_date', columns='type', values='amount_current', aggfunc='sum').fillna(0)
        pivot_hrs = df_earn.pivot_table(index='pay_date', columns='type', values='hours_float', aggfunc='sum').fillna(0)
        
        # --- CUSTOM CALCULATION: Adjusted Overtime (OT + FLSA) ---
        # Identify the exact column names used in your DB (based on logic.py)
        col_ot = "True Overtime"
        col_flsa = "FLSA Premium"
        col_total_ot = "Overtime (with FLSA)" # New calculated column name
        col_real_rate = "Real OT Rate ($/hr)" # New calculated rate column

        # If the columns exist, create the combined metric
        if col_ot in pivot_amt.columns:
            # 1. Calculate Total OT Pay (OT + FLSA) including any retro adjustments
            flsa_amt = pivot_amt[col_flsa] if col_flsa in pivot_amt.columns else 0.0
            pivot_amt[col_total_ot] = pivot_amt[col_ot] + flsa_amt
            
            # 2. Calculate Real Rate strictly from current-period OT pay / current-period OT hours so retro lump sums don't spike $/hr
            curr_ot_amt = pivot_curr_amt[col_ot] if col_ot in pivot_curr_amt.columns else 0.0
            curr_flsa_amt = pivot_curr_amt[col_flsa] if col_flsa in pivot_curr_amt.columns else 0.0
            ot_hours = pivot_hrs[col_ot]
            # Replace 0 hours with NaN temporarily to prevent infinite rates in the graph
            safe_hours = ot_hours.replace(0, pd.NA)
            pivot_amt[col_real_rate] = (curr_ot_amt + curr_flsa_amt) / safe_hours

        # --- CONTROLS ---
        # Default selections: Gross Pay (from metadata if available, otherwise sum pivot)
        available_cols = list(pivot_amt.columns)
        
        # Pre-select interesting columns if they exist
        defaults = []
        if "Regular" in available_cols: defaults.append("Regular")
        if col_total_ot in available_cols: defaults.append(col_total_ot)
        
        # Multiselect for Earnings
        cols_to_graph = st.multiselect(
            "Select Earnings to Graph:", 
            options=available_cols, 
            default=defaults
        )
        
        if cols_to_graph:
            st.line_chart(pivot_amt[cols_to_graph])
        
        # --- Special Rate Graph ---
        if col_real_rate in available_cols:
            with st.expander("📈 View Real Overtime Rate (Effective Hourly)", expanded=False):
                st.caption("This graph tracks your effective overtime rate: *(True OT Pay + FLSA Premium) / OT Hours*.")
                # Drop NAs so we don't plot gaps where you didn't work OT
                rate_series = pivot_amt[col_real_rate].dropna()
                if not rate_series.empty:
                    st.line_chart(rate_series)
                    avg_rate = rate_series.mean()
                    st.metric("Average Real OT Rate", f"${avg_rate:,.2f}/hr")
                else:
                    st.info("No Overtime hours found to calculate rate.")

        st.divider()

        # ==========================================
        # SECTION 2: DEDUCTIONS
        # ==========================================
        st.subheader("Deductions Analysis")
        
        pivot_ded = df_ded.pivot_table(index='pay_date', columns='type', values='amount_total', aggfunc='sum').fillna(0)
        
        ded_cols = list(pivot_ded.columns)
        
        # Smart defaults for deductions
        ded_defaults = []
        for c in ["Federal Tax", "OASDI", "FERS", "TSP"]:
            if c in ded_cols: ded_defaults.append(c)
            
        ded_to_graph = st.multiselect(
            "Select Deductions to Graph:", 
            options=ded_cols, 
            default=ded_defaults
        )
        
        if ded_to_graph:
            st.line_chart(pivot_ded[ded_to_graph])

        st.divider()

        # ==========================
        # Tax Prep: OT Deduction
        # ==========================
        st.subheader("🇺🇸 Tax Prep: Deductible Overtime (FLSA)")
        st.markdown("""
        **Instructions:** Enter this amount if your tax software asks for the *"half amount"* of your time-and-a-half overtime (The 0.5 premium portion).
        """)

        # 1. Select Tax Year
        tax_year = st.selectbox("Select Tax Year", [current_year - 1, current_year], index=0, key="tax_year_select_graphs")

        # 2. Filter by Year (using already fetched df_earn, aggregated per pay_date + type to net +/- retro lines)
        df_tax_raw = df_earn[df_earn['pay_date'].dt.year == tax_year].copy()

        if not df_tax_raw.empty:
            df_tax = (
                df_tax_raw.groupby(['pay_date', 'type'], as_index=False)
                .agg(
                    amount_current=('amount_current', 'sum'),
                    amount_adjusted=('amount_adjusted', 'sum'),
                    amount_total=('amount_total', 'sum'),
                )
            )
            # 3. Calculate Deductible Portion
            # Logic: 
            # - If "Overtime" (1.5x) -> Divide by 3 to get the 0.5x premium (excludes FAA "True Overtime", which is 1.0x base).
            # - If "FLSA Premium" (0.5x) -> Take 100% (it's already the premium).
            # - If "Double" (2.0x) -> Divide by 4 (to get 0.5x premium), if applicable.
            
            def calculate_deductible(row):
                t = row['type'].lower()
                amt = row['amount_total']
                
                if "double" in t:
                    return amt / 4.0 # 2.0x -> 0.5x
                elif "flsa" in t and "premium" in t:
                    return amt       # Already 0.5x
                elif "overtime" in t and "true" not in t:
                    return amt / 3.0 # Bundled 1.5x -> 0.5x
                return 0.0

            df_tax['Deductible_Amount'] = df_tax.apply(calculate_deductible, axis=1)
            
            # Total OT cash paid (True Overtime 1.0x + FLSA Premium 0.5x + any bundled OT) vs Deductible 0.5x FLSA portion
            ot_cash_rows = df_tax[df_tax['type'].str.lower().str.contains('overtime|flsa|double', regex=True, na=False)]
            qualified_rows = df_tax[df_tax['Deductible_Amount'].abs() > 0.01].copy()
            
            total_deduction = qualified_rows['Deductible_Amount'].sum()
            total_gross_ot = ot_cash_rows['amount_total'].sum()

            # 4. Display
            m1, m2 = st.columns(2)
            m1.metric(
                label="Total Overtime Gross Paid",
                value=f"${total_gross_ot:,.2f}",
                help="The total cash amount you received for overtime lines (True Overtime + FLSA Premium, including retro adjustments)."
            )
            m2.metric(
                label="📉 Deductible Compensation",
                value=f"${total_deduction:,.2f}",
                delta="Enter this amount",
                delta_color="normal",
                help="This is the 'half' (0.5x FLSA premium) portion of your overtime."
            )

            with st.expander("Show Calculation Details"):
                st.dataframe(
                    qualified_rows[['pay_date', 'type', 'amount_current', 'amount_adjusted', 'Deductible_Amount']].sort_values('pay_date'),
                    width='stretch',
                    column_config={
                        "amount_current": st.column_config.NumberColumn("Current Pay", format="$%.2f"),
                        "amount_adjusted": st.column_config.NumberColumn("Retro Adjusted", format="$%.2f"),
                        "Deductible_Amount": st.column_config.NumberColumn("Deductible (0.5x)", format="$%.2f")
                    }
                )
                st.caption("Note: 'Holiday Worked' is generally excluded as it is a premium shift, not FLSA overtime > 40hrs.")
        else:
            st.warning(f"No earnings data found for {tax_year}.")

        st.divider()

        # ==========================
        # Government Shutdown History
        # ==========================
        st.subheader("🏛️ Government Shutdown History")
        hist_episodes = logic.detect_shutdown_episodes()
        if not hist_episodes:
            st.info("No government shutdowns detected in your paystub history.")
        else:
            def highlight_hist_status(val):
                s = str(val)
                if "Gov Owes" in s or "Shutdown Check" in s:
                    return 'background-color: rgba(255, 75, 75, 0.25);'
                if "Backpay" in s:
                    return 'background-color: rgba(39, 174, 96, 0.25);'
                return ''

            fmt_hist_money = lambda v: f"${v:,.2f}" if pd.notna(v) else "—"

            for ep in reversed(hist_episodes):
                ep_df = ep['ledger_df']
                pp_count = len(ep_df)
                if ep['is_active']:
                    bal_txt = f"Gov Owes ${abs(ep['balance']):,.2f}" if ep['balance'] < -1.0 else "In Progress"
                    exp_label = f"🏛️ {ep['label']} — ⚠️ Active ({bal_txt})"
                elif ep['settled_reason'] == "manual":
                    exp_label = f"🏛️ {ep['label']} — ✅ Reconciled Manually ({pp_count} Pay Periods)"
                elif not ep['has_schedule_data']:
                    exp_label = f"🏛️ {ep['label']} — 📜 Historical ({pp_count} Pay Periods)"
                else:
                    exp_label = f"🏛️ {ep['label']} — ✅ Settled (Peak Owed: ${ep['peak_owed']:,.2f})"

                with st.expander(exp_label, expanded=False):
                    if ep['has_schedule_data']:
                        s1, s2, s3 = st.columns(3)
                        s1.metric("Pay Periods Impacted", str(pp_count))
                        s2.metric("Peak Shortfall Owed", f"${ep['peak_owed']:,.2f}")
                        final_lbl = "$0.00 (Settled)" if abs(ep['balance']) <= logic.SETTLED_TOLERANCE and ep['is_settled'] else f"${ep['balance']:+,.2f}"
                        s3.metric("Final Net Balance", final_lbl)

                        st.dataframe(
                            ep_df.style.format({
                                "Expected": fmt_hist_money,
                                "Actual": fmt_hist_money,
                                "Diff": fmt_hist_money,
                                "Balance": fmt_hist_money,
                            }).map(highlight_hist_status, subset=['Status']),
                            width="stretch",
                            hide_index=True
                        )
                    else:
                        st.caption("Pre-tracker historical shutdown (no standard schedule or timesheets saved for this year). Showing official paystubs impacted.")
                        pre_df = ep_df[['Period Ending', 'Actual', 'Status']].copy()
                        st.dataframe(
                            pre_df.style.format({"Actual": fmt_hist_money}).map(highlight_hist_status, subset=['Status']),
                            width="stretch",
                            hide_index=True
                        )

                    if ep['settled_reason'] == "manual":
                        if st.button("↩️ Reopen Shutdown Reconciliation", key=f"reopen_{ep['episode_start']}"):
                            models.unmark_shutdown_reconciled(ep['episode_start'])
                            st.rerun()

# --- TAB: YTD IN DETAIL ---
with tab_ytd:
    st.header("📅 Year-to-Date & Custom Range Totals")
    
    # 1. Mode Selector
    mode = st.radio(
        "Select View Mode:", 
        ["🏢 Payroll Year (Leave & Agency Hours)", "🇺🇸 Tax Year (W-2 Math)", "📅 Custom Date Range"], 
        horizontal=True
    )

    # Explanatory Text based on selection
    if mode == "🇺🇸 Tax Year (W-2 Math)":
        st.info("💡 **Why use this?** The IRS calculates your taxes based strictly on the **Pay Date** (when the money is deposited), not the days you worked. In a normal year, this matches your Payroll Year. However, if calendar quirks cause 27 pay dates to fall within a single year, this view will show exactly what will appear on your W-2.")

    current_year = datetime.now().year

    # 2. Setup Filter Variables
    start_date = None
    end_date = None
    selected_year = current_year
    
    if mode == "📅 Custom Date Range":
        date_range = st.date_input("Select Date Range", value=(date(current_year, 1, 1), date.today()), max_value=date.today())
        if len(date_range) == 2:
            start_date, end_date = date_range
    else:
        # For Payroll and Tax year, we just need the year integer
        selected_year = st.selectbox("Select Year", [current_year - 1, current_year, current_year + 1], index=1)

    # 3. Fetch & Filter Data
    if (mode == "📅 Custom Date Range" and start_date and end_date) or (mode != "📅 Custom Date Range"):
        df_earn, df_ded = models.get_all_line_items()

        if not df_earn.empty or not df_ded.empty:
            
            # Helper to convert "HH:MM" string hours to float
            def parse_hours(val):
                if isinstance(val, str) and ":" in val:
                    parts = val.split(":")
                    return float(parts[0]) + float(parts[1]) / 60.0
                return float(val) if pd.notna(val) else 0.0

            # Helper to calculate the true Payroll Year
            def calc_payroll_year(row):
                y = row['period_ending'].year
                m = row['period_ending'].month
                pp = row['pay_period_num']
                
                if pd.isna(pp): 
                    return y
                # If it's an early PP (1-4) but happens in December, it belongs to NEXT year
                if pp < 5 and m == 12: 
                    return y + 1
                # If it's a late PP (25-27) but happens in January, it belongs to PREVIOUS year
                if pp > 20 and m == 1: 
                    return y - 1
                return y

            # --- Earnings Filter ---
            if not df_earn.empty:
                df_earn['pay_date'] = pd.to_datetime(df_earn['pay_date'])
                df_earn['period_ending'] = pd.to_datetime(df_earn['period_ending'])
                df_earn['payroll_year'] = df_earn.apply(calc_payroll_year, axis=1)
                
                if mode == "🏢 Payroll Year (Leave & Agency Hours)":
                    filt_earn = df_earn[df_earn['payroll_year'] == selected_year].copy()
                    
                    if not filt_earn.empty:
                        min_pp = filt_earn['pay_period_num'].min()
                        max_pp = filt_earn['pay_period_num'].max()
                        if pd.notna(min_pp) and pd.notna(max_pp):
                            st.caption(f"Showing data from PP{int(min_pp):02d} to PP{int(max_pp):02d} of {selected_year}.")
                        else:
                            st.caption(f"Showing data for {selected_year} (Pay Period numbers missing).")

                elif mode == "🇺🇸 Tax Year (W-2 Math)":
                    filt_earn = df_earn[df_earn['pay_date'].dt.year == selected_year].copy()
                    st.caption(f"Showing all paychecks where the official Pay Date fell in {selected_year}.")
                    
                else: # Custom
                    mask_earn = (df_earn['pay_date'].dt.date >= start_date) & (df_earn['pay_date'].dt.date <= end_date)
                    filt_earn = df_earn[mask_earn].copy()

                filt_earn['amount_total'] = filt_earn['amount_current'].fillna(0.0) + (
                    filt_earn['amount_adjusted'].fillna(0.0) if 'amount_adjusted' in filt_earn.columns else 0.0
                )
                filt_earn['hours_float'] = (
                    filt_earn['hours_current'].apply(logic.ee_hmm_to_hours) +
                    (filt_earn['hours_adjusted'].apply(logic.ee_hmm_to_hours) if 'hours_adjusted' in filt_earn.columns else 0.0)
                )
                ytd_earn = filt_earn.groupby('type').agg(Amount=('amount_total', 'sum'), Hours=('hours_float', 'sum')).reset_index()
                ytd_earn = ytd_earn.sort_values(by='Amount', ascending=False)
            else:
                ytd_earn = pd.DataFrame()

            # --- Deductions Filter ---
            if not df_ded.empty:
                df_ded['pay_date'] = pd.to_datetime(df_ded['pay_date'])
                df_ded['period_ending'] = pd.to_datetime(df_ded['period_ending'])
                df_ded['payroll_year'] = df_ded.apply(calc_payroll_year, axis=1)
                
                if mode == "🏢 Payroll Year (Leave & Agency Hours)":
                    filt_ded = df_ded[df_ded['payroll_year'] == selected_year].copy()
                elif mode == "🇺🇸 Tax Year (W-2 Math)":
                    filt_ded = df_ded[df_ded['pay_date'].dt.year == selected_year].copy()
                else: # Custom
                    mask_ded = (df_ded['pay_date'].dt.date >= start_date) & (df_ded['pay_date'].dt.date <= end_date)
                    filt_ded = df_ded[mask_ded].copy()

                filt_ded['amount_total'] = filt_ded['amount_current'].fillna(0.0) + (
                    filt_ded['amount_adjusted'].fillna(0.0) if 'amount_adjusted' in filt_ded.columns else 0.0
                )
                ytd_ded = filt_ded.groupby('type').agg(Amount=('amount_total', 'sum')).reset_index()
                ytd_ded = ytd_ded.sort_values(by='Amount', ascending=False)
            else:
                ytd_ded = pd.DataFrame()

            # 4. Display Data
            c1, c2 = st.columns(2)

            with c1:
                st.subheader("🟢 Earnings Totals")
                if not ytd_earn.empty:
                    st.dataframe(
                        ytd_earn,
                        hide_index=True,
                        width='stretch',
                        column_order=("type", "Hours", "Amount"),
                        column_config={
                            "type": "Earning Type",
                            "Hours": st.column_config.NumberColumn("Total Hours", format="%.2f"),
                            "Amount": st.column_config.NumberColumn("Total Amount", format="$%.2f")
                        }
                    )
                    st.metric("Total Gross Earnings", f"${ytd_earn['Amount'].sum():,.2f}")
                else:
                    st.info("No earnings found for this selection.")

            with c2:
                st.subheader("🔴 Deduction Totals")
                if not ytd_ded.empty:
                    st.dataframe(
                        ytd_ded,
                        hide_index=True,
                        width='stretch',
                        column_config={
                            "type": "Deduction Type",
                            "Amount": st.column_config.NumberColumn("Total Amount", format="$%.2f")
                        }
                    )
                    st.metric("Total Deductions", f"${ytd_ded['Amount'].sum():,.2f}")
                else:
                    st.info("No deductions found for this selection.")
        else:
            st.warning("No data found in the database. Please ingest paystubs first.")

# --- TAB: INGEST ---
with tab_ingest:
    st.header("📥 Data Ingestion")
    
    c1, c2 = st.columns(2)
    
    with c1:
        st.subheader("1. Download Paystubs")
        st.write("Automate login.gov to download missing paystubs.")
        
        if st.button("Download New Paystubs"):
            log_text = ""
            # st.status creates a nice animated box that we can update on the fly
            with st.status("Initializing browser...", expanded=True) as status:
                log_container = st.empty()
                
                paystubs_script = os.path.join(script_dir, "src", "paystubs.py")
                # Use Popen to run it in the background, and "-u" to force unbuffered output (real-time)
                process = subprocess.Popen(
                    [sys.executable, "-u", paystubs_script], 
                    stdout=subprocess.PIPE, 
                    stderr=subprocess.STDOUT, 
                    text=True
                )
                
                # Read the output line by line as it is generated
                for line in iter(process.stdout.readline, ''):
                    clean_line = line.strip()
                    if not clean_line:
                        continue
                        
                    # Append to our raw log view
                    log_text += clean_line + "\n"
                    log_container.text(log_text)
                    
                    # Update the Streamlit status message based on the script's output
                    if "Navigating to Employee" in clean_line:
                        status.update(label="Connecting to Employee Express...")
                    elif "Entering email" in clean_line:
                        status.update(label="Logging in... Entering username/password")
                    elif "Generating and submitting TOTP" in clean_line:
                        status.update(label="Logging in... Entering OTP (2FA)")
                    elif "Redirected to Home page" in clean_line:
                        status.update(label="Logged in! Navigating to Paystubs...")
                    elif "Finding available pay periods" in clean_line:
                        status.update(label="Scanning for missing paystubs...")
                    elif "Downloading paystub" in clean_line:
                        status.update(label=clean_line) # Shows "Downloading paystub for 2024-01-13..."
                        
                process.stdout.close()
                return_code = process.wait()
                
                if return_code == 0:
                    status.update(label="Download complete!", state="complete", expanded=False)
                    st.success("All missing paystubs downloaded successfully.")
                else:
                    status.update(label="An error occurred during download.", state="error", expanded=False)
            
            with st.expander("View Download Log", expanded=False):
                st.text(log_text if log_text.strip() else "No output generated.")

    with c2:
        st.subheader("2. Parse HTML to Database")
        st.write("Scan the downloaded files and update the tracker.")
        
        if st.button("Scan PayStubs"):
            with st.spinner("Parsing files..."):
                ingest_script = os.path.join(script_dir, "src", "ingest.py")
                result = subprocess.run([sys.executable, ingest_script], capture_output=True, text=True)
                
                if result.returncode == 0:
                    st.success("Scan processed successfully.")
                else:
                    st.error("Error processing scan.")
                
                full_log = result.stdout
                if result.stderr:
                    full_log += "\n" + result.stderr
                    
                with st.expander("View Scan Log", expanded=False):
                    st.text(full_log if full_log.strip() else "No output generated.")

# --- TAB: BID CALCULATOR ---
with tab_bid:
    st.header("⚖️ Schedule Bid Calculator")
    st.info("Compare how different weekly schedules affect your Night and Sunday differential pay. Calculations are based on a standard 14-day pay period (excluding holidays) and annualized (x26).")
    
    # 1. Initialize State (Clean naming: Option 1, Option 2, etc.)
    if 'bids' not in st.session_state:
        # Load current schedule as a baseline for Option 1
        curr_sched = models.get_user_schedule(datetime.now().year)
        days_map = {0: "Monday", 1: "Tuesday", 2: "Wednesday", 3: "Thursday", 4: "Friday", 5: "Saturday", 6: "Sunday"}
        curr_sched['Day'] = curr_sched['day_of_week'].map(days_map)
        curr_sched = curr_sched[['Day', 'start_time', 'end_time', 'day_of_week']]
        
        st.session_state['bids'] = {"Option 1": curr_sched.copy()}
        st.session_state['bid_counter'] = 2
        
    # 2. Top Controls
    c1, c2 = st.columns([1, 4])
    with c1:
        if st.button("➕ Add Bid Option"):
            new_name = f"Option {st.session_state['bid_counter']}"
            blank_sched = st.session_state['bids']["Option 1"].copy()
            blank_sched['start_time'] = None
            blank_sched['end_time'] = None
            st.session_state['bids'][new_name] = blank_sched
            st.session_state['bid_counter'] += 1
            st.rerun()
    with c2:
        if st.button("🗑️ Reset Options"):
            del st.session_state['bids']
            st.rerun()
            
    st.divider()
    
    # 3. Render Grid of Editors
    st.subheader("Define Schedules (HH:MM)")
    time_regex = r"^$|^([0-1]?[0-9]|2[0-3]):[0-5][0-9]$"
    
    bid_names = list(st.session_state['bids'].keys())
    updated_bids = {}
    
    # Display max 3 editors per row to avoid squishing columns
    cols_per_row = 3
    for i in range(0, len(bid_names), cols_per_row):
        cols = st.columns(cols_per_row)
        for j in range(cols_per_row):
            if i + j < len(bid_names):
                name = bid_names[i+j]
                with cols[j]:
                    st.markdown(f"**{name}**")
                    edited = st.data_editor(
                        st.session_state['bids'][name],
                        hide_index=True,
                        width="stretch",
                        column_config={
                            "day_of_week": None,
                            "Day": st.column_config.TextColumn(disabled=True),
                            "start_time": st.column_config.TextColumn("Start", validate=time_regex),
                            "end_time": st.column_config.TextColumn("End", validate=time_regex)
                        },
                        key=f"bid_editor_{name}"
                    )
                    updated_bids[name] = edited
                    
    # REMOVED: st.session_state['bids'] = updated_bids (Prevents typing lag/overwrite)
    
    st.divider()
    
    # 4. Calculation Engine
    if st.button("🚀 Calculate & Compare Differentials", type="primary"):
        # Fetch base rate from most recent stub
        stubs = models.get_paystubs_meta()
        if not stubs.empty:
            ref_rate, _, _ = models.get_reference_data(stubs.iloc[0]['id'])
        else:
            ref_rate = 50.00
            st.warning("No paystubs found. Using $50.00/hr as a default base rate.")
            
        # Dummy 14-day pay period with NO holidays (Aug 11, 2024 to Aug 24, 2024)
        dummy_dates = [(datetime(2024, 8, 11) + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(14)]
        
        # Setup the transposed table structure (Metrics down the first column)
        metrics = [
            "Night Hours (PP)", 
            "Night Pay (PP)",
            "Night Pay (Annual)",
            "Sunday Hours (PP)", 
            "Sunday Pay (PP)", 
            "Sunday Pay (Annual)",
            "AWS Hol Bonus (Annual)",
            "Total Diff (PP)", 
            "Total Diff (Annual)"
        ]
        table_data = {"Metric": metrics}
        
        # Iterate over updated_bids so we use the live editor data
        for name, bid_df in updated_bids.items():
            calc_sched = bid_df.copy()
            
            # Clean pandas NaNs into pure None types so logic.py doesn't crash on floats
            calc_sched['start_time'] = calc_sched['start_time'].where(pd.notna(calc_sched['start_time']), None)
            calc_sched['end_time'] = calc_sched['end_time'].where(pd.notna(calc_sched['end_time']), None)
            
            # Format for logic.py (needs index as day_of_week, and is_workday boolean)
            def check_workday(val):
                if val is None: return 0
                v = str(val).strip().lower()
                return 1 if v and v not in ["none", "nan", ""] else 0
                
            calc_sched['is_workday'] = calc_sched['start_time'].apply(check_workday)
            
            # Check if this is a 4-day compressed schedule (AWS)
            is_aws = calc_sched['is_workday'].sum() == 4
            
            calc_sched = calc_sched.set_index('day_of_week')
            
            t_night = 0.0
            t_sun = 0.0
            
            for d_str in dummy_dates:
                dt = datetime.strptime(d_str, "%Y-%m-%d")
                wd = dt.weekday()
                
                if wd in calc_sched.index:
                    row = calc_sched.loc[wd]
                    s_raw = row['start_time']
                    e_raw = row['end_time']
                    
                    # Safe parsing helper to handle None, NaN, and empty strings
                    def parse_time(val):
                        if pd.isna(val): return None
                        val_str = str(val).strip().lower()
                        if not val_str or val_str in ["none", "nan", "nat"]: return None
                        try:
                            return pd.to_datetime(val_str, format='%H:%M').time()
                        except Exception:
                            return None
                            
                    s_obj = parse_time(s_raw)
                    e_obj = parse_time(e_raw)
                    
                    # Pass through existing logic to grab exact hours
                    b = logic.calculate_daily_breakdown(d_str, s_obj, e_obj, None, 0, 0, calc_sched)
                    
                    t_night += b['Night']
                    t_sun += b['Sunday']
                    
            # Financial Math
            night_pay = t_night * (ref_rate * 0.10)
            night_annual = night_pay * 26
            
            sun_pay = t_sun * (ref_rate * 0.25)
            sun_annual = sun_pay * 26
            
            # 11 National Holidays * 2 extra hours per holiday * base rate
            aws_bonus_annual = (11 * 2 * ref_rate) if is_aws else 0.0
            
            pp_total = night_pay + sun_pay
            annual_total = (pp_total * 26) + aws_bonus_annual
            
            # Append this option's results to the table as formatted strings
            table_data[name] = [
                f"{t_night:.2f}",
                f"${night_pay:,.2f}",
                f"${night_annual:,.2f}",
                f"{t_sun:.2f}",
                f"${sun_pay:,.2f}",
                f"${sun_annual:,.2f}",
                f"${aws_bonus_annual:,.2f}",
                f"${pp_total:,.2f}",
                f"${annual_total:,.2f}"
            ]
            
        res_df = pd.DataFrame(table_data)
        
        st.subheader("Comparison Results")
        
        # Highlight "Annual" rows with a semi-transparent gray (works in both light/dark mode)
        def highlight_annual(row):
            if "(Annual)" in row['Metric']:
                return ['background-color: rgba(128, 128, 128, 0.2)'] * len(row)
            return [''] * len(row)
        
        st.dataframe(
            res_df.style.apply(highlight_annual, axis=1),
            hide_index=True,
            width="stretch"
        )
