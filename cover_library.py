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


def search(source):
    source = normalize_source(source)
    # 用 Bing 图片搜索（无需 API Key）
    try:
        response = _session().get(
            'https://www.bing.com/images/search',
            params={'q': source + ' 书籍 电影 封面', 'form': 'HDRSC2', 'first': '1'},
            headers={
                'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
                'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
                'Referer': 'https://www.bing.com/',
            },
            timeout=15,
        )
        response.raise_for_status()
    except Exception as exc:
        raise RuntimeError('封面搜索请求失败，请检查网络连接') from exc

    import re as _re
    # 从 Bing 页面提取原图 URL（murl 字段）
    urls = _re.findall(r'"murl"\s*:\s*"(https?://[^"]+)"', response.text)
    if not urls:
        raise RuntimeError('未找到封面图片，请尝试其他关键词或手动上传')

    results = []
    now = time.time()
    with _lock:
        for token, item in list(_candidates.items()):
            if now - item['time'] > 1800:
                _candidates.pop(token, None)
        for url in urls:
            if len(results) >= 8:
                break
            parsed = urlparse(url)
            if parsed.scheme not in ('http', 'https'):
                continue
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
    with _session().get(url, timeout=20, stream=True) as response:
        response.raise_for_status()
        data = bytearray()
        for chunk in response.iter_content(65536):
            data.extend(chunk)
            if len(data) > MAX_BYTES:
                raise ValueError('图片超过 12MB')
    return save_image(source, data)
