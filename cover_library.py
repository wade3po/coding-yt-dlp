"""Local selected-cover cache and non-AI image search."""
import hashlib
import html
import io
import json
import os
import re
import threading
import time
import unicodedata
import urllib.request
import uuid
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
from PIL import Image, ImageOps, UnidentifiedImageError

ROOT = Path(__file__).resolve().parent / '作品封面库'
TRANSITION_ROOT = Path(__file__).resolve().parent / '封面转场样片' / '素材封面'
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


def resolve_cover(source):
    """Use an explicitly selected cover first, or a matching local transition cover."""
    selected = cover_path(source)
    if selected.is_file():
        return selected
    title = normalize_source(source)
    matches = [p for p in TRANSITION_ROOT.glob('*.jpg')
               if p.is_file() and p.stem.partition('_')[2] == title]
    return matches[0] if len(matches) == 1 else selected


def _session():
    session = requests.Session()
    # 允许使用系统/环境代理：公司电脑能搜索、家里不能搜索时这一步很关键。
    session.trust_env = True
    try:
        proxies = urllib.request.getproxies()
        for scheme in ('http', 'https'):
            if proxies.get(scheme):
                session.proxies.setdefault(scheme, proxies[scheme])
    except Exception:
        pass
    session.headers.update({
        'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
        'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8',
        'Accept-Language': 'zh-CN,zh;q=0.9,en;q=0.8',
        # 不声明 br：当前环境没有 Brotli 解码器，声明后百度可能返回无法解析的响应。
        'Accept-Encoding': 'gzip, deflate',
    })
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


def _safe_bing_url(url):
    if not isinstance(url, str):
        return False
    try:
        parsed = urlparse(url)
        return (parsed.scheme == 'https' and parsed.username is None and parsed.password is None
                and parsed.port in (None, 443)
                and re.fullmatch(r'(?:tse[0-9]+(?:-mm\.cn|\.mm)|ts[0-9]+\.mm)\.bing\.net',
                                 parsed.hostname or '') is not None)
    except ValueError:
        return False


def _safe_book_url(url):
    if not isinstance(url, str):
        return False
    try:
        parsed = urlparse(url)
        host = parsed.hostname or ''
        return (parsed.scheme == 'https' and parsed.username is None and parsed.password is None
                and parsed.port in (None, 443)
                and (host in {'openlibrary.org', 'covers.openlibrary.org', 'archive.org', 'www.archive.org'}
                     or host.endswith('.archive.org')))
    except ValueError:
        return False


def _safe_cover_url(url):
    return _safe_thumbnail_url(url) or _safe_bing_url(url) or _safe_book_url(url)


def _append_unique(urls, values):
    for value in values:
        if value and value not in urls:
            urls.append(value)


def _search_baidu(session, source):
    urls = []
    for keyword in (source + ' 书籍 封面', source + ' 封面'):
        try:
            response = session.get(
                'https://image.baidu.com/search/acjson',
                params={'tn': 'resultjson_com', 'ipn': 'rj', 'ct': '201326592',
                        'fp': 'result', 'queryWord': keyword, 'cl': '2', 'lm': '-1',
                        'ie': 'utf-8', 'oe': 'utf-8', 'st': '-1', 'ic': '0',
                        'istype': '2', 'nc': '1', 'word': keyword, 'rn': '30',
                        'pn': '0', 'gsm': '1e'},
                headers={'Referer': 'https://image.baidu.com/'},
                timeout=(4, 10), allow_redirects=False,
            )
            response.raise_for_status()
            payload = json.loads(response.text, strict=False)
        except (requests.RequestException, ValueError, TypeError):
            continue
        # 百度在家用网络可能返回 antiFlag，或页面格式异常；继续尝试下一个关键词。
        if (not isinstance(payload, dict) or payload.get('antiFlag')
                or not isinstance(payload.get('data'), list)):
            continue
        _append_unique(urls, (item.get('thumbURL') for item in payload['data']
                              if isinstance(item, dict) and _safe_thumbnail_url(item.get('thumbURL'))))
        if urls:
            break
    return urls


def _search_bing(session, source):
    found = []
    # www.bing.com 在部分家用网络会被清空，cn.bing.com 通常仍可用。
    for host in ('https://cn.bing.com/images/search', 'https://www.bing.com/images/search'):
        try:
            response = session.get(
                host, params={'q': source + ' 书籍 封面', 'form': 'HDRSC2', 'first': '1'},
                timeout=(4, 10), allow_redirects=False,
            )
            response.raise_for_status()
            text = response.text
            # Bing 的 murl 常常是第三方原图，murl 存在时也不能跳过 Bing 缩略图。
            # tse*.bing.net 才是当前网络下稳定可取到的候选地址。
            found = re.findall(r'https://tse[^"\\\s<]+', text)
            if not found:
                found = re.findall(r'murl&quot;:&quot;(.*?)&quot;', text)
            if not found:
                found = re.findall(r'"murl"\s*:\s*"([^"]+)"', text)
            if found:
                break
        except requests.RequestException:
            continue
    urls = []
    for raw_url in found:
        # re.findall 可能把结尾的 &quot; 一起吃进来；先截断，再解码实体。
        raw_url = raw_url.split('&quot;', 1)[0].split('"', 1)[0]
        url = html.unescape(raw_url).replace('\\/', '/')
        if _safe_bing_url(url) and url not in urls:
            urls.append(url)
    return urls


def _search_openlibrary(session, source):
    # Open Library 对少于 3 个字符的中文查询直接返回 422，由调用方跳过即可。
    response = session.get(
        'https://openlibrary.org/search.json',
        params={'q': source, 'limit': 10},
        timeout=(4, 10), allow_redirects=False,
    )
    response.raise_for_status()
    payload = response.json()
    urls = []
    for doc in payload.get('docs', []):
        cover_id = doc.get('cover_i')
        if cover_id:
            urls.append(f'https://covers.openlibrary.org/b/id/{cover_id}-L.jpg')
    return urls


def search(source):
    source = normalize_source(source)
    session = _session()
    urls = []
    errors = []
    # 中文作品优先百度；百度反爬或空结果时继续 Bing 和 Open Library。
    for name, finder in (('百度', _search_baidu), ('Bing', _search_bing),
                         ('Open Library', _search_openlibrary)):
        try:
            _append_unique(urls, finder(session, source))
            if urls:
                break
        except Exception as exc:
            errors.append(f'{name}: {type(exc).__name__}')
    if not urls and len(errors) == 3:
        detail = '，'.join(errors)
        raise RuntimeError(f'封面搜索网络失败（{detail}），请检查网络或代理设置，也可以上传本地封面')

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
    if not _safe_cover_url(url):
        raise ValueError('封面来源不安全，请重新搜索')
    session = _session()
    for _ in range(3):
        response = session.get(url, timeout=20, stream=True, allow_redirects=False)
        try:
            if 300 <= response.status_code < 400:
                target = urljoin(url, response.headers.get('Location', ''))
                if not _safe_cover_url(target):
                    raise ValueError('封面地址跳转到不安全来源，请重新搜索')
                url = target
                continue
            response.raise_for_status()
            data = bytearray()
            for chunk in response.iter_content(65536):
                data.extend(chunk)
                if len(data) > MAX_BYTES:
                    raise ValueError('图片超过 12MB')
            return save_image(source, data)
        finally:
            response.close()
    raise ValueError('封面地址跳转次数过多，请重新搜索或上传图片')
