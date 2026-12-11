from __future__ import annotations
import os
import re
import json
import time
import logging
import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
from typing import Dict, Any, Optional, List
import requests
from atomic_io import atomic_write_json as _shared_atomic_write_json, get_json_data_timestamp

logger = logging.getLogger(__name__)

BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BACKEND_DIR, "data")
FRONTEND_PUBLIC_DIR = os.path.abspath(os.path.join(BACKEND_DIR, "..", "frontend", "public"))

LOTTERY_CACHE_FILE = os.path.join(DATA_DIR, "vancouver_lottery_cache.json")
FRONTEND_LOTTERY_CACHE_FILE = os.path.join(FRONTEND_PUBLIC_DIR, "vancouver_lottery_cache.json")

# In-memory cache (TTL: 12 hours = 43200 seconds) with multi-worker disk mtime sync
_lottery_cache: Dict[str, Any] = {
    "timestamp": 0.0,
    "disk_mtime": 0.0,
    "data": None,
}

# 卑詩省常年固定太平洋時間 (PCT = UTC-7)
PCT_TZ = timezone(timedelta(hours=-7))

LOTTOLORE_URLS: Dict[str, str] = {
    "SIX49": "https://www.lottolore.com/lotto649.html",
    "BC49": "https://www.lottolore.com/bc49.html",
    "LMAX": "https://www.lottolore.com/lottomax.html",
    "DGRD": "https://www.lottolore.com/dailygn.html",
}

_BROWSER_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/133.0.0.0 Safari/537.36",
    "Accept": "text/html,application/json,text/plain,*/*",
}


def get_vancouver_now() -> datetime:
    return datetime.now(PCT_TZ)


def _atomic_write_json(target_path: str, payload: Any) -> None:
    _shared_atomic_write_json(target_path, payload, indent=2, prefix=".lottery_", suffix=".tmp", fsync=True)


def calculate_next_draw_date(draw_days: list[int]) -> str:
    """
    計算下次開彩日期 (以溫哥華當地時間 PCT 計算)。
    draw_days: 0=Mon, 1=Tue, 2=Wed, 3=Thu, 4=Fri, 5=Sat, 6=Sun
    開彩截止時間一般為晚上 19:30。若當天是開彩日且時間在 19:30 前，下次開彩為今日；否則計算下個開彩日。
    """
    now = get_vancouver_now()
    cur_weekday = now.weekday()

    if cur_weekday in draw_days and (now.hour < 19 or (now.hour == 19 and now.minute < 30)):
        target = now
    else:
        for offset in range(1, 8):
            next_day = now + timedelta(days=offset)
            if next_day.weekday() in draw_days:
                target = next_day
                break
        else:
            target = now + timedelta(days=1)

    weekday_names = ["週一", "週二", "週三", "週四", "週五", "週六", "週日"]
    return f"{target.strftime('%Y-%m-%d')} ({weekday_names[target.weekday()]})"


def _format_draw_date(raw_date: str) -> str:
    """Convert 'December 9, 2026' -> 'Dec 09, 2026' matching PlayNow display format."""
    cleaned = re.sub(r"\s+", " ", (raw_date or "").strip())
    for fmt in ("%B %d, %Y", "%b %d, %Y"):
        try:
            dt = datetime.strptime(cleaned, fmt)
            return dt.strftime("%b %d, %Y")
        except ValueError:
            continue
    return cleaned


def _extract_bc_extra(block: str) -> List[int]:
    """Extract the 4 BC Extra numbers from a LottoLore draw block (supports all 3 table layouts)."""
    # Layout A (649 / Lotto Max): <td>...BC Extra...</td><td>34</td><td>68</td><td>69</td><td>87</td></tr>
    m_inline = re.search(r"BC\s*Extra(.*?)</tr>", block, re.I | re.S)
    if m_inline:
        cells = re.findall(r"<td[^>]*>(.*?)</td>", m_inline.group(1), re.I | re.S)
        nums = [int(re.sub(r"\D", "", c)) for c in cells if re.fullmatch(r"\s*\d{1,2}\s*", re.sub(r"<[^>]+>", "", c))]
        if len(nums) == 4:
            return nums

    # Layout B (BC49) & Layout C (Daily Grand): BC Extra header row followed by <tr> containing 4 trailing 1-2 digit cells
    m_hdr = re.search(r"BC\s*Extra.*?</tr>\s*<tr[^>]*>(.*?)</tr>", block, re.I | re.S)
    if m_hdr:
        cells = re.findall(r"<td[^>]*>(.*?)</td>", m_hdr.group(1), re.I | re.S)
        plain_cells = [re.sub(r"<[^>]+>", "", c).strip() for c in cells]
        trailing_2d = [int(c) for c in plain_cells[-4:] if re.fullmatch(r"\d{1,2}", c)]
        if len(trailing_2d) == 4:
            return trailing_2d
    return []


def _parse_lottolore_game(game_key: str, html: str) -> Optional[Dict[str, Any]]:
    """Parse the latest draw block from a LottoLore game page into PlayNow-compatible schema."""
    hdr_matches = list(
        re.finditer(
            r"(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun),\s+([A-Z][a-z]+\s+\d{1,2},\s+\d{4})\s*-\s*</font>\s*<font[^>]*>([^<]+)</font>",
            html,
            re.I,
        )
    )
    if not hdr_matches:
        return None

    first_m = hdr_matches[0]
    draw_date = _format_draw_date(first_m.group(1))
    block_start = first_m.end()
    block_end = hdr_matches[1].start() if len(hdr_matches) > 1 else len(html)
    block = html[block_start:block_end]

    # First table right after header holds main draw numbers + Bonus / GN
    tbl_m = re.search(r"<table[^>]*>(.*?)</table>", block, re.I | re.S)
    if not tbl_m:
        return None

    cells = re.findall(r"<td[^>]*>(.*?)</td>", tbl_m.group(1), re.I | re.S)
    draw_nbrs: List[int] = []
    bonus_nbr: Optional[int] = None
    for cell in cells:
        txt = re.sub(r"<[^>]+>", "", cell).strip()
        if re.fullmatch(r"\d{1,2}", txt):
            draw_nbrs.append(int(txt))
        else:
            bm = re.search(r"(?:Bonus|GN)\s*(\d{1,2})", txt, re.I)
            if bm:
                bonus_nbr = int(bm.group(1))

    expected_main = {"SIX49": 6, "BC49": 6, "LMAX": 7, "DGRD": 5}[game_key]
    if len(draw_nbrs) != expected_main or bonus_nbr is None:
        return None

    extra_nbrs = _extract_bc_extra(block)

    entry: Dict[str, Any] = {
        "drawNbr": None,
        "drawDate": draw_date,
        "drawNbrs": draw_nbrs,
        "bonusNbr": bonus_nbr,
        "extraNbrs": extra_nbrs,
        "bonusDraws": [],
        "gpNumbers": None,
        "source": "LottoLore (BCLC / ILC Official Draw Results)",
    }

    # Lotto 6/49 Gold Ball / Guaranteed Prize Draw
    if game_key == "SIX49":
        next_gold_amt: Optional[float] = None
        m_est = re.search(r"Gold\s+Ball\s*-\s*\$([\d,]+)", html[: first_m.start()], re.I)
        if m_est:
            try:
                next_gold_amt = float(m_est.group(1).replace(",", ""))
            except ValueError:
                next_gold_amt = None

        gp_m = re.search(r"Guaranteed\s+Prize\s+Draw.*?<table[^>]*>(.*?)</table>", block, re.I | re.S)
        if gp_m:
            gp_txt = re.sub(r"<[^>]+>", " ", gp_m.group(1))
            gp_txt = re.sub(r"\s+", " ", gp_txt).strip()
            code_m = re.search(r"(\d{8})-(\d{2})", gp_txt)
            is_gold = "gold ball" in gp_txt.lower()
            prize_m = re.search(r"\$[\d,\.]+\s*(?:MILLION)?", gp_txt, re.I)
            prize_desc = prize_m.group(0).strip() if prize_m else ("$1,000,000.00" if not is_gold else "$10,000,000.00")

            # Compute official 30-ball Gold Ball pool progression ($10M base + $2M per white ball drawn)
            gold_prize = next_gold_amt if (next_gold_amt and next_gold_amt >= 10_000_000) else 10_000_000.0
            if is_gold:
                # Parse won Gold Ball prize if shown (e.g. "$14 MILLION")
                m_won = re.search(r"\$([\d,\.]+)\s*MILLION", prize_desc, re.I)
                if m_won:
                    try:
                        gold_prize = float(m_won.group(1).replace(",", "")) * 1_000_000.0
                    except ValueError:
                        pass
                white_drawn = max(0, min(29, int(round((gold_prize - 10_000_000.0) / 2_000_000.0))))
                gold_drawn = 1
                nth_drawn = min(30, white_drawn + 1)
            else:
                # Next draw's estimated Gold Ball reflects white balls already drawn in this cycle
                white_drawn = max(1, min(29, int(round((gold_prize - 10_000_000.0) / 2_000_000.0))))
                gold_drawn = 0
                nth_drawn = white_drawn

            digits = [int(ch) for ch in (code_m.group(1) + code_m.group(2))] if code_m else []
            entry["gpNumbers"] = [
                {
                    "prizeDesc": prize_desc,
                    "whiteBallPrizeAmount": 1000000.0,
                    "goldBallPrizeAmount": gold_prize,
                    "goldBallDrawn": is_gold,
                    "whiteBallsDrawn": white_drawn,
                    "goldBallsDrawn": gold_drawn,
                    "nthBallDrawn": nth_drawn,
                    "startingBallTotal": 30,
                    "drawNbrs": digits,
                }
            ]

    # Lotto Max Maxmillions ($1,000,000 bonus draws, excluding $100k Max Plus)
    if game_key == "LMAX":
        mm_m = re.search(r"Max\s*Millions\s*Numbers.*?<table[^>]*>(.*?)</table>", block, re.I | re.S)
        if mm_m:
            mm_txt = re.sub(r"<[^>]+>", "\n", mm_m.group(1))
            bonus_sets: List[List[int]] = []
            for line in mm_txt.splitlines():
                nums = [int(x) for x in re.findall(r"\b\d{1,2}\b", line)]
                if len(nums) == 7:
                    bonus_sets.append(nums)
            entry["bonusDraws"] = bonus_sets

    return entry


def _fetch_from_lottolore() -> Optional[Dict[str, Any]]:
    """Fetch all 4 Canadian/BC lotteries concurrently from LottoLore."""
    def _get_one(item: tuple[str, str]) -> tuple[str, Optional[Dict[str, Any]]]:
        key, url = item
        try:
            r = requests.get(url, headers=_BROWSER_HEADERS, timeout=12)
            if r.status_code == 200 and len(r.text) > 500:
                return key, _parse_lottolore_game(key, r.text)
        except Exception as exc:
            logger.warning(f"[LotteryService] LottoLore fetch error for {key}: {exc}")
        return key, None

    raw_draws: Dict[str, Any] = {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        for k, parsed in pool.map(_get_one, LOTTOLORE_URLS.items()):
            if parsed:
                raw_draws[k] = parsed

    if len(raw_draws) >= 2 and "SIX49" in raw_draws:
        return raw_draws
    return None


def enrich_lottery_data(raw_data: Dict[str, Any]) -> Dict[str, Any]:
    """
    為 4 款彩種計算下次開彩日期並結構化輸出。
    """
    if not isinstance(raw_data, dict):
        return {}

    schedules = {
        "SIX49": [2, 5],      # 週三及六晚上
        "BC49": [2, 5],       # 週三及六晚上
        "LMAX": [1, 4],       # 週二及五晚上
        "DGRD": [0, 3],       # 週一及四晚上
    }

    result = {
        "success": True,
        "updated_at": get_vancouver_now().isoformat(),
        "draws": {},
    }

    for key in ["SIX49", "BC49", "LMAX", "DGRD"]:
        item = raw_data.get(key)
        if isinstance(item, dict):
            enriched_item = dict(item)
            enriched_item["nextDrawDate"] = calculate_next_draw_date(schedules.get(key, [2, 5]))
            result["draws"][key] = enriched_item

    return result


def load_disk_cache() -> Optional[Dict[str, Any]]:
    for path in [LOTTERY_CACHE_FILE, FRONTEND_LOTTERY_CACHE_FILE]:
        if os.path.exists(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                    if isinstance(data, dict) and data.get("draws"):
                        return data
            except Exception:
                pass
    return None


def fetch_lottery_latest(force: bool = False) -> Dict[str, Any]:
    """
    取得最新開彩號碼 (每 12 小時更新一次)：
    1. 優先嘗試 PlayNow 官方 JSON API；若遇防爬頁或無 JSON，自動切換至 LottoLore 即時開彩頁 (支援 SIX49/BC49/LMAX/DGRD + BC Extra + 金白球 + Maxmillions)。
    2. 支援多 Gunicorn Worker 磁碟 mtime 同步與 JSON 內部 updated_at 新鮮度判定。
    """
    global _lottery_cache
    now = time.time()
    LOTTERY_TTL = 43200  # 12 小時

    disk_mtime = 0.0
    if os.path.exists(LOTTERY_CACHE_FILE):
        try:
            disk_mtime = os.path.getmtime(LOTTERY_CACHE_FILE)
        except OSError:
            disk_mtime = 0.0

    # 1. 記憶體快取 (若其他 worker 已寫入新檔則自動重載)
    if (
        not force
        and _lottery_cache["data"]
        and (now - _lottery_cache["timestamp"] < LOTTERY_TTL)
        and (disk_mtime <= _lottery_cache["disk_mtime"])
    ):
        return _lottery_cache["data"]

    # 2. 磁碟快取 (以 JSON 內部 updated_at 判斷實際新鮮度)
    disk_data = load_disk_cache()
    if not force and disk_data:
        try:
            data_ts = get_json_data_timestamp(file_path=LOTTERY_CACHE_FILE, data=disk_data) or 0.0
            if now - data_ts < LOTTERY_TTL:
                _lottery_cache["data"] = disk_data
                _lottery_cache["timestamp"] = data_ts
                _lottery_cache["disk_mtime"] = disk_mtime
                return disk_data
        except Exception:
            pass

    raw_data: Optional[Dict[str, Any]] = None

    # 3A. 優先嘗試 PlayNow 官方 JSON API
    playnow_url = "https://www.playnow.com/services2/lotto/draw/latest/"
    playnow_headers = {
        **_BROWSER_HEADERS,
        "Accept": "application/json, text/plain, */*",
        "Referer": "https://www.playnow.com/lottery/",
        "Origin": "https://www.playnow.com",
    }
    try:
        resp = requests.get(playnow_url, headers=playnow_headers, timeout=6)
        ctype = resp.headers.get("Content-Type", "").lower()
        if resp.status_code == 200 and "json" in ctype:
            cand = resp.json()
            if isinstance(cand, dict) and "SIX49" in cand:
                raw_data = cand
    except Exception as e:
        logger.debug(f"PlayNow JSON endpoint unavailable: {e}")

    # 3B. 自動備援：LottoLore 即時加拿大官方開彩結果 (SIX49 / BC49 / LMAX / DGRD)
    if not raw_data:
        raw_data = _fetch_from_lottolore()

    if raw_data:
        # 若有任一彩種暫時缺漏，沿用舊快取該彩種以免畫面空白
        if disk_data and isinstance(disk_data.get("draws"), dict):
            for k in ("SIX49", "BC49", "LMAX", "DGRD"):
                if k not in raw_data and k in disk_data["draws"]:
                    raw_data[k] = disk_data["draws"][k]

        enriched = enrich_lottery_data(raw_data)
        new_mtime = now
        try:
            _atomic_write_json(LOTTERY_CACHE_FILE, enriched)
            new_mtime = os.path.getmtime(LOTTERY_CACHE_FILE)
            if os.path.exists(FRONTEND_PUBLIC_DIR):
                _atomic_write_json(FRONTEND_LOTTERY_CACHE_FILE, enriched)
        except Exception as e:
            logger.warning(f"Failed to persist lottery cache: {e}")

        _lottery_cache["data"] = enriched
        _lottery_cache["timestamp"] = now
        _lottery_cache["disk_mtime"] = new_mtime
        return enriched

    # 4. 若所有來源暫時不可達，回傳既有磁碟快取但 10 分鐘後自動重試 (避免鎖死 12 小時)
    if disk_data:
        _lottery_cache["data"] = disk_data
        _lottery_cache["timestamp"] = now - LOTTERY_TTL + 600
        _lottery_cache["disk_mtime"] = disk_mtime
        return disk_data

    return {"success": False, "draws": {}, "error": "無法連線彩票開彩資料來源"}


async def run_lottery_background_loop():
    """
    OCI 後台 24/7 自動排程預熱快取 (每 12 小時更新 1 次)。
    """
    print("🎱 [LotteryService] 官方彩票最新開彩背景定時快取服務啟動 (12 小時週期)...")
    loop = asyncio.get_event_loop()
    try:
        await loop.run_in_executor(None, fetch_lottery_latest, False)
    except Exception as e:
        logger.warning(f"Lottery initial warm-up failed: {e}")

    while True:
        try:
            await asyncio.sleep(43200)  # 12 小時
            await loop.run_in_executor(None, fetch_lottery_latest, True)
        except Exception as e:
            logger.warning(f"⚠️ [LotteryService] 背景彩票更新失敗: {e}")
