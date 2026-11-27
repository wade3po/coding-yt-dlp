"""Local selected-cover cache and non-AI image search."""
import hashlib
import io
import json
import os
import re
import threading
import time
import unicodedata
import uuid
from pathlib import Path
from urllib.parse import urlparse

import requests
from PIL import Image, ImageOps, UnidentifiedImageError

ROOT = Path(__file__).resolve().parent / '作品封面库'
MAX_BYTES = 12 * 1024 * 1024
_candidates = {}
_lock = threading.Lock()


def normalize_source(source):
    if not isinstance(source, str):
        raise ValueError('缺少作品出处')
    source = unicodedata.normalize('NFKC', source).strip().strip('《》〈〉「」『』 ').strip()
    if not source or len(source) > 200:
        raise ValueError('作品出处不能为空或超过 200 字')
    return source


def cover_path(source):
    key = hashlib.sha256(normalize_source(source).encode('utf-8')).hexdigest()
    return ROOT / (key + '.jpg')


def _session():
    session = requests.Session()
    session.trust_env = False
    session.headers.update({'User-Agent': 'Mozilla/5.0'})
    return session


def _safe_thumbnail_url(url):
    if not isinstance(url, str):
        return False
    try:
        parsed = urlparse(url)
        return (parsed.scheme == 'https' and parsed.username is None and parsed.password is None
                and parsed.port in (None, 443)
                and re.fullmatch(r'img[0-9]+\.baidu\.com', parsed.hostname or '') is not None)
    except ValueError:
        return False


def search(source):
    source = normalize_source(source)
    urls = []
    received_valid_response = False
    for keyword in (source + ' 书籍 封面', source + ' 作品 封面'):
        try:
            response = _session().get(
                'https://image.baidu.com/search/acjson',
                params={'tn': 'resultjson_com', 'word': keyword, 'rn': 20, 'pn': 0},
                timeout=15, allow_redirects=False)
            if 300 <= response.status_code < 400:
                raise ValueError('unexpected redirect')
            response.raise_for_status()
            payload = json.loads(response.text, strict=False)
            if not isinstance(payload, dict) or not isinstance(payload.get('data'), list):
                raise ValueError('invalid search response')
            received_valid_response = True
            urls = [item.get('thumbURL') for item in payload['data'] if isinstance(item, dict)]
            urls = list(dict.fromkeys(url for url in urls if _safe_thumbnail_url(url)))
            if urls:
                break
        except (requests.RequestException, ValueError, TypeError):
            continue
    if not received_valid_response:
        raise RuntimeError('封面搜索暂时不可用，请稍后重试或上传本地封面')

    results = []
    now = time.time()
    with _lock:
        for token, item in list(_candidates.items()):
            if now - item['time'] > 1800:
                _candidates.pop(token, None)
        for url in urls:
            if len(results) >= 8:
                break
            token = uuid.uuid4().hex
            _candidates[token] = {'url': url, 'source': source, 'time': now}
            results.append({'token': token, 'url': url})
    return results


def save_image(source, data):
    source = normalize_source(source)
    if not data or len(data) > MAX_BYTES:
        raise ValueError('图片为空或超过 12MB')
    try:
        with Image.open(io.BytesIO(data)) as image:
            if image.width * image.height > 40000000 or min(image.size) < 100:
                raise ValueError('图片尺寸不合适，请选择清晰的封面')
            image = ImageOps.exif_transpose(image).convert('RGB')
            image.thumbnail((2400, 2400))
            ROOT.mkdir(parents=True, exist_ok=True)
            dest = cover_path(source)
            temporary = ROOT / (uuid.uuid4().hex + '.tmp')
            try:
                image.save(temporary, 'JPEG', quality=94)
                os.replace(temporary, dest)
            finally:
                if temporary.exists():
                    temporary.unlink()
    except (UnidentifiedImageError, OSError) as exc:
        raise ValueError('无法读取图片，请选择有效的封面图片') from exc
    return dest


def save_candidate(source, token):
    source = normalize_source(source)
    with _lock:
        item = _candidates.get(token)
        if not item or item['source'] != source or time.time() - item['time'] > 1800:
            raise ValueError('搜索结果已失效，请重新查找')
        url = item['url']
    if not _safe_thumbnail_url(url):
        raise ValueError('封面来源不安全，请重新搜索')
    with _session().get(url, timeout=20, stream=True, allow_redirects=False) as response:
        if 300 <= response.status_code < 400:
            raise ValueError('封面地址已跳转，请重新搜索或上传图片')
        response.raise_for_status()
        data = bytearray()
        for chunk in response.iter_content(65536):
            data.extend(chunk)
            if len(data) > MAX_BYTES:
                raise ValueError('图片超过 12MB')
    return save_image(source, data)
