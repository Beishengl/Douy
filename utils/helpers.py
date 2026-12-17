import os
import re
import random
import asyncio
from datetime import datetime
from typing import List, Dict, Any, Optional
from urllib.parse import urlparse, parse_qs


def get_timestamp() -> int:
    return int(datetime.now().timestamp())


def ensure_dir(path: str) -> str:
    os.makedirs(path, exist_ok=True)
    return path


def format_time(timestamp: int) -> str:
    return datetime.fromtimestamp(timestamp).strftime('%Y-%m-%d %H:%M:%S')


def safe_str(value: Any, default: str = '') -> str:
    if value is None or value == '' or str(value).lower() in ('nan', 'none', 'null'):
        return default
    return str(value).strip().replace('\n', ' ').replace('\r', ' ')


def safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(value) if value is not None else default
    except (ValueError, TypeError):
        return default


def jitter_delay(base: float, ratio: float = 0.3) -> float:
    """返回 base ± ratio 的随机延迟，模拟人类行为。
    
    例: base=1.0, ratio=0.3 → 返回 0.7~1.3
    """
    return base + random.uniform(-base * ratio, base * ratio)


async def sleep_jitter(base: float, ratio: float = 0.3):
    """随机抖动等待，替代 asyncio.sleep(delay)。"""
    if base is None:
        base = 1.0
    await asyncio.sleep(jitter_delay(base, ratio))


_URL_RE = re.compile(r'https?://[^\s\'"<>\]）)]+')
_AWEME_PATH_RE = re.compile(r'/(?:video|note|slides|share/video)/(\d{10,25})')


def extract_first_url(text: str) -> Optional[str]:
    """从文本或分享文案中提取第一个 HTTP(S) URL。"""
    if not text:
        return None
    m = _URL_RE.search(text.strip())
    return m.group(0).rstrip('.,;!！。，；') if m else None


def extract_aweme_id_from_text(text: str) -> Optional[str]:
    """从视频 ID、标准抖音视频链接或包含 modal_id 的 URL 中提取 aweme_id。"""
    if not text:
        return None
    cleaned = text.strip()
    if cleaned.isdigit() and 10 <= len(cleaned) <= 25:
        return cleaned

    url = extract_first_url(cleaned) or cleaned
    m = _AWEME_PATH_RE.search(url)
    if m:
        return m.group(1)

    parsed = urlparse(url)
    qs = parse_qs(parsed.query)
    for key in ('modal_id', 'aweme_id', 'item_ids', 'vid'):
        vals = qs.get(key)
        if vals and vals[0].isdigit():
            return vals[0]
    return None
