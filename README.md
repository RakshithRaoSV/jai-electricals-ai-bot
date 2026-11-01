# Jai Electricals - AI Quoting Engine & ERP

An enterprise-grade, automated Request For Quotation (RFQ) system built for electrical supply distributors. This system monitors incoming client emails, utilizes Google's Gemini 3.5 Flash Lite multimodal AI to extract and standardize messy electrical material requests, pushes the data to a Google Sheets dashboard for human approval, and automatically dispatches formatted PDF quotations.

---

## 🏗️ System Architecture

1. **`main.py` (The AI Ingestion Engine)**: Scans a designated Gmail inbox for unread RFQs. Downloads attachments (PDFs/Images) and uses Gemini AI to extract company names, item descriptions, and quantities. Standardizes the data (e.g., "1.5 poly blk" -> "1.5 Sqmm FR PVC Insulated Copper Wire - Black") and writes it to the Google Sheet.
2. **`quote_manager.py` (The Execution Engine)**: Scans the Google Sheet for quotes marked `APPROVE` or `REJECT`. Applies flat discounts, generates sequential quote numbers, builds a customized PDF invoice, uploads it to Google Drive, emails it to the client, and archives the transaction in a History tab.
3. **`master_loop.py` (The Orchestrator)**: A self-healing automation loop. Runs continuously during business hours, triggering ingestion and execution every 2 minutes while handling network crashes and API rate limits.

---

## ⚙️ Phase 1: Google Cloud Platform (GCP) Setup

To allow the Python scripts to read your Gmail and edit your Google Sheets, you must create a dedicated Google Cloud Project.

### 1. Create the Project
1. Go to the [Google Cloud Console](https://console.cloud.google.com/).
2. Log in with your business Gmail account.
3. In the top-left dropdown, click **New Project**. Name it `AI Quoting Engine` and click **Create**.
4. Make sure the new project is selected in the top-left dropdown.

### 2. Enable Required APIs
1. In the left sidebar, go to **APIs & Services** > **Library**.
2. Search for and click on **Gmail API**. Click **Enable**.
3. Go back to the Library, search for **Google Sheets API**. Click **Enable**.
4. Go back to the Library, search for **Google Drive API**. Click **Enable**.

### 3. Configure the OAuth Consent Screen
1. Go to **APIs & Services** > **OAuth consent screen**.
2. Select **External** and click **Create**.
3. **App Information**: Name it `Quote Bot`. Select your email for the support email.
4. **Developer Contact Information**: Enter your email again at the very bottom. Click **Save and Continue**.
5. **Scopes**: Skip this page. Click **Save and Continue**.
6. **Test Users**: Skip this page. Click **Save and Continue**.
7. **CRITICAL STEP**: On the summary screen, go back to the main OAuth consent screen menu. Click the **PUBLISH APP** button under "Publishing status". *(If you do not do this, your system will break every 7 days because Google auto-expires testing tokens).*

### 4. Generate the Credentials File
1. Go to **APIs & Services** > **Credentials**.
2. Click **+ CREATE CREDENTIALS** at the top and select **OAuth client ID**.
3. Under **Application type**, select **Desktop app**. Name it `Quote Bot Desktop`.
4. Click **Create**.
5. A popup will appear with your Client ID and Client Secret. Click the **DOWNLOAD JSON** button.
6. Rename this downloaded file to exactly `client_secret.json`. 
7. Move `client_secret.json` into your local project folder (the same folder as `main.py`).

---

## 📊 Phase 2: Google Workspace Architecture

### 1. The Google Drive Folder
1. Open Google Drive and create a new folder (e.g., `Client Quotations Archive`).
2. Open the folder. Look at the URL in your browser: `https://drive.google.com/drive/folders/1A2B3C4D5E...`
3. Copy that long string of characters (`1A2B3C4D5E...`). This is your `ARCHIVE_FOLDER_ID`.

### 2. The Google Sheet Setup
1. Create a new Google Sheet. 
2. Copy the ID from the URL: `https://docs.google.com/spreadsheets/d/1X2Y3Z.../edit`. This is your `SPREADSHEET_ID`.
3. Create the following exact tabs:
   * **`Bulk Import`** & **`Manual Entry`**: Create 18 columns (A through R): *Contact Info, Address, PO Ref, Source Link, Status, Client Request, Official Name, Brand, HSN, Qty, UOM, Unit Price, Discount (Flat ₹), Total, Freight, GST Mode, Tax Region, Action*. 
   * **`Client Master`**: Column A: `Company Name`, Column B: `Next Quote Number` (e.g., 1001).
   * **`History`**: Columns A-E: *Date/Time, Quote No, Company Name, Email, PO Ref*.
   * **`Quotation`**: Visually design this tab as your official PDF invoice. Line items must start on Row 12.

---

## 💻 Phase 3: Local Installation & Environment Setup

These steps must be run on the Windows machine that will host the automation.

### 1. Download the Code
If using Git:
```bash
git clone <your-github-repo-url>
cd <your-repo-folder-name>

```

### 2. Create a Virtual Environment

This isolates the project so it doesn't interfere with other Python software on the computer.
Open Windows PowerShell or Command Prompt in the project folder and run:

```bash
python -m venv venv

```

Activate the environment:

```bash
# On Windows Command Prompt / PowerShell:
venv\Scripts\activate

```

*(You will know it worked if you see `(venv)` at the beginning of your terminal line).*

### 3. Install Required Libraries

```bash
pip install -r requirements.txt

```

---

## 🔐 Phase 4: Configuration & Environment Variables

**SECURITY WARNING**: Never upload your `.env` or `client_secret.json` files to GitHub or share them publicly.

1. Create a new file in your project folder named exactly `.env` (with the dot).
2. Get a free Gemini API key from [Google AI Studio](https://aistudio.google.com/app/apikey).
3. Open the `.env` file in a text editor and paste the following, replacing the placeholders with your actual IDs:

```text
GEMINI_API_KEY=your_gemini_api_key_here
SPREADSHEET_ID=your_google_sheet_id_here
ARCHIVE_FOLDER_ID=your_google_drive_folder_id_here

```

---

## 🚀 Phase 5: First Run & Authentication

Before the orchestrator can run autonomously, you must manually grant it permission to access your Gmail and Drive for the first time.

1. Ensure your virtual environment is active `(venv)`.
2. Run the main loop:
```bash
python master_loop.py

```


3. A web browser will automatically pop up. Google will warn you that "Google hasn't verified this app."
4. Click **Advanced**, then click **Go to Quote Bot (unsafe)**.
5. Check all the boxes allowing access to Gmail, Google Drive, and Google Sheets, then click **Continue**.
6. You can now close the browser.
7. Look in your project folder—a new file named `token.json` has been automatically created. The bot is now fully authorized and running.

---

## 🛠️ Phase 6: Routine Operations & Maintenance

* **To Start the System Daily**: Open Command Prompt, navigate to the folder, type `venv\Scripts\activate`, and then type `python master_loop.py`. Keep the terminal window open.
* **To Stop the System**: Press `Ctrl + C` in the terminal window.
* **Preventing Sleep**: Ensure the Windows machine hosting the bot is configured so that "Sleep" and "Turn off hard disk" are set to "Never" in the Windows Power & Sleep settings.
* **Resetting Authentication**: If you ever change the Gmail account or need to revoke access, simply delete `token.json` and run the script again to trigger a new browser login.

```

```