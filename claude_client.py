"""Claude での読み取り(領収書・請求書の共通部品)。ANTHROPIC_API_KEY があるときだけ使う。"""
import os
import time
import base64

import requests

CLAUDE_MODEL = os.environ.get('CLAUDE_OCR_MODEL', 'claude-haiku-5-5')
CLAUDE_IMAGE_MIMES = ('image/jpeg', 'image/png', 'image/webp', 'image/gif')


def claude_key():
    """登録されていれば API キー、無ければ空文字。前後の空白・引用符は落とす。"""
    return os.environ.get('ANTHROPIC_API_KEY', '').strip().strip('"\'')


def prep_image(blob, mime):
    """Claudeに渡せる形にそろえる(対応形式・約3.5MB以下)。大きい/HEICなどは長辺2000pxのJPEGに変換。"""
    if mime in CLAUDE_IMAGE_MIMES and len(blob) <= 3_500_000:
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


def nullable(props):
    """Gemini向けの properties を「読めなければ null」を許す形に直す(enum はそのまま)。"""
    out = {}
    for k, v in props.items():
        v = dict(v)
        if 'enum' not in v and isinstance(v.get('type'), str):
            v['type'] = [v['type'], 'null']
        out[k] = v
    return out


def claude_extract(blob, mime, prompt, props, tool_name='record'):
    """画像/PDF 1枚を読み、props の形の dict を返す。"""
    if mime == 'application/pdf':
        src = {'type': 'document', 'source': {'type': 'base64', 'media_type': 'application/pdf',
                                              'data': base64.b64encode(blob).decode()}}
    else:
        blob, mime = prep_image(blob, mime)
        src = {'type': 'image', 'source': {'type': 'base64', 'media_type': mime,
                                           'data': base64.b64encode(blob).decode()}}
    payload = {
        'model': CLAUDE_MODEL,
        'max_tokens': 1500,
        'tools': [{
            'name': tool_name,
            'description': '書類から読み取った内容を記録する',
            'input_schema': {'type': 'object', 'properties': nullable(props), 'required': list(props)},
        }],
        'tool_choice': {'type': 'tool', 'name': tool_name},
        'messages': [{'role': 'user', 'content': [
            src, {'type': 'text', 'text': prompt + f'\n\n結果は {tool_name} で記録して。'}]}],
    }
    r = None
    for attempt in range(4):
        r = requests.post('https://api.anthropic.com/v1/messages', json=payload, timeout=120, headers={
            'x-api-key': claude_key(), 'anthropic-version': '2023-06-01', 'content-type': 'application/json'})
        if r.status_code < 500 and r.status_code != 429:
            break
        time.sleep(2 ** attempt)
    if r.status_code != 200:
        raise RuntimeError(f'Claude API {r.status_code}: {r.text[:200]}')
    for block in r.json().get('content', []):
        if block.get('type') == 'tool_use':
            return block['input']
    raise RuntimeError('Claude API: 読み取り結果が返らなかった')
