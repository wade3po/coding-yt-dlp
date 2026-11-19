"""Search and save landscape images using the existing Unsplash configuration."""
import json
import math
import os
from io import BytesIO

import requests
from PIL import Image

API = 'https://api.unsplash.com'
KEYWORDS = [
    (('山', '高峰', '豪情', '豪气', '壮志', '天地', '江山'), 'mountain landscape'),
    (('海', '浪', '港湾', '大海'), 'ocean coast landscape'),
    (('雨', '忧伤', '伤心', '失落', '孤独', '离别', '低落'), 'rain mist forest landscape'),
    (('雪', '冬', '寒'), 'snow winter mountain landscape'),
    (('秋', '枫'), 'autumn forest landscape'),
    (('春', '花', '桃'), 'spring flowers landscape'),
    (('星', '夜', '月'), 'stars night sky landscape'),
    (('日出', '黎明', '希望', '新生'), 'sunrise mountain landscape'),
    (('日落', '黄昏', '夕阳', '晚霞'), 'sunset landscape'),
    (('湖', '水', '江', '河'), 'lake river landscape'),
    (('森林', '树林', '树', '木'), 'forest landscape'),
    (('草', '原野', '田野'), 'meadow landscape'),
]


def _key():
    key = os.environ.get('UNSPLASH_ACCESS_KEY', '').strip()
    if key:
        return key
    env_path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'wechat-gzh', '.env')
    if os.path.isfile(env_path):
        with open(env_path, encoding='utf-8-sig') as f:
            for line in f:
                if line.strip().startswith('UNSPLASH_ACCESS_KEY='):
                    return line.strip().split('=', 1)[1].strip().strip('"\'')
    raise RuntimeError('未找到 Unsplash 配置，请设置 UNSPLASH_ACCESS_KEY 或检查相邻 wechat-gzh 项目的 .env')


def search_term(text):
    for words, query in KEYWORDS:
        if any(word in text for word in words):
            return query
    return 'nature landscape'


def download_landscapes(segments, total_duration, directory, log=print):
    """Return (start, duration, path); save photo credits alongside downloads."""
    os.makedirs(directory, exist_ok=True)
    # For very short videos, an exact 6–8 second split may be impossible.
    candidates = {max(1, math.floor(total_duration / 7)), max(1, math.ceil(total_duration / 7))}
    def fit_score(n):
        length = total_duration / n
        return (max(0, 6 - length, length - 8), abs(length - 7))
    count = min(candidates, key=fit_score)
    seconds = total_duration / count
    headers = {'Authorization': 'Client-ID ' + _key(), 'Accept-Version': 'v1'}
    cache, used, result, credits = {}, set(), [], []
    for i in range(count):
        start = i * seconds
        midpoint = start + seconds / 2
        segment = next((s for s in segments if s['start'] <= midpoint < s['end']), segments[-1])
        query = search_term(segment['text'])
        if query not in cache:
            response = requests.get(API + '/search/photos', headers=headers,
                                    params={'query': query, 'per_page': 30, 'orientation': 'landscape'}, timeout=20)
            response.raise_for_status()
            cache[query] = response.json().get('results', [])
        photos = cache[query]
        photo = next((p for p in photos if p['id'] not in used), None)
        if not photo:
            raise RuntimeError(f'风景图片不足（搜索词：{query}），请稍后重试或改用本地图片')
        used.add(photo['id'])
        # Unsplash asks clients to report each selected download.
        report = requests.get(photo['links']['download_location'], headers=headers, timeout=20)
        report.raise_for_status()
        image_response = requests.get(photo['urls']['raw'],
                                      params={'w': 1920, 'fit': 'max', 'q': 85, 'fm': 'jpg'}, timeout=30)
        image_response.raise_for_status()
        path = os.path.join(directory, f'{i+1:03d}_{photo["id"]}.jpg')
        with Image.open(BytesIO(image_response.content)) as image:
            image.convert('RGB').save(path, 'JPEG', quality=95)
        credits.append({'file': os.path.basename(path), 'query': query,
                        'photographer': photo['user']['name'],
                        'photographer_url': photo['user']['links']['html'],
                        'photo_url': photo['links']['html'], 'source': 'Unsplash'})
        result.append((start, seconds, path))
        log(f'🖼️ 风景 {i+1}/{count}：{query}，摄影师 {photo["user"]["name"]}')
    with open(os.path.join(directory, '图片来源.json'), 'w', encoding='utf-8') as f:
        json.dump(credits, f, ensure_ascii=False, indent=2)
    return result
