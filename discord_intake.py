#!/usr/bin/env python3
"""Discord「経費管理」チャンネルの領収書画像を読み取り、経費シートへ追記して返信する。

RECEIPT_CHANNEL_ID を巡回 → 画像添付の新着メッセージ → Gemini OCR → シート追記
→ Webフックで「✅ 読み取り: 日付 店名 ¥金額（科目）」と返信。
処理済みは経費シートの _discord_seen タブにメッセージIDを記録し、二度読みしない。
"""
import os
import re
import sys
import json
import time
import base64
import datetime

import requests
from google.oauth2 import service_account
from googleapiclient.discovery import build

from clients_loader import load_clients
from categories import prompt_block as category_prompt, normalize as normalize_category, CATEGORY_NAMES

GEMINI_MODEL = 'gemini-2.5-flash'
JST = datetime.timezone(datetime.timedelta(hours=9))
PROCESSED_TAB = '_processed'
SEEN_TAB = '_discord_seen'
DISCORD_API = 'https://discord.com/api/v10'
AVATAR = 'https://raw.githubusercontent.com/Ryotaro0416/fleet-icons/main/expense.png'
IMG_EXT = ('.jpg', '.jpeg', '.png', '.webp', '.heic', '.heif', '.gif')


def sheets_service():
    creds = service_account.Credentials.from_service_account_info(
        json.loads(os.environ['GCP_SA_KEY']),
        scopes=['https://www.googleapis.com/auth/spreadsheets'])
    return build('sheets', 'v4', credentials=creds, cache_discovery=False)


def drive_service():
    creds = service_account.Credentials.from_service_account_info(
        json.loads(os.environ['GCP_SA_KEY']),
        scopes=['https://www.googleapis.com/auth/drive'])
    return build('drive', 'v3', credentials=creds, cache_discovery=False)


_folder_cache = {}


def ensure_month_folder(drive, parent_id, ym):
    """保管親フォルダ配下に 'YYYY/MM' フォルダ(既存の領収書フォルダと同じ名前)を見つける/無ければ作る。"""
    if ym in _folder_cache:
        return _folder_cache[ym]
    q = (f"'{parent_id}' in parents and name = '{ym}' and "
         "mimeType = 'application/vnd.google-apps.folder' and trashed = false")
    res = drive.files().list(q=q, fields='files(id)', supportsAllDrives=True,
                             includeItemsFromAllDrives=True).execute(num_retries=3)
    files = res.get('files', [])
    if files:
        fid = files[0]['id']
    else:
        meta = {'name': ym, 'mimeType': 'application/vnd.google-apps.folder', 'parents': [parent_id]}
        fid = drive.files().create(body=meta, fields='id', supportsAllDrives=True).execute(num_retries=3)['id']
        print(f'created month folder: {ym}')
    _folder_cache[ym] = fid
    return fid


def archive_image(drive, parent_id, ym, name, blob, mime):
    """月別フォルダへ保存し、Drive のファイルIDを返す。"""
    from googleapiclient.http import MediaInMemoryUpload
    fid = ensure_month_folder(drive, parent_id, ym)
    media = MediaInMemoryUpload(blob, mimetype=mime or 'image/jpeg')
    created = drive.files().create(body={'name': name, 'parents': [fid]}, media_body=media,
                                   fields='id', supportsAllDrives=True).execute(num_retries=3)
    return created['id']


def posted_month(msg):
    """Discordメッセージの投稿日時(JST)から 'YYYY/MM' を返す。"""
    try:
        ts = datetime.datetime.fromisoformat(msg['timestamp'].replace('Z', '+00:00'))
        return ts.astimezone(JST).strftime('%Y/%m')
    except Exception:
        return datetime.datetime.now(JST).strftime('%Y/%m')


def posted_day(msg):
    """Discordメッセージの投稿日(JST) 'YYYY-MM-DD'。取れなければ今日。"""
    try:
        ts = datetime.datetime.fromisoformat(msg['timestamp'].replace('Z', '+00:00'))
        return ts.astimezone(JST).strftime('%Y-%m-%d')
    except Exception:
        return datetime.datetime.now(JST).strftime('%Y-%m-%d')


def archive_selftest(drive, parent_id):
    """Driveへ保存できるかの確認。小さなテキストを置いてすぐ消す(画像ではないのでOCR対象外)。"""
    if not drive:
        print('selftest: 保管先フォルダが未設定'); sys.exit(1)
    ym = datetime.datetime.now(JST).strftime('%Y/%m')
    try:
        archive_image(drive, parent_id, ym, '_selftest.txt', b'selftest', 'text/plain')
        folder = ensure_month_folder(drive, parent_id, ym)
        res = drive.files().list(q=f"'{folder}' in parents and name = '_selftest.txt' and trashed = false",
                                 fields='files(id)', supportsAllDrives=True,
                                 includeItemsFromAllDrives=True).execute(num_retries=3)
        print(f"selftest: 保存OK ({ym})")
        for x in res.get('files', []):
            try:
                trash_file(drive, x['id'])
            except Exception as e:  # noqa: BLE001 - 投稿者権限だと消せない。保存できていれば目的は達成
                print(f"selftest: 後片付け不可(手で消す) {x['id']}: {str(e)[:80]}")
    except Exception as e:
        print(f'selftest: NG {e}'); sys.exit(1)


def trash_file(drive, fid):
    """ゴミ箱へ移す(共有ドライブのコンテンツ管理者は完全削除できないため delete は使わない)。"""
    drive.files().update(fileId=fid, body={'trashed': True}, supportsAllDrives=True).execute(num_retries=3)


def _titles(svc, sid):
    meta = svc.spreadsheets().get(spreadsheetId=sid).execute(num_retries=3)
    return [s['properties']['title'] for s in meta['sheets']]


def main_tab(svc, sid):
    return next((t for t in _titles(svc, sid) if t not in (PROCESSED_TAB, SEEN_TAB)), None)


def ensure_seen_tab(svc, sid):
    if SEEN_TAB not in _titles(svc, sid):
        svc.spreadsheets().batchUpdate(spreadsheetId=sid, body={
            'requests': [{'addSheet': {'properties': {'title': SEEN_TAB}}}]}).execute(num_retries=3)


def load_seen(svc, sid):
    try:
        vals = svc.spreadsheets().values().get(
            spreadsheetId=sid, range=f"'{SEEN_TAB}'!A:A").execute(num_retries=3).get('values', [])
        return {r[0] for r in vals if r}
    except Exception:
        return set()


def append(svc, sid, rng, values):
    svc.spreadsheets().values().append(
        spreadsheetId=sid, range=rng, valueInputOption='USER_ENTERED',
        body={'values': values}).execute(num_retries=3)


def gemini_ocr(blob, mime, api_key):
    payload = {
        'contents': [{'parts': [
            {'inlineData': {'mimeType': mime, 'data': base64.b64encode(blob).decode()}},
            {'text': (
                'この領収書/レシートから以下を抽出してJSON出力。\n'
                '- date: 日付(YYYY-MM-DD)。「決済日」「ご利用日」「お支払い日」など決済が成立した日を最優先。\n'
                '- amount: 税込合計金額(整数のみ、カンマや円記号は除く)\n'
                '- store: 店名・事業者名\n'
                '- category: 勘定科目 (下記から選ぶ)\n'
                '読み取れない項目はnull。\n\n' + category_prompt())},
        ]}],
        'generationConfig': {
            'responseMimeType': 'application/json',
            'responseSchema': {'type': 'object', 'properties': {
                'date': {'type': 'string'}, 'amount': {'type': 'integer'},
                'store': {'type': 'string'},
                'category': {'type': 'string', 'enum': CATEGORY_NAMES}}}},
    }
    url = f'https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent?key={api_key}'
    last = None
    for attempt in range(4):
        r = requests.post(url, json=payload, timeout=60)
        if r.status_code < 500 and r.status_code != 429:
            break
        last = f'{r.status_code} {r.text[:150]}'
        time.sleep(2 ** attempt)
    r.raise_for_status()
    return json.loads(r.json()['candidates'][0]['content']['parts'][0]['text'])


CLAUDE_MODEL = os.environ.get('CLAUDE_OCR_MODEL', 'claude-haiku-5-5')
CLAUDE_MIMES = ('image/jpeg', 'image/png', 'image/webp', 'image/gif')


def prep_image(blob, mime):
    """Claudeに渡せる形にそろえる(対応形式・約3.5MB以下)。大きい/HEICなどは長辺2000pxのJPEGに変換。"""
    if mime in CLAUDE_MIMES and len(blob) <= 3_500_000:
        return blob, mime
    import io
    from PIL import Image, ImageOps
    try:
        import pillow_heif
        pillow_heif.register_heif_opener()
    except Exception:  # noqa: BLE001 - HEIC以外は無くても動く
        pass
    im = ImageOps.exif_transpose(Image.open(io.BytesIO(blob))).convert('RGB')
    im.thumbnail((2000, 2000))
    buf = io.BytesIO()
    im.save(buf, 'JPEG', quality=85)
    return buf.getvalue(), 'image/jpeg'


def claude_ocr(blob, mime, api_key, posted=''):
    blob, mime = prep_image(blob, mime)
    hint = (f'この画像は {posted} に投稿された。年が書かれていない・読み取りにくい場合は投稿日に近い年にする'
            '(和暦は西暦に直す。令和8年=2026年)。\n') if posted else ''
    payload = {
        'model': CLAUDE_MODEL,
        'max_tokens': 500,
        'tools': [{
            'name': 'record_receipt',
            'description': '領収書から読み取った内容を記録する',
            'input_schema': {'type': 'object', 'properties': {
                'date': {'type': ['string', 'null'], 'description': 'YYYY-MM-DD'},
                'amount': {'type': ['integer', 'null'], 'description': '税込合計金額(円)'},
                'store': {'type': ['string', 'null']},
                'category': {'type': 'string', 'enum': CATEGORY_NAMES}},
                'required': ['date', 'amount', 'store', 'category']},
        }],
        'tool_choice': {'type': 'tool', 'name': 'record_receipt'},
        'messages': [{'role': 'user', 'content': [
            {'type': 'image', 'source': {'type': 'base64', 'media_type': mime,
                                         'data': base64.b64encode(blob).decode()}},
            {'type': 'text', 'text': (
                'この領収書/レシートから以下を読み取って record_receipt で記録して。\n'
                '- date: 日付(YYYY-MM-DD)。「決済日」「ご利用日」「お支払い日」など決済が成立した日を最優先。\n'
                '- amount: 税込合計金額(整数)\n'
                '- store: 店名・事業者名\n'
                '- category: 勘定科目 (下記から選ぶ)\n'
                '読み取れない項目はnull。\n' + hint + '\n' + category_prompt())},
        ]}],
    }
    r = None
    for attempt in range(4):
        r = requests.post('https://api.anthropic.com/v1/messages', json=payload, timeout=90, headers={
            'x-api-key': api_key, 'anthropic-version': '2023-06-01', 'content-type': 'application/json'})
        if r.status_code < 500 and r.status_code != 429:
            break
        time.sleep(2 ** attempt)
    if r.status_code != 200:
        raise RuntimeError(f'Claude API {r.status_code}: {r.text[:200]}')
    for block in r.json().get('content', []):
        if block.get('type') == 'tool_use':
            return block['input']
    raise RuntimeError('Claude API: 読み取り結果が返らなかった')


def ocr(blob, mime, posted=''):
    """ANTHROPIC_API_KEY があれば Claude、無ければ Gemini で読む。"""
    key = os.environ.get('ANTHROPIC_API_KEY', '').strip().strip('"\'')
    if key:
        return claude_ocr(blob, mime, key, posted)
    return gemini_ocr(blob, mime, os.environ['GEMINI_API_KEY'])


def fetch_messages(channel_id, token, limit=50):
    r = requests.get(
        f'{DISCORD_API}/channels/{channel_id}/messages?limit={limit}',
        headers={'Authorization': f'Bot {token}', 'User-Agent': 'expense-intake/1.0'}, timeout=30)
    r.raise_for_status()
    return r.json()


def reply(webhook, text):
    if not webhook:
        return
    try:
        requests.post(webhook, json={'content': text, 'username': '🧾 経費部隊', 'avatar_url': AVATAR}, timeout=15)
    except Exception as e:
        print(f'reply failed: {e}')


def safe_err(e):
    """エラー文からAPIキー入りのURLを落とす(Discord返信やログに鍵を出さない)。"""
    s = str(e)
    if '402' in s and 'generativelanguage' in s:
        return 'Gemini APIの支払いエラー(402)'
    return re.sub(r'https?://\S+', '(url)', s)


def is_image(att):
    if (att.get('content_type') or '').lower().startswith('image/'):
        return True
    return (att.get('filename') or '').lower().endswith(IMG_EXT)


def main():
    token = os.environ['DISCORD_BOT_TOKEN']
    channel_id = os.environ['RECEIPT_CHANNEL_ID']
    webhook = os.environ.get('RECEIPT_REPLY_WEBHOOK', '')

    client = next((c for c in load_clients() if c.get('receipts')), None)
    if not client:
        print('no receipts client'); return
    sid = client['receipts']['sheet_id']

    svc = sheets_service()
    ensure_seen_tab(svc, sid)
    tab = main_tab(svc, sid)
    seen = load_seen(svc, sid)

    # 領収書画像を Drive の月別フォルダ(YYYY/MM)に保管する(RECEIPT_ARCHIVE_FOLDER_ID 設定時のみ)。
    # ⚠️ サービスアカウントはマイドライブ配下に保存できない(容量枠なし・403 storageQuotaExceeded)。
    #    保管先は必ず「共有ドライブ内のフォルダ」にし、SAをメンバーに入れること。
    # 保管したファイルIDは _processed に記録し、毎日のDrive OCR(main.py)が同じ画像を二重に読まないようにする。
    archive_parent = os.environ.get('RECEIPT_ARCHIVE_FOLDER_ID', '')
    drive = drive_service() if archive_parent else None

    if '--archive-selftest' in sys.argv:
        archive_selftest(drive, archive_parent)
        return

    msgs = list(reversed(fetch_messages(channel_id, token)))  # 古い順
    processed = 0
    for m in msgs:
        mid = m['id']
        if mid in seen:
            continue
        imgs = [a for a in m.get('attachments', []) if is_image(a)]
        if not imgs:
            continue
        errors = []
        for a in imgs:
            akey = f"a:{a['id']}"
            if akey in seen:   # 前回の巡回で読み取り済みの画像(同じ投稿の別画像が失敗して再巡回している)
                continue
            try:
                blob = requests.get(a['url'], timeout=60).content
                data = ocr(blob, a.get('content_type') or 'image/jpeg', posted_day(m))
                now = datetime.datetime.now(JST).strftime('%Y-%m-%d %H:%M:%S')
                cat = normalize_category(data.get('category'))
                # DiscordのCDN URLは約24hで失効するため、Drive保管できたらそのリンクをシートに残す
                link = a['url']
                if drive:
                    try:
                        d0 = data.get('date') or ''
                        # 月フォルダは投稿月で決める(手書き領収書で年を読み違えても変なフォルダを作らない)
                        ym = posted_month(m)
                        store = (data.get('store') or 'store').replace('/', '_')[:20]
                        ext = os.path.splitext(a.get('filename', ''))[1] or '.jpg'
                        fid = archive_image(drive, archive_parent, ym,
                                            f"{d0 or 'nodate'}_{store}_{mid}{ext}", blob, a.get('content_type'))
                        # main.py の重複判定(_processed)に先に登録 → Drive側OCRで二重計上しない
                        try:
                            append(svc, sid, f"'{PROCESSED_TAB}'!A:B", [[fid, now]])
                        except Exception:
                            # 登録できないまま残すと二重計上になるので、保管を取り消す
                            try:
                                trash_file(drive, fid)
                            except Exception as e2:  # noqa: BLE001
                                print(f'archive rollback failed {fid}: {e2}')
                            raise
                        link = f'https://drive.google.com/file/d/{fid}/view'
                    except Exception as e:  # noqa: BLE001 - 保管失敗でOCR/シートは止めない
                        print(f'archive failed {mid}: {e}')
                append(svc, sid, f"'{tab}'!A:F", [[
                    data.get('date') or '',
                    data.get('amount') if data.get('amount') is not None else '',
                    data.get('store') or '', link, now, cat,
                ]])
                amt = data.get('amount')
                amt_s = f"¥{int(amt):,}" if isinstance(amt, (int, float)) else '¥?'
                reply(webhook, f"✅ 読み取り: {data.get('date') or '?'} {data.get('store') or '?'} {amt_s}（{cat}）")
                processed += 1
                append(svc, sid, f"'{SEEN_TAB}'!A:B", [[akey, datetime.datetime.now(JST).isoformat()]])
                seen.add(akey)
            except Exception as e:
                errors.append(safe_err(e))
                print(f'fail {mid}: {safe_err(e)}')
        if errors:
            # 失敗した投稿は処理済みにしない → 次の巡回で読み直す。失敗の返信は投稿ごとに1回だけ。
            fkey = f'fail:{mid}'
            if fkey not in seen:
                reply(webhook, f"⚠️ 読み取り失敗 {len(errors)}枚 — {errors[0][:100]}（直り次第、自動で読み直します）")
                append(svc, sid, f"'{SEEN_TAB}'!A:B", [[fkey, datetime.datetime.now(JST).isoformat()]])
                seen.add(fkey)
            continue
        append(svc, sid, f"'{SEEN_TAB}'!A:B", [[mid, datetime.datetime.now(JST).isoformat()]])
        seen.add(mid)
    print(f'processed {processed} image(s) / scanned {len(msgs)} messages')


if __name__ == '__main__':
    main()
