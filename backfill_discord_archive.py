#!/usr/bin/env python3
"""過去にDiscordへ貼られた領収書を Drive(RECEIPT_ARCHIVE_FOLDER_ID)へ保管し、経費シートD列の
失効したDiscordリンクをDriveリンクへ張り替える。1回きりの移行用(何度流しても未移行の行だけ処理)。

DRY_RUN=1 なら何も書かずに件数だけ出す。公開リポのログに店名・金額を出さないよう、行番号だけ表示する。
"""
import os
import re
import datetime

import requests

from clients_loader import load_clients
from discord_intake import (DISCORD_API, JST, archive_image, drive_service, main_tab, sheets_service)

URL_RE = re.compile(r'^https://cdn\.discordapp\.com/attachments/\d+/(\d+)/')
# 年の読み違いの修正(行番号, 今の値, 正しい値)。今の値が一致する行だけ直す。
DATE_FIXES = [(55, '2014-07-25', '2026-07-25'), (59, '2006-08-07', '2026-08-07'),
              (62, '2020-09-09', '2026-09-09'), (64, '2020-09-08', '2026-09-08')]


def all_attachments(channel_id, token):
    """チャンネル全履歴から {attachment_id: (attachment, message)} を作る。"""
    out, before = {}, None
    while True:
        url = f'{DISCORD_API}/channels/{channel_id}/messages?limit=100' + (f'&before={before}' if before else '')
        r = requests.get(url, headers={'Authorization': f'Bot {token}', 'User-Agent': 'expense-intake/1.0'}, timeout=30)
        r.raise_for_status()
        msgs = r.json()
        if not msgs:
            return out
        for m in msgs:
            for a in m.get('attachments', []):
                out[a['id']] = (a, m)
        before = msgs[-1]['id']


def main():
    dry = os.environ.get('DRY_RUN', '1') != '0'
    parent = os.environ['RECEIPT_ARCHIVE_FOLDER_ID']
    client = next(c for c in load_clients() if c.get('receipts'))
    sid = client['receipts']['sheet_id']
    svc = sheets_service()
    tab = main_tab(svc, sid)
    rows = svc.spreadsheets().values().get(spreadsheetId=sid, range=f"'{tab}'!A1:F").execute(num_retries=3).get('values', [])

    def put(cell, value):
        svc.spreadsheets().values().update(
            spreadsheetId=sid, range=f"'{tab}'!{cell}", valueInputOption='USER_ENTERED',
            body={'values': [[value]]}).execute(num_retries=3)

    fixed = 0
    for rownum, old, new in DATE_FIXES:
        cur = rows[rownum - 1][0] if len(rows) >= rownum and rows[rownum - 1] else ''
        if cur == old:
            if not dry:
                put(f'A{rownum}', new)
                rows[rownum - 1][0] = new
            fixed += 1
            print(f'date fix row {rownum}')
        else:
            print(f'date fix row {rownum}: skip (値が想定と違う)')

    atts = all_attachments(os.environ['RECEIPT_CHANNEL_ID'], os.environ['DISCORD_BOT_TOKEN'])
    print(f'discord attachments found: {len(atts)}')
    drive = None if dry else drive_service()
    moved, missing, failed = 0, [], []
    for i, r in enumerate(rows[1:], start=2):
        link = r[3] if len(r) > 3 else ''
        mt = URL_RE.match(link)
        if not mt:
            continue
        hit = atts.get(mt.group(1))
        if not hit:
            missing.append(i)
            continue
        a, m = hit
        if dry:
            moved += 1
            continue
        try:
            blob = requests.get(a['url'], timeout=60).content
            ts = datetime.datetime.fromisoformat(m['timestamp'].replace('Z', '+00:00')).astimezone(JST)
            store = (r[2] if len(r) > 2 else 'store').replace('/', '_')[:20]
            ext = os.path.splitext(a.get('filename', ''))[1] or '.jpg'
            fid = archive_image(drive, parent, ts.strftime('%Y/%m'),
                                f"{r[0] or 'nodate'}_{store}_{m['id']}{ext}", blob, a.get('content_type'))
            put(f'D{i}', f'https://drive.google.com/file/d/{fid}/view')
            moved += 1
        except Exception as e:  # noqa: BLE001
            failed.append(i)
            print(f'row {i} failed: {type(e).__name__}')
    print(f"{'DRY ' if dry else ''}date fixed {fixed} / archived {moved} / "
          f"not found in discord rows {missing} / failed rows {failed}")


if __name__ == '__main__':
    main()
