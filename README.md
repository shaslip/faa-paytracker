# PayTracker & Audit System

A local Python-based dashboard to audit paystubs, detect payroll anomalies, and track missed payments during government shutdowns. Coded with the assistance of AI, and not currently ready for any type of real-world use.

## Features

* **Automated Data Fetching:** Securely downloads paystubs via Login.gov (handling TOTP 2FA automatically)
* **Auditing:** Flags if leave balance math isn't correct, if new deduction codes appear, or if tax rates shift unexpectedly.
* **Visual Replica:** Recreates the Employee Express paystub but highlights errors with explanatory tooltips.
* **Government Shutdowns:** Includes a "Missed payments Ledger" to project missed paychecks during a shutdown and reconcile them against the eventual "Lump Sum" payout.
* **Graphs and Statistics:** Visualizes various earnings and deductions over time.

## Prerequisites

You need Python installed. This project relies on the following libraries:

**1. For the Server & Dashboard (Desktop)**
```bash
pip install -r server/requirements-server.txt
playwright install chromium
```

**2. Environment Variables (.env)**
Create a `.env` file in the root directory to enable automated downloads:
```env
# Employee Express / Login.gov
LOGIN_GOV_EMAIL=your_email@example.com
LOGIN_GOV_PASSWORD=your_password
LOGIN_GOV_TOTP_SECRET=YOUR_AUTHENTICATOR_SECRET_KEY
```

Note: to get the LOGIN_GOV_TOTP_SECRET sign in to login.gov, find "Add authentication apps" in the left menu, then copy the long string of text below the QR code. If instead you see a page called "Your authentication methods" you already have two "Authentication apps" set-up and you'd need to delete one of them and click "Add authentication apps" again. 

**3. Install the Mobile App on your phone**
The mobile app APK is automatically built and hosted in the GitHub Releases section.
* **Recommended:** Use [Obtainium](https://github.com/ImranR98/Obtainium) to install and automatically update the app directly from this repository.
* **Manual:** Download `app-release.apk` from the latest GitHub Release and sideload it. The app will notify you when a new release is pushed to GitHub.

## Files and Descriptions

```text
PayTracker/
├── mobile/                      # Mobile App (Flet)
│   ├── mobile_app.py            # The Android/Mobile app UI and logic
│   ├── version.json             # Used by the mobile app to check for OTA updates
│   └── requirements.txt         # Dependencies strictly for building the mobile app
│
├── server/                      # Desktop Server & Dashboard
│   ├── dashboard.py             # Main Streamlit visualization app
│   ├── listener.py              # Local API server (Port 5000) for the mobile app
│   ├── debug_ingest.py          # One-off debug script for ingestion testing
│   ├── debug_login.py           # One-off debug script for login testing
│   ├── requirements-server.txt  # Dependencies for the desktop dashboard/server
│   └── src/                     # Core reusable modules
│       ├── logic.py             # Core math, payroll rules, and audit logic
│       ├── models.py            # Database queries and table setup
│       ├── views.py             # UI rendering and HTML generation for the dashboard
│       ├── style.css            # Custom styling for the Streamlit dashboard
│       ├── ingest.py            # Parses downloaded HTML paystubs to the database
│       └── paystubs.py          # Playwright script to automate downloading paystubs
│
├── data/                        # Configuration & Data
│   ├── holidays.json            # Holiday reference dates
│   └── PayStubs/                # Directory where HTML paystubs are saved
│
├── .gitignore                   # Tells git which files/folders to ignore
│
└── Auto-Generated (Not tracked in git)
    ├── .env                     # Your credentials and 2FA secrets (Keep private!)
    ├── payroll_audit.db         # Desktop database
    └── mobile_data.db           # Mobile app database
```

## How to Use

### 1. Launch the Dashboard
Start the visual interface from the root directory:

```bash
streamlit run server/dashboard.py
```
Your browser will open to `http://localhost:8501`.

### 2. Ingest the Data
Navigate to the **"Ingestion"** tab in the dashboard:
1. Click **"Download New Paystubs"** to automatically log in to Employee Express and download any missing paystubs.
2. Click **"Scan PayStubs"** to parse the newly downloaded files and update the tracker database.

*(Note: You can manually save raw HTML files in the format `YYYY-MM-DD.html` into the `data/PayStubs/` folder if you prefer).*

## The Workflow

### The "Audit & Time" Tab
* **Shutdown Reconciliation:** Appears automatically during an active government shutdown (detected via `$0.00` or partial shutdown paystubs) and closes automatically once backpay is settled (or manually marked reconciled).
* **Deep Dive Audit:** See past, current and future pay periods, enter schedules, OT, OJTI, etc. 
* **Your Calculation:** A projected paystub generated by hours you input yourself, showing what your paystub SHOULD be for any given pay period.
* **Official Paystub:** The actual paystub generated by Employee Express which you can use to compare against your projected paystub.

### The "Statistics & Graphs" Tab
* Graphs of various earnings, deductions, and effective overtime rates over time.
* Calculates deductible FLSA overtime for tax preparation.
* **Government Shutdown History:** Archived ledgers of past reconciled government shutdowns.

### The "YTD in detail" Tab
* Select a custom date range (defaults to the current year) to see cumulative totals.
* View total aggregate hours and gross amounts for specific earnings (e.g., True Overtime hours, Holiday worked) that the official paystub leaves out.
* View total aggregate amounts for all deductions over the selected timeframe.

### The "Basic Facts" Tab
* Enter your standard schedule for the year.
* Automatically calculates observed holidays based on your specific standard schedule and RDOs.

### The "Ingestion" Tab
* Trigger automated downloads from Login.gov.
* Scan and parse the HTML files into the local database.
