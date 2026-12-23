import os
import json
import time
import base64
import datetime
import requests
from google.oauth2 import service_account
from googleapiclient.discovery import build
from clients_loader import load_clients, report_run, notify_discord
from claude_client import claude_key, claude_extract
from categories import prompt_block as category_prompt, normalize as normalize_category, CATEGORY_NAMES

PROCESSED_TAB = '_processed'
GEMINI_MODEL = 'gemini-2.5-flash'
SCOPES = [
    'https://www.googleapis.com/auth/drive.readonly',
    'https://www.googleapis.com/auth/spreadsheets',
]
JST = datetime.timezone(datetime.timedelta(hours=9))

HEADER = [
    '請求日', '支払期限', '請求元', '宛先',
    '小計(税抜)', '消費税', '合計(税込)',
    '請求書番号', '品目', 'リンク', '処理日時',
]


def main():
    creds = service_account.Credentials.from_service_account_info(
        json.loads(os.environ['GCP_SA_KEY']), scopes=SCOPES,
    )
    drive = build('drive', 'v3', credentials=creds)
    sheets = build('sheets', 'v4', credentials=creds)
    api_key = os.environ.get('GEMINI_API_KEY', '')   # Claude で読むときは使わない

    clients = load_clients()

    summary = []
    for c in clients:
        cfg = c.get('invoices')
        if not cfg:
            continue
        try:
            n, fails = run_for_client(drive, sheets, api_key, cfg['folder_id'], cfg['sheet_id'], cfg.get('tab'))
            summary.append((c['name'], n, fails))
            print(f"[{c['name']}] invoices: {n} new, {len(fails)} failed")
            for x in fails:
                print(f"  - {x}")
            report_run('invoices', c['name'], n, len(fails))
        except Exception as e:
            summary.append((c['name'], 0, [f"FATAL: {e}"]))
            print(f"[{c['name']}] FATAL: {e}")
            report_run('invoices', c['name'], 0, 0, fatal_error=str(e))

    notify_discord('請求書OCR', summary)


def run_for_client(drive, sheets, api_key, folder_id, sheet_id, tab=None):
    main_tab = ensure_tabs(sheets, sheet_id, tab)
    seen = load_seen(sheets, sheet_id)
    files = list_images(drive, folder_id)

    new_rows = []
    seen_rows = []
    failures = []
    for f in files:
        if f['id'] in seen:
            continue
        try:
            data = extract(drive, f, api_key)
            now = datetime.datetime.now(JST).strftime('%Y-%m-%d %H:%M:%S')
            link = f"https://drive.google.com/file/d/{f['id']}/view"
            items = data.get('items') or []
            items_str = '\n'.join(items) if isinstance(items, list) else str(items)
            new_rows.append([
                data.get('issue_date') or '',
                data.get('due_date') or '',
                data.get('issuer') or '',
                data.get('recipient') or '',
                data.get('subtotal') if data.get('subtotal') is not None else '',
                data.get('tax') if data.get('tax') is not None else '',
                data.get('total') if data.get('total') is not None else '',
                data.get('invoice_number') or '',
                items_str,
                link,
                now,
                normalize_category(data.get('category')),
            ])
            seen_rows.append([f['id'], now])
        except Exception as e:
            failures.append(f"{f['name']}: {e}")

    if new_rows:
        append(sheets, sheet_id, f"'{main_tab}'!A:L", new_rows)
        append(sheets, sheet_id, f"'{PROCESSED_TAB}'!A:B", seen_rows)

    return len(new_rows), failures


def list_images(drive, root_id):
    out = []
    stack = [root_id]
    while stack:
        fid = stack.pop()
        page_token = None
        while True:
            res = drive.files().list(
                q=f"'{fid}' in parents and trashed = false",
                fields='nextPageToken, files(id, name, mimeType)',
                pageToken=page_token,
                pageSize=200,
                supportsAllDrives=True,
                includeItemsFromAllDrives=True,
            ).execute(num_retries=3)
            for f in res.get('files', []):
                if f['mimeType'] == 'application/vnd.google-apps.folder':
                    stack.append(f['id'])
                elif f['mimeType'] in ('image/jpeg', 'image/png', 'application/pdf'):
                    out.append(f)
            page_token = res.get('nextPageToken')
            if not page_token:
                break
    return out


def extract(drive, f, api_key):
    blob = drive.files().get_media(fileId=f['id'], supportsAllDrives=True).execute(num_retries=3)
    prompt = (
        'この請求書(invoice)から以下を抽出してJSON出力。\n'
        '- issue_date: 請求日/発行日(YYYY-MM-DD)\n'
        '- due_date: 支払期限/お支払い期日(YYYY-MM-DD)\n'
        '- issuer: 請求元の事業者名・会社名(発行者)\n'
        '- recipient: 宛先・宛名(請求を受ける側)\n'
        '- subtotal: 税抜小計(整数、カンマや円記号は除く)\n'
        '- tax: 消費税額(整数)\n'
        '- total: 税込合計金額(整数)\n'
        '- invoice_number: 請求書番号/インボイス番号\n'
        '- items: 品目・摘要の配列(各要素は短い文字列)\n'
        '- category: 勘定科目 (下記から選ぶ)\n'
        '読み取れない項目はnull。金額は数値のみ。\n\n'
        + category_prompt()
    )
    if claude_key():   # ANTHROPIC_API_KEY があれば Claude で読む(無ければ従来の Gemini)
        return claude_extract(blob, f['mimeType'], prompt, {
            'issue_date': {'type': 'string'}, 'due_date': {'type': 'string'},
            'issuer': {'type': 'string'}, 'recipient': {'type': 'string'},
            'subtotal': {'type': 'integer'}, 'tax': {'type': 'integer'}, 'total': {'type': 'integer'},
            'invoice_number': {'type': 'string'},
            'items': {'type': 'array', 'items': {'type': 'string'}},
            'category': {'type': 'string', 'enum': CATEGORY_NAMES},
        }, 'record_invoice')
    payload = {
        'contents': [{
            'parts': [
                {'inlineData': {'mimeType': f['mimeType'], 'data': base64.b64encode(blob).decode()}},
                {'text': prompt},
            ],
        }],
        'generationConfig': {
            'responseMimeType': 'application/json',
            'responseSchema': {
                'type': 'object',
                'properties': {
                    'issue_date': {'type': 'string'},
                    'due_date': {'type': 'string'},
                    'issuer': {'type': 'string'},
                    'recipient': {'type': 'string'},
                    'subtotal': {'type': 'integer'},
                    'tax': {'type': 'integer'},
                    'total': {'type': 'integer'},
                    'invoice_number': {'type': 'string'},
                    'items': {'type': 'array', 'items': {'type': 'string'}},
                    'category': {'type': 'string', 'enum': CATEGORY_NAMES},
                },
            },
        },
    }
    url = f'https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent?key={api_key}'
    last_err = None
    for attempt in range(4):
        r = requests.post(url, json=payload, timeout=60)
        if r.status_code < 500 and r.status_code != 429:
            break
        last_err = f'{r.status_code} {r.text[:200]}'
        time.sleep(2 ** attempt)
    else:
        raise RuntimeError(f'Gemini retried 4x, last: {last_err}')
    r.raise_for_status()
    text = r.json()['candidates'][0]['content']['parts'][0]['text']
    return json.loads(text)


def ensure_tabs(sheets, sheet_id, tab=None):
    meta = sheets.spreadsheets().get(spreadsheetId=sheet_id).execute(num_retries=3)
    titles = [s['properties']['title'] for s in meta['sheets']]
    if tab:
        main_tab = tab
        if main_tab not in titles:
            sheets.spreadsheets().batchUpdate(spreadsheetId=sheet_id, body={
                'requests': [{'addSheet': {'properties': {'title': main_tab}}}],
            }).execute(num_retries=3)
    else:
        main_tab = next((t for t in titles if t != PROCESSED_TAB), None)
        if main_tab is None:
            raise RuntimeError('No main tab found in spreadsheet')
    if PROCESSED_TAB not in titles:
        sheets.spreadsheets().batchUpdate(spreadsheetId=sheet_id, body={
            'requests': [{'addSheet': {'properties': {'title': PROCESSED_TAB}}}],
        }).execute(num_retries=3)
        append(sheets, sheet_id, f"'{PROCESSED_TAB}'!A1", [['fileId', 'processedAt']])
    ensure_header(sheets, sheet_id, main_tab)
    return main_tab


def ensure_header(sheets, sheet_id, tab):
    res = sheets.spreadsheets().values().get(
        spreadsheetId=sheet_id, range=f"'{tab}'!A1:K1",
    ).execute(num_retries=3)
    if not res.get('values'):
        sheets.spreadsheets().values().update(
            spreadsheetId=sheet_id,
            range=f"'{tab}'!A1",
            valueInputOption='USER_ENTERED',
            body={'values': [HEADER]},
        ).execute(num_retries=3)


def load_seen(sheets, sheet_id):
    try:
        res = sheets.spreadsheets().values().get(
            spreadsheetId=sheet_id, range=f"'{PROCESSED_TAB}'!A2:A",
        ).execute(num_retries=3)
    except Exception:
        return set()
    return {r[0] for r in res.get('values', []) if r}


def append(sheets, sheet_id, range_, values):
    sheets.spreadsheets().values().append(
        spreadsheetId=sheet_id,
        range=range_,
        valueInputOption='USER_ENTERED',
        body={'values': values},
    ).execute(num_retries=3)


if __name__ == '__main__':
    main()
