#!/usr/bin/env python3
"""Claude での読み取りが3経路(Discord領収書・Drive領収書・請求書PDF)とも通るかの確認。
作り物の領収書画像と請求書PDFをその場で生成して読ませる(実データは使わない・シートにも書かない)。"""
import io
import sys
import types

from PIL import Image, ImageDraw, ImageFont


def sample(lines, fmt):
    im = Image.new('RGB', (900, 120 + 70 * len(lines)), 'white')
    d = ImageDraw.Draw(im)
    font = ImageFont.load_default(size=44)
    for i, line in enumerate(lines):
        d.text((40, 40 + 70 * i), line, fill='black', font=font)
    buf = io.BytesIO()
    im.save(buf, fmt)
    return buf.getvalue()


class FakeDrive:
    """main.extract / invoice.extract が呼ぶ files().get_media().execute() だけ真似る。"""
    def __init__(self, blob):
        self.blob = blob

    def files(self):
        return self

    def get_media(self, **_):
        return self

    def execute(self, **_):
        return self.blob


def main():
    import discord_intake
    import main as receipts
    import invoice
    ok = True
    rc = sample(['RECEIPT', 'Test Cafe Shibuya', '12/20', 'TOTAL  1,234 JPY (tax incl.)'], 'JPEG')
    pdf = sample(['INVOICE  No. INV-0042', 'From: Sample Design LLC', 'To: Example Inc.',
                  'Issue date: 2026-12-01', 'Due date: 2026-12-31',
                  'Web design fee', 'Subtotal 100,000  Tax 10,000', 'Total 110,000 JPY'], 'PDF')
    checks = [
        ('discord receipt', lambda: discord_intake.ocr(rc, 'image/jpeg', '2026-12-23'),
         lambda d: d.get('amount') == 1234 and str(d.get('date')) == '2026-12-20'),
        ('drive receipt', lambda: receipts.extract(FakeDrive(rc), {'id': 'x', 'mimeType': 'image/jpeg'}, ''),
         lambda d: d.get('amount') == 1234),
        ('invoice pdf', lambda: invoice.extract(FakeDrive(pdf), {'id': 'x', 'mimeType': 'application/pdf'}, ''),
         lambda d: d.get('total') == 110000 and d.get('invoice_number') == 'INV-0042'),
    ]
    for name, run, good in checks:
        try:
            d = run()
            res = 'OK' if good(d) else 'NG(値が想定と違う)'
            ok = ok and good(d)
            print(f'{name}: {res} {d}')
        except Exception as e:  # noqa: BLE001
            ok = False
            print(f'{name}: NG {type(e).__name__}: {str(e)[:200]}')
    sys.exit(0 if ok else 1)


if __name__ == '__main__':
    main()
