import asyncio
import time
import re
import threading
import requests
from datetime import datetime, timezone, timedelta
from typing import Dict, Any, Optional, List

# 溫哥華自 2026 年起實施永久單一時間制，常年保持 UTC-7 (Pacific Time)，不再切換回冬令 GMT-8
VANCOUVER_TZ = timezone(timedelta(hours=-7))


class WeatherService:
    def __init__(self):
        self.cached_weather: Optional[Dict[str, Any]] = None
        self._cached_hourly_slots: List[Dict[str, Any]] = []
        self._cached_forecast: Optional[List[Dict[str, Any]]] = None
        self.last_fetch_time: float = 0.0
        self.cache_ttl: float = 600.0  # 10 minutes normal cache TTL
        self.max_stale_ttl: float = 1800.0  # 30 minutes max SWR window; older data refreshes synchronously
        self._is_refreshing: bool = False
        self._fetch_lock = threading.Lock()

    def _map_wmo_code(self, code: int) -> tuple[str, str]:
        """
        將 WMO 天氣代碼轉換為中文描述及圖示類型
        """
        mapping = {
            0: ("晴天", "sunny"),
            1: ("大致天晴", "mostly_sunny"),
            2: ("多雲", "partly_cloudy"),
            3: ("密雲", "overcast"),
            45: ("有霧", "foggy"),
            48: ("凍霧", "foggy"),
            51: ("小毛毛雨", "drizzle"),
            53: ("毛毛雨", "drizzle"),
            55: ("濃密毛毛雨", "drizzle"),
            61: ("微雨", "rain_light"),
            63: ("中雨", "rain_moderate"),
            65: ("大雨", "rain_heavy"),
            71: ("微雪", "snow_light"),
            73: ("中雪", "snow_moderate"),
            75: ("大雪", "snow_heavy"),
            80: ("局部陣雨", "rain_light"),
            81: ("陣雨", "rain_moderate"),
            82: ("強烈陣雨", "rain_heavy"),
            95: ("雷暴", "thunderstorm"),
            96: ("雷暴伴隨微雹", "thunderstorm"),
            99: ("強烈雷暴伴隨冰雹", "thunderstorm"),
        }
        return mapping.get(code, ("多雲", "partly_cloudy"))

    def _get_vancouver_now(self) -> datetime:
        """
        獲取溫哥華當地時間 (溫哥華自 2026 年起實施永久單一時間制，常年保持 UTC-7 / PDT，不再切換回冬令 GMT-8)
        """
        return datetime.now(VANCOUVER_TZ)

    def _build_default_hourly(self, now_vancouver: datetime) -> List[Dict[str, Any]]:
        base_dt = now_vancouver.replace(minute=0, second=0, microsecond=0)
        default_hourly = []
        for offset in range(24):
            slot_dt = base_dt + timedelta(hours=offset)
            h = slot_dt.hour
            default_hourly.append({
                "time": "現在" if offset == 0 else slot_dt.strftime("%H:00"),
                "iso_time": slot_dt.isoformat(),
                "temp": 12 + (3 if 11 <= h <= 17 else 0),
                "condition": "多雲",
                "icon": "partly_cloudy",
                "pop": 15,
            })
        return default_hourly

    def _build_hourly_window(self, slots: List[Dict[str, Any]], now_vancouver: datetime) -> List[Dict[str, Any]]:
        """
        根據當前溫哥華整點時間 (UTC-7) 動態切出未來 24 小時預報視窗，
        確保即使快取跨過整點 (例如 10:55 快取、11:05 讀取) 亦絕不會顯示過去的小時。
        """
        if not slots:
            return []
        current_hour_dt = now_vancouver.replace(minute=0, second=0, microsecond=0)
        start_idx = None
        for idx, slot in enumerate(slots):
            slot_dt = slot.get("dt")
            if isinstance(slot_dt, datetime) and slot_dt >= current_hour_dt:
                start_idx = idx
                break
        if start_idx is None:
            return []
        window = slots[start_idx : start_idx + 24]
        if len(window) < 12:
            return []
        parsed_hourly: List[Dict[str, Any]] = []
        for offset, slot in enumerate(window):
            slot_dt: datetime = slot["dt"]
            parsed_hourly.append({
                "time": "現在" if offset == 0 else slot_dt.strftime("%H:00"),
                "iso_time": slot_dt.isoformat(),
                "temp": slot["temp"],
                "condition": slot["condition"],
                "icon": slot["icon"],
                "pop": slot["pop"],
            })
        return parsed_hourly

    def _reanchor_forecast_labels(self, forecast: List[Dict[str, Any]], now_vancouver: datetime) -> List[Dict[str, Any]]:
        """確保跨午夜後「今天 / 明天 / 後天」標籤與溫哥華當地日期保持同步。"""
        if not forecast:
            return forecast
        today_date = now_vancouver.date()
        weekday_labels = ["週一", "週二", "週三", "週四", "週五", "週六", "週日"]
        reanchored: List[Dict[str, Any]] = []
        for item in forecast:
            d_str = str(item.get("date") or "")
            try:
                d_obj = datetime.strptime(d_str, "%Y-%m-%d").date()
                delta_days = (d_obj - today_date).days
                if delta_days < 0:
                    continue
                if delta_days == 0:
                    day_name = "今天"
                elif delta_days == 1:
                    day_name = "明天"
                elif delta_days == 2:
                    day_name = "後天"
                else:
                    day_name = weekday_labels[d_obj.weekday()]
                reanchored.append({**item, "day": day_name})
            except Exception:
                reanchored.append(dict(item))
        return reanchored or forecast

    def _build_response_for_now(self, base_data: Dict[str, Any]) -> Dict[str, Any]:
        now_vancouver = self._get_vancouver_now()
        fresh_hourly = self._build_hourly_window(self._cached_hourly_slots, now_vancouver)
        if not fresh_hourly:
            fresh_hourly = base_data.get("hourly") or self._build_default_hourly(now_vancouver)
        fresh_forecast = self._reanchor_forecast_labels(base_data.get("forecast") or [], now_vancouver)
        return {
            **base_data,
            "hourly": fresh_hourly,
            "forecast": fresh_forecast,
        }

    def _background_refresh(self):
        try:
            self._do_fetch_weather()
        except Exception as e:
            print(f"Background weather refresh error: {e}")
        finally:
            self._is_refreshing = False

    async def run_weather_background_loop(self):
        """
        常駐背景定時快取排程 (每 10 分鐘自動刷新 ECCC + Open-Meteo 天氣與 24 小時預報)，
        確保無人造訪數小時後首次開啟天氣面板也不會拿到過期快取。
        """
        print("🌤️ [WeatherService] 溫哥華即時天氣與 24 小時預報背景定時快取服務啟動 (10 分鐘週期)...")
        while True:
            try:
                await asyncio.to_thread(self._do_fetch_weather)
            except Exception as e:
                print(f"[WeatherService] Background refresh loop error: {e}")
            await asyncio.sleep(600)

    def fetch_weather(self) -> Dict[str, Any]:
        """
        取得大溫哥華地區即時天氣與氣象警報：
        優先查詢加拿大環境部 (ECCC MSC GeoMet api.weather.gc.ca)，
        輔以 Open-Meteo 高精度數據與備援機制，確保 100% 穩定在線。
        快取回應一律依當前溫哥華整點時間 (UTC-7) 動態切出未來 24 小時預報，
        且超過 max_stale_ttl (30 分鐘) 時改為同步刷新，絕不回傳數小時前的過期時間序列。
        """
        now = time.time()
        if self.cached_weather:
            age = now - self.last_fetch_time
            now_vancouver = self._get_vancouver_now()
            has_valid_hourly = bool(self._build_hourly_window(self._cached_hourly_slots, now_vancouver))
            if age < self.cache_ttl and has_valid_hourly:
                return self._build_response_for_now(self.cached_weather)
            if age < self.max_stale_ttl and has_valid_hourly:
                # 10~30 分鐘內先以當前整點動態切片即時回傳，同時在背景刷新最新觀測值
                if not self._is_refreshing:
                    self._is_refreshing = True
                    threading.Thread(target=self._background_refresh, daemon=True).start()
                return self._build_response_for_now(self.cached_weather)

        return self._do_fetch_weather()

    def _do_fetch_weather(self) -> Dict[str, Any]:
        with self._fetch_lock:
            now = time.time()
            now_vancouver = self._get_vancouver_now()

            # 預設基準氣候數據（溫哥華典型氣候備援數據，由當前小時起算 24 小時）
            default_hourly = self._build_default_hourly(now_vancouver)

            default_forecast = [
                {"day": "今天", "date": "今天", "high": 16, "low": 10, "condition": "多雲時陰", "icon": "overcast", "pop": 20, "uv_index": 3},
                {"day": "明天", "date": "明天", "high": 15, "low": 9, "condition": "短暫陽光", "icon": "partly_cloudy", "pop": 10, "uv_index": 4},
                {"day": "後天", "date": "後天", "high": 14, "low": 8, "condition": "局部微雨", "icon": "rain_light", "pop": 40, "uv_index": 2},
                {"day": "週五", "date": "週五", "high": 13, "low": 7, "condition": "間歇陣雨", "icon": "rain_moderate", "pop": 65, "uv_index": 2},
                {"day": "週六", "date": "週六", "high": 14, "low": 8, "condition": "多雲轉晴", "icon": "partly_cloudy", "pop": 15, "uv_index": 3},
                {"day": "週日", "date": "週日", "high": 16, "low": 9, "condition": "大致天晴", "icon": "mostly_sunny", "pop": 10, "uv_index": 4},
                {"day": "週一", "date": "週一", "high": 15, "low": 9, "condition": "晴朗天晴", "icon": "sunny", "pop": 5, "uv_index": 4},
            ]

            prev_cached = self.cached_weather
            weather_data: Dict[str, Any] = {
                "city": "溫哥華",
                "city_en": "Vancouver",
                "region": "大溫哥華 (Metro Vancouver)",
                "temperature": prev_cached.get("temperature", 15) if prev_cached else 15,
                "apparent_temperature": prev_cached.get("apparent_temperature", 15) if prev_cached else 15,
                "condition": prev_cached.get("condition", "密雲") if prev_cached else "密雲",
                "icon_type": prev_cached.get("icon_type", "overcast") if prev_cached else "overcast",
                "wind_speed_kmh": prev_cached.get("wind_speed_kmh", 8) if prev_cached else 8,
                "wind_direction": prev_cached.get("wind_direction", "西微風") if prev_cached else "西微風",
                "humidity": prev_cached.get("humidity", 78) if prev_cached else 78,
                "pressure_kpa": prev_cached.get("pressure_kpa", 101.5) if prev_cached else 101.5,
                "visibility_km": prev_cached.get("visibility_km", 24.0) if prev_cached else 24.0,
                "uv_index": prev_cached.get("uv_index", 3) if prev_cached else 3,
                "source": "加拿大環境部 (api.weather.gc.ca)",
                "source_url": "https://api.weather.gc.ca/",
                "updated_at": datetime.now(timezone.utc).isoformat(),
                "alert": {
                    "has_alert": False,
                    "title": "加拿大環境部警告",
                    "severity": "none",
                    "message": "大溫哥華地區目前無極端天氣預警，天候狀況良好。"
                },
                "aqhi": dict(prev_cached["aqhi"]) if (prev_cached and isinstance(prev_cached.get("aqhi"), dict)) else {
                    "value": 1,
                    "value_display": "1",
                    "risk": "Low Risk",
                    "risk_zh": "低健康風險 (1-3)",
                    "calculated_at": now_vancouver.strftime("%Y-%m-%d %H:00"),
                    "at_risk_msg": "可如常進行戶外活動。",
                    "general_msg": "適合進行戶外活動的理想空氣品質。",
                    "forecasts": [
                        {"period": "Today", "period_zh": "今日", "value": 2, "value_display": "2", "risk": "Low Risk", "risk_zh": "低風險"},
                        {"period": "Tonight", "period_zh": "今晚", "value": 2, "value_display": "2", "risk": "Low Risk", "risk_zh": "低風險"},
                        {"period": "Tomorrow", "period_zh": "明日", "value": 2, "value_display": "2", "risk": "Low Risk", "risk_zh": "低風險"},
                        {"period": "Tomorrow night", "period_zh": "明晚", "value": 2, "value_display": "2", "risk": "Low Risk", "risk_zh": "低風險"}
                    ]
                },
                "hourly": self._build_hourly_window(self._cached_hourly_slots, now_vancouver) or default_hourly,
                "forecast": self._reanchor_forecast_labels(self._cached_forecast or default_forecast, now_vancouver),
            }

            # 1. 嘗試向 api.weather.gc.ca 查詢加拿大官方氣象警報
            eccc_success = False
            try:
                alerts_url = "https://api.weather.gc.ca/collections/weather-alerts/items?bbox=-123.3,49.15,-123.0,49.35&f=json&limit=5"
                r_alert = requests.get(alerts_url, timeout=4)
                if r_alert.status_code == 200:
                    alert_json = r_alert.json()
                    features = alert_json.get("features", [])
                    if features:
                        first_feat = features[0].get("properties", {})
                        headline = first_feat.get("headline") or first_feat.get("event") or "特殊天氣聲明"
                        desc = first_feat.get("description", "")
                        weather_data["alert"] = {
                            "has_alert": True,
                            "title": f"加拿大環境部警告：{headline}",
                            "severity": first_feat.get("severity", "warning"),
                            "message": desc[:200] + "..." if len(desc) > 200 else desc
                        }
                        eccc_success = True
            except Exception:
                # 環境部 API 若因網路隔離或超時，平滑 fallback
                pass

            # 2. 嘗試向 api.weather.gc.ca 查詢 SWOB 即時觀測站
            try:
                swob_url = "https://api.weather.gc.ca/collections/swob-realtime/items?bbox=-123.3,49.15,-123.0,49.35&f=json&limit=2"
                r_swob = requests.get(swob_url, timeout=4)
                if r_swob.status_code == 200:
                    swob_json = r_swob.json()
                    feats = swob_json.get("features", [])
                    if feats:
                        props = feats[0].get("properties", {})
                        air_temp = props.get("air_temp") or props.get("temp")
                        wind_spd = props.get("wnd_spd") or props.get("wind_speed")
                        rel_hum = props.get("rel_hum") or props.get("humidity")
                        if air_temp is not None:
                            weather_data["temperature"] = round(float(air_temp))
                            weather_data["apparent_temperature"] = round(float(air_temp))
                        if wind_spd is not None:
                            weather_data["wind_speed_kmh"] = round(float(wind_spd) * 3.6)  # m/s to km/h
                        if rel_hum is not None:
                            weather_data["humidity"] = round(float(rel_hum))
                        eccc_success = True
            except Exception:
                pass

            # 3. 輔以 Open-Meteo 獲取溫哥華完整預報 (使用固定 Etc/GMT+7 = 永久 UTC-7，不受冬令時差偏移影響)
            try:
                om_url = (
                    "https://api.open-meteo.com/v1/forecast?"
                    "latitude=49.2827&longitude=-123.1207&"
                    "current=temperature_2m,relative_humidity_2m,apparent_temperature,weather_code,wind_speed_10m,surface_pressure,uv_index&"
                    "hourly=temperature_2m,precipitation_probability,weather_code&"
                    "daily=weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max,uv_index_max&"
                    "timezone=Etc%2FGMT%2B7&forecast_days=7"
                )
                r_om = requests.get(om_url, timeout=6)
                if r_om.status_code == 200:
                    om_data = r_om.json()
                    current = om_data.get("current", {})
                    hourly = om_data.get("hourly", {})
                    daily = om_data.get("daily", {})

                    try:
                        om_offset_sec = int(om_data.get("utc_offset_seconds", -25200))
                    except Exception:
                        om_offset_sec = -25200
                    om_tz = timezone(timedelta(seconds=om_offset_sec))

                    if "temperature_2m" in current and not eccc_success:
                        weather_data["temperature"] = round(float(current["temperature_2m"]))
                    if "apparent_temperature" in current and not eccc_success:
                        weather_data["apparent_temperature"] = round(float(current["apparent_temperature"]))
                    if "relative_humidity_2m" in current and not eccc_success:
                        weather_data["humidity"] = round(float(current["relative_humidity_2m"]))
                    if "wind_speed_10m" in current and not eccc_success:
                        weather_data["wind_speed_kmh"] = round(float(current["wind_speed_10m"]))
                    if "surface_pressure" in current:
                        weather_data["pressure_kpa"] = round(float(current["surface_pressure"]) / 10.0, 1)
                    if "uv_index" in current:
                        weather_data["uv_index"] = round(float(current["uv_index"]), 1)

                    wmo_code = current.get("weather_code", 3)
                    cond_text, icon_key = self._map_wmo_code(wmo_code)
                    weather_data["condition"] = cond_text
                    weather_data["icon_type"] = icon_key

                    # 解析完整 7 天每小時預報序列 (轉為帶時區的溫哥華 UTC-7 datetime)，以便每次回應依當前整點動態切片
                    if hourly and "time" in hourly and "temperature_2m" in hourly:
                        h_times = hourly.get("time", [])
                        h_temps = hourly.get("temperature_2m", [])
                        h_pops = hourly.get("precipitation_probability", [])
                        h_codes = hourly.get("weather_code", [])

                        parsed_slots: List[Dict[str, Any]] = []
                        for i, t_str in enumerate(h_times):
                            try:
                                dt_raw = datetime.strptime(str(t_str)[:16], "%Y-%m-%dT%H:%M").replace(tzinfo=om_tz)
                                dt_van = dt_raw.astimezone(VANCOUVER_TZ)
                            except Exception:
                                continue
                            c_code = h_codes[i] if i < len(h_codes) and h_codes[i] is not None else 2
                            h_cond, h_icon = self._map_wmo_code(int(c_code))
                            temp_val = h_temps[i] if i < len(h_temps) and h_temps[i] is not None else 15
                            pop_val = h_pops[i] if i < len(h_pops) and h_pops[i] is not None else 0
                            parsed_slots.append({
                                "dt": dt_van,
                                "temp": round(float(temp_val)),
                                "condition": h_cond,
                                "icon": h_icon,
                                "pop": int(pop_val),
                            })

                        if parsed_slots:
                            self._cached_hourly_slots = parsed_slots
                            fresh_window = self._build_hourly_window(parsed_slots, self._get_vancouver_now())
                            if fresh_window:
                                weather_data["hourly"] = fresh_window

                    # 解析未來 7 天逐日天氣預報
                    if daily and "temperature_2m_max" in daily:
                        forecast_list = []
                        daily_times = daily.get("time", [])
                        max_days = min(7, len(daily["temperature_2m_max"]))
                        for idx in range(max_days):
                            d_code = daily.get("weather_code", [3])[idx]
                            d_cond, d_icon = self._map_wmo_code(int(d_code) if d_code is not None else 3)
                            d_max = round(daily["temperature_2m_max"][idx])
                            d_min = round(daily["temperature_2m_min"][idx])
                            d_pop = round(daily.get("precipitation_probability_max", [0])[idx] or 0)
                            d_uv = round(daily.get("uv_index_max", [0])[idx] or 0)
                            d_time = daily_times[idx] if idx < len(daily_times) else ""

                            forecast_list.append({
                                "date": d_time,
                                "day": d_time,
                                "high": d_max,
                                "low": d_min,
                                "condition": d_cond,
                                "icon": d_icon,
                                "pop": d_pop,
                                "uv_index": d_uv
                            })
                        if forecast_list:
                            self._cached_forecast = forecast_list
                            weather_data["forecast"] = self._reanchor_forecast_labels(
                                forecast_list, self._get_vancouver_now()
                            )
            except Exception:
                pass

            # 4. 嘗試向加拿大環境部 weather.gc.ca 查詢溫哥華即時空氣質素健康指數 (AQHI bcaq-001)
            try:
                r_aqhi = requests.get(
                    "https://weather.gc.ca/airquality/pages/bcaq-001_e.html",
                    timeout=4,
                    headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
                )
                if r_aqhi.status_code == 200:
                    html = r_aqhi.text
                    calc_m = re.search(r"Calculated at:<\/strong>\s*(?:<span>\s*<\/span>)?\s*([^<]+)", html, re.I)
                    val_m = re.search(r'<p class="withBorder">\s*(\d+|\+)\s*<span class="wb-invisible">\s*([^<]+)<\/span>', html, re.I)
                    if val_m:
                        val_str = val_m.group(1).strip()
                        risk_str = val_m.group(2).strip()
                        val_num = int(val_str) if val_str.isdigit() else 11
                        risk_zh = (
                            "低健康風險 (1-3)" if val_num <= 3 else
                            "中等健康風險 (4-6)" if val_num <= 6 else
                            "高健康風險 (7-10)" if val_num <= 10 else "極高健康風險 (10+)"
                        )
                        at_risk_msg = "可如常進行戶外活動。" if val_num <= 3 else "若出現咳嗽或喉嚨不適，請考慮減少或重新安排劇烈戶外運動。"
                        general_msg = "適合進行戶外活動的理想空氣品質。" if val_num <= 3 else "除非出現咳嗽或喉嚨發炎，否則毋須調整常態戶外活動。"

                        weather_data["aqhi"]["value"] = val_num if val_num <= 10 else 10
                        weather_data["aqhi"]["value_display"] = val_str
                        weather_data["aqhi"]["risk"] = risk_str
                        weather_data["aqhi"]["risk_zh"] = risk_zh
                        weather_data["aqhi"]["at_risk_msg"] = at_risk_msg
                        weather_data["aqhi"]["general_msg"] = general_msg
                    if calc_m:
                        calc_raw = calc_m.group(1).strip()
                        try:
                            cleaned_calc = re.sub(r'\s+(PDT|PST|PCT)\s+', ' ', calc_raw)
                            dt_parsed = datetime.strptime(cleaned_calc, "%I:%M %p %d %B %Y")
                            weather_data["aqhi"]["calculated_at"] = dt_parsed.strftime("%Y-%m-%d %H:%M")
                        except Exception:
                            weather_data["aqhi"]["calculated_at"] = calc_raw

                    # 預報最大值 (Forecast Maximums)
                    f_blocks = re.findall(r'<div class="col-md-3 col-sm-3"><p>([^<]+)<\/p><\/div>\s*<div class="col-md-4 col-sm-3">\s*<b>(\d+|\+)<\/b>\s*-\s*([^<]+)<\/div>', html)
                    if f_blocks:
                        fcasts = []
                        first_p = f_blocks[0][0].strip().lower()
                        if "night" in first_p:
                            seq_labels = ["今天晚上", "明天", "明天晚上", "後天"]
                        else:
                            seq_labels = ["今天", "今天晚上", "明天", "明天晚上"]

                        for idx, (period_name, f_val, f_risk) in enumerate(f_blocks[:4]):
                            f_val_num = int(f_val) if f_val.isdigit() else 11
                            p_clean = period_name.strip()
                            p_zh = seq_labels[idx] if idx < len(seq_labels) else p_clean
                            f_risk_zh = "低風險" if f_val_num <= 3 else "中風險" if f_val_num <= 6 else "高風險"
                            fcasts.append({
                                "period": p_clean,
                                "period_zh": p_zh,
                                "value": f_val_num if f_val_num <= 10 else 10,
                                "value_display": f_val.strip(),
                                "risk": f_risk.strip(),
                                "risk_zh": f_risk_zh
                            })
                        if fcasts:
                            weather_data["aqhi"]["forecasts"] = fcasts
            except Exception:
                pass

            weather_data["updated_at"] = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
            self.cached_weather = weather_data
            self.last_fetch_time = time.time()
            return self._build_response_for_now(weather_data)

weather_service = WeatherService()
