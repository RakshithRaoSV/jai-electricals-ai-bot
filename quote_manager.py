import os
import io
import re
import base64
import socket
import time
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from concurrent.futures import ThreadPoolExecutor, as_completed
from dotenv import load_dotenv

from google.auth.transport.requests import Request, AuthorizedSession
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.http import MediaIoBaseUpload

try:
    from num2words import num2words
except ImportError:
    print("Please run: pip install num2words")
    num2words = None

load_dotenv()

socket.setdefaulttimeout(300)
SCOPES = [
    'https://mail.google.com/',
    'https://www.googleapis.com/auth/spreadsheets',
    'https://www.googleapis.com/auth/drive'
]
SPREADSHEET_ID = os.getenv('SPREADSHEET_ID')
ARCHIVE_FOLDER_ID = os.getenv('ARCHIVE_FOLDER_ID')
STAFF_EMAIL_ADDRESS = "jaielectri@gmail.com" 

def get_oauth_credentials(force_refresh=False):
    if force_refresh and os.path.exists('token.json'): os.remove('token.json')
    creds = None
    if os.path.exists('token.json'):
        try: creds = Credentials.from_authorized_user_file('token.json', SCOPES)
        except Exception: os.remove('token.json')
    if not creds or not creds.valid or not creds.has_scopes(SCOPES):
        if creds and creds.expired and creds.refresh_token and creds.has_scopes(SCOPES):
            try: creds.refresh(Request())
            except Exception:
                os.remove('token.json')
                creds = None
        if not creds:
            flow = InstalledAppFlow.from_client_secrets_file('client_secret.json', SCOPES)
            creds = flow.run_local_server(port=0, prompt='consent')
        with open('token.json', 'w') as token_file: token_file.write(creds.to_json())
    return creds

def get_services(force_refresh=False):
    creds = get_oauth_credentials(force_refresh)
    return build('sheets', 'v4', credentials=creds), build('drive', 'v3', credentials=creds), build('gmail', 'v1', credentials=creds), AuthorizedSession(creds)

def get_or_create_company_folder(drive_service, company_name):
    safe_name = company_name.replace("'", "\\'")
    query = f"'{ARCHIVE_FOLDER_ID}' in parents and name = '{safe_name}' and mimeType = 'application/vnd.google-apps.folder' and trashed = false"
    res = drive_service.files().list(q=query, fields="files(id, name)").execute(num_retries=3)
    if res.get('files'): return res['files'][0]['id']
    folder = drive_service.files().create(body={'name': company_name, 'mimeType': 'application/vnd.google-apps.folder', 'parents': [ARCHIVE_FOLDER_ID]}, fields='id').execute(num_retries=3)
    return folder['id']

def export_sheet_to_pdf_InDrive(sheets_service, drive_service, authed_session, spreadsheet_id, gid, pdf_filename, folder_id):
    try:
        sheets_service.spreadsheets().batchUpdate(spreadsheetId=spreadsheet_id, body={'requests': [{'updateDimensionProperties': {'range': {'sheetId': gid, 'dimension': 'COLUMNS', 'startIndex': 10, 'endIndex': 26}, 'properties': {'hiddenByUser': True}, 'fields': 'hiddenByUser'}}]}).execute(num_retries=3)
        export_url = f"https://docs.google.com/spreadsheets/d/{spreadsheet_id}/export?format=pdf&gid={gid}&size=A4&portrait=true&fitw=true&gridlines=false&printtitle=false"
        resp = authed_session.get(export_url, timeout=300)
        if resp.status_code != 200: raise RuntimeError(f"Failed to export PDF: {resp.status_code} {resp.text}")
        pdf_bytes = resp.content
        safe_pdf_name = pdf_filename.replace("'", "\\'")
        q = f"'{folder_id}' in parents and name = '{safe_pdf_name}' and trashed = false"
        existing = drive_service.files().list(q=q, fields="files(id)").execute(num_retries=3).get('files', [])
        media = MediaIoBaseUpload(io.BytesIO(pdf_bytes), mimetype='application/pdf', resumable=True)
        if existing: drive_service.files().update(fileId=existing[0]['id'], media_body=media).execute(num_retries=5)
        else: drive_service.files().create(body={'name': pdf_filename, 'parents': [folder_id]}, media_body=media, fields='id').execute(num_retries=5)
        return pdf_bytes
    finally:
        sheets_service.spreadsheets().batchUpdate(spreadsheetId=spreadsheet_id, body={'requests': [{'updateDimensionProperties': {'range': {'sheetId': gid, 'dimension': 'COLUMNS', 'startIndex': 10, 'endIndex': 26}, 'properties': {'hiddenByUser': False}, 'fields': 'hiddenByUser'}}]}).execute(num_retries=3)

def send_quote_email(gmail_service, recipient_email, cc_emails, quote_no, company_name, pdf_bytes, pdf_filename, po_ref, thread_id="", message_id="", ref_id=""):
    if not recipient_email or '@' not in recipient_email: return
    msg = EmailMessage()
    
    # --- GMAIL SUBJECT & HEADER MATCHING LOGIC ---
    original_subject = ""
    thread_exists = False
    if thread_id:
        try:
            thread_data = gmail_service.users().threads().get(
                userId='me', id=thread_id, format='metadata', 
                metadataHeaders=['Subject', 'Message-ID', 'References']
            ).execute(num_retries=3)
            thread_exists = True
            for t_msg in thread_data.get('messages', []):
                for header in t_msg.get('payload', {}).get('headers', []):
                    h_name = header['name'].lower()
                    if h_name == 'subject' and not original_subject:
                        original_subject = header['value']
                    # Auto-heal if the sheet had an old non-RFC hex MID
                    elif h_name == 'message-id' and ('@' not in message_id):
                        message_id = header['value']
                    elif h_name == 'references' and not ref_id:
                        ref_id = header['value']
        except Exception as e:
            print(f"    [!] Warning: Could not fetch original thread metadata: {e}")
            
    is_manual_fwd = bool(re.match(r'^(?:fwd?|fw):', original_subject.strip(), re.IGNORECASE))
    if original_subject:
        if is_manual_fwd:
            clean_subj = re.sub(r'^(?:(?:re|fwd?):\s*)+', '', original_subject.strip(), flags=re.IGNORECASE)
            msg['Subject'] = f"Quotation {quote_no} - {clean_subj}"
            thread_exists = False  # Don't bind internal forward headers to the client's email
            message_id = ""
        else:
            if not original_subject.lower().startswith('re:'):
                original_subject = f"Re: {original_subject}"
            msg['Subject'] = original_subject
    else:
        clean_po = po_ref.strip()
        if not clean_po or clean_po.upper() == 'GENERAL':
            subject_tail = f"({company_name})"
        else:
            subject_tail = f"({company_name} - {clean_po})"
        msg['Subject'] = f"Quotation {quote_no} - Jai Electricals {subject_tail}"
        
    email_pattern = r'[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+'
    to_match = re.search(email_pattern, recipient_email)
    if not to_match: return
    clean_to = to_match.group(0).strip()

    msg['From'] = "JAI ELECTRICALS <quotes@jaigroups.online>"
    msg['To'] = clean_to
    
    # --- EXTRACT & DEDUPLICATE CCs (Immune to commas/quotes in display names) ---
    raw_ccs = [STAFF_EMAIL_ADDRESS]
    if cc_emails:
        raw_ccs.extend(re.findall(email_pattern, cc_emails))
        
    clean_ccs = []
    # Never CC the primary recipient or the bot itself
    seen_emails = {clean_to.lower(), "quotes@jaigroups.online"}
    for addr in raw_ccs:
        addr_lower = addr.strip().lower()
        if addr_lower not in seen_emails:
            seen_emails.add(addr_lower)
            clean_ccs.append(addr.strip())
            
    if clean_ccs:
        msg['Cc'] = ", ".join(clean_ccs)
    
    # Only bind headers if message_id is a valid RFC Message-ID (contains '@')
    if thread_id and message_id and '@' in message_id:
        msg['In-Reply-To'] = message_id
        if ref_id and '@' in ref_id:
            msg['References'] = f"{ref_id} {message_id}"
        else:
            msg['References'] = message_id
    
    msg['Reply-To'] = STAFF_EMAIL_ADDRESS
    po_note = f" (Ref: {po_ref.strip()})" if po_ref and po_ref.strip().upper() != 'GENERAL' else ""
    msg.set_content(
        f"Dear {company_name} Team,\n\n"
        f"Thank you for your inquiry. Please find attached our quotation {quote_no}{po_note} for your requested materials.\n\n"
        f"Please let us know if you need any clarifications or revisions.\n\n"
        f"Best Regards,\n"
        f"Jai Electricals\n"
    )
    msg.add_attachment(pdf_bytes, maintype='application', subtype='pdf', filename=pdf_filename)
    
    send_body = {'raw': base64.urlsafe_b64encode(msg.as_bytes()).decode('utf-8')}
    if thread_exists:
        send_body['threadId'] = thread_id
    gmail_service.users().messages().send(userId='me', body=send_body).execute(num_retries=3)

def get_amount_in_words(amount):
    if not num2words: return f"Rupees {amount} Only"
    return f"Rupees {num2words(amount, lang='en_IN').title()} Only"

def clean_num(v):
    if not v: return 0.0
    s = str(v).replace(',', '')
    m = re.search(r'-?\d+(?:\.\d+)?', s)
    return float(m.group()) if m else 0.0

def peek_next_quote_number(sheets_service, company_name):
    """Reads the next quote number and unified company name WITHOUT modifying Client Master."""
    import difflib
    result = sheets_service.spreadsheets().values().get(
        spreadsheetId=SPREADSHEET_ID, range='Client Master!A:B'
    ).execute(num_retries=3)
    rows = result.get('values', [])
    clean_company = company_name.strip()
    clean_lower = clean_company.lower()
    
    existing_companies = [row[0].strip() for row in rows[1:] if len(row) > 0 and row[0].strip()] if len(rows) > 1 else []
    best_match = None
    
    # 1. Exact Match
    for ext in existing_companies:
        if clean_lower == ext.lower():
            best_match = ext
            break
            
    # 2. Substring Match (Catches short vs long forms like "TTK" vs "TTK Prestige")
    if not best_match:
        for ext in existing_companies:
            ext_lower = ext.lower()
            if len(clean_lower) >= 3 and (clean_lower in ext_lower or ext_lower in clean_lower):
                best_match = ext
                break
                
    # 3. Fuzzy Match for minor typos
    if not best_match and existing_companies:
        matches = difflib.get_close_matches(clean_company, existing_companies, n=1, cutoff=0.85)
        if matches:
            best_match = matches[0]

    if best_match:
        for i, row in enumerate(rows):
            if len(row) > 0 and row[0].strip() == best_match:
                raw_num = str(row[1]).strip() if len(row) > 1 else ""
                next_quote_num = int(raw_num) if raw_num.isdigit() else 1000
                quote_meta = {'row_index': i + 1, 'company': best_match, 'next_num': next_quote_num + 1}
                return f"QTN-{next_quote_num}", best_match, quote_meta
                
    # Truly a new company — wait until quote succeeds before adding to Client Master
    quote_meta = {'row_index': None, 'company': clean_company, 'next_num': 1001}
    return "QTN-1000", clean_company, quote_meta

def commit_quote_number(sheets_service, quote_meta):
    """Writes the incremented quote number (or adds the new company) to Client Master AFTER success."""
    if quote_meta['row_index'] is not None:
        sheets_service.spreadsheets().values().update(
            spreadsheetId=SPREADSHEET_ID,
            range=f"Client Master!B{quote_meta['row_index']}",
            valueInputOption='USER_ENTERED',
            body={'values': [[quote_meta['next_num']]]}
        ).execute(num_retries=3)
    else:
        sheets_service.spreadsheets().values().append(
            spreadsheetId=SPREADSHEET_ID,
            range='Client Master!A:B',
            valueInputOption='USER_ENTERED',
            insertDataOption='INSERT_ROWS',
            body={'values': [[quote_meta['company'], quote_meta['next_num']]]}
        ).execute(num_retries=3)

def _process_single_quote(sheets_service, drive_service, gmail_service, authed_session, quote_no, data):
    print(f" -> [Worker] Generating PDF for '{data['company']}' (PO: {data['po_ref']})...")
    company, address, items, po_ref = data['company'], data['address'], data['items'], data['po_ref']
    folder_id = get_or_create_company_folder(drive_service, company)
    
    clean_po = re.sub(r'[\\/*?:"<>|]', '', po_ref).strip()
    if clean_po and clean_po.upper() != 'GENERAL':
        sheet_title = f"{quote_no} {company} - {clean_po}"
    else:
        sheet_title = f"{quote_no} {company}"

    safe_sheet_title = sheet_title.replace("'", "\\'")

    for old_f in drive_service.files().list(q=f"'{folder_id}' in parents and name = '{safe_sheet_title}' and mimeType = 'application/vnd.google-apps.spreadsheet' and trashed = false", fields="files(id)").execute(num_retries=3).get('files', []):
        drive_service.files().delete(fileId=old_f['id']).execute(num_retries=3)

    new_sheet_id = None
    email_sent = False

    try:
        new_sheet_id = drive_service.files().copy(fileId=SPREADSHEET_ID, body={'name': sheet_title, 'parents': [folder_id]}).execute(num_retries=3)['id']
        meta = sheets_service.spreadsheets().get(spreadsheetId=new_sheet_id).execute(num_retries=3)
        
        quotation_gid = 0
        current_cols = 10
        for s in meta['sheets']:
            if s['properties']['title'].lower() == 'quotation':
                quotation_gid = s['properties']['sheetId']
                current_cols = s['properties'].get('gridProperties', {}).get('columnCount', 10)
                
        if current_cols < 13:
            sheets_service.spreadsheets().batchUpdate(spreadsheetId=new_sheet_id, body={'requests': [{'appendDimension': {'sheetId': quotation_gid, 'dimension': 'COLUMNS', 'length': 13 - current_cols}}]}).execute(num_retries=3)

        sheet_data = sheets_service.spreadsheets().values().get(spreadsheetId=new_sheet_id, range='Quotation!I1:I150').execute(num_retries=3).get('values', [])
        subtotal_idx = 111 
        for i, row in enumerate(sheet_data):
            if row and len(row) > 0 and 'SUBTOTAL' in str(row[0]).upper():
                subtotal_idx = i
                break

        sheets_service.spreadsheets().values().clear(spreadsheetId=new_sheet_id, range=f'Quotation!A12:J{subtotal_idx}').execute(num_retries=3)

        item_rows, python_subtotal = [], 0.0
        for idx, item in enumerate(items, start=1):
            row_num = 11 + idx  
            bp_val = clean_num(item.get('base_price'))
            qty_val = clean_num(item.get('qty'))
            
            d_val = clean_num(item.get('discount'))
            sheet_disc = d_val / 100 if d_val > 0 else "" 
            
            net_rate_fmla = f'=IF(B{row_num}="", "", G{row_num} * (1 - IF(ISNUMBER(H{row_num}), H{row_num}, 0)))'
            amt_fmla = f'=IF(B{row_num}="", "", D{row_num} * I{row_num})'
            
            item_rows.append([idx, str(item.get('official_name', '')).upper(), str(item.get('hsn', '')).upper(), qty_val, str(item.get('uom', '')).upper(), str(item.get('brand', '')).upper(), bp_val, sheet_disc, net_rate_fmla, amt_fmla])
            python_subtotal += (qty_val * bp_val) * (1 - (d_val / 100))

        last_row = 11 + len(items)
        frt_val = clean_num(data.get('freight'))
        taxable = python_subtotal + frt_val
        gst_mode, tax_reg = str(data.get('gst', '')).upper(), str(data.get('tax_reg', '')).upper()
        is_without_gst = any(k in gst_mode for k in ('WITHOUT', 'INCLUSIVE', 'NO GST'))
        is_igst = ('IGST' in tax_reg or 'INTERSTATE' in tax_reg)

        structural_reqs = []

        # Auto-expand template rows above Subtotal if items exceed template capacity
        extra_rows = max(0, last_row - subtotal_idx)
        if extra_rows > 0:
            structural_reqs.append({
                'insertDimension': {
                    'range': {
                        'sheetId': quotation_gid,
                        'dimension': 'ROWS',
                        'startIndex': subtotal_idx,
                        'endIndex': subtotal_idx + extra_rows
                    },
                    'inheritFromBefore': True
                }
            })
            subtotal_idx += extra_rows

        gt_idx = subtotal_idx + 3 
        
        if is_without_gst or is_igst:
            structural_reqs.append({'deleteDimension': {'range': {'sheetId': quotation_gid, 'dimension': 'ROWS', 'startIndex': subtotal_idx + 2, 'endIndex': subtotal_idx + 3}}})
            gt_idx -= 1
        if 'WITHOUT' in gst_mode:
            structural_reqs.append({'deleteDimension': {'range': {'sheetId': quotation_gid, 'dimension': 'ROWS', 'startIndex': subtotal_idx + 1, 'endIndex': subtotal_idx + 2}}})
            gt_idx -= 1
        if frt_val > 0:
            structural_reqs.append({'insertDimension': {'range': {'sheetId': quotation_gid, 'dimension': 'ROWS', 'startIndex': subtotal_idx + 1, 'endIndex': subtotal_idx + 2}, 'inheritFromBefore': True}})
            gt_idx += 1
            
        structural_reqs.append({'insertDimension': {'range': {'sheetId': quotation_gid, 'dimension': 'ROWS', 'startIndex': gt_idx + 1, 'endIndex': gt_idx + 2}, 'inheritFromBefore': False}})
        if structural_reqs: sheets_service.spreadsheets().batchUpdate(spreadsheetId=new_sheet_id, body={'requests': structural_reqs}).execute(num_retries=3)

        new_subtotal_row = subtotal_idx + 1
        current_row = new_subtotal_row
        
        freight_row = None
        if frt_val > 0:
            current_row += 1
            freight_row = current_row
            
        tax1_row, tax2_row = None, None
        if 'WITHOUT' in gst_mode:
            current_row += 1
            gt_row = current_row
            est_gt = taxable
        elif is_igst:
            current_row += 1
            tax1_row = current_row
            current_row += 1
            gt_row = current_row
            est_gt = taxable * 1.18
        else:
            current_row += 1
            tax1_row = current_row
            current_row += 1
            tax2_row = current_row
            current_row += 1
            gt_row = current_row
            est_gt = taxable * 1.18
            
        words_row = gt_row + 1
        to_text = f"To:\n{str(company).upper()}\n{address}"
        if po_ref.upper() != 'GENERAL': to_text += f"\nPO Ref: {po_ref}"

        update_data = [
            {'range': 'Quotation!B4', 'values': [[quote_no]]},
            {'range': 'Quotation!J4', 'values': [[datetime.now().strftime('%d/%m/%Y')]]},
            {'range': 'Quotation!A6', 'values': [[to_text]]},
            {'range': f'Quotation!A12:J{last_row}', 'values': item_rows},
            {'range': f'Quotation!A{words_row}', 'values': [[f"Amount in Words: {get_amount_in_words(round(est_gt))}"]]},
            {'range': f'Quotation!J{new_subtotal_row}', 'values': [[f"=SUM(J12:J{new_subtotal_row - 1})"]]},
            {'range': 'Quotation!L3:L5', 'values': [["STAFF REVISION CONTROL"], ["Click Box to Generate PDF ->"], ["Status: Initial Quote Sent"]]},
            {'range': 'Quotation!M4', 'values': [["FALSE"]]}
        ]
        
        # --- ADD FREIGHT & TAXES & GRAND TOTAL TO SHEET ---
        tax_base = f"J{new_subtotal_row}"
        if freight_row:
            update_data.append({'range': f'Quotation!I{freight_row}:J{freight_row}', 'values': [["Freight", frt_val]]})
            tax_base = f"(J{new_subtotal_row}+J{freight_row})"
            
        if tax1_row and is_igst:
            update_data.append({'range': f'Quotation!I{tax1_row}:J{tax1_row}', 'values': [["IGST (18%)", f"=IFERROR({tax_base}*0.18, 0)"]]})
        elif tax1_row:
            update_data.append({'range': f'Quotation!I{tax1_row}:J{tax1_row}', 'values': [["CGST (9%)", f"=IFERROR({tax_base}*0.09, 0)"]]})
            update_data.append({'range': f'Quotation!I{tax2_row}:J{tax2_row}', 'values': [["SGST (9%)", f"=IFERROR({tax_base}*0.09, 0)"]]})

        update_data.append({'range': f'Quotation!J{gt_row}', 'values': [[f"=SUM(J{new_subtotal_row}:J{gt_row-1})"]]})
        
        formula_fill = []
        sno_fill = []
        for r_num in range(last_row + 1, new_subtotal_row):
            sno_fill.append([f'=IF(B{r_num}="", "", {r_num}-11)'])
            formula_fill.append([
                f'=IF(B{r_num}="", "", G{r_num} * (1 - IF(ISNUMBER(H{r_num}), H{r_num}, 0)))',
                f'=IF(B{r_num}="", "", D{r_num} * I{r_num})'
            ])
            
        if formula_fill:
            update_data.append({'range': f'Quotation!A{last_row + 1}:A{new_subtotal_row - 1}', 'values': sno_fill})
            update_data.append({'range': f'Quotation!I{last_row + 1}:J{new_subtotal_row - 1}', 'values': formula_fill})

        sheets_service.spreadsheets().values().batchUpdate(spreadsheetId=new_sheet_id, body={'valueInputOption': 'USER_ENTERED', 'data': update_data}).execute(num_retries=3)

        post_reqs = []
        if last_row > 13:
            post_reqs.append({
                'copyPaste': {
                    'source': {'sheetId': quotation_gid, 'startRowIndex': 12, 'endRowIndex': 13, 'startColumnIndex': 0, 'endColumnIndex': 10},
                    'destination': {'sheetId': quotation_gid, 'startRowIndex': 13, 'endRowIndex': last_row, 'startColumnIndex': 0, 'endColumnIndex': 10},
                    'pasteType': 'PASTE_FORMAT',
                    'pasteOrientation': 'NORMAL'
                }
            })
        post_reqs.extend([
            {'mergeCells': {'range': {'sheetId': quotation_gid, 'startRowIndex': words_row - 1, 'endRowIndex': words_row, 'startColumnIndex': 0, 'endColumnIndex': 10}, 'mergeType': 'MERGE_ALL'}},
            {'repeatCell': {'range': {'sheetId': quotation_gid, 'startRowIndex': new_subtotal_row - 1, 'endRowIndex': gt_row, 'startColumnIndex': 9, 'endColumnIndex': 10}, 'cell': {'userEnteredFormat': {'numberFormat': {'type': 'CURRENCY', 'pattern': '\"₹\"#,##0.00'}}}, 'fields': 'userEnteredFormat.numberFormat'}},
            {'repeatCell': {'range': {'sheetId': quotation_gid, 'startRowIndex': 11, 'endRowIndex': last_row, 'startColumnIndex': 7, 'endColumnIndex': 8}, 'cell': {'userEnteredFormat': {'numberFormat': {'type': 'PERCENT', 'pattern': '0%'}}}, 'fields': 'userEnteredFormat.numberFormat'}},
            {'setDataValidation': {'range': {'sheetId': quotation_gid, 'startRowIndex': 3, 'endRowIndex': 4, 'startColumnIndex': 12, 'endColumnIndex': 13}, 'rule': {'condition': {'type': 'BOOLEAN'}, 'showCustomUi': True, 'strict': True}}},
            {'repeatCell': {'range': {'sheetId': quotation_gid, 'startRowIndex': 5, 'endRowIndex': 9, 'startColumnIndex': 0, 'endColumnIndex': 10}, 'cell': {'userEnteredFormat': {'textFormat': {'fontSize': 12}}}, 'fields': 'userEnteredFormat.textFormat.fontSize'}},
            {'repeatCell': {'range': {'sheetId': quotation_gid, 'startRowIndex': 10, 'endRowIndex': gt_row + 15, 'startColumnIndex': 0, 'endColumnIndex': 10}, 'cell': {'userEnteredFormat': {'textFormat': {'fontSize': 12}}}, 'fields': 'userEnteredFormat.textFormat.fontSize'}},
            {'repeatCell': {'range': {'sheetId': quotation_gid, 'startRowIndex': 10, 'endRowIndex': gt_row + 5, 'startColumnIndex': 0, 'endColumnIndex': 10}, 'cell': {'userEnteredFormat': {'padding': {'top': 8, 'bottom': 8, 'left': 5, 'right': 5}}}, 'fields': 'userEnteredFormat.padding'}},
            {'repeatCell': {'range': {'sheetId': quotation_gid, 'startRowIndex': 11, 'endRowIndex': last_row, 'startColumnIndex': 1, 'endColumnIndex': 2}, 'cell': {'userEnteredFormat': {'wrapStrategy': 'WRAP'}}, 'fields': 'userEnteredFormat.wrapStrategy'}},
            {'autoResizeDimensions': {'dimensions': {'sheetId': quotation_gid, 'dimension': 'ROWS', 'startIndex': 11, 'endIndex': last_row}}}
        ])
        if last_row < new_subtotal_row - 1:
            post_reqs.append(
                {'updateDimensionProperties': {'range': {'sheetId': quotation_gid, 'dimension': 'ROWS', 'startIndex': last_row, 'endIndex': new_subtotal_row - 1}, 'properties': {'hiddenByUser': True}, 'fields': 'hiddenByUser'}}
            )
        sheets_service.spreadsheets().batchUpdate(spreadsheetId=new_sheet_id, body={'requests': post_reqs}).execute(num_retries=3)

        pdf_filename = f"{sheet_title}.pdf"
        pdf_bytes = export_sheet_to_pdf_InDrive(sheets_service, drive_service, authed_session, new_sheet_id, quotation_gid, pdf_filename, folder_id)
        
        send_quote_email(gmail_service, data['email'], data.get('cc_emails', ''), quote_no, company, pdf_bytes, pdf_filename, po_ref, data.get('thread_id', ''), data.get('message_id', ''), data.get('ref_id', ''))
        email_sent = True
        
        print(f" -> [Worker] Successfully finalized {quote_no} for {company}.")
        return quote_no, data

    except Exception:
        if new_sheet_id and not email_sent:
            try:
                drive_service.files().delete(fileId=new_sheet_id).execute(num_retries=3)
                print(f" -> [Rollback] Deleted incomplete Google Sheet '{sheet_title}' from Drive.")
            except Exception as del_err:
                print(f" -> [Rollback Warning] Could not delete partial Sheet: {del_err}")
        raise

def process_quotes(sheets_service, drive_service, gmail_service, authed_session, tab_name):
    meta = sheets_service.spreadsheets().get(spreadsheetId=SPREADSHEET_ID).execute(num_retries=3)
    sheet_gid = next(s['properties']['sheetId'] for s in meta['sheets'] if s['properties']['title'] == tab_name)
    
    result = sheets_service.spreadsheets().values().get(spreadsheetId=SPREADSHEET_ID, range=f'{tab_name}!A:R').execute(num_retries=3)
    rows = result.get('values', [])
    if len(rows) <= 1: return

    approved_batches = {}
    rejected_blocks = []
    
    current_block_key = None
    current_rejected_block = None

    for i, row in enumerate(rows[1:], start=2): 
        row += [''] * (18 - len(row))
        col_a, address, po_ref, source_link, status, client_req, official_name, brand, hsn, qty, uom, unit_price, discount, total, freight, gst_mode, tax_region, action = row[:18]
        
        if col_a.strip():
            # BACKWARD COMPATIBILITY: If staff accidentally pastes multi-line text into Col A
            parts = col_a.strip().split('\n')
            current_company = parts[0].strip() # Always take the first line as the Company Name
            
            current_email = ""
            client_cc_str = ""
            clean_address_lines = []
            
            # 1. Look for emails in Col A (Old format)
            if len(parts) > 1:
                for p in parts[1:]:
                    p_clean = p.strip()
                    if p_clean.upper().startswith('CC:'):
                        client_cc_str = p_clean[3:].strip()
                    elif '@' in p_clean and not current_email:
                        current_email = p_clean

            # 2. Look for emails in Col B (New format - takes precedence!)
            for line in address.split('\n'):
                line_clean = line.strip()
                if line_clean.upper().startswith("EMAIL:"):
                    current_email = line_clean[6:].strip()
                elif line_clean.upper().startswith("CC:"):
                    client_cc_str = line_clean[3:].strip()
                elif line_clean.upper().startswith(("COMPANY NAME:", "AI EXTRACTED COMPANY:", "COMPANY:")):
                    pass  # Skip printing this on the actual PDF quote
                elif line_clean:
                    clean_address_lines.append(line_clean)
                    
            clean_address = "\n".join(clean_address_lines)
            
            current_po = po_ref.strip() if po_ref.strip() else 'General'
            current_action = action.strip().upper()
            
            current_thread, current_msg, current_ref = "", "", ""
            if "TID:" in source_link:
                s_parts = source_link.split(" | ")
                for p in s_parts:
                    if p.startswith("TID:"): current_thread = p.replace("TID:", "").strip()
                    elif p.startswith("MID:"): current_msg = p.replace("MID:", "").strip()
                    elif p.startswith("REF:"): current_ref = p.replace("REF:", "").strip()
            
            if current_action == 'APPROVE' and current_company:
                current_block_key = f"{current_company}_{current_po}_{i}"
                current_rejected_block = None
                approved_batches[current_block_key] = {
                    'company': current_company, 'email': current_email, 'cc_emails': client_cc_str, 'address': clean_address, 
                    'po_ref': current_po, 'freight': freight, 'gst': gst_mode, 'tax_reg': tax_region, 
                    'action_row': i, 'items': [], 'row_indices': [i],
                    'thread_id': current_thread, 'message_id': current_msg, 'ref_id': current_ref
                }
                
                if client_req.strip() or official_name.strip():
                    approved_batches[current_block_key]['items'].append({
                        'official_name': official_name.strip(), 'qty': qty, 'uom': uom, 'discount': discount, 
                        'brand': brand.strip(), 'hsn': hsn.strip(), 'base_price': unit_price.strip()
                    })
                    
            elif current_action == 'REJECT' and current_company:
                current_block_key = None
                current_rejected_block = {
                    'company': current_company, 'email': current_email, 'po_ref': current_po, 
                    'action_row': i, 'row_indices': [i]
                }
                rejected_blocks.append(current_rejected_block)
            else:
                current_block_key = None 
                current_rejected_block = None
                
        # --- NEW SAFEGUARD: STOP ITEM STEALING ---
        # If Col A is blank, but Col B (Address) or Col D (Source Link) has data, 
        # this is the header of a NEW unassigned quote. We MUST sever the previous block key.
        elif address.strip() or source_link.strip() or status.strip() == 'NEW RFQ':
            current_block_key = None
            current_rejected_block = None
        # -----------------------------------------
            
        elif current_block_key and (client_req.strip() or official_name.strip()):
            approved_batches[current_block_key]['items'].append({
                'official_name': official_name.strip(), 'qty': qty, 'uom': uom, 'discount': discount, 
                'brand': brand.strip(), 'hsn': hsn.strip(), 'base_price': unit_price.strip()
            })
            approved_batches[current_block_key]['row_indices'].append(i)
            
        elif current_rejected_block and (client_req.strip() or official_name.strip()):
            current_rejected_block['row_indices'].append(i)

    if not approved_batches and not rejected_blocks: 
        return

    lock_requests = []
    for data in approved_batches.values(): lock_requests.append({'range': f"{tab_name}!R{data['action_row']}", 'values': [['⌛ PROCESSING...']]})
    for r_data in rejected_blocks: lock_requests.append({'range': f"{tab_name}!R{r_data['action_row']}", 'values': [['🗑️ REJECTING...']]})
    if lock_requests:
        sheets_service.spreadsheets().values().batchUpdate(spreadsheetId=SPREADSHEET_ID, body={'valueInputOption': 'USER_ENTERED', 'data': lock_requests}).execute(num_retries=3)
    
    print(f"\n[Module] Found {len(approved_batches)} approved and {len(rejected_blocks)} rejected quotes in {tab_name}.")
    
    history_records = []
    blocks_to_delete = []
    
    if approved_batches:
        for index, (key, data) in enumerate(approved_batches.items()):
            try:
                quote_no, unified_company, quote_meta = peek_next_quote_number(sheets_service, data['company'])
                data['company'] = unified_company
                completed_quote_no, completed_data = _process_single_quote(
                    sheets_service, drive_service, gmail_service, authed_session, quote_no, data
                )
            except Exception as e:
                print(f" -> [Error] Quote failed for '{data['company']}': {e}")
                try:
                    sheets_service.spreadsheets().values().update(
                        spreadsheetId=SPREADSHEET_ID,
                        range=f"{tab_name}!R{data['action_row']}",
                        valueInputOption='USER_ENTERED',
                        body={'values': [['❌ FAILED']]}
                    ).execute(num_retries=3)
                    print(f" -> [Rollback] Reset Row {data['action_row']} to '❌ FAILED' (quote number NOT incremented).")
                except Exception as rb_err:
                    print(f" -> [Rollback Warning] Could not reset status cell: {rb_err}")
                continue

            try:
                commit_quote_number(sheets_service, quote_meta)
            except Exception as num_err:
                print(f" -> [Warning] Quote sent, but failed to increment Client Master: {num_err}")

            history_records.append([
                datetime.now().strftime('%d/%m/%Y %H:%M'),
                completed_quote_no,
                completed_data['company'],
                completed_data['email'],
                completed_data['po_ref']
            ])
            blocks_to_delete.append((completed_data['row_indices'][0], completed_data['row_indices'][-1]))
            time.sleep(1)

    for r_block in rejected_blocks:
        history_records.append([datetime.now().strftime('%d/%m/%Y %H:%M'), "[REJECTED]", r_block['company'], r_block['email'], r_block['po_ref']])
        blocks_to_delete.append((r_block['row_indices'][0], r_block['row_indices'][-1]))

    if history_records:
        sheets_service.spreadsheets().values().append(
            spreadsheetId=SPREADSHEET_ID, range='History!A:E', valueInputOption='USER_ENTERED', 
            insertDataOption='INSERT_ROWS', body={'values': history_records}
        ).execute(num_retries=3)

    if blocks_to_delete:
        blocks_to_delete.sort(key=lambda x: x[0], reverse=True)
        delete_requests = []
        for start_r, end_r in blocks_to_delete:
            delete_requests.append({'deleteDimension': {'range': {'sheetId': sheet_gid, 'dimension': 'ROWS', 'startIndex': start_r - 1, 'endIndex': end_r}}})
        sheets_service.spreadsheets().batchUpdate(spreadsheetId=SPREADSHEET_ID, body={'requests': delete_requests}).execute(num_retries=3)
        print(f"[Module] Cleaned up '{tab_name}' tab by removing {len(blocks_to_delete)} blocks.")

def process_revisions(sheets_service, drive_service, authed_session):
    time_limit = (datetime.now(timezone.utc) - timedelta(days=2)).strftime('%Y-%m-%dT%H:%M:%SZ')
    query = f"name contains 'QTN-' and mimeType = 'application/vnd.google-apps.spreadsheet' and trashed = false and modifiedTime > '{time_limit}'"
    
    files = drive_service.files().list(q=query, pageSize=5, orderBy="modifiedTime desc", fields="files(id, name, parents)").execute(num_retries=3).get('files', [])

    for f in files:
        sheet_id, sheet_name, folder_id = f['id'], f['name'], f.get('parents', [ARCHIVE_FOLDER_ID])[0]
        try:
            time.sleep(2)
            val = sheets_service.spreadsheets().values().get(spreadsheetId=sheet_id, range='Quotation!M4').execute(num_retries=3).get('values', [['']])[0][0]
            if str(val).strip().upper() not in ('REVISE', 'TRUE', 'YES', '1'): continue
        except Exception: continue
            
        print(f"\n[Revision] Processing '{sheet_name}'...")
        sheet_data = sheets_service.spreadsheets().values().get(spreadsheetId=sheet_id, range='Quotation!A12:J500').execute(num_retries=3).get('values', [])
        gt_val, words_row, last_item_idx, subtotal_idx = -1, -1, -1, -1
        
        for idx, r in enumerate(sheet_data):
            r += [''] * (10 - len(r))
            if r[1].strip(): last_item_idx = idx
                
            row_text = " ".join([str(cell).upper() for cell in r]).replace(" ", "")
            if "SUBTOTAL" in row_text: subtotal_idx = idx
            if "GRAND TOTAL" in str(r[8]).upper():
                try: gt_val = round(float(str(r[9]).replace('₹', '').replace(',', '').strip()))
                except: pass
            if "AMOUNT IN WORDS:" in str(r[0]).upper(): words_row = 12 + idx
        
        if gt_val > 0 and words_row > 0:
            sheets_service.spreadsheets().values().batchUpdate(spreadsheetId=sheet_id, body={'valueInputOption': 'USER_ENTERED', 'data': [{'range': f'Quotation!A{words_row}', 'values': [[f"Amount in Words: {get_amount_in_words(gt_val)}"]]}]}).execute(num_retries=3)

        meta = sheets_service.spreadsheets().get(spreadsheetId=sheet_id).execute(num_retries=3)
        quotation_gid = meta['sheets'][0]['properties']['sheetId']
        
        if last_item_idx != -1 and subtotal_idx != -1 and subtotal_idx > (last_item_idx + 1):
            hide_req = {'updateDimensionProperties': {'range': {'sheetId': quotation_gid, 'dimension': 'ROWS', 'startIndex': 12 + last_item_idx, 'endIndex': 11 + subtotal_idx}, 'properties': {'hiddenByUser': True}, 'fields': 'hiddenByUser'}}
            sheets_service.spreadsheets().batchUpdate(spreadsheetId=sheet_id, body={'requests': [hide_req]}).execute(num_retries=3)

        quote_no = sheet_name.split()[0] if ' ' in sheet_name else "QTN-XXXX"
        company_part = sheet_name.replace(quote_no, '').split(' - ')[0].strip() or "Client"
        revised_pdf_name = f"{quote_no} Revised {company_part}.pdf"
        
        export_sheet_to_pdf_InDrive(sheets_service, drive_service, authed_session, sheet_id, quotation_gid, revised_pdf_name, folder_id)

        now_str = datetime.now().strftime('%d/%m %H:%M')
        sheets_service.spreadsheets().values().batchUpdate(spreadsheetId=sheet_id, body={'valueInputOption': 'USER_ENTERED', 'data': [{'range': 'Quotation!M4', 'values': [['FALSE']]}, {'range': 'Quotation!L5', 'values': [[f'✅ {revised_pdf_name} ready ({now_str})']]}]}).execute(num_retries=3)
        
if __name__ == '__main__':
    print("=== Jai Electricals Quote Manager (Optimized) ===")
    try:
        sheets_svc, drive_svc, gmail_svc, session = get_services()
        try: drive_svc.files().list(pageSize=1).execute(num_retries=3)
        except Exception as e:
            if "403" in str(e) or "401" in str(e) or "insufficientPermissions" in str(e):
                print("\n[Auto-Heal] Detected insufficient permissions! Resetting auth...")
                sheets_svc, drive_svc, gmail_svc, session = get_services(force_refresh=True)
            else: raise e
        
        process_quotes(sheets_svc, drive_svc, gmail_svc, session, tab_name='Inbox')
        process_quotes(sheets_svc, drive_svc, gmail_svc, session, tab_name='Manual Entry')
        process_revisions(sheets_svc, drive_svc, session)
        
        print("\n=== Quote Manager Complete ===")
        
    except Exception as e:
        if "429" in str(e) or "Quota" in str(e):
            print("\n[API Limit] Google's 60-requests-per-minute limit was hit. The bot is safely pausing.")
        else: raise e