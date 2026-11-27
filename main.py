import os
import base64
import json
import re
import time
import zipfile
from dotenv import load_dotenv

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build

# GenAI SDK
from google import genai
from google.genai import types

load_dotenv()

# --- CONFIGURATION ---
SCOPES = [
    'https://mail.google.com/',
    'https://www.googleapis.com/auth/spreadsheets',
    'https://www.googleapis.com/auth/drive'
]
SPREADSHEET_ID = os.getenv('SPREADSHEET_ID')
API_KEY = os.getenv('GEMINI_API_KEY') 

client = genai.Client(api_key=API_KEY)

def normalize_company_name(name):
    """Strips punctuation and legal suffixes to create a standardized grouping name."""
    if not name or name.upper() == "CLIENT":
        return ""
    clean_name = re.sub(r'[^\w\s]', ' ', name)
    clean_name = re.sub(r'(?i)\b(pvt|ltd|private|limited|llc|llp|inc|corp|corporation)\b', '', clean_name)
    clean_name = ' '.join(clean_name.split()).title()
    return clean_name

def get_oauth_credentials():
    creds = None
    if os.path.exists('token.json'):
        try:
            creds = Credentials.from_authorized_user_file('token.json', SCOPES)
        except Exception:
            os.remove('token.json')
    if not creds or not creds.valid or not creds.has_scopes(SCOPES):
        if creds and creds.expired and creds.refresh_token and creds.has_scopes(SCOPES):
            try:
                creds.refresh(Request())
            except Exception:
                os.remove('token.json')
                creds = None
        if not creds:
            flow = InstalledAppFlow.from_client_secrets_file('client_secret.json', SCOPES)
            creds = flow.run_local_server(port=0, prompt='consent')
        with open('token.json', 'w') as token_file:
            token_file.write(creds.to_json())
    return creds

def get_services():
    creds = get_oauth_credentials()
    gmail_service = build('gmail', 'v1', credentials=creds)
    sheets_service = build('sheets', 'v4', credentials=creds)
    return gmail_service, sheets_service

def download_attachments(gmail_service, msg_id, payload, save_dir="temp_attachments"):
    if not os.path.exists(save_dir):
        os.makedirs(save_dir)
        
    attachments = []
    
    def extract_parts(parts):
        for part in parts:
            filename = part.get('filename')
            mimeType = part.get('mimeType', '').lower()
            
            if filename:
                # Skip our own sent quotation PDFs if bounced back in a reply/forward
                if filename.lower().startswith('qtn-') and filename.lower().endswith('.pdf'):
                    print(f"    -> Skipping own quotation PDF: {filename}")
                    continue

                # Ignore tiny inline signature icons (< 3KB images with Content-ID)
                headers = {h['name'].lower(): h['value'] for h in part.get('headers', [])}
                size = part.get('body', {}).get('size', 0)
                if 'content-id' in headers and 'image' in mimeType and 0 < size < 3072:
                    continue

                # Force a valid extension only if missing
                if '.' not in filename:
                    if 'jpeg' in mimeType or 'jpg' in mimeType:
                        filename += '.jpg'
                    elif 'png' in mimeType:
                        filename += '.png'
                    elif 'spreadsheetml' in mimeType or 'xlsx' in mimeType:
                        filename += '.xlsx'
                    elif 'ms-excel' in mimeType or 'excel' in mimeType:
                        filename += '.xls'
                    elif 'wordprocessingml' in mimeType or 'docx' in mimeType:
                        filename += '.docx'
                    elif 'msword' in mimeType:
                        filename += '.doc'
                    elif 'csv' in mimeType:
                        filename += '.csv'
                    elif 'zip' in mimeType:
                        filename += '.zip'
                    elif 'pdf' in mimeType:
                        filename += '.pdf'
                        
                if 'body' in part and ('attachmentId' in part['body'] or 'data' in part['body']):
                    print(f"    -> Downloading attachment: {filename} ({mimeType})")
                    if 'attachmentId' in part['body']:
                        att_id = part['body']['attachmentId']
                        att = gmail_service.users().messages().attachments().get(
                            userId='me', messageId=msg_id, id=att_id).execute(num_retries=3)
                        data = att['data']
                    else:
                        data = part['body']['data']
                        
                    file_data = base64.urlsafe_b64decode(data.encode('UTF-8'))
                    safe_fname = re.sub(r'[\\/*?:"<>|]', '_', filename)
                    filepath = os.path.join(save_dir, f"{msg_id[:6]}_{safe_fname}")
                    with open(filepath, 'wb') as f:
                        f.write(file_data)
                        
                    # If the client sent a .zip archive, unpack all files inside it automatically
                    if filepath.lower().endswith('.zip') and zipfile.is_zipfile(filepath):
                        try:
                            with zipfile.ZipFile(filepath, 'r') as zf:
                                for member in zf.namelist():
                                    if not member.endswith('/') and not os.path.basename(member).startswith('.'):
                                        clean_member = re.sub(r'[\\/*?:"<>|]', '_', os.path.basename(member))
                                        extracted_name = f"{msg_id[:6]}_zip_{clean_member}"
                                        extracted_path = os.path.join(save_dir, extracted_name)
                                        with open(extracted_path, 'wb') as ef:
                                            ef.write(zf.read(member))
                                        attachments.append(extracted_path)
                            os.remove(filepath)
                        except Exception as e:
                            print(f"    [!] Zip extraction error on {filename}: {e}")
                    else:
                        attachments.append(filepath)
                        
            if 'parts' in part:
                extract_parts(part['parts'])

    if 'parts' in payload:
        extract_parts(payload['parts'])
    else:
        extract_parts([payload])
        
    return attachments

def parse_local_document(filepath):
    """Extracts clean tabular/text content from Excel (.xlsx/.xlsm/.xls/.xlsb), Word (.docx), CSV, and text files."""
    ext = os.path.splitext(filepath)[1].lower()
    fname = os.path.basename(filepath)
    
    # 1. Modern Excel (.xlsx, .xlsm) - Streamed in read_only mode to handle massive 8MB+ files effortlessly
    if ext in ('.xlsx', '.xlsm'):
        try:
            import openpyxl
            wb = openpyxl.load_workbook(filepath, data_only=True, read_only=True)
            extracted_sheets = []
            for sheet_name in wb.sheetnames:
                ws = wb[sheet_name]
                rows_text = []
                for row in ws.iter_rows(values_only=True):
                    if any(cell is not None and str(cell).strip() != '' for cell in row):
                        # Trim trailing empty cells on wide sheets
                        vals = [str(cell).strip().replace('\n', ' ') if cell is not None else "" for cell in row]
                        while vals and vals[-1] == "":
                            vals.pop()
                        if any(vals):
                            rows_text.append(" | ".join(vals))
                if rows_text:
                    extracted_sheets.append(f"--- Sheet: {sheet_name} ---\n" + "\n".join(rows_text))
            wb.close()
            return f"\n[EXCEL ATTACHMENT: {fname}]\n" + "\n\n".join(extracted_sheets)
        except Exception as e:
            print(f"    [!] openpyxl error on {fname}, trying pandas fallback: {e}")
            try:
                import pandas as pd
                sheets = pd.read_excel(filepath, sheet_name=None)
                extracted_sheets = []
                for s_name, df in sheets.items():
                    df = df.dropna(how='all').dropna(axis=1, how='all')
                    if not df.empty:
                        extracted_sheets.append(f"--- Sheet: {s_name} ---\n" + df.to_csv(index=False, sep='|'))
                return f"\n[EXCEL ATTACHMENT: {fname}]\n" + "\n\n".join(extracted_sheets)
            except Exception as e2:
                print(f"    [!] Fallback Excel parse error on {fname}: {e2}")
                return ""

    # 2. Legacy/Binary/OpenDocument Spreadsheets (.xls, .xlsb, .ods)
    elif ext in ('.xls', '.xlsb', '.ods'):
        try:
            import pandas as pd
            sheets = pd.read_excel(filepath, sheet_name=None)
            extracted_sheets = []
            for s_name, df in sheets.items():
                df = df.dropna(how='all').dropna(axis=1, how='all')
                if not df.empty:
                    extracted_sheets.append(f"--- Sheet: {s_name} ---\n" + df.to_csv(index=False, sep='|'))
            return f"\n[SPREADSHEET ATTACHMENT: {fname}]\n" + "\n\n".join(extracted_sheets)
        except Exception as e:
            print(f"    [!] Spreadsheet parse error on {fname}: {e}")
            return ""

    # 3. Word Documents (.docx)
    elif ext == '.docx':
        try:
            import docx
            doc = docx.Document(filepath)
            parts = [p.text.strip() for p in doc.paragraphs if p.text.strip()]
            for table in doc.tables:
                for row in table.rows:
                    row_vals = [c.text.strip().replace('\n', ' ') for c in row.cells]
                    if any(row_vals):
                        parts.append(" | ".join(row_vals))
            return f"\n[WORD ATTACHMENT: {fname}]\n" + "\n".join(parts)
        except Exception as e:
            print(f"    [!] Word parse error on {fname}: {e}")
            return ""

    # 4. CSV, TSV, TXT, HTML, XML, JSON, RTF
    elif ext in ('.csv', '.txt', '.tsv', '.html', '.htm', '.xml', '.json', '.rtf'):
        try:
            with open(filepath, 'r', encoding='utf-8', errors='ignore') as f:
                return f"\n[TEXT/CSV ATTACHMENT: {fname}]\n" + f.read()
        except Exception as e:
            print(f"    [!] Text parse error on {fname}: {e}")
            return ""

    # Return None for PDFs, Images (.jpg, .png, .webp, .heic, .tiff), etc. so they go to Gemini File API
    return None

def extract_items_with_ai(email_text, local_attachment_paths, is_recovery=False):
    gemini_files = []
    parsed_doc_texts = []
    
    for path in local_attachment_paths:
        # 1. Parse Excel / Word / CSV / Text locally into clean tabular text
        doc_text = parse_local_document(path)
        if doc_text is not None:
            if doc_text.strip():
                print(f"    -> Extracted structured text from {os.path.basename(path)}")
                parsed_doc_texts.append(doc_text)
            continue

        # 2. Upload PDFs, Images, and other media to Gemini File API
        try:
            print(f"    -> Uploading {os.path.basename(path)} to AI Engine...")
            uploaded_file = client.files.upload(file=path)
            gemini_files.append(uploaded_file)
        except Exception as e:
            print(f"    [!] Skipping unreadable attachment {os.path.basename(path)} to prevent crash: {e}")
            continue 

    # Build text chunks (30 rows per chunk for large spreadsheets so JSON never truncates)
    text_chunks = []
    if parsed_doc_texts:
        all_doc_lines = [line for line in "\n".join(parsed_doc_texts).splitlines() if line.strip()]
        chunk_size = 30
        if len(all_doc_lines) > chunk_size:
            header_only = "\n".join(email_text.splitlines()[:5])
            for i in range(0, len(all_doc_lines), chunk_size):
                chunk_text = "\n".join(all_doc_lines[i:i + chunk_size])
                part_no = (i // chunk_size) + 1
                if part_no == 1:
                    text_chunks.append(f"{email_text}\n\n[ATTACHMENT PART 1]\n{chunk_text}")
                else:
                    text_chunks.append(
                        f"Context header only (DO NOT re-extract email body items):\n{header_only}"
                        f"\n\n[ATTACHMENT PART {part_no} — extract ONLY items from this block]\n{chunk_text}"
                    )
        else:
            text_chunks.append(email_text + "\n\n" + "\n\n".join(parsed_doc_texts))
    else:
        text_chunks.append(email_text)

    base_prompt = """
    You are an expert technical estimator for an Indian industrial electrical, hardware, plumbing, carpentry, and M&E tools distributor (Jai Group: Jai Electricals & Jai Hardware). 
    Analyze the attached documents (PDFs/Images/Spreadsheets/Word docs) and the email text. 
    
    CRITICAL MISSIONS:
1. Scan the email signature, document headers, and text to find the EXACT COMPANY NAME of the sender. 
2. Extract EVERY requested item across the email and all attachments — including electrical, hardware, plumbing spares, carpentry spares, fasteners, adhesives, paints, batteries, and M&E tools. Do NOT skip non-electrical maintenance items.
3. SEGREGATE MIXED ITEMS (STRICT): If a client lists multiple different products on a single line (e.g., "10 nos of 10A switch and socket", "5 pcs 32A and 63A MCB"), you MUST split them into completely separate item objects in the JSON array. Never group distinct products into a single item.
4. DATA STANDARDIZATION (CRUCIAL): You must translate messy client abbreviations into clean, professional catalog descriptions for the 'official_name' field. 
5. You MUST extract or infer the Brand.
6. You MUST determine the correct 4, 6, or 8 digit HSN Code for every single item."""
    
    if is_recovery:
        base_prompt += """
7. RECOVERY MODE: This is a missed email thread. You MUST scan the ENTIRE email history and attachments below and extract the originally requested items. Ignore conversational bumps like "Any update?" or "Please process"."""
    else:
        base_prompt += """
7. IGNORE CONVERSATIONS (EXTREMELY IMPORTANT): ONLY return an empty list [] if there are NO attached RFQ documents AND the client is merely replying with conversational text (e.g., "Thanks", "Approved", "What brand?", "Proceed") without listing new items. If an attachment contains an item list, you MUST extract all items from it."""

    base_prompt += """
    Return a JSON list of objects. Each object must have these exact keys:
    "sender_company" (string, the company name. If no company name is found, extract the personal name of the sender. Do NOT output "Client"),
    "po_number" (string, extract the explicit PO number if mentioned in the email text, attachment, or subject. Leave empty string "" if none found),
    "sender_address" (string, the full address. Leave blank if none),
    "tax_region" (string, "LOCAL" or "INTERSTATE"),
    "original_request" (string, the messy raw text the client typed),
    "official_name" (string, the clean, professional, standardized item description),
    "qty" (number, default 1),
    "uom" (string, NOS, MTR, COIL, SET, BOX, KG, LTR, or LUM. Default "NOS"),
    "brand" (string, if specified or inferred, else ""),
    "hsn" (string, MUST provide a valid numerical HSN code),
    "base_price" (string, leave empty string "" if not explicitly specified in RFQ),
    "discount" (string, leave empty string "" if not explicitly specified)
    
    Email and attachment text:
    """

    models_to_try = ['gemini-3.8-flash', 'gemini-3.5-flash-lite', 'gemini-3.8-flash']
    backoff_delays = [5, 15, 25]
    all_extracted_items = []

    try:
        for idx, chunk in enumerate(text_chunks):
            prompt = base_prompt + chunk
            # Only attach binary Gemini files (PDFs/Images) on the first chunk
            contents = [prompt] + (gemini_files if idx == 0 else [])
            chunk_items = None

            for attempt in range(1, 4):
                model_name = models_to_try[attempt - 1]
                try:
                    batch_label = f" (Batch {idx + 1}/{len(text_chunks)})" if len(text_chunks) > 1 else ""
                    print(f" -> [Attempt {attempt}/3 | {model_name}]{batch_label} Processing multimodal payload...")
                    response = client.models.generate_content(
                        model=model_name,
                        contents=contents,
                        config=types.GenerateContentConfig(
                            response_mime_type="application/json",
                            temperature=0.1,
                            max_output_tokens=8192
                        )
                    )
                    raw_text = response.text
                    match = re.search(r'\[.*\]', raw_text, re.DOTALL)
                    chunk_items = json.loads(match.group(0)) if match else json.loads(raw_text)
                    break
                except Exception as e:
                    print(f"    [!] AI Error Details ({model_name}): {str(e)}")
                    if attempt < 3:
                        time.sleep(backoff_delays[attempt - 1])

            if chunk_items is None:
                return None  # API failed — signal caller to keep email UNREAD
            all_extracted_items.extend(chunk_items)

        return all_extracted_items
    finally:
        for g_file in gemini_files:
            try:
                client.files.delete(name=g_file.name)
            except Exception:
                pass

def get_unread_emails(gmail_service):
    print("\n[Module A] Scanning inbox for unread messages...")
    
    # 1. API-Level Filter: Tell Gmail to ignore obvious automated emails before downloading them
    search_query = "is:unread in:inbox -from:no-reply -from:noreply -from:google.com -from:mailer-daemon"
    results = gmail_service.users().messages().list(userId='me', q=search_query).execute(num_retries=3)
    
    messages = results.get('messages', [])
    rfqs = []
    
    if not messages:
        return rfqs

    for msg in messages:
        msg_id = msg['id']
        thread_id = msg['threadId']
        msg_data = gmail_service.users().messages().get(userId='me', id=msg_id).execute(num_retries=3)
        payload = msg_data.get('payload', {})
        headers = payload.get('headers', [])
        
        subject = ""
        sender = ""
        cc = ""
        rfc_message_id = ""
        references = ""
        
        for header in headers:
            h_name = header['name'].lower()
            if h_name == 'subject': subject = header['value']
            elif h_name == 'from': sender = header['value']
            elif h_name == 'cc': cc = header['value']
            elif h_name == 'message-id': rfc_message_id = header['value']
            elif h_name == 'references': references = header['value']
            
        # 2. Python-Level Filter: Catch any disguised system emails or security alerts
        sender_lower = sender.lower()
        subject_lower = subject.lower()
        
        junk_keywords = ['no-reply', 'noreply', 'google.com', 'security alert', 'delivery status', 'mailer-daemon', 'quotes@jaigroups.online']
        
        if any(keyword in sender_lower or keyword in subject_lower for keyword in junk_keywords):
            print(f" -> Skipping automated system email: '{subject}' from {sender}")
            gmail_service.users().messages().modify(userId='me', id=msg_id, body={'removeLabelIds': ['UNREAD']}).execute()
            continue
            
        body = ""
        def get_text(parts):
            text = ""
            for part in parts:
                if part.get('mimeType') == 'text/plain' and not part.get('filename'):
                    data = part.get('body', {}).get('data', '')
                    if data: text += base64.urlsafe_b64decode(data).decode('utf-8', errors='ignore')
                if 'parts' in part:
                    text += get_text(part['parts'])
            return text

        if 'parts' in payload:
            body = get_text(payload['parts'])
        else:
            data = payload.get('body', {}).get('data', '')
            if data: body = base64.urlsafe_b64decode(data).decode('utf-8', errors='ignore')
            
        print(f"Loaded RFQ from: {sender}")
        rfqs.append({
            'id': msg_id,
            'thread_id': thread_id,
            'rfc_message_id': rfc_message_id,
            'references': references,
            'subject': subject,
            'sender': sender,
            'cc': cc,
            'body': body,
            'payload': payload
        })
        
    return rfqs

def mark_as_read(gmail_service, msg_id):
    gmail_service.users().messages().modify(userId='me', id=msg_id, body={'removeLabelIds': ['UNREAD']}).execute()

def process_and_append(sheets_service, gmail_service, rfqs):
    existing_tids = ""
    try:
        sheet_res = sheets_service.spreadsheets().values().get(
            spreadsheetId=SPREADSHEET_ID, range='Inbox!D:D'
        ).execute(num_retries=3)
        existing_tids = str(sheet_res.get('values', []))
    except Exception:
        pass

    for rfq in rfqs:
        sender = rfq['sender']
        print(f"\nProcessing RFQ from {sender}...")

        # 1. Skip immediately if this thread is already pending in Inbox
        if rfq['thread_id'] in existing_tids:
            print(" -> [Skip] Thread is already pending in Inbox. Marking as READ.")
            mark_as_read(gmail_service, rfq['id'])
            continue

        # 2. Skip immediately if quotes@jaigroups.online already sent a quote in this thread
        bot_replied = False
        try:
            thread_data = gmail_service.users().threads().get(
                userId='me', id=rfq['thread_id'], format='metadata', metadataHeaders=['From']
            ).execute(num_retries=3)
            for t_msg in thread_data.get('messages', []):
                for header in t_msg.get('payload', {}).get('headers', []):
                    if header['name'].lower() == 'from' and 'quotes' in header['value'].lower():
                        bot_replied = True
                        break
                if bot_replied:
                    break
        except Exception:
            pass

        if bot_replied or "please find attached our quotation qtn-" in rfq['body'].lower():
            print(" -> [Skip] Bot has already quoted this thread. Marking as READ.")
            mark_as_read(gmail_service, rfq['id'])
            continue

        local_files = download_attachments(gmail_service, rfq['id'], rfq['payload'])
        
        # --- EMAIL HISTORY STRIPPER ---
        history_pattern = re.compile(
            r'(\nOn\s+.*?\s+wrote:\n|'
            r'\n-{5,}\s*Original Message\s*-{5,}|'
            r'\n_{10,}\n|'
            r'\nFrom:\s*.*?\nSent:\s*|'
            r'\n>\s*|' 
            r'\nOn\s+.*?(?:at|@).*?wrote:)',
            re.IGNORECASE | re.DOTALL
        )
        clean_body = history_pattern.split(rfq['body'])[0].strip()
        
        full_text_clean = f"Subject: {rfq['subject']}\n\n{clean_body}"
        items = extract_items_with_ai(full_text_clean, local_files, is_recovery=False)
        
        if items is None:
            for file in local_files:
                if os.path.exists(file): os.remove(file)
            print(" -> [!] AI service error (e.g., 503). Leaving email UNREAD to retry next cycle.")
            continue

        if len(items) == 0:
            print(" -> [Info] No items found in latest reply. Checking if this is a missed thread...")
            
            # 1. Check if it's already sitting in Inbox
            in_inbox = False
            try:
                sheet_res = sheets_service.spreadsheets().values().get(spreadsheetId=SPREADSHEET_ID, range='Inbox!D:D').execute(num_retries=3)
                existing_tids = str(sheet_res.get('values', []))
                if rfq['thread_id'] in existing_tids:
                    in_inbox = True
            except Exception: pass
            
            # 2. Check if the bot already quoted this thread
            bot_replied = False
            try:
                thread_data = gmail_service.users().threads().get(userId='me', id=rfq['thread_id']).execute(num_retries=3)
                for t_msg in thread_data.get('messages', []):
                    for header in t_msg.get('payload', {}).get('headers', []):
                        if header['name'].lower() == 'from' and 'quotes' in header['value'].lower():
                            bot_replied = True
                            break
                    if bot_replied: break
            except Exception: pass
            
            if in_inbox:
                print(" -> [Skip] Thread is already pending in Inbox. Marking as READ.")
            elif bot_replied:
                print(" -> [Skip] Bot has already quoted this thread. Marking as READ.")
            else:
                print(" -> [Recovery] Missed thread detected! Analyzing full email history...")
                full_text_history = f"Subject: {rfq['subject']}\n\n{rfq['body']}"
                items = extract_items_with_ai(full_text_history, local_files, is_recovery=True)
                
        # Clean up local temporary files
        for file in local_files:
            if os.path.exists(file): os.remove(file)

        if items is None:
            print(" -> [!] AI service error during recovery (e.g., 503). Leaving email UNREAD to retry next cycle.")
            continue
        
        if len(items) == 0:
            print(" -> [!] Still no parsable items found. Marking as READ.")
            mark_as_read(gmail_service, rfq['id'])
            continue
            
        print(f" -> Successfully extracted {len(items)} items. Pushing to Google Sheets...")
        
        match = re.search(r'(.*)<(.*)>', sender)
        email = match.group(2).strip() if match else sender.strip()
        
        # --- MANUAL FORWARD DETECTOR ---
        is_forwarded = 'fwd:' in rfq['subject'].lower() or 'fw:' in rfq['subject'].lower()
        if is_forwarded or 'jaielectri' in email.lower():
            fwd_match = re.search(r'From:\s*.*?<([a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+)>', rfq['body'], re.IGNORECASE)
            if not fwd_match:
                fwd_match = re.search(r'From:\s*([a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+)', rfq['body'], re.IGNORECASE)
            if fwd_match:
                email = fwd_match.group(1).strip()
        # -------------------------------------
        
        first_item = items[0]
        # 1. Try to get what the AI found
        ai_company = first_item.get("sender_company", "").strip()
        
        # 2. If AI found nothing or hallucinated "Client", use the email prefix
        if not ai_company or ai_company.upper() == "CLIENT":
            company = email.split('@')[0].replace('.', ' ').title()
        else:
            company = ai_company
            
        address_block = f"Company Name: {company}\nEmail: {email}"
        if rfq['cc']: address_block += f"\nCC: {rfq['cc']}"
        
        raw_address = first_item.get('sender_address', '').strip()
        if raw_address: address_block += f"\n{raw_address}"
            
        po_ref = first_item.get('po_number', '').strip() 
        ref_str = rfq.get('references', '').replace('\n', ' ').replace('\r', ' ')
        source_link = f"TID:{rfq['thread_id']} | MID:{rfq['rfc_message_id']} | REF:{ref_str}"
        
        total_formula = '=IF(ISBLANK(INDIRECT("J"&ROW())), "", (INDIRECT("J"&ROW())*INDIRECT("L"&ROW())) * (1 - (IF(ISBLANK(INDIRECT("M"&ROW())), 0, INDIRECT("M"&ROW()))/100)))'
        
        rows_to_append = []
        for i, item in enumerate(items):
            if i == 0:
                col_A_contact = ""  # Left blank so staff MUST select from Dropdown
                col_B_address = address_block
                col_C_po = po_ref
                col_D_source = source_link
                col_E_status = "NEW RFQ"
                col_O_freight = "0"
                col_P_gst = "WITH GST" 
                col_Q_tax = "INTERSTATE" if "INTERSTATE" in str(item.get('tax_region', '')).upper() else "LOCAL"
                col_R_action = "PENDING"
            else:
                col_A_contact = ""
                col_B_address = ""
                col_C_po = ""
                col_D_source = ""
                col_E_status = ""
                col_O_freight = ""
                col_P_gst = ""
                col_Q_tax = ""
                col_R_action = ""
                
            row = [
                col_A_contact,                    # Col A: Company Name
                col_B_address,                    # Col B: Emails & Address
                col_C_po,                         # Col C: PO Ref
                col_D_source,                     # Col D: Source Link
                col_E_status,                     # Col E: Status
                item.get('original_request', ''), # Col F: Client Request
                item.get('official_name', ''),    # Col G: Official Name
                item.get('brand', ''),            # Col H: Brand
                item.get('hsn', ''),              # Col I: HSN
                item.get('qty', 1),               # Col J: Qty
                item.get('uom', 'NOS'),           # Col K: UOM
                item.get('base_price', ''),       # Col L: Unit Price
                item.get('discount', ''),         # Col M: Discount (%)
                total_formula,                    # Col N: Total
                col_O_freight,                    # Col O: Freight
                col_P_gst,                        # Col P: GST Mode
                col_Q_tax,                        # Col Q: Tax Region
                col_R_action                      # Col R: Action
            ]
            rows_to_append.append(row)

        if rows_to_append:
            sheets_service.spreadsheets().values().append(
                spreadsheetId=SPREADSHEET_ID,
                range='Inbox!A:R',
                valueInputOption='USER_ENTERED',
                insertDataOption='OVERWRITE', 
                body={'values': rows_to_append}
            ).execute(num_retries=3)
            
        existing_tids += f" {rfq['thread_id']}"
        mark_as_read(gmail_service, rfq['id'])

def main():
    print("=== Jai Electricals AI Quoting Engine (High-Speed Mode) ===")
    try:
        gmail_service, sheets_service = get_services()
        rfqs = get_unread_emails(gmail_service)
        if rfqs:
            process_and_append(sheets_service, gmail_service, rfqs)
        print("\n=== Pipeline Execution Complete ===")
    except Exception as e:
        print(f"\n[CRITICAL ERROR] Pipeline crashed: {e}")

if __name__ == '__main__':
    main()