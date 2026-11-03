import os
import base64
import json
import re
import time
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
                # Target PDFs, Images, and weird "octet-stream" files that might be PDFs
                if 'pdf' in mimeType or 'image' in mimeType or 'octet-stream' in mimeType:
                    
                    # BULLETPROOF FIX: Force a valid extension so the AI never crashes
                    if '.' not in filename:
                        if 'jpeg' in mimeType or 'jpg' in mimeType:
                            filename += '.jpg'
                        elif 'png' in mimeType:
                            filename += '.png'
                        else:
                            filename += '.pdf' # Default to PDF for unknown blobs
                            
                    if 'body' in part and 'attachmentId' in part['body']:
                        att_id = part['body']['attachmentId']
                        print(f"    -> Downloading attachment: {filename}")
                        att = gmail_service.users().messages().attachments().get(
                            userId='me', messageId=msg_id, id=att_id).execute()
                        data = att['data']
                        file_data = base64.urlsafe_b64decode(data.encode('UTF-8'))
                        
                        filepath = os.path.join(save_dir, filename)
                        with open(filepath, 'wb') as f:
                            f.write(file_data)
                        attachments.append(filepath)
                        
            if 'parts' in part:
                extract_parts(part['parts'])

    if 'parts' in payload:
        extract_parts(payload['parts'])
        
    return attachments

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
        
        junk_keywords = ['no-reply', 'noreply', 'google.com', 'security alert', 'delivery status', 'mailer-daemon']
        
        if any(keyword in sender_lower or keyword in subject_lower for keyword in junk_keywords):
            print(f" -> Skipping automated system email: '{subject}' from {sender}")
            # Mark it as read instantly so it stops clogging the queue
            gmail_service.users().messages().modify(userId='me', id=msg_id, body={'removeLabelIds': ['UNREAD']}).execute()
            continue
            
        body = ""
        def get_text(parts):
            text = ""
            for part in parts:
                if part['mimeType'] == 'text/plain':
                    data = part.get('body', {}).get('data', '')
                    if data: text += base64.urlsafe_b64decode(data).decode('utf-8')
                if 'parts' in part:
                    text += get_text(part['parts'])
            return text

        if 'parts' in payload:
            body = get_text(payload['parts'])
        else:
            data = payload.get('body', {}).get('data', '')
            if data: body = base64.urlsafe_b64decode(data).decode('utf-8')
            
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

def extract_items_with_ai(email_text, local_attachment_paths):
    gemini_files = []
    for path in local_attachment_paths:
        try:
            print(f"    -> Uploading {os.path.basename(path)} to AI Engine...")
            uploaded_file = client.files.upload(file=path)
            gemini_files.append(uploaded_file)
        except Exception as e:
            print(f"    [!] Skipping unreadable attachment {os.path.basename(path)} to prevent crash: {e}")
            continue 
        
    prompt = """
    You are an expert technical estimator for an Indian electrical supply distributor (Jai Electricals). 
    Analyze the attached documents (PDFs/Images) and the email text. 
    
    CRITICAL MISSIONS:
    1. Scan the email signature and text to find the EXACT COMPANY NAME of the sender. 
    2. Extract EVERY electrical item requested. 
    3. DATA STANDARDIZATION (CRUCIAL): You must translate messy client abbreviations into clean, professional catalog descriptions for the 'official_name' field. 
    4. You MUST extract or infer the Brand.
    5. You MUST determine the correct 4, 6, or 8 digit HSN Code for every single item. 

    Return a JSON list of objects. Each object must have these exact keys:
    "sender_company" (string, the company name. If no company name is found, extract the personal name of the sender. Do NOT output "Client"),
    "original_request" (string, the messy raw text the client typed),
    "official_name" (string, the clean, professional, standardized item description),
    "qty" (number, default 1),
    "uom" (string, NOS, MTR, COIL, SET, or LUM. Default "NOS"),
    "brand" (string, if specified or inferred, else ""),
    "hsn" (string, MUST provide a valid numerical HSN code),
    "base_price" (string, leave empty string "" if not explicitly specified in RFQ),
    "discount" (string, leave empty string "" if not explicitly specified)
    
    Email text:
    """ + email_text
    
    contents = [prompt] + gemini_files

    for attempt in range(1, 4):
        try:
            print(f" -> [Attempt {attempt}/3] Processing multimodal payload...")
            response = client.models.generate_content(
                model='gemini-3.5-flash-lite',
                contents=contents,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    temperature=0.1 # Keep it very low so it doesn't hallucinate HSN codes
                )
            )
            raw_text = response.text
            match = re.search(r'\[.*\]', raw_text, re.DOTALL)
            items = json.loads(match.group(0)) if match else json.loads(raw_text)
            
            for g_file in gemini_files:
                client.files.delete(name=g_file.name)
                
            return items
            
        except Exception as e:
            print(f"    [!] AI Error Details: {str(e)}")
            time.sleep(2)
            
    return None

def process_and_append(sheets_service, gmail_service, rfqs):
    for rfq in rfqs:
        sender = rfq['sender']
        print(f"\nProcessing RFQ from {sender}...")
        
        local_files = download_attachments(gmail_service, rfq['id'], rfq['payload'])
        full_text = f"Subject: {rfq['subject']}\n\n{rfq['body']}"
        
        items = extract_items_with_ai(full_text, local_files)
        
        # Clean up local temporary files
        for file in local_files:
            if os.path.exists(file): os.remove(file)
        
        if not items:
            print(" -> [!] No parsable items found. Marking as READ.")
            mark_as_read(gmail_service, rfq['id'])
            continue
            
        print(f" -> Successfully extracted {len(items)} items. Pushing to Google Sheets...")
        
        match = re.search(r'(.*)<(.*)>', sender)
        email = match.group(2).strip() if match else sender.strip()
        
        # --- NEW: MANUAL FORWARD DETECTOR ---
        # If jaielectri manually forwards the email, dig into the forwarded body to find the real client
        is_forwarded = 'fwd:' in rfq['subject'].lower() or 'fw:' in rfq['subject'].lower()
        if is_forwarded or 'jaielectri' in email.lower():
            fwd_match = re.search(r'From:\s*.*?<([a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+)>', full_text, re.IGNORECASE)
            if not fwd_match:
                fwd_match = re.search(r'From:\s*([a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+)', full_text, re.IGNORECASE)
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
            
        contact_str = f"{company}\n{email}"
        if rfq['cc']: contact_str += f"\nCC: {rfq['cc']}"
            
        po_ref = rfq['subject'][:50].replace('\n', ' ') 
        # FIX: Build the complete family tree (TID + MID + REF) to thread for both client and staff
        ref_str = rfq.get('references', '').replace('\n', ' ').replace('\r', ' ')
        source_link = f"TID:{rfq['thread_id']} | MID:{rfq['rfc_message_id']} | REF:{ref_str}"
        
        total_formula = '=IF(ISBLANK(INDIRECT("J"&ROW())), "", (INDIRECT("J"&ROW())*INDIRECT("L"&ROW())) * (1 - (IF(ISBLANK(INDIRECT("M"&ROW())), 0, INDIRECT("M"&ROW()))/100)))'
        
        rows_to_append = []
        for i, item in enumerate(items):
            # HEADER LOGIC: Only populate administrative data on the first row
            if i == 0:
                col_A_contact = contact_str
                col_C_po = po_ref
                col_D_source = source_link
                col_E_status = "NEW RFQ"
                col_O_freight = "0"
                col_P_gst = "INCLUSIVE" 
                col_Q_tax = "LOCAL"
                col_R_action = "PENDING"
            else:
                col_A_contact = ""
                col_C_po = ""
                col_D_source = ""
                col_E_status = ""
                col_O_freight = ""
                col_P_gst = ""
                col_Q_tax = ""
                col_R_action = ""
                
            row = [
                col_A_contact,                    # Col A: Contact Info
                "",                               # Col B: Address (Blank)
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
                range='Bulk Import!A:R',
                valueInputOption='USER_ENTERED',
                insertDataOption='OVERWRITE', 
                body={'values': rows_to_append}
            ).execute(num_retries=3)
            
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