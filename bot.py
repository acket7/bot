import os
import re
import sys
import html
import time
import json
import csv
import io
import datetime
import subprocess
import threading
state_lock = threading.Lock()
import telebot
from telebot.types import InlineKeyboardMarkup, InlineKeyboardButton, BotCommand
from pybit.unified_trading import HTTP
from dotenv import load_dotenv
import requests
import xml.etree.ElementTree as ET

def safe_float(val, default=0.0):
    try:
        if val == "" or val is None:
            return default
        return float(val)
    except (ValueError, TypeError):
        return default
from google import genai

load_dotenv()

DEMO_MODE = os.getenv("BYBIT_DEMO", "true").lower() in ("1", "true", "yes")
if DEMO_MODE:
    API_KEY = os.getenv("BYBIT_DEMO_API_KEY") or os.getenv("DEMO_API_KEY") or os.getenv("BYBIT_API_KEY") or os.getenv("API_KEY")
    API_SECRET = os.getenv("BYBIT_DEMO_API_SECRET") or os.getenv("DEMO_API_SECRET") or os.getenv("BYBIT_API_SECRET") or os.getenv("API_SECRET")
else:
    API_KEY = os.getenv("BYBIT_API_KEY") or os.getenv("API_KEY")
    API_SECRET = os.getenv("BYBIT_API_SECRET") or os.getenv("API_SECRET")

BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN") or os.getenv("BOT_TOKEN") or os.getenv("TELEGRAM_TOKEN")
user_id_str = os.getenv("TELEGRAM_USER_ID") or os.getenv("USER_ID") or os.getenv("ADMIN_ID") or os.getenv("ALLOWED_USER_ID") or "0"
ALLOWED_USER_ID = int(user_id_str)
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")
GEMINI_MODEL = os.getenv("GEMINI_MODEL") or "gemini-4-hydrogen"

if not BOT_TOKEN:
    print("CRITICAL ERROR: Telegram Bot Token is missing in environment variables!")

BYBIT_PROXY = os.getenv("BYBIT_PROXY") or os.getenv("BYBIT_HTTP_PROXY")

session = HTTP(testnet=False, demo=DEMO_MODE, api_key=API_KEY, api_secret=API_SECRET)
if BYBIT_PROXY and hasattr(session, "client"):
    session.client.proxies.update({"http": BYBIT_PROXY, "https": BYBIT_PROXY})
bot = telebot.TeleBot(BOT_TOKEN)
STATE_FILE = "bot_state_demo.json" if DEMO_MODE else "bot_state.json"

gemini_client = genai.Client(api_key=GEMINI_API_KEY) if GEMINI_API_KEY else None

def check_auth(message):
    return message.from_user.id == ALLOWED_USER_ID

def load_state():
    default_state = {
        "step": 500.0,
        "qty": 0.002,
        "auto_trade": False,
        "base_price": 0,
        "max_dca": 0,                 # Одиночные сделки без мартингейла
        "rr_ratio": 2.0,              # Соотношение риск:прибыль (по умолчанию 1:2)
        "risk_percent": 2.0,          # Фиксированный риск на сделку (% от бюджета) — работает всегда
        "auto_pilot": True,           # По умолчанию включен расчет объема от фиксированного риска
        "fixed_qty_mode": False,      # False = объем считается от риска; True = ручной фикс (/set_qty)
        "sl_atr_mult": 2.0,           # Множитель ATR(14) для расчета SL
        "sl_percent": 2.0,            # Запасной лимит убытка в % от бюджета
        "early_cut_pct": 0.0,         # 0 = выкл (чистый 1:2 SL/TP); >0 = % от дистанции SL на пробое
        "dump_pause_until": 0,
        "entry_cooldown_until": 0,
        "budget": 1000.0,
        "dynamic_step": True,
        "trailing_drop": 0.0,         # 0 = чистый биржевой 1:2
        "breakeven_at_1r": False,     # Выключено по умолчанию для чистой статистики 1:2 (/set_breakeven 1 для вкл)
        "trailing_active": False,
        "breakeven_moved": False,
        "highest_price": 0.0,
        "lowest_price": 0.0,
        "sl_price": 0.0,
        "tp_price": 0.0,
        "in_position": False,
        "last_entry_candle_ts": "",
        "pending_close_sync": False,
        "pending_close_since": 0.0,
        "pending_close_silent": False,
        "position_opened_at": 0.0,
        "last_known_upnl": 0.0,
        "last_error_text": "",
        "error_notified": False,
        "strategy_v2_migrated": True,
        "aggression": "normal"        # Без принудительного сброса в high при рестарте
    }
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r") as f:
            try:
                data = json.load(f)
                if "symbols" in data:
                    return default_state # Reset if it has multi-coin format
                needs_v2_migration = not data.get("strategy_v2_migrated")
                for k, v in default_state.items():
                    if k not in data:
                        data[k] = v
                if needs_v2_migration:
                    data["breakeven_at_1r"] = False
                    data["auto_pilot"] = True
                    data["fixed_qty_mode"] = False
                    data["aggression"] = "normal"
                    data["max_dca"] = 0
                    data["early_cut_pct"] = 0.0
                    data["trailing_drop"] = 0.0
                    data["strategy_v2_migrated"] = True
                    save_state(data)
                return data
            except Exception:
                return default_state
    return default_state

def save_state(st):
    with state_lock:
        with open(STATE_FILE, "w") as f:
            json.dump(st, f, indent=4)

state = load_state()

def log_trade(action, qty, price, pnl=0.0):
    try:
        t_str = time.strftime('%Y-%m-%d %H:%M:%S')
        with open("trades.log", "a") as f:
            f.write(f"{t_str} | {action} | QTY: {qty} | Price: {price} | PnL: {pnl}\n")
            
        # Ведем структурированный JSON-журнал сделок
        trades_json_file = "trades_history.json"
        trades_list = []
        if os.path.exists(trades_json_file):
            try:
                with open(trades_json_file, "r") as f:
                    trades_list = json.load(f)
            except Exception:
                trades_list = []
        trades_list.append({
            "timestamp": t_str,
            "epoch": time.time(),
            "action": action,
            "symbol": "BTCUSDT",
            "qty": float(qty),
            "price": float(price),
            "pnl": float(pnl)
        })
        if len(trades_list) > 1000:
            trades_list = trades_list[-1000:]
        with open(trades_json_file, "w") as f:
            json.dump(trades_list, f, indent=2)
    except Exception as e:
        pass

def get_klines(symbol="BTCUSDT", interval="15", limit=50):
    try:
        resp = session.get_kline(category="linear", symbol=symbol, interval=interval, limit=limit)
        return list(reversed(resp['result']['list']))
    except Exception:
        return []

def calculate_atr(klines):
    if len(klines) < 2: return 0
    tr_list = []
    for i in range(1, len(klines)):
        high = float(klines[i][2])
        low = float(klines[i][3])
        prev_close = float(klines[i-1][4])
        tr = max(high - low, abs(high - prev_close), abs(low - prev_close))
        tr_list.append(tr)
    return sum(tr_list[-14:]) / min(14, len(tr_list))

def calculate_rsi(klines):
    if len(klines) < 15: return 50
    gains = []
    losses = []
    for i in range(1, len(klines)):
        change = float(klines[i][4]) - float(klines[i-1][4])
        if change > 0:
            gains.append(change)
            losses.append(0)
        else:
            gains.append(0)
            losses.append(abs(change))
    avg_gain = sum(gains[-14:]) / 14
    avg_loss = sum(losses[-14:]) / 14
    if avg_loss == 0: return 100
    rs = avg_gain / avg_loss
    return 100 - (100 / (1 + rs))


def calculate_ema(closes, period=200):
    if len(closes) < period:
        return None
    ema = sum(closes[:period]) / period
    multiplier = 2 / (period + 1)
    for price in closes[period:]:
        ema = (price - ema) * multiplier + ema
    return ema
def check_volume_spike(klines, multiplier=1.3):
    if len(klines) < 20: return False
    try:
        volumes = [float(k[5]) for k in klines]
        avg_vol = sum(volumes[-20:-1]) / 19
        current_vol = volumes[-1]
        return current_vol > (avg_vol * multiplier)
    except:
        return False

def check_rsi_divergence(klines, period=14):
    if len(klines) < period + 15: return False
    try:
        rsis = []
        for end_idx in range(period, len(klines)):
            window = klines[end_idx-period:end_idx+1]
            gains = [max(0, float(window[i][4]) - float(window[i-1][4])) for i in range(1, len(window))]
            losses = [abs(min(0, float(window[i][4]) - float(window[i-1][4]))) for i in range(1, len(window))]
            avg_gain = sum(gains) / period
            avg_loss = sum(losses) / period
            rsis.append(100 if avg_loss == 0 else 100 - (100 / (1 + avg_gain / avg_loss)))
        
        current_price = float(klines[-1][4])
        current_rsi = rsis[-1]
        
        past_prices = [float(k[4]) for k in klines[-15:-3]]
        past_rsis = rsis[-15:-3]
        
        min_past_price = min(past_prices)
        min_past_idx = past_prices.index(min_past_price)
        min_past_rsi = past_rsis[min_past_idx]
        
        if current_price < min_past_price and current_rsi > min_past_rsi and min_past_rsi < 40:
            return True
        return False
    except:
        return False

def check_bearish_breakdown_for_cut(klines_15m):
    """
    Анализ слома структуры ТОЛЬКО по закрытым 15m свечам (исключая текущую незакрытую свечу),
    чтобы не резать позицию на внутрисвечном шуме.
    """
    if not klines_15m or len(klines_15m) < 16:
        return False, "Недостаточно данных"
    try:
        closed = klines_15m[:-1]
        closes = [float(k[4]) for k in closed]
        opens = [float(k[1]) for k in closed]
        lows = [float(k[3]) for k in closed]
        volumes = [float(k[5]) for k in closed]

        curr_red = closes[-1] < opens[-1]
        c1_red = closes[-2] < opens[-2]
        c2_red = closes[-3] < opens[-3]

        local_min_past = min(lows[-10:-1])
        is_breakdown = closes[-1] < local_min_past

        avg_vol = sum(volumes[-15:-1]) / 14 if len(volumes) >= 15 else volumes[-1]
        high_sell_vol = volumes[-1] > (avg_vol * 1.5) or volumes[-2] > (avg_vol * 1.5)

        if is_breakdown and curr_red and high_sell_vol:
            return True, f"Пробой закрытой поддержки ({closes[-1]:.1f}) на 15m с объемом"
        if curr_red and c1_red and c2_red and high_sell_vol:
            return True, "Безоткатный дамп (3 закрытые красные 15m свечи с объемом)"
        return False, ""
    except Exception as e:
        return False, str(e)

def analyze_market_entry(klines_15m, current_price, aggression="normal"):
    """
    Дисциплинированный алгоритм входа по ЗАКРЫТЫМ 15m свечам (klines_15m[:-1]):
    1. Исключает незакрытую текущую свечу (нет ложных сигналов от мигания).
    2. Требует строгого восходящего тренда: EMA20 > EMA50 и цена закрытия > EMA50.
    3. Запрещает покупать перегретые вершины (RSI > 68 в normal, > 72 в high) и падающие ножи.
    4. Ищет подтвержденный откат к EMA20 / в зону RSI 38-56 с бычьей свечой подтверждения,
       либо чистый импульс (в режиме high) при здоровом RSI <= 66.
    """
    if not klines_15m or len(klines_15m) < 52:
        return False, "Сбор закрытых свечей для EMA50...", 50.0, "UNKNOWN"

    closed = klines_15m[:-1]
    closes = [float(k[4]) for k in closed]
    opens = [float(k[1]) for k in closed]
    highs = [float(k[2]) for k in closed]
    lows = [float(k[3]) for k in closed]
    volumes = [float(k[5]) for k in closed]

    rsi = calculate_rsi(closed)
    ema_20 = calculate_ema(closes, 20)
    ema_50 = calculate_ema(closes, 50)

    if not ema_20 or not ema_50:
        return False, "Недостаточно данных для EMA", rsi, "UNKNOWN"

    last_close = closes[-1]
    last_open = opens[-1]
    prev_close = closes[-2]
    last_green = last_close > last_open
    prev_green = closes[-2] > opens[-2]

    avg_vol = sum(volumes[-15:-1]) / 14 if len(volumes) >= 15 else volumes[-1]
    healthy_vol = volumes[-1] >= (avg_vol * 0.85)

    upper_wick = highs[-1] - max(last_open, last_close)
    body = max(1e-9, abs(last_close - last_open))
    is_rejection_candle = (upper_wick > body * 1.8) and (upper_wick > (last_close * 0.0015))

    # Строгий тренд-фильтр (НЕ через три 'ИЛИ')
    strict_uptrend = (ema_20 > ema_50) and (last_close > ema_50)
    if not strict_uptrend:
        return False, f"Нет бычьего тренда (EMA20={ema_20:.1f} vs EMA50={ema_50:.1f}, close={last_close:.1f})", rsi, "NO_UPTREND"

    # Защита от перекупленности (не покупаем хаи)
    max_rsi = 72.0 if aggression == "high" else 68.0
    if rsi > max_rsi:
        return False, f"Перекупленность (RSI {rsi:.1f} > {max_rsi:.0f}). Жду остывания и отката", rsi, "OVERBOUGHT"

    if is_rejection_candle:
        return False, f"Длинная тень сверху на закрытой свече (риск разворота, RSI {rsi:.1f})", rsi, "REJECTION_WICK"

    # 1. Вход на подтвержденном откате в восходящем тренде (лучший R:R 1:2)
    touched_ema20 = (lows[-1] <= ema_20 * 1.0025) or (lows[-2] <= ema_20 * 1.0025)
    pullback_zone = (38.0 <= rsi <= 56.0) or touched_ema20
    if pullback_zone and last_green and (last_close > prev_close) and (current_price >= ema_50):
        return True, f"Подтвержденный отскок от поддержки/EMA20 в аптренде (RSI: {rsi:.1f})", rsi, "TREND_PULLBACK_LONG"

    # 2. Вход по моментуму (только подтвержденный пробой/рост, не на перегреве)
    if aggression == "high":
        if (52.0 <= rsi <= 66.0) and last_green and prev_green and (last_close > ema_20) and healthy_vol:
            return True, f"Импульсное продолжение тренда (2 зеленые закрытые 15m, RSI: {rsi:.1f})", rsi, "HIGH_MOMENTUM_LONG"
    else:
        if (48.0 <= rsi <= 62.0) and last_green and (last_close > ema_20) and (last_close > prev_close) and healthy_vol:
            return True, f"Устойчивый рост выше EMA20 (RSI: {rsi:.1f})", rsi, "NORMAL_TREND_LONG"

    return False, f"Тренд бычий, но нет четкой точки входа (RSI: {rsi:.1f}, жду подтверждения закрытой свечой)", rsi, "WAITING_SETUP"

def fetch_crypto_news():
    try:
        url = "https://www.coindesk.com/arc/outboundfeeds/rss/"
        resp = requests.get(url, timeout=10)
        root = ET.fromstring(resp.content)
        headlines = [f"- {item.find('title').text}" for item in root.findall('./channel/item')[:5]]
        return "\n".join(headlines)
    except Exception:
        return ""

def analyze_sentiment(news_text, rsi, atr, current_price):
    if not gemini_client:
        return "ERROR_NO_KEY", "⚠️ GEMINI_API_KEY не установлен."
    if not news_text:
        return "ERROR_NO_NEWS", "⚠️ Не удалось загрузить новостную ленту."
    try:
        prompt = (
            "Ты профессиональный крипто-аналитик. Оцени, как новости и тех. индикаторы повлияют на цену BTC в краткосрок.\n"
            f"Текущая цена BTC: {current_price}, RSI(14): {rsi:.1f}, ATR: {atr:.1f}\n"
            "Если RSI > 70 — рынок перегрет (перекуплен), если < 30 — перепродан. ATR показывает волатильность.\n"
            "Ответь СТРОГО в следующем формате (без лишних слов и markdown-разметки):\n"
            "СЕНТИМЕНТ: [одно слово POSITIVE, NEUTRAL или NEGATIVE]\n"
            "ПЕРЕВОД:\n"
            "[перевод заголовков и краткий вывод тех. анализа на русском, каждый с новой строки через дефис]\n\n"
            f"Заголовки:\n{news_text}"
        )
        response = gemini_client.models.generate_content(
            model=GEMINI_MODEL,
            contents=prompt
        )
        result = (response.text or "").strip()
        if not result:
            return "ERROR", f"⚠️ Пустой ответ от модели {GEMINI_MODEL}"
        
        sentiment = "NEUTRAL"
        translated = news_text
        
        if "СЕНТИМЕНТ:" in result:
            lines = result.split('\n')
            for i, line in enumerate(lines):
                if line.startswith("СЕНТИМЕНТ:"):
                    sent_str = line.replace("СЕНТИМЕНТ:", "").strip().upper()
                    if "NEGATIVE" in sent_str: sentiment = "NEGATIVE"
                    elif "POSITIVE" in sent_str: sentiment = "POSITIVE"
                    else: sentiment = "NEUTRAL"
                elif line.startswith("ПЕРЕВОД:"):
                    translated = "\n".join(lines[i+1:]).strip()
                    break
        else:
            if "NEGATIVE" in result.upper(): sentiment = "NEGATIVE"
            elif "POSITIVE" in result.upper(): sentiment = "POSITIVE"
            translated = result
            
        return sentiment, translated
    except Exception as e:
        print(f"Gemini AI error ({GEMINI_MODEL}): {e}")
        return "ERROR", f"⚠️ Ошибка Gemini API ({GEMINI_MODEL}): {e}"


# ================= БИРЖЕВЫЕ SL/TP И УТИЛИТЫ РИСК-МЕНЕДЖМЕНТА =================

def calculate_sl_tp_levels(entry_price, klines_15m=None, rr_ratio=None, sl_atr_mult=None):
    """
    Рассчитывает дистанцию Stop-Loss и Take-Profit для одиночной сделки (ЛОНГ) с R:R (по умолчанию 1:2).
    - Минимум SL >= max(0.45% цены, 250$), чтобы Take-Profit (>= 0.90%) уверенно перекрывал комиссии (~0.11%).
    - Использует только ЗАКРЫТЫЕ 15m свечи (klines_15m[:-1]) для ATR(14).
    """
    if rr_ratio is None:
        rr_ratio = max(1.5, safe_float(state.get("rr_ratio", 2.0), 2.0))
    if sl_atr_mult is None:
        sl_atr_mult = max(1.0, safe_float(state.get("sl_atr_mult", 2.0), 2.0))

    atr_val = 0.0
    if klines_15m and len(klines_15m) >= 16:
        atr_val = calculate_atr(klines_15m[:-1])

    min_sl_dist = max(entry_price * 0.0045, 250.0)
    max_sl_dist = max(min_sl_dist, entry_price * 0.03)
    sl_dist = max(min_sl_dist, atr_val * sl_atr_mult) if atr_val > 0 else min_sl_dist
    sl_dist = min(sl_dist, max_sl_dist)

    tp_dist = sl_dist * rr_ratio
    sl_price = round(entry_price - sl_dist, 1)
    tp_price = round(entry_price + tp_dist, 1)
    return sl_price, tp_price, sl_dist, tp_dist

def apply_exchange_tpsl(symbol="BTCUSDT", sl_price=0.0, tp_price=0.0, pos_idx=0):
    """
    Устанавливает или обновляет Stop-Loss и Take-Profit непосредственно на бирже Bybit (set_trading_stop).
    """
    params = {
        "category": "linear",
        "symbol": symbol,
        "tpslMode": "Full",
        "positionIdx": int(pos_idx),
    }
    if sl_price and sl_price > 0:
        params["stopLoss"] = f"{round(sl_price, 1):.1f}"
        params["slTriggerBy"] = "MarkPrice"
    if tp_price and tp_price > 0:
        params["takeProfit"] = f"{round(tp_price, 1):.1f}"
        params["tpTriggerBy"] = "LastPrice"

    try:
        return session.set_trading_stop(**params)
    except Exception as e:
        err_s = str(e)
        if "34040" in err_s:
            return {"retCode": 0, "retMsg": "not modified"}
        if int(pos_idx) == 0 and ("10001" in err_s or "position idx" in err_s.lower()):
            params["positionIdx"] = 1
            try:
                return session.set_trading_stop(**params)
            except Exception as e2:
                if "34040" in str(e2):
                    return {"retCode": 0, "retMsg": "not modified"}
                raise e2
        raise e

def place_entry_with_tpsl(symbol, side, qty_str, sl_price, tp_price, pos_idx=0):
    """
    Открывает рыночный ордер с прикрепленным биржевым SL и TP (1:2 и выше).
    НЕ делает повторный ордер при сетевом таймауте: перед любым повтором проверяет наличие позиции на бирже
    и повторяет только при явном отказе биржи по параметрам TP/SL или positionIdx.
    """
    try:
        resp = session.place_order(
            category="linear",
            symbol=symbol,
            side=side,
            orderType="Market",
            qty=qty_str,
            takeProfit=f"{round(tp_price, 1):.1f}",
            stopLoss=f"{round(sl_price, 1):.1f}",
            tpTriggerBy="LastPrice",
            slTriggerBy="MarkPrice",
            positionIdx=int(pos_idx)
        )
        return resp
    except Exception as e:
        err_lower = str(e).lower()
        # Проверяем биржу: мог ли первый ордер уже исполниться (например, при таймауте сети)?
        try:
            pos_check = session.get_positions(category="linear", symbol=symbol)
            if pos_check.get("result", {}).get("list"):
                for p in pos_check["result"]["list"]:
                    if safe_float(p.get("size", 0)) > 0:
                        detected_idx = int(p.get("positionIdx", pos_idx) or pos_idx)
                        apply_exchange_tpsl(symbol, sl_price=sl_price, tp_price=tp_price, pos_idx=detected_idx)
                        return {"retCode": 0, "retMsg": "position already opened, SL/TP attached"}
        except Exception as check_err:
            print(f"Position check after place_order error failed: {check_err}")

        # Повторяем только при конкретном отказе Bybit по формату/параметрам SL/TP или positionIdx
        retryable_markers = ("10001", "position idx", "tpsl", "takeprofit", "stoploss", "not support")
        if not any(m in err_lower for m in retryable_markers):
            raise e

        retry_idx = 1 if (int(pos_idx) == 0 and ("10001" in err_lower or "position idx" in err_lower)) else int(pos_idx)
        resp = session.place_order(
            category="linear",
            symbol=symbol,
            side=side,
            orderType="Market",
            qty=qty_str,
            positionIdx=retry_idx
        )
        try:
            apply_exchange_tpsl(symbol, sl_price=sl_price, tp_price=tp_price, pos_idx=retry_idx)
        except Exception as ts_err:
            print(f"Fallback set_trading_stop warning: {ts_err}")
        return resp

def get_safe_order_qty(current_price, sl_dist, budget):
    """
    Считает объем (BTC) с проверкой НОМИНАЛЬНОЙ стоимости позиции (positionValue <= budget).
    По умолчанию (fixed_qty_mode=False) ВСЕГДА фиксирует денежный риск на сделку:
    qty = (budget * risk_percent / 100) / sl_dist, чтобы риск не плавал от длины стопа.
    """
    max_qty_by_budget = budget / current_price if current_price > 0 else 0.001
    use_fixed_qty = bool(state.get("fixed_qty_mode", False)) and not bool(state.get("auto_pilot", True))

    if not use_fixed_qty:
        risk_pct = max(0.25, safe_float(state.get("risk_percent", 2.0), 2.0))
        risk_usdt = budget * (risk_pct / 100.0)
        qty_by_risk = (risk_usdt / sl_dist) if sl_dist > 0 else 0.001
        raw_qty = min(qty_by_risk, max_qty_by_budget)
    else:
        raw_qty = safe_float(state.get("qty", 0.002), 0.002)
        if raw_qty * current_price > budget:
            raw_qty = max_qty_by_budget

    floored_qty = round(int((max(0.0, raw_qty) + 1e-9) * 1000) / 1000.0, 3)
    final_qty = max(0.001, floored_qty)
    if final_qty * current_price > budget * 1.05 and final_qty == 0.001:
        return None, f"Номинал 0.001 BTC (~{0.001 * current_price:.1f}$) превышает бюджет {budget:.1f}$"
    return final_qty, None


# ================= КОМАНДЫ БОТА =================

@bot.message_handler(commands=['start', 'help'])
def send_welcome(message):
    if not check_auth(message): return
    rr = safe_float(state.get("rr_ratio", 2.0), 2.0)
    env_label = "🧪 DEMO (api-demo.bybit.com)" if DEMO_MODE else "🟢 LIVE (api.bybit.com)"
    bot.reply_to(message, 
        f"🤖 <b>Торговый бот BTCUSDT [{env_label}]</b>\n"
        f"<i>Одиночные сделки + Биржевой SL/TP</i>\n\n"
        "📊 <b>Статистика и отчеты:</b>\n"
        "/stats или /report - 📈 Полная интерактивная статистика (WinRate, PnL, Fees)\n"
        "/export_csv - 📥 Выгрузить историю сделок в CSV (Excel)\n"
        "/last_trades - 🧾 Список последних 10 закрытых сделок\n"
        "/profit - 💸 Быстрый PnL за последние 50 сделок\n\n"
        f"⚡ <b>Управление торговлей (R:R 1:{rr:g}):</b>\n"
        "/start_auto - Запустить автоторговлю\n"
        "/stop_auto - Остановить автоторговлю\n"
        "/status - 🤖 Статус бота (торгует/нет, SL/TP на бирже, позиция) + Аналитика\n"
        "/force_buy - Мгновенно открыть лонг с биржевым SL/TP\n"
        "/close_all - Закрыть все позиции\n\n"
        "⚙️ <b>Риск-менеджмент и ИИ:</b>\n"
        "/set_rr [2.0] - Соотношение Risk:Reward (например 1:2)\n"
        "/set_risk [2.0] - Риск на сделку (%) для AutoPilot\n"
        "/set_breakeven [0|1] - Авто-перевод в БУ на +1R (0 = чистый 1:2)\n"
        "/set_aggression [normal/high] - Режим фильтра входа\n"
        "/set_trailing [0|DROP] - Трейлинг после +1.25R (0 = чистый 1:2)\n"
        "/set_early_cut [0|%] - Досрочный срез (% от SL на пробое, 0 = выкл)\n"
        f"/check_ai - ИИ-анализ рынка ({GEMINI_MODEL})\n"
        "/balance, /price, /set_budget, /set_qty, /set_sl, /auto_pilot", parse_mode="HTML"
    )

@bot.message_handler(commands=['force_buy'])
def force_buy_cmd(message):
    if not check_auth(message): return
    try:
        response = session.get_tickers(category="linear", symbol="BTCUSDT")
        current_price = float(response['result']['list'][0]['lastPrice'])

        pos_resp = session.get_positions(category="linear", symbol="BTCUSDT")
        pos_size = 0.0
        pos_idx = 0
        if pos_resp.get('result') and pos_resp['result'].get('list'):
            p0 = pos_resp['result']['list'][0]
            pos_size = safe_float(p0.get('size', 0))
            pos_idx = int(p0.get('positionIdx', 0) or 0)

        if pos_size > 0:
            bot.reply_to(message, f"⚠️ У вас уже открыта позиция <b>{pos_size} BTC</b>! В режиме одиночных сделок дождитесь закрытия по SL/TP или используйте /close_all.", parse_mode="HTML")
            return

        klines = get_klines("BTCUSDT", "15", 60)
        rr = max(1.5, safe_float(state.get("rr_ratio", 2.0), 2.0))
        sl_price, tp_price, sl_dist, tp_dist = calculate_sl_tp_levels(current_price, klines, rr_ratio=rr)

        budget = safe_float(state.get("budget", 1000.0), 1000.0)
        order_qty, qty_err = get_safe_order_qty(current_price, sl_dist, budget)
        if qty_err:
            bot.reply_to(message, f"⚠️ {qty_err}")
            return
        qty = str(order_qty)

        place_entry_with_tpsl("BTCUSDT", "Buy", qty, sl_price, tp_price, pos_idx=pos_idx)
        log_trade("Force Buy", float(qty), current_price, 0.0)

        now_fb = time.time()
        state["auto_trade"] = True
        state["in_position"] = True
        state["position_opened_at"] = now_fb
        state["last_known_upnl"] = 0.0
        state["pending_close_sync"] = False
        state["pending_close_silent"] = False
        if klines and len(klines) >= 2:
            state["last_entry_candle_ts"] = str(klines[-2][0])
        state["base_price"] = current_price
        state["sl_price"] = sl_price
        state["tp_price"] = tp_price
        state["highest_price"] = current_price
        state["lowest_price"] = current_price
        state["trailing_active"] = False
        state["breakeven_moved"] = False
        state["trade_direction"] = "Buy"
        state["auto_paused"] = False
        state.pop("waiting_entry_notified", None)
        state.pop("sl_watchdog_notified", None)
        state.pop("sl_watchdog_err_notified", None)
        save_state(state)

        risk_usd = float(qty) * sl_dist
        risk_pct_real = (risk_usd / budget * 100.0) if budget > 0 else 0.0
        bot.reply_to(
            message,
            f"⚡ <b>Открыта одиночная сделка ЛОНГ 🟢 (BTCUSDT)</b>\n"
            f"• Вход: <b>{current_price:.1f} USDT</b> | Объем: <b>{qty} BTC</b>\n"
            f"• Биржевой TP (1:{rr:g}): <code>{tp_price:.1f} USDT</code> (+{tp_dist:.1f}$)\n"
            f"• Биржевой SL: <code>{sl_price:.1f} USDT</code> (-{sl_dist:.1f}$ | Риск: <b>{risk_usd:.2f}$ / {risk_pct_real:.2f}%</b>)\n"
            f"<i>Ордера SL/TP установлены напрямую на сервере Bybit.</i>",
            parse_mode="HTML"
        )
    except Exception as e:
        bot.reply_to(message, f"❌ Ошибка при входе: {e}")

@bot.message_handler(commands=['set_aggression'])
def set_aggression_cmd(message):
    if not check_auth(message): return
    try:
        parts = message.text.split()
        if len(parts) > 1 and parts[1].lower() in ['high', 'normal']:
            val = parts[1].lower()
            state["aggression"] = val
            save_state(state)
            desc = "Сбалансированный вход по закрытым 15m свечам (EMA20 > EMA50, RSI 38-68)" if val == "normal" else "Активный вход в растущий тренд (EMA20 > EMA50, RSI до 72)"
            bot.reply_to(message, f"✅ Режим входа установлен: <b>{val.upper()}</b>\n{desc}", parse_mode="HTML")
        else:
            bot.reply_to(message, "Использование: <code>/set_aggression normal</code> (или <code>high</code>)\n<i>По умолчанию: NORMAL (вход по закрытым свечам)</i>", parse_mode="HTML")
    except Exception as e:
        bot.reply_to(message, f"❌ Ошибка: {e}")

@bot.message_handler(commands=['set_dynamic_step'])
def set_dynamic_step_cmd(message):
    if not check_auth(message): return
    try:
        parts = message.text.split()
        if len(parts) > 1:
            val = int(parts[1])
            state["dynamic_step"] = (val == 1)
            save_state(state)
            status = "ВКЛЮЧЕН" if val == 1 else "ВЫКЛЮЧЕН"
            bot.reply_to(message, f"✅ Динамический шаг (ATR) {status}")
        else:
            bot.reply_to(message, "Использование: /set_dynamic_step 1 (или 0)")
    except Exception as e:
        bot.reply_to(message, f"Ошибка: {e}")

@bot.message_handler(commands=['set_trailing'])
def set_trailing_cmd(message):
    if not check_auth(message): return
    try:
        parts = message.text.split()
        if len(parts) > 1:
            drop = max(0.0, float(parts[1]))
            state["trailing_drop"] = drop
            save_state(state)
            if drop == 0:
                bot.reply_to(message, "✅ Трейлинг отключен (чистый биржевой 1:2 SL/TP + перевод в БУ на +1R).")
            else:
                bot.reply_to(message, f"✅ Трейлинг-откат установлен на <b>{drop} USDT</b> (активируется после +1.25R и двигает биржевой SL).", parse_mode="HTML")
        else:
            bot.reply_to(message, "Использование: <code>/set_trailing 0</code> (выкл) или <code>/set_trailing 150</code>", parse_mode="HTML")
    except Exception as e:
        bot.reply_to(message, f"Ошибка: {e}")

@bot.message_handler(commands=['set_rr'])
def set_rr_cmd(message):
    if not check_auth(message): return
    try:
        parts = message.text.split()
        if len(parts) > 1:
            val = float(parts[1])
            if val < 1.5 or val > 10.0:
                bot.reply_to(message, "❌ Укажите соотношение Risk:Reward от 1.5 до 10.0 (например: <code>/set_rr 2.0</code> для 1:2).", parse_mode="HTML")
                return
            state["rr_ratio"] = val
            save_state(state)
            bot.reply_to(message, f"✅ Соотношение Risk:Reward установлено на <b>1:{val:g}</b>", parse_mode="HTML")
        else:
            bot.reply_to(message, "Использование: <code>/set_rr 2.0</code> (для 1:2) или <code>/set_rr 2.5</code>", parse_mode="HTML")
    except Exception as e:
        bot.reply_to(message, f"Ошибка: {e}")

@bot.message_handler(commands=['set_risk'])
def set_risk_cmd(message):
    if not check_auth(message): return
    try:
        parts = message.text.split()
        if len(parts) > 1:
            val = float(parts[1])
            if val < 0.25 or val > 10.0:
                bot.reply_to(message, "❌ Риск на сделку должен быть от 0.25% до 10.0%.")
                return
            state["risk_percent"] = val
            state["fixed_qty_mode"] = False
            state["auto_pilot"] = True
            save_state(state)
            budget = safe_float(state.get("budget", 1000.0), 1000.0)
            bot.reply_to(
                message,
                f"✅ Фиксированный риск на сделку: <b>{val:.2f}%</b> (~<b>{budget * val / 100:.2f} USDT</b> от бюджета {budget:.0f}$).\n"
                f"Объём BTC теперь подбирается автоматически под длину стопа.",
                parse_mode="HTML"
            )
        else:
            bot.reply_to(message, "Использование: <code>/set_risk 2.0</code> (риск 2% от бюджета на стоп-лосс)", parse_mode="HTML")
    except Exception as e:
        bot.reply_to(message, f"Ошибка: {e}")

@bot.message_handler(commands=['set_breakeven'])
def set_breakeven_cmd(message):
    if not check_auth(message): return
    try:
        parts = message.text.split()
        if len(parts) > 1 and parts[1] in ("0", "1", "off", "on"):
            enabled = parts[1] in ("1", "on")
            state["breakeven_at_1r"] = enabled
            save_state(state)
            if enabled:
                bot.reply_to(message, "✅ Автоперевод SL в безубыток на +1R <b>ВКЛЮЧЕН</b>.", parse_mode="HTML")
            else:
                bot.reply_to(message, "✅ Автоперевод SL в безубыток <b>ВЫКЛЮЧЕН</b> (чистая статистика 1:2).", parse_mode="HTML")
        else:
            bot.reply_to(message, "Использование: <code>/set_breakeven 0</code> (выкл, чистый 1:2) или <code>/set_breakeven 1</code> (вкл)", parse_mode="HTML")
    except Exception as e:
        bot.reply_to(message, f"Ошибка: {e}")

@bot.message_handler(commands=['start_auto'])
def start_auto(message):
    if not check_auth(message): return
    try:
        response = session.get_tickers(category="linear", symbol="BTCUSDT")
        current_price = float(response['result']['list'][0]['lastPrice'])
        state["base_price"] = current_price
        state["auto_trade"] = True
        state["trailing_active"] = False
        state["auto_paused"] = False
        save_state(state)
        bot.reply_to(message, f"✅ Автоторговля BTC ЗАПУЩЕНА!\nБазовая цена: {current_price}")
    except Exception as e:
        bot.reply_to(message, f"❌ Ошибка: {e}")

@bot.message_handler(commands=['stop_auto'])
def stop_auto(message):
    if not check_auth(message): return
    state["auto_trade"] = False
    state["auto_paused"] = False
    save_state(state)
    bot.reply_to(message, f"⏸ Автоторговля BTC ОСТАНОВЛЕНА вручную (авто-возобновление отключено).")

@bot.message_handler(commands=['status'])
def get_status(message):
    if not check_auth(message): return
    try:
        status_text = generate_full_status_text()
        bot.reply_to(message, status_text, reply_markup=get_status_inline_keyboard(), parse_mode="HTML")
    except Exception as e:
        ec_pct = safe_float(state.get("early_cut_pct", 0.0), 0.0)
        tr_drop = safe_float(state.get("trailing_drop", 0.0), 0.0)
        env_tag = "DEMO" if DEMO_MODE else "LIVE"
        status_text = (
            f"📊 <b>Статус бота (BTCUSDT • {env_tag})</b>\n\n"
            f"Автоторговля: {'✅ ВКЛ' if state.get('auto_trade') else '⏸ ВЫКЛ'}\n"
            f"Пауза входов (ИИ): {'⏸ ДА' if state.get('auto_paused') else 'НЕТ'}\n"
            f"Режим входа: <b>{state.get('aggression', 'normal').upper()}</b>\n"
            f"Риск:Прибыль: <b>1:{safe_float(state.get('rr_ratio', 2.0), 2.0):g}</b>\n"
            f"Расчет объема: <b>{'Фикс ' + str(state.get('qty', 0.002)) + ' BTC' if (state.get('fixed_qty_mode') and not state.get('auto_pilot', True)) else 'От риска ' + str(safe_float(state.get('risk_percent', 2.0), 2.0)) + '%'}</b> | Бюджет: <code>{state.get('budget', 1000)} USDT</code>\n"
            f"Безубыток на +1R: {'✅ ВКЛ' if state.get('breakeven_at_1r', False) else 'ВЫКЛ (чистый 1:2)'}\n"
            f"Early Cut: <b>{f'{ec_pct:.0f}% от SL' if ec_pct > 0 else 'ВЫКЛ'}</b>\n"
            f"Трейлинг: <b>{f'{tr_drop:.0f} USDT' if tr_drop > 0 else 'ВЫКЛ (чистый 1:2)'}</b>\n\n"
            f"⚠️ Ошибка получения расширенных данных: {e}"
        )
        bot.reply_to(message, status_text, parse_mode="HTML")

@bot.message_handler(commands=['check_keys'])
def check_keys_cmd(message):
    if not check_auth(message): return
    key_status = "Установлен" if API_KEY else "НЕ УСТАНОВЛЕН"
    secret_status = "Установлен" if API_SECRET else "НЕ УСТАНОВЛЕН"

    masked_key = f"{API_KEY[:4]}...{API_KEY[-4:]}" if API_KEY and len(API_KEY) > 8 else "Нет"
    env_desc = "🧪 <b>DEMO TRADING</b> (<code>api-demo.bybit.com</code>)" if DEMO_MODE else "🟢 <b>LIVE MAINNET</b> (<code>api.bybit.com</code>)"

    ip_info_str = "не определен"
    try:
        ip_kwargs = {"timeout": 3}
        if BYBIT_PROXY:
            ip_kwargs["proxies"] = {"http": BYBIT_PROXY, "https": BYBIT_PROXY}
        ip_resp = requests.get("https://ipinfo.io/json", **ip_kwargs).json()
        ip_addr = ip_resp.get("ip", "?")
        country = ip_resp.get("country", "?")
        city = ip_resp.get("city", "")
        org = ip_resp.get("org", "")
        ip_info_str = f"<code>{ip_addr}</code> ({country}{f', {city}' if city else ''})"
        if org:
            ip_info_str += f" | <i>{html.escape(org[:40])}</i>"
    except Exception:
        pass

    proxy_desc = "ВКЛ (BYBIT_PROXY)" if BYBIT_PROXY else "ВЫКЛ"

    reply = (
        f"🔑 <b>Диагностика API ключей и сети:</b>\n"
        f"<b>Среда:</b> {env_desc}\n"
        f"<b>IP для Bybit:</b> {ip_info_str}\n"
        f"<b>Прокси:</b> {proxy_desc}\n"
        f"<b>API_KEY:</b> {key_status} ({masked_key})\n"
        f"<b>API_SECRET:</b> {secret_status}\n"
        f"<b>Длина KEY:</b> {len(API_KEY) if API_KEY else 0} симв.\n"
        f"<b>Длина SECRET:</b> {len(API_SECRET) if API_SECRET else 0} симв.\n\n"
        f"<i>Если IP определяется как US или Bybit отдает 403, проверьте, что в Railway после смены региона на EU West нажата кнопка Deploy, либо задайте европейский HTTP-прокси в BYBIT_PROXY.</i>"
    )
    bot.reply_to(message, reply, parse_mode="HTML")

@bot.message_handler(commands=['check_ai'])
def check_ai_manual(message):
    if not check_auth(message): return
    bot.reply_to(message, f"🧠 Собираю новости и тех. анализ для BTC...")
    news = fetch_crypto_news()
    klines = get_klines("BTCUSDT", "60", 30)
    rsi = calculate_rsi(klines)
    atr = calculate_atr(klines)
    
    try:
        response = session.get_tickers(category="linear", symbol="BTCUSDT")
        current_price = float(response['result']['list'][0]['lastPrice'])
    except Exception:
        current_price = 0.0
        
    sentiment, translated = analyze_sentiment(news, rsi, atr, current_price)
    
    bot.reply_to(message, f"📊 <b>Тех. данные:</b>\nЦена: {current_price}\nRSI: {rsi:.1f}\nATR: {atr:.1f}\n\n<b>ИИ-Сентимент:</b> {sentiment}\n\n<b>Отчет ИИ:</b>\n{translated}", parse_mode="HTML")

@bot.message_handler(commands=['balance'])
def get_balance(message):
    if not check_auth(message): return
    try:
        response = session.get_wallet_balance(accountType="UNIFIED", coin="USDT")
        
        # Если аккаунт не единый (UNIFIED), пробуем деривативный (CONTRACT)
        if not response.get('result') or not response['result'].get('list'):
            response = session.get_wallet_balance(accountType="CONTRACT", coin="USDT")
            
        if not response.get('result') or not response['result'].get('list'):
            bot.reply_to(message, "💰 <b>Баланс:</b> 0.00 USDT\n(Возможно, аккаунт пуст или ключи не имеют нужных прав)", parse_mode="HTML")
            return
            
        coins = response['result']['list'][0].get('coin', [])
        balance = 0.0
        for c in coins:
            if c.get('coin') == 'USDT':
                balance = safe_float(c.get('walletBalance', 0))
                break
                
        bot.reply_to(message, f"💰 <b>Баланс:</b> {balance:.2f} USDT", parse_mode="HTML")
    except Exception as e:
        bot.reply_to(message, f"❌ Ошибка: {e}\nПожалуйста, проверьте правильность API ключей Bybit и тип вашего аккаунта.")

@bot.message_handler(commands=['price'])
def get_price(message):
    if not check_auth(message): return
    try:
        response = session.get_tickers(category="linear", symbol="BTCUSDT")
        price = float(response['result']['list'][0]['lastPrice'])
        bot.reply_to(message, f"📈 Текущая цена <b>BTCUSDT</b>: {price}", parse_mode="HTML")
    except Exception as e:
        bot.reply_to(message, f"❌ Ошибка: {e}")

@bot.message_handler(commands=['set_mode'])
def set_mode(message):
    if not check_auth(message): return
    try:
        mode = message.text.split()[1].lower()
        if mode == 'scalp':
            state["step"] = 250
            state["trailing_drop"] = 150
            bot.reply_to(message, "🚀 <b>Режим СКАЛЬПИНГ включен!</b>\nБот ловит микро-движения. Шаг: 250, Откат: 150.", parse_mode="HTML")
        elif mode == 'standard':
            state["step"] = 500
            state["trailing_drop"] = 250
            bot.reply_to(message, "⚖️ <b>Режим СТАНДАРТ включен!</b>\nБаланс риска и прибыли. Шаг: 500, Откат: 250.", parse_mode="HTML")
        elif mode == 'safe':
            state["step"] = 800
            state["trailing_drop"] = 400
            bot.reply_to(message, "🛡 <b>Режим БЕЗОПАСНЫЙ включен!</b>\nТолько крупные движения. Шаг: 800, Откат: 400.", parse_mode="HTML")
        else:
            bot.reply_to(message, "❌ Неизвестный режим.\nДоступно: scalp, standard, safe")
        save_state(state)
    except:
        bot.reply_to(message, "Использование: /set_mode [scalp|standard|safe]")

@bot.message_handler(commands=['set_step'])
def set_step(message):
    if not check_auth(message): return
    try:
        val = float(message.text.split()[1])
        state["step"] = val
        save_state(state)
        bot.reply_to(message, f"✅ Шаг сетки установлен на {val}")
    except:
        bot.reply_to(message, "Использование: /set_step 50")

@bot.message_handler(commands=['set_qty'])
def set_qty(message):
    if not check_auth(message): return
    try:
        arg = message.text.split()[1].lower()
        if arg == "auto":
            state["fixed_qty_mode"] = False
            state["auto_pilot"] = True
            save_state(state)
            bot.reply_to(message, f"✅ Включен авторасчет объема от риска <b>{safe_float(state.get('risk_percent', 2.0), 2.0):.2f}%</b>.", parse_mode="HTML")
            return
        val = float(arg)
        if val < 0.001:
            bot.reply_to(message, "❌ Минимальный объем на Bybit: 0.001 BTC.")
            return
        state["qty"] = val
        state["fixed_qty_mode"] = True
        state["auto_pilot"] = False
        save_state(state)
        bot.reply_to(
            message,
            f"✅ Установлен фиксированный объем <b>{val} BTC</b>.\n"
            f"<i>⚠️ Внимание: при фиксированном лоте риск в $ будет меняться в зависимости от ширины SL. Вернуть расчет от % риска: /set_qty auto или /set_risk</i>",
            parse_mode="HTML"
        )
    except:
        bot.reply_to(message, "Использование: <code>/set_qty auto</code> (расчет от риска) или <code>/set_qty 0.002</code> (фикс)", parse_mode="HTML")

@bot.message_handler(commands=['set_early_cut'])
def handle_set_early_cut(message):
    if not check_auth(message): return
    try:
        val = float(message.text.split()[1])
        if val < 0 or val > 95:
            bot.reply_to(message, "❌ Укажите значение от 0 (выкл) до 95 (% от дистанции SL).")
            return
        state["early_cut_pct"] = val
        save_state(state)
        if val == 0:
            bot.reply_to(message, "✅ Early Cut <b>ОТКЛЮЧЕН</b> — позиция работает строго по биржевому SL/TP 1:2.", parse_mode="HTML")
        else:
            bot.reply_to(message, f"✅ Early Cut установлен на <b>{val:.0f}% от дистанции SL</b> (при подтвержденном пробое закрытой 15m свечи).", parse_mode="HTML")
    except (IndexError, ValueError):
        bot.reply_to(message, "Использование: <code>/set_early_cut 0</code> (выкл) или <code>/set_early_cut 70</code> (% от SL)", parse_mode="HTML")

@bot.message_handler(commands=['set_sl'])
def set_sl(message):
    if not check_auth(message): return
    try:
        val = float(message.text.split()[1])
        state["sl_percent"] = val
        save_state(state)
        bot.reply_to(message, f"✅ Лимит аварийного Stop-Loss установлен на {val}% от бюджета")
    except:
        bot.reply_to(message, "Использование: /set_sl 2")

@bot.message_handler(commands=['set_budget'])
def set_budget(message):
    if not check_auth(message): return
    try:
        val = float(message.text.split()[1])
        state["budget"] = val
        save_state(state)
        bot.reply_to(message, f"✅ Бюджет (максимальный номинал позиции) установлен на {val} USDT")
    except:
        bot.reply_to(message, "Использование: /set_budget 1000")

@bot.message_handler(commands=['close_all'])
def close_all(message):
    if not check_auth(message): return
    try:
        pos_resp = session.get_positions(category="linear", symbol="BTCUSDT")
        for p in pos_resp['result']['list']:
            if safe_float(p.get('size', 0)) > 0:
                side = "Sell" if p['side'] == "Buy" else "Buy"
                session.place_order(category="linear", symbol="BTCUSDT", side=side, orderType="Market", qty=p['size'], reduceOnly=True)
        state["in_position"] = False
        state["pending_close_sync"] = True
        state["pending_close_since"] = time.time()
        state["pending_close_silent"] = True
        state["trailing_active"] = False
        state["breakeven_moved"] = False
        state["highest_price"] = 0.0
        state["sl_price"] = 0.0
        state["tp_price"] = 0.0
        state.pop("highest_price_notified", None)
        state.pop("tp_level", None)
        state.pop("budget_exceeded_notified", None)
        state.pop("margin_error_notified", None)
        state.pop("sl_watchdog_notified", None)
        state.pop("sl_watchdog_err_notified", None)
        save_state(state)
        bot.reply_to(message, f"✅ Все позиции по BTCUSDT закрыты!")
    except Exception as e:
        bot.reply_to(message, f"❌ Ошибка: {e}")

@bot.message_handler(commands=['set_leverage'])
def set_leverage(message):
    if not check_auth(message): return
    try:
        val = int(message.text.split()[1])
        session.set_leverage(category="linear", symbol="BTCUSDT", buyLeverage=str(val), sellLeverage=str(val))
        bot.reply_to(message, f"✅ Плечо установлено на {val}x")
    except Exception as e:
        bot.reply_to(message, f"❌ Ошибка: (Возможно плечо уже стоит {val}x) {e}")


@bot.message_handler(commands=['auto_pilot'])
def auto_pilot_toggle(message):
    if not check_auth(message): return
    current = state.get("auto_pilot", True)
    new_val = not current
    state["auto_pilot"] = new_val
    state["fixed_qty_mode"] = not new_val
    save_state(state)

    if new_val:
        bot.reply_to(message, f"🧠 <b>ДИНАМИЧЕСКИЙ РИСК-САЙЗИНГ ВКЛЮЧЕН!</b>\nОбъем сделки рассчитывается автоматически под фиксированный риск <b>{state.get('risk_percent', 2.0):.2f}%</b> от бюджета при любой ширине ATR-стопа.", parse_mode="HTML")
    else:
        bot.reply_to(message, f"🧠 Переключено на фиксированный объем: <code>{state.get('qty', 0.002)} BTC</code> (изменить: /set_qty, вернуть риск-сайзинг: /auto_pilot или /set_risk).", parse_mode="HTML")

# ================= СИСТЕМА ПОЛНОЙ СТАТИСТИКИ И ОТЧЕТНОСТИ =================

def fetch_closed_trades(period_hours=None, limit=100):
    """
    Загружает закрытые сделки напрямую из Bybit Closed PnL API.
    При необходимости фильтрует по заданному окну в часах (например, 24ч, 168ч, 720ч).
    """
    try:
        try:
            resp = session.get_closed_pnl(category="linear", symbol="BTCUSDT", limit=min(limit, 100))
        except Exception:
            resp = session.get_closed_pnl(category="linear", limit=min(limit, 100))
            
        raw_list = resp.get('result', {}).get('list', [])
        if not raw_list:
            return []
            
        now_ms = time.time() * 1000
        cutoff_ms = (now_ms - period_hours * 3600 * 1000) if period_hours else 0
        
        filtered = []
        for t in raw_list:
            t_time = safe_float(t.get('updatedTime') or t.get('createdTime'), 0)
            if cutoff_ms == 0 or t_time >= cutoff_ms:
                filtered.append(t)
        return filtered
    except Exception as e:
        print(f"Error fetching closed trades: {e}")
        return []

def compute_trade_metrics(trades):
    """
    Вычисляет полную профессиональную аналитику торговли:
    - Net PnL, Win Rate, Profit Factor, Gross Profit/Loss, Avg Win/Loss, Best/Worst Trade, Fees, Volume
    """
    if not trades:
        return {
            "total_trades": 0,
            "wins": 0,
            "losses": 0,
            "breakeven": 0,
            "win_rate": 0.0,
            "net_pnl": 0.0,
            "gross_profit": 0.0,
            "gross_loss": 0.0,
            "profit_factor": 0.0,
            "avg_win": 0.0,
            "avg_loss": 0.0,
            "best_trade": 0.0,
            "worst_trade": 0.0,
            "total_fees": 0.0,
            "total_volume": 0.0
        }
        
    wins_list = []
    losses_list = []
    be_list = []
    pnls = []
    total_fees = 0.0
    total_volume = 0.0
    
    for t in trades:
        pnl = safe_float(t.get('closedPnl', 0))
        qty = safe_float(t.get('qty', 0))
        exit_p = safe_float(t.get('avgExitPrice', 0)) or safe_float(t.get('orderPrice', 0))
        fee = safe_float(t.get('cumExecFee', 0)) or safe_float(t.get('execFee', 0))
        
        total_fees += abs(fee)
        total_volume += (qty * exit_p)
        pnls.append(pnl)
        
        if pnl > 0.00001:
            wins_list.append(pnl)
        elif pnl < -0.00001:
            losses_list.append(abs(pnl))
        else:
            be_list.append(pnl)
            
    total_count = len(trades)
    wins_count = len(wins_list)
    losses_count = len(losses_list)
    be_count = len(be_list)
    
    net_pnl = sum(pnls)
    gross_profit = sum(wins_list)
    gross_loss = sum(losses_list)
    
    win_rate = (wins_count / total_count * 100.0) if total_count > 0 else 0.0
    
    if gross_loss > 0:
        profit_factor = gross_profit / gross_loss
    elif gross_profit > 0:
        profit_factor = 99.99
    else:
        profit_factor = 1.0
        
    avg_win = (gross_profit / wins_count) if wins_count > 0 else 0.0
    avg_loss = (gross_loss / losses_count) if losses_count > 0 else 0.0
    best_trade = max(pnls) if pnls else 0.0
    worst_trade = min(pnls) if pnls else 0.0
    
    return {
        "total_trades": total_count,
        "wins": wins_count,
        "losses": losses_count,
        "breakeven": be_count,
        "win_rate": win_rate,
        "net_pnl": net_pnl,
        "gross_profit": gross_profit,
        "gross_loss": gross_loss,
        "profit_factor": profit_factor,
        "avg_win": avg_win,
        "avg_loss": avg_loss,
        "best_trade": best_trade,
        "worst_trade": worst_trade,
        "total_fees": total_fees,
        "total_volume": total_volume
    }

def get_status_inline_keyboard():
    markup = InlineKeyboardMarkup(row_width=2)
    b_refresh = InlineKeyboardButton("🔄 Обновить статус", callback_data="status_refresh")
    b_report = InlineKeyboardButton("📊 Полный отчет", callback_data="stats_all")
    b_24h = InlineKeyboardButton("⏱ 24 часа", callback_data="stats_24h")
    b_7d = InlineKeyboardButton("📅 7 дней", callback_data="stats_7d")
    b_recent = InlineKeyboardButton("🧾 Посл. 10 сделок", callback_data="stats_recent")
    b_csv = InlineKeyboardButton("📥 Скачать CSV", callback_data="stats_csv")
    markup.add(b_refresh, b_report)
    markup.add(b_24h, b_7d)
    markup.add(b_recent, b_csv)
    return markup

def get_stats_inline_keyboard():
    markup = InlineKeyboardMarkup(row_width=2)
    b_status = InlineKeyboardButton("🤖 Статус бота", callback_data="show_status")
    b4 = InlineKeyboardButton("🏆 Все время", callback_data="stats_all")
    b1 = InlineKeyboardButton("⏱ 24 часа", callback_data="stats_24h")
    b2 = InlineKeyboardButton("📅 7 дней", callback_data="stats_7d")
    b3 = InlineKeyboardButton("🗓 30 дней", callback_data="stats_30d")
    b5 = InlineKeyboardButton("🧾 Посл. 10 сделок", callback_data="stats_recent")
    b6 = InlineKeyboardButton("📥 Скачать CSV", callback_data="stats_csv")
    markup.add(b_status, b4)
    markup.add(b1, b2)
    markup.add(b3, b5)
    markup.add(b6)
    return markup

def generate_full_status_text():
    """
    Формирует полный объединенный статус бота:
    1. Торгует бот или нет (АКТИВНА / НА ПАУЗЕ ИИ / ВЫКЛ)
    2. Текущая цена Bybit в реальном времени
    3. Открытая позиция: размер (BTC), вход, uPnL, номинал vs маржа, реальные SL и TP на бирже!
    4. Баланс кошелька USDT
    5. Параметры стратегии (одиночные сделки 1:2 R:R, риск, БУ на +1R, трейлинг)
    6. Полная аналитика торговли Bybit Closed PnL
    """
    is_auto = state.get("auto_trade", False)
    is_paused = state.get("auto_paused", False)
    if is_auto and is_paused:
        status_trade_str = "⏸ <b>НА ПАУЗЕ ИИ</b> (Новые входы закрыты, открытые позиции под защитой)"
    elif is_auto:
        status_trade_str = "🟢 <b>АКТИВНА (ТОРГУЕТ)</b>"
    else:
        status_trade_str = "🛑 <b>ВЫКЛЮЧЕНА (Остановлена)</b>"

    use_fixed_qty = bool(state.get("fixed_qty_mode", False)) and not bool(state.get("auto_pilot", True))
    auto_pilot_str = f"⏸ ВЫКЛ (Фикс {state.get('qty', 0.002)} BTC)" if use_fixed_qty else f"✅ ВКЛ (Фикс. риск {state.get('risk_percent', 2.0):.2f}%)"
    aggression = str(state.get("aggression", "normal")).upper()

    current_price = 0.0
    try:
        ticker_resp = session.get_tickers(category="linear", symbol="BTCUSDT")
        if ticker_resp.get("result", {}).get("list"):
            current_price = safe_float(ticker_resp["result"]["list"][0].get("lastPrice", 0))
    except Exception as e:
        print(f"Status ticker fetch error: {e}")

    pos_size = 0.0
    avg_price = 0.0
    unrealised_pnl = 0.0
    pos_margin = 0.0
    pos_value = 0.0
    liq_price = 0.0
    exch_sl = 0.0
    exch_tp = 0.0
    pos_side = "None"
    try:
        pos_resp = session.get_positions(category="linear", symbol="BTCUSDT")
        if pos_resp.get("result", {}).get("list"):
            p_data = pos_resp["result"]["list"][0]
            pos_size = safe_float(p_data.get("size", 0))
            avg_price = safe_float(p_data.get("avgPrice", 0))
            unrealised_pnl = safe_float(p_data.get("unrealisedPnl", 0))
            pos_margin = safe_float(p_data.get("positionIM", 0))
            pos_value = safe_float(p_data.get("positionValue", 0)) or (pos_size * current_price)
            liq_price = safe_float(p_data.get("liqPrice", 0))
            exch_sl = safe_float(p_data.get("stopLoss", 0))
            exch_tp = safe_float(p_data.get("takeProfit", 0))
            pos_side = p_data.get("side", "None")
    except Exception as e:
        print(f"Status position fetch error: {e}")

    if pos_size > 0:
        upnl_sign = "+" if unrealised_pnl > 0 else ""
        upnl_pct = (unrealised_pnl / pos_margin * 100) if pos_margin > 0 else 0.0
        upnl_badge = "🟢" if unrealised_pnl > 0 else ("🔴" if unrealised_pnl < 0 else "⚪")
        side_label = "LONG" if pos_side == "Buy" else ("SHORT" if pos_side == "Sell" else pos_side.upper())
        sl_str = f"<code>{exch_sl:,.1f}</code> ✅" if exch_sl > 0 else "⚠️ <b>НЕ УСТАНОВЛЕН</b>"
        tp_str = f"<code>{exch_tp:,.1f}</code> ✅" if exch_tp > 0 else "⚠️ <b>НЕ УСТАНОВЛЕН</b>"
        pos_details = (
            f"• Статус: 🟢 <b>В позиции ({side_label})</b>\n"
            f"• Объем: <b>{pos_size} BTC</b> (Номинал: <code>{pos_value:.1f}$</code> | Маржа: <code>{pos_margin:.2f}$</code>)\n"
            f"• Вход: <code>{avg_price:,.1f} USDT</code>\n"
            f"• uPnL: {upnl_badge} <b>{upnl_sign}{unrealised_pnl:.2f} USDT</b> (<code>{upnl_pct:+.2f}%</code>)\n"
            f"• Биржевой SL: {sl_str}\n"
            f"• Биржевой TP: {tp_str}"
        )
        if liq_price > 0:
            pos_details += f"\n• Ликвидация: <code>{liq_price:,.1f} USDT</code>"
    else:
        pos_details = "• Статус: ⚪ <b>Вне позиции</b> (ожидает закрытую 15m свечу для входа)"

    wallet_bal = 0.0
    avail_bal = 0.0
    try:
        bal_resp = session.get_wallet_balance(accountType="UNIFIED", coin="USDT")
        if not bal_resp.get("result") or not bal_resp["result"].get("list"):
            bal_resp = session.get_wallet_balance(accountType="CONTRACT", coin="USDT")
        if bal_resp.get("result", {}).get("list"):
            coins = bal_resp["result"]["list"][0].get("coin", [])
            for c in coins:
                if c.get("coin") == "USDT":
                    wallet_bal = safe_float(c.get("walletBalance", 0))
                    avail_bal = safe_float(c.get("availableToWithdraw", 0)) or safe_float(c.get("walletBalance", 0))
                    break
    except Exception as e:
        print(f"Status balance error: {e}")

    rr_ratio = safe_float(state.get("rr_ratio", 2.0), 2.0)
    qty = state.get("qty", 0.002)
    budget = state.get("budget", 1000)
    early_cut_pct = safe_float(state.get("early_cut_pct", 0.0), 0.0)
    trailing_drop = safe_float(state.get("trailing_drop", 0.0), 0.0)
    trailing_active = "✅ ДА" if state.get("trailing_active") else "⏸ НЕТ"
    be_status = "✅ В безубытке" if state.get("breakeven_moved") else ("ВКЛ на +1R" if state.get("breakeven_at_1r", False) else "ВЫКЛ (чистый 1:2)")

    try:
        trades_24h = fetch_closed_trades(period_hours=24)
        m24 = compute_trade_metrics(trades_24h)
    except Exception:
        m24 = compute_trade_metrics([])

    try:
        trades_all = fetch_closed_trades(period_hours=None)
        m_all = compute_trade_metrics(trades_all)
    except Exception:
        m_all = compute_trade_metrics([])

    pnl_24_sign = "+" if m24["net_pnl"] > 0 else ""
    pnl_all_sign = "+" if m_all["net_pnl"] > 0 else ""
    badge_24 = "🟢" if m24["net_pnl"] > 0 else ("🔴" if m24["net_pnl"] < 0 else "⚪")
    badge_all = "🟢" if m_all["net_pnl"] > 0 else ("🔴" if m_all["net_pnl"] < 0 else "⚪")
    cur_price_str = f"<b>{current_price:,.1f} USDT</b>" if current_price > 0 else "<code>API Недоступен</code>"

    trail_str = f"{trailing_drop:.0f} USDT ({trailing_active})" if trailing_drop > 0 else "ВЫКЛ (чистый 1:2)"
    cut_str = f"{early_cut_pct:.0f}% от SL" if early_cut_pct > 0 else "ВЫКЛ"

    sizing_line = (
        f"• Режим объема: <code>Фикс {qty} BTC</code> | Лимит номинала: <code>{budget} USDT</code>"
        if (bool(state.get("fixed_qty_mode", False)) and not bool(state.get("auto_pilot", True)))
        else f"• Объем: <code>Авто под риск {safe_float(state.get('risk_percent', 2.0), 2.0):.2f}% (~{safe_float(budget) * safe_float(state.get('risk_percent', 2.0), 2.0) / 100:.1f}$)</code> | Лимит: <code>{budget} USDT</code>"
    )
    env_badge = "🧪 DEMO" if DEMO_MODE else "🟢 LIVE"
    msg = (
        f"🤖 <b>СТАТУС И АНАЛИТИКА БОТА (BTCUSDT • {env_badge})</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━\n"
        f"⚡ <b>Автоторговля:</b> {status_trade_str}\n"
        f"🧠 <b>Автопилот:</b> {auto_pilot_str}\n"
        f"🎯 <b>Фильтр входа:</b> <code>{aggression}</code> (Закрытые 15m свечи)\n"
        f"🤖 <b>Модель ИИ:</b> <code>{GEMINI_MODEL}</code>\n\n"
        f"📈 <b>РЫНОК И БАЛАНС:</b>\n"
        f"• Цена BTC: {cur_price_str}\n"
        f"• Баланс кошелька: <b>{wallet_bal:.2f} USDT</b> (Доступно: {avail_bal:.2f})\n\n"
        f"💼 <b>ТЕКУЩАЯ ПОЗИЦИЯ:</b>\n"
        f"{pos_details}\n\n"
        f"⚙️ <b>СТРАТЕГИЯ (ОДИНОЧНЫЕ СДЕЛКИ):</b>\n"
        f"• Risk:Reward: <b>1 : {rr_ratio:g}</b> (SL от ATR x{state.get('sl_atr_mult', 2.0):g})\n"
        f"{sizing_line}\n"
        f"• Перевод в БУ: <code>{be_status}</code> | Трейлинг: <code>{trail_str}</code>\n"
        f"• Early Cut: <code>{cut_str}</code>\n\n"
        f"━━━━━━━━━━━━━━━━━━━━━━\n"
        f"📊 <b>РЕЗУЛЬТАТЫ ТОРГОВЛИ (АНАЛИТИКА):</b>\n"
        f"💰 <b>PnL за 24 часа:</b> {badge_24} <code>{pnl_24_sign}{m24['net_pnl']:.2f} USDT</code>\n"
        f"🎯 <b>Винрейт (24ч):</b> <b>{m24['win_rate']:.1f}%</b> ({m24['wins']}W / {m24['losses']}L)\n"
        f"💰 <b>PnL общий (Bybit):</b> {badge_all} <code>{pnl_all_sign}{m_all['net_pnl']:.2f} USDT</code>\n"
        f"🏆 <b>Винрейт общий:</b> <b>{m_all['win_rate']:.1f}%</b> ({m_all['wins']}W / {m_all['losses']}L / {m_all['breakeven']}BE)\n"
        f"⚖️ <b>Профит-фактор:</b> <b>{m_all['profit_factor']:.2f}</b>\n"
        f"💳 <b>Комиссии биржи:</b> <code>{m_all['total_fees']:.2f} USDT</code>\n"
        f"🧾 <b>Всего закрыто сделок:</b> {m_all['total_trades']}\n"
        f"━━━━━━━━━━━━━━━━━━━━━━"
    )
    return msg

def format_stats_report(metrics, period_name="За все время"):
    pnl = metrics["net_pnl"]
    pnl_sign = "+" if pnl > 0 else ""
    pnl_badge = "🟢 В ПЛЮСЕ" if pnl > 0 else ("🔴 В МИНУСЕ" if pnl < 0 else "⚪ В НОЛЬ")
    
    filled_blocks = min(10, max(0, int(round(metrics["win_rate"] / 10))))
    bar = "█" * filled_blocks + "░" * (10 - filled_blocks)
    
    text = (
        f"📊 <b>ПОЛНЫЙ ОТЧЕТ И СТАТИСТИКА БОТА</b>\n"
        f"Период: <b>{period_name}</b>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━\n"
        f"💰 <b>Чистый PnL:</b> <code>{pnl_sign}{pnl:.2f} USDT</code> ({pnl_badge})\n\n"
        f"🎯 <b>Винрейт (Win Rate):</b> <b>{metrics['win_rate']:.1f}%</b>\n"
        f"<code>[{bar}]</code>\n"
        f"• Всего закрыто сделок: <b>{metrics['total_trades']}</b>\n"
        f"• Прибыльных (Win): <b>{metrics['wins']}</b> 🟢\n"
        f"• Убыточных (Loss): <b>{metrics['losses']}</b> 🔴\n"
        f"• В безубыток (BE): <b>{metrics['breakeven']}</b> ⚪\n\n"
        f"⚖️ <b>Показатели эффективности:</b>\n"
        f"• Профит-фактор: <b>{metrics['profit_factor']:.2f}</b>\n"
        f"• Общая прибыль (Gross): <code>+{metrics['gross_profit']:.2f} USDT</code>\n"
        f"• Общий убыток (Gross): <code>-{metrics['gross_loss']:.2f} USDT</code>\n"
        f"• Средний плюс (Avg Win): <code>+{metrics['avg_win']:.2f} USDT</code>\n"
        f"• Средний минус (Avg Loss): <code>-{metrics['avg_loss']:.2f} USDT</code>\n"
        f"• Лучшая сделка: <code>+{metrics['best_trade']:.2f} USDT</code> 🚀\n"
        f"• Худшая сделка: <code>{metrics['worst_trade']:.2f} USDT</code> 🛡\n\n"
        f"💳 <b>Комиссии биржи:</b> <code>{metrics['total_fees']:.2f} USDT</code>\n"
        f"📦 <b>Оборот (Volume):</b> <code>~{metrics['total_volume']:.2f} USDT</code>\n"
        f"━━━━━━━━━━━━━━━━━━━━━━\n"
        f"<i>Нажмите кнопки ниже для переключения периода или выгрузки:</i>"
    )
    return text

def format_recent_trades_message(trades, count=10):
    if not trades:
        return "ℹ️ Нет закрытых сделок в истории биржи."
        
    trades_subset = trades[:count]
    lines = [f"🧾 <b>Последние {len(trades_subset)} закрытых сделок (Bybit)</b>\n━━━━━━━━━━━━━━━━━━━━━━"]
    
    for i, t in enumerate(trades_subset, 1):
        t_time_ms = safe_float(t.get('updatedTime') or t.get('createdTime'), 0)
        dt_str = time.strftime('%d.%m %H:%M', time.gmtime(t_time_ms / 1000)) if t_time_ms else "Н/Д"
        side = t.get('side', 'Buy')
        action_name = "LONG" if side == "Buy" else "SHORT"
        qty = safe_float(t.get('qty', 0))
        entry_p = safe_float(t.get('avgEntryPrice', 0)) or safe_float(t.get('orderPrice', 0))
        exit_p = safe_float(t.get('avgExitPrice', 0))
        pnl = safe_float(t.get('closedPnl', 0))
        symbol = t.get('symbol', 'BTCUSDT')
        
        sign = "+" if pnl > 0 else ""
        icon = "🟢" if pnl > 0 else ("🔴" if pnl < 0 else "⚪")
        
        lines.append(
            f"{i}️⃣ <b>{dt_str}</b> | <b>{action_name}</b> {qty} {symbol.replace('USDT','')}\n"
            f"   Вход: <code>{entry_p:.1f}</code> ➔ Выход: <code>{exit_p:.1f}</code>\n"
            f"   PnL: <b>{sign}{pnl:.2f} USDT</b> {icon}"
        )
    lines.append("━━━━━━━━━━━━━━━━━━━━━━")
    return "\n".join(lines)

def generate_trades_csv_content(trades):
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow([
        "DateTime_UTC", "Symbol", "Side", "Qty", 
        "AvgEntryPrice", "AvgExitPrice", "ClosedPnL_USDT", 
        "Fee_USDT", "Leverage", "OrderID"
    ])
    
    for t in trades:
        t_time_ms = safe_float(t.get('updatedTime') or t.get('createdTime'), 0)
        dt_str = time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime(t_time_ms / 1000)) if t_time_ms else ""
        writer.writerow([
            dt_str,
            t.get('symbol', 'BTCUSDT'),
            t.get('side', ''),
            t.get('qty', ''),
            t.get('avgEntryPrice', ''),
            t.get('avgExitPrice', ''),
            t.get('closedPnl', ''),
            t.get('cumExecFee', '') or t.get('execFee', ''),
            t.get('leverage', ''),
            t.get('orderId', '')
        ])
    return output.getvalue().encode('utf-8')

@bot.message_handler(commands=['stats', 'report'])
def stats_cmd(message):
    if not check_auth(message): return
    try:
        trades = fetch_closed_trades(period_hours=None)
        metrics = compute_trade_metrics(trades)
        text = format_stats_report(metrics, period_name="За все время (история Bybit)")
        bot.reply_to(message, text, reply_markup=get_stats_inline_keyboard(), parse_mode="HTML")
    except Exception as e:
        bot.reply_to(message, f"❌ Ошибка при получении статистики: {e}")

@bot.message_handler(commands=['export_csv'])
def export_csv_cmd(message):
    if not check_auth(message): return
    try:
        trades = fetch_closed_trades(limit=100)
        if not trades:
            bot.reply_to(message, "ℹ️ На бирже пока нет закрытых сделок для экспорта.")
            return
        csv_bytes = generate_trades_csv_content(trades)
        csv_file = io.BytesIO(csv_bytes)
        csv_file.name = f"trades_report_BTC_{time.strftime('%Y%m%d_%H%M')}.csv"
        bot.send_document(
            message.chat.id, 
            csv_file, 
            caption=f"📊 <b>Экспорт торговой истории Bybit</b>\nВсего сделок в выгрузке: {len(trades)}\nФормат: CSV (Excel / Google Sheets).",
            parse_mode="HTML"
        )
    except Exception as e:
        bot.reply_to(message, f"❌ Ошибка при генерации CSV: {e}")

@bot.message_handler(commands=['last_trades'])
def last_trades_cmd(message):
    if not check_auth(message): return
    try:
        trades = fetch_closed_trades(limit=10)
        text = format_recent_trades_message(trades, count=10)
        bot.reply_to(message, text, reply_markup=get_stats_inline_keyboard(), parse_mode="HTML")
    except Exception as e:
        bot.reply_to(message, f"❌ Ошибка: {e}")

@bot.callback_query_handler(func=lambda call: call.data and (call.data.startswith('stats_') or call.data in ('show_status', 'status_refresh')))
def handle_stats_callbacks(call):
    if call.from_user.id != ALLOWED_USER_ID:
        try:
            bot.answer_callback_query(call.id, "Доступ запрещен!")
        except Exception:
            pass
        return
        
    data = call.data
    try:
        if data in ("show_status", "status_refresh"):
            text = generate_full_status_text()
            try:
                bot.edit_message_text(text, chat_id=call.message.chat.id, message_id=call.message.message_id, reply_markup=get_status_inline_keyboard(), parse_mode="HTML")
                bot.answer_callback_query(call.id, "✅ Статус бота обновлен")
            except Exception as edit_err:
                if "message is not modified" in str(edit_err).lower():
                    bot.answer_callback_query(call.id, "⚡ Данные уже актуальны")
                else:
                    bot.answer_callback_query(call.id, f"Ошибка: {edit_err}")
        elif data == "stats_24h":
            trades = fetch_closed_trades(period_hours=24)
            metrics = compute_trade_metrics(trades)
            text = format_stats_report(metrics, period_name="За последние 24 часа")
            bot.edit_message_text(text, chat_id=call.message.chat.id, message_id=call.message.message_id, reply_markup=get_stats_inline_keyboard(), parse_mode="HTML")
            bot.answer_callback_query(call.id, "Статистика за 24 часа")
        elif data == "stats_7d":
            trades = fetch_closed_trades(period_hours=168)
            metrics = compute_trade_metrics(trades)
            text = format_stats_report(metrics, period_name="За последние 7 дней")
            bot.edit_message_text(text, chat_id=call.message.chat.id, message_id=call.message.message_id, reply_markup=get_stats_inline_keyboard(), parse_mode="HTML")
            bot.answer_callback_query(call.id, "Статистика за 7 дней")
        elif data == "stats_30d":
            trades = fetch_closed_trades(period_hours=720)
            metrics = compute_trade_metrics(trades)
            text = format_stats_report(metrics, period_name="За последние 30 дней")
            bot.edit_message_text(text, chat_id=call.message.chat.id, message_id=call.message.message_id, reply_markup=get_stats_inline_keyboard(), parse_mode="HTML")
            bot.answer_callback_query(call.id, "Статистика за 30 дней")
        elif data == "stats_all":
            trades = fetch_closed_trades(period_hours=None)
            metrics = compute_trade_metrics(trades)
            text = format_stats_report(metrics, period_name="За все время (история Bybit)")
            bot.edit_message_text(text, chat_id=call.message.chat.id, message_id=call.message.message_id, reply_markup=get_stats_inline_keyboard(), parse_mode="HTML")
            bot.answer_callback_query(call.id, "Статистика за все время")
        elif data == "stats_recent":
            trades = fetch_closed_trades(limit=10)
            text = format_recent_trades_message(trades, count=10)
            bot.edit_message_text(text, chat_id=call.message.chat.id, message_id=call.message.message_id, reply_markup=get_stats_inline_keyboard(), parse_mode="HTML")
            bot.answer_callback_query(call.id, "Последние 10 сделок")
        elif data == "stats_csv":
            bot.answer_callback_query(call.id, "Формирую CSV...")
            trades = fetch_closed_trades(limit=100)
            if not trades:
                bot.send_message(call.message.chat.id, "ℹ️ Нет закрытых сделок для экспорта.")
                return
            csv_bytes = generate_trades_csv_content(trades)
            csv_file = io.BytesIO(csv_bytes)
            csv_file.name = f"trading_report_BTC_{time.strftime('%Y%m%d_%H%M')}.csv"
            bot.send_document(call.message.chat.id, csv_file, caption="📥 <b>Полный отчет по сделкам Bybit (CSV)</b>\nФайл можно открыть в Excel или Google Таблицах.", parse_mode="HTML")
    except Exception as e:
        try:
            bot.answer_callback_query(call.id, f"Ошибка: {e}")
        except Exception:
            pass

@bot.message_handler(commands=['profit'])
def profit_cmd(message):
    if not check_auth(message): return
    try:
        trades = fetch_closed_trades(limit=50)
        metrics = compute_trade_metrics(trades)
        pnl = metrics["net_pnl"]
        sign = "+" if pnl > 0 else ""
        badge = "🟢 В ПЛЮСЕ" if pnl > 0 else ("🔴 В МИНУСЕ" if pnl < 0 else "⚪")
        
        reply = (
            f"💸 <b>Финансовый результат (последние 50 сделок):</b>\n"
            f"Чистый PnL: <b>{sign}{pnl:.2f} USDT</b> ({badge})\n"
            f"Винрейт: <b>{metrics['win_rate']:.1f}%</b> ({metrics['wins']}W / {metrics['losses']}L)\n"
            f"Комиссии биржи: <code>{metrics['total_fees']:.2f} USDT</code>\n\n"
            f"<i>Для детальной аналитики по периодам и выгрузки нажмите кнопки ниже или используйте /stats</i>"
        )
        bot.reply_to(message, reply, reply_markup=get_stats_inline_keyboard(), parse_mode="HTML")
    except Exception as e:
        bot.reply_to(message, f"❌ Ошибка: {e}")


# ================= ОСНОВНОЙ ЦИКЛ БОТА =================

def monitor_price():
    global last_ai_check, last_report_time
    last_ai_check = 0
    last_report_time = 0

    while True:
        try:
            now_ts = time.time()

            # 1. ВСЕГДА получаем актуальную цену и позицию с биржи (независимо от auto_trade / auto_paused)
            response = session.get_tickers(category="linear", symbol="BTCUSDT")
            current_price = float(response['result']['list'][0]['lastPrice'])

            pos_resp = session.get_positions(category="linear", symbol="BTCUSDT")
            pos_size = 0.0
            unrealised_pnl = 0.0
            position_im = 0.0
            position_value = 0.0
            avg_price = current_price
            exch_sl = 0.0
            exch_tp = 0.0
            pos_side = "Buy"
            pos_idx = 0
            pos_data = {}

            if pos_resp.get('result') and pos_resp['result'].get('list'):
                pos_data = pos_resp['result']['list'][0]
                pos_size = safe_float(pos_data.get('size', 0))
                unrealised_pnl = safe_float(pos_data.get('unrealisedPnl', 0))
                position_im = safe_float(pos_data.get('positionIM', 0))
                position_value = safe_float(pos_data.get('positionValue', 0))
                avg_price = safe_float(pos_data.get('avgPrice'), current_price) if pos_size > 0 else current_price
                exch_sl = safe_float(pos_data.get('stopLoss', 0))
                exch_tp = safe_float(pos_data.get('takeProfit', 0))
                pos_side = pos_data.get('side', 'Buy') or 'Buy'
                pos_idx = int(pos_data.get('positionIdx', 0) or 0)

            is_long = (pos_side == "Buy")
            rr = max(1.5, safe_float(state.get("rr_ratio", 2.0), 2.0))
            budget = safe_float(state.get("budget", 1000.0), 1000.0)

            # 2. ОТСЛЕЖИВАНИЕ ЗАКРЫТИЯ СДЕЛКИ НА БИРЖЕ (с ожиданием задержки Closed PnL API)
            if pos_size == 0 and state.get("in_position"):
                state["in_position"] = False
                state["trailing_active"] = False
                state["breakeven_moved"] = False
                state["highest_price"] = 0.0
                state["lowest_price"] = 0.0
                state["sl_price"] = 0.0
                state["tp_price"] = 0.0
                state["pending_close_sync"] = True
                state["pending_close_since"] = now_ts
                state["pending_close_silent"] = False
                state.pop("highest_price_notified", None)
                state.pop("breakeven_notified", None)
                state.pop("sl_watchdog_notified", None)
                state.pop("sl_watchdog_err_notified", None)
                state.pop("budget_exceeded_notified", None)
                state.pop("margin_error_notified", None)
                save_state(state)

            if pos_size == 0 and state.get("pending_close_sync"):
                closed_trades = fetch_closed_trades(limit=5)
                latest_tr = closed_trades[0] if closed_trades else None
                last_rep_id = state.get("last_closed_order_id")
                tr_id = latest_tr.get("orderId") if latest_tr else None
                tr_epoch = safe_float(latest_tr.get("updatedTime") or latest_tr.get("createdTime"), 0) / 1000.0 if latest_tr else 0.0
                opened_at = safe_float(state.get("position_opened_at", 0.0), 0.0)

                is_matching_close = (
                    latest_tr is not None
                    and tr_id != last_rep_id
                    and (opened_at == 0.0 or tr_epoch >= opened_at - 10.0)
                    and (now_ts - tr_epoch < 3600)
                )

                if is_matching_close:
                    real_pnl = safe_float(latest_tr.get("closedPnl", 0.0))
                    exit_p = safe_float(latest_tr.get("avgExitPrice") or latest_tr.get("orderPrice"), current_price)
                    entry_p = safe_float(latest_tr.get("avgEntryPrice"), avg_price)
                    tr_qty = safe_float(latest_tr.get("qty", 0.0))
                    fee_val = abs(safe_float(latest_tr.get("cumExecFee") or latest_tr.get("execFee"), 0.0))
                    is_silent = bool(state.get("pending_close_silent", False))

                    state["last_closed_order_id"] = tr_id
                    state["pending_close_sync"] = False
                    state["pending_close_silent"] = False

                    if not is_silent:
                        if real_pnl < 0:
                            state["entry_cooldown_until"] = now_ts + 900  # 15 мин пауза после стопа
                        log_trade("Exchange TP/SL Close", tr_qty, exit_p, real_pnl)
                        save_state(state)

                        emoji = "🎯" if real_pnl >= 0 else "🛑"
                        res_title = "Сделка закрыта по TP в ПЛЮС!" if real_pnl >= 0 else "Сработал биржевой Stop-Loss"
                        sign = "+" if real_pnl > 0 else ""
                        cooldown_note = "\n⏳ Пауза 15 мин перед новым входом." if real_pnl < 0 else ""
                        bot.send_message(
                            ALLOWED_USER_ID,
                            f"{emoji} <b>{res_title} (BTCUSDT)</b>\n"
                            f"• Вход: <code>{entry_p:.1f}</code> ➔ Выход: <code>{exit_p:.1f}</code>\n"
                            f"• Объем: <b>{tr_qty} BTC</b> | Комиссия: <code>{fee_val:.3f}$</code>\n"
                            f"• Итоговый PnL: <b>{sign}{real_pnl:.2f} USDT</b>{cooldown_note}",
                            parse_mode="HTML"
                        )
                    else:
                        save_state(state)
                elif (now_ts - safe_float(state.get("pending_close_since", now_ts))) >= 45.0:
                    # Таймаут ожидания Closed PnL API (45 сек) — подстраховка по последнему uPnL
                    is_silent = bool(state.get("pending_close_silent", False))
                    last_upnl = safe_float(state.get("last_known_upnl", 0.0), 0.0)
                    state["pending_close_sync"] = False
                    state["pending_close_silent"] = False
                    if not is_silent and last_upnl < 0:
                        state["entry_cooldown_until"] = now_ts + 900
                        bot.send_message(
                            ALLOWED_USER_ID,
                            f"🛑 <b>Позиция закрыта (Bybit API задержал детали сделки)</b>\n"
                            f"• Последний uPnL был: <b>{last_upnl:.2f} USDT</b>\n"
                            f"⏳ Включена защитная пауза 15 мин.",
                            parse_mode="HTML"
                        )
                    save_state(state)

            # 3. WATCHDOG БИРЖЕВЫХ SL/TP: работает ВСЕГДА при открытой позиции (даже если рестарт сбросил auto_trade)
            pos_closed_in_cycle = False
            if pos_size > 0:
                state["last_known_upnl"] = unrealised_pnl
                if not state.get("in_position"):
                    state["in_position"] = True
                    state["position_opened_at"] = now_ts
                    state["pending_close_sync"] = False
                    state["pending_close_silent"] = False
                    state["trade_direction"] = pos_side
                    state["base_price"] = avg_price
                    save_state(state)

                if exch_sl <= 0 or exch_tp <= 0:
                    klines_wd = get_klines("BTCUSDT", "15", 60)
                    calc_sl, calc_tp, wd_sl_dist, _ = calculate_sl_tp_levels(avg_price, klines_wd, rr_ratio=rr)
                    if not is_long:
                        calc_sl = round(avg_price + wd_sl_dist, 1)
                        calc_tp = round(max(100.0, avg_price - wd_sl_dist * rr), 1)
                    target_sl = exch_sl if exch_sl > 0 else calc_sl
                    target_tp = exch_tp if exch_tp > 0 else calc_tp

                    # Баг 4: если цена УЖЕ пробила расчетный SL, Bybit отклонит set_trading_stop — закрываем экстренно по рынку!
                    sl_already_breached = (exch_sl <= 0) and (
                        (is_long and current_price <= target_sl) or ((not is_long) and current_price >= target_sl)
                    )
                    if sl_already_breached:
                        close_side = "Sell" if is_long else "Buy"
                        session.place_order(category="linear", symbol="BTCUSDT", side=close_side, orderType="Market", qty=str(pos_size), reduceOnly=True, positionIdx=pos_idx)
                        log_trade("Watchdog Emergency SL", pos_size, current_price, unrealised_pnl)
                        state["in_position"] = False
                        state["pending_close_sync"] = True
                        state["pending_close_since"] = now_ts
                        state["pending_close_silent"] = True
                        state["entry_cooldown_until"] = now_ts + 900
                        state["trailing_active"] = False
                        state["breakeven_moved"] = False
                        state["sl_price"] = 0.0
                        state["tp_price"] = 0.0
                        save_state(state)
                        bot.send_message(
                            ALLOWED_USER_ID,
                            f"🚨 <b>Watchdog: цена ({current_price:.1f}) уже ниже расчетного SL ({target_sl:.1f})!</b>\n"
                            f"Позиция {pos_size} BTC экстренно закрыта по рынку (uPnL: {unrealised_pnl:.2f} USDT).\n⏳ Пауза 15 мин.",
                            parse_mode="HTML"
                        )
                        pos_closed_in_cycle = True
                    else:
                        try:
                            apply_exchange_tpsl("BTCUSDT", sl_price=target_sl, tp_price=target_tp, pos_idx=pos_idx)
                            exch_sl = target_sl
                            exch_tp = target_tp
                            state["sl_price"] = target_sl
                            state["tp_price"] = target_tp
                            state.pop("sl_watchdog_err_notified", None)
                            if not state.get("sl_watchdog_notified"):
                                bot.send_message(
                                    ALLOWED_USER_ID,
                                    f"🛡️ <b>Защита позиции восстановлена (Watchdog)</b>\n"
                                    f"На бирже Bybit не стояли SL/TP — выставлены автоматически (1:{rr:g}):\n"
                                    f"• SL: <code>{target_sl:.1f}</code> | TP: <code>{target_tp:.1f}</code>",
                                    parse_mode="HTML"
                                )
                                state["sl_watchdog_notified"] = True
                            save_state(state)
                        except Exception as wd_err:
                            print(f"Watchdog SL/TP error: {wd_err}")
                            if not state.get("sl_watchdog_err_notified"):
                                bot.send_message(
                                    ALLOWED_USER_ID,
                                    f"⚠️ <b>Watchdog не смог выставить биржевой SL/TP!</b>\n"
                                    f"SL={target_sl:.1f}, TP={target_tp:.1f}, цена={current_price:.1f}\n"
                                    f"Ошибка: <code>{html.escape(str(wd_err))}</code>",
                                    parse_mode="HTML"
                                )
                                state["sl_watchdog_err_notified"] = True
                                save_state(state)

            # --- РЕГУЛЯРНЫЙ ОТЧЕТ (Раз в 10 минут) ---
            if now_ts - last_report_time >= 600:
                last_report_time = now_ts
                try:
                    resp_pnl = session.get_closed_pnl(category="linear", limit=50)
                    total_pnl = sum(safe_float(x.get('closedPnl', 0)) for x in resp_pnl.get('result', {}).get('list', []))

                    if state.get("auto_trade") and state.get("auto_paused"):
                        status_str = "ПАУЗА ВХОДОВ (ИИ)"
                    elif state.get("auto_trade"):
                        status_str = f"АКТИВНА (1:{rr:g} SL/TP)"
                    else:
                        status_str = "ВЫКЛ"

                    env_tag_rep = "DEMO" if DEMO_MODE else "LIVE"
                    tpsl_str = f"SL: {exch_sl:.1f} / TP: {exch_tp:.1f}" if pos_size > 0 else "—"
                    report_text = (
                        f"📝 <b>Регулярный отчет (BTCUSDT • {env_tag_rep})</b>\n\n"
                        f"🤖 Статус: Автоторговля <b>{status_str}</b>\n"
                        f"📈 Текущая цена: <b>{current_price:.1f} USDT</b>\n"
                        f"📊 Позиция: <b>{pos_size} BTC</b> (uPnL: <code>{unrealised_pnl:.2f} USDT</code>)\n"
                        f"🛡️ Биржевые SL/TP: <code>{tpsl_str}</code>\n"
                        f"💸 Прибыль (посл. 50): <b>{total_pnl:.2f} USDT</b>"
                    )
                    quick_kb = InlineKeyboardMarkup(row_width=2)
                    quick_kb.add(
                        InlineKeyboardButton("🤖 Статус бота", callback_data="show_status"),
                        InlineKeyboardButton("📊 Аналитика", callback_data="stats_all")
                    )
                    quick_kb.add(
                        InlineKeyboardButton("⏱ За 24ч", callback_data="stats_24h"),
                        InlineKeyboardButton("📥 Скачать CSV", callback_data="stats_csv")
                    )
                    bot.send_message(ALLOWED_USER_ID, report_text, reply_markup=quick_kb, parse_mode="HTML")
                except Exception as e:
                    print(f"Report error: {e}")

            # --- ЕЖЕДНЕВНЫЙ АВТОМАТИЧЕСКИЙ ОТЧЕТ (Раз в сутки) ---
            try:
                utc_today = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
                if state.get("last_daily_report_date") != utc_today:
                    d_trades = fetch_closed_trades(period_hours=24)
                    d_metrics = compute_trade_metrics(d_trades)

                    bal_resp = session.get_wallet_balance(accountType="UNIFIED", coin="USDT")
                    if not bal_resp.get('result') or not bal_resp['result'].get('list'):
                        bal_resp = session.get_wallet_balance(accountType="CONTRACT", coin="USDT")
                    cur_bal = 0.0
                    if bal_resp.get('result') and bal_resp['result'].get('list'):
                        for c in bal_resp['result']['list'][0].get('coin', []):
                            if c.get('coin') == 'USDT':
                                cur_bal = safe_float(c.get('walletBalance', 0))
                                break
                    pnl_sign = "+" if d_metrics['net_pnl'] > 0 else ""
                    daily_msg = (
                        f"🌅 <b>ИТОГОВЫЙ ОТЧЕТ ЗА ДЕНЬ ({utc_today} UTC)</b>\n"
                        f"━━━━━━━━━━━━━━━━━━━━━━\n"
                        f"💰 <b>PnL за 24 часа:</b> <code>{pnl_sign}{d_metrics['net_pnl']:.2f} USDT</code>\n"
                        f"🎯 <b>Сделок за день:</b> {d_metrics['total_trades']} (Win: {d_metrics['wins']} | Loss: {d_metrics['losses']})\n"
                        f"📈 <b>Винрейт (24ч):</b> <b>{d_metrics['win_rate']:.1f}%</b>\n"
                        f"⚖️ <b>Профит-фактор:</b> <b>{d_metrics['profit_factor']:.2f}</b>\n"
                        f"💳 <b>Комиссии биржи:</b> <code>{d_metrics['total_fees']:.2f} USDT</code>\n"
                        f"🏦 <b>Баланс кошелька:</b> <b>{cur_bal:.2f} USDT</b>\n"
                        f"━━━━━━━━━━━━━━━━━━━━━━\n"
                        f"<i>Для детальной истории введите /stats или нажмите кнопку:</i>"
                    )
                    bot.send_message(ALLOWED_USER_ID, daily_msg, reply_markup=get_stats_inline_keyboard(), parse_mode="HTML")
                    state["last_daily_report_date"] = utc_today
                    save_state(state)
            except Exception as d_err:
                print(f"Daily digest error: {d_err}")

            # 4. РАБОЧАЯ ЛОГИКА АВТОТОРГОВЛИ
            if not pos_closed_in_cycle and state.get("auto_trade"):
                # --- AI CHECK (Раз в 30 мин): блокирует ТОЛЬКО новые входы, НЕ бросает открытую позицию ---
                if now_ts - last_ai_check >= 1800:
                    last_ai_check = now_ts
                    try:
                        news = fetch_crypto_news()
                        klines_ai = get_klines("BTCUSDT", "60", 35)
                        rsi_ai = calculate_rsi(klines_ai[:-1] if len(klines_ai) > 1 else klines_ai)
                        atr_ai = calculate_atr(klines_ai[:-1] if len(klines_ai) > 1 else klines_ai)
                        sentiment, translated = analyze_sentiment(news, rsi_ai, atr_ai, current_price)
                        if sentiment == "ERROR":
                            if not state.get("ai_error_notified"):
                                bot.send_message(ALLOWED_USER_ID, f"⚠️ <b>ИИ-фильтр ({GEMINI_MODEL}):</b> {translated}\nТорговля продолжается по теханализу.", parse_mode="HTML")
                                state["ai_error_notified"] = True
                                save_state(state)
                        else:
                            state.pop("ai_error_notified", None)
                            bot.send_message(ALLOWED_USER_ID, f"🧠 <b>Анализ рынка ИИ ({GEMINI_MODEL})</b>\nСентимент: {sentiment}\nRSI: {rsi_ai:.1f}, ATR: {atr_ai:.1f}\n{translated}", parse_mode="HTML")
                            if sentiment == "NEGATIVE":
                                state["auto_paused"] = True  # auto_trade остается True, чтобы вести открытую позицию!
                                save_state(state)
                                bot.send_message(ALLOWED_USER_ID, "🚨 <b>ИИ-ТРЕВОГА (BTCUSDT)</b>\nРынок негативен. Новые входы на паузе, открытая позиция под защитой SL/TP.", parse_mode="HTML")
                    except Exception as e:
                        print("AI Check error:", e)

                # --- СОПРОВОЖДЕНИЕ ОТКРЫТОЙ ПОЗИЦИИ (работает даже при auto_paused!) ---
                if pos_size > 0:
                    active_sl = exch_sl if exch_sl > 0 else safe_float(state.get("sl_price", 0.0), 0.0)
                    sl_dist = abs(avg_price - active_sl) if active_sl > 0 else max(avg_price * 0.0045, 250.0)
                    if sl_dist < 50.0:
                        sl_dist = max(avg_price * 0.0045, 250.0)
                    current_tp = exch_tp if exch_tp > 0 else safe_float(state.get("tp_price", 0.0), 0.0)

                    # A. Опциональный автоперевод SL в безубыток на +1R (по умолчанию выкл для чистого 1:2)
                    if state.get("breakeven_at_1r", False) and not state.get("breakeven_moved") and is_long:
                        if current_price >= avg_price + sl_dist and unrealised_pnl > 0:
                            be_price = round(avg_price * 1.0015, 1)  # Покрывает ~0.11% комиссий + буфер
                            if exch_sl < be_price and current_price > be_price + 10.0:
                                try:
                                    apply_exchange_tpsl("BTCUSDT", sl_price=be_price, tp_price=current_tp, pos_idx=pos_idx)
                                    exch_sl = be_price
                                    state["sl_price"] = be_price
                                    state["breakeven_moved"] = True
                                    save_state(state)
                                    bot.send_message(
                                        ALLOWED_USER_ID,
                                        f"🛡️ <b>Цена прошла +1R (+{unrealised_pnl:.2f}$)!</b>\nБиржевой Stop-Loss переведен в безубыток: <code>{be_price:.1f}</code>",
                                        parse_mode="HTML"
                                    )
                                except Exception as be_err:
                                    print(f"Breakeven SL update error: {be_err}")

                    # B. Исправленный фиксированный Трейлинг-Стоп (проверяется ВСЕГДА, пока trailing_active=True!)
                    trailing_drop = safe_float(state.get("trailing_drop", 0.0), 0.0)
                    if trailing_drop > 0 and is_long:
                        if not state.get("trailing_active") and current_price >= avg_price + sl_dist * 1.25 and unrealised_pnl > 0:
                            state["trailing_active"] = True
                            state["highest_price"] = current_price
                            save_state(state)
                            bot.send_message(
                                ALLOWED_USER_ID,
                                f"🚀 <b>Активирован трейлинг-стоп (+{unrealised_pnl:.2f}$)</b>\nПик: <b>{current_price:.1f}</b> | Откат: <code>{trailing_drop:.0f}$</code>",
                                parse_mode="HTML"
                            )

                        if state.get("trailing_active"):
                            prev_high = safe_float(state.get("highest_price", 0.0), 0.0)
                            highest = max(prev_high, current_price)
                            if highest > prev_high:
                                state["highest_price"] = highest
                                last_notified = safe_float(state.get("highest_price_notified", avg_price), avg_price)
                                if highest > last_notified + 50.0:
                                    bot.send_message(ALLOWED_USER_ID, f"🔥 <b>Трейлинг растет!</b>\nНовый пик: <b>{highest:.1f}</b> (uPnL: +{unrealised_pnl:.2f}$)", parse_mode="HTML")
                                    state["highest_price_notified"] = highest
                                save_state(state)

                            trail_sl = round(max(avg_price * 1.0015, highest - trailing_drop), 1)
                            if trail_sl > exch_sl + 15.0 and current_price > trail_sl + 10.0:
                                try:
                                    apply_exchange_tpsl("BTCUSDT", sl_price=trail_sl, tp_price=current_tp, pos_idx=pos_idx)
                                    exch_sl = trail_sl
                                    state["sl_price"] = trail_sl
                                    save_state(state)
                                except Exception as tr_err:
                                    print(f"Trailing SL sync error: {tr_err}")

                            if current_price <= trail_sl and unrealised_pnl > 0:
                                session.place_order(category="linear", symbol="BTCUSDT", side="Sell", orderType="Market", qty=str(pos_size), reduceOnly=True, positionIdx=pos_idx)
                                log_trade("Take-Profit (Trailing)", pos_size, current_price, unrealised_pnl)
                                state["in_position"] = False
                                state["pending_close_sync"] = True
                                state["pending_close_since"] = now_ts
                                state["pending_close_silent"] = True
                                state["trailing_active"] = False
                                state["breakeven_moved"] = False
                                state["highest_price"] = 0.0
                                state["sl_price"] = 0.0
                                state["tp_price"] = 0.0
                                state.pop("highest_price_notified", None)
                                save_state(state)
                                bot.send_message(
                                    ALLOWED_USER_ID,
                                    f"🎯 <b>Трейлинг-стоп зафиксировал ПЛЮС!</b>\nВыход: <b>{current_price:.1f}</b> | uPnL: <b>+{unrealised_pnl:.2f} USDT</b>",
                                    parse_mode="HTML"
                                )
                                pos_closed_in_cycle = True

                    # C. Опциональный процентный Early Cut (% от дистанции SL, 0 = выключен)
                    early_cut_pct = safe_float(state.get("early_cut_pct", 0.0), 0.0)
                    if not pos_closed_in_cycle and early_cut_pct > 0 and is_long and unrealised_pnl < 0:
                        loss_dist = avg_price - current_price
                        if loss_dist >= sl_dist * (early_cut_pct / 100.0) and loss_dist < sl_dist * 0.95:
                            klines_dump = get_klines("BTCUSDT", "15", 25)
                            is_dumping, dump_reason = check_bearish_breakdown_for_cut(klines_dump)
                            if is_dumping:
                                session.place_order(category="linear", symbol="BTCUSDT", side="Sell", orderType="Market", qty=str(pos_size), reduceOnly=True, positionIdx=pos_idx)
                                log_trade("Early Cut (% SL)", pos_size, current_price, unrealised_pnl)
                                state["dump_pause_until"] = now_ts + 900
                                state["in_position"] = False
                                state["pending_close_sync"] = True
                                state["pending_close_since"] = now_ts
                                state["pending_close_silent"] = True
                                state["trailing_active"] = False
                                state["breakeven_moved"] = False
                                state["highest_price"] = 0.0
                                state["sl_price"] = 0.0
                                state["tp_price"] = 0.0
                                save_state(state)
                                bot.send_message(
                                    ALLOWED_USER_ID,
                                    f"✂️ <b>Early Cut ({early_cut_pct:.0f}% от SL)</b>\n"
                                    f"Закрыто по {current_price:.1f} | Убыток: <b>{unrealised_pnl:.2f} USDT</b>\n"
                                    f"Причина: <i>{dump_reason}</i>\n⏸ Пауза 15 минут.",
                                    parse_mode="HTML"
                                )
                                pos_closed_in_cycle = True

                    # D. Аварийный программный SL (только если по какой-то причине на бирже SL=0)
                    sl_percent = safe_float(state.get("sl_percent", 2.0), 2.0)
                    max_loss_usdt = budget * (sl_percent / 100.0)
                    if not pos_closed_in_cycle and exch_sl <= 0 and unrealised_pnl <= -max_loss_usdt:
                        close_side = "Sell" if is_long else "Buy"
                        session.place_order(category="linear", symbol="BTCUSDT", side=close_side, orderType="Market", qty=str(pos_size), reduceOnly=True, positionIdx=pos_idx)
                        log_trade("Emergency SL", pos_size, current_price, unrealised_pnl)
                        state["in_position"] = False
                        state["pending_close_sync"] = True
                        state["pending_close_since"] = now_ts
                        state["pending_close_silent"] = True
                        state["entry_cooldown_until"] = now_ts + 900
                        state["trailing_active"] = False
                        state["breakeven_moved"] = False
                        state["sl_price"] = 0.0
                        state["tp_price"] = 0.0
                        save_state(state)
                        bot.send_message(ALLOWED_USER_ID, f"🚨 <b>АВАРИЙНЫЙ STOP-LOSS (BTCUSDT)</b>\nЗакрыто {pos_size} BTC по {current_price:.1f} | Убыток: {unrealised_pnl:.2f} USDT\n⏸ Пауза 15 мин.", parse_mode="HTML")

                # --- АВТО-ВОЗОБНОВЛЕНИЕ ПОСЛЕ ИИ-ПАУЗЫ (когда нет позиции) ---
                elif pos_size == 0 and state.get("auto_paused"):
                    klines_res = get_klines("BTCUSDT", "15", 65)
                    closed_res = klines_res[:-1] if len(klines_res) > 2 else klines_res
                    if closed_res:
                        rsi_res = calculate_rsi(closed_res)
                        closes_res = [float(k[4]) for k in closed_res]
                        ema_50_res = calculate_ema(closes_res, 50) or closes_res[-1]
                        if closes_res[-1] > ema_50_res and 40.0 <= rsi_res <= 65.0:
                            state["auto_paused"] = False
                            state["base_price"] = current_price
                            save_state(state)
                            bot.send_message(
                                ALLOWED_USER_ID,
                                f"🟢 <b>Рынок стабилизировался (Закр. 15m > EMA50, RSI: {rsi_res:.1f})</b>\nАвтоторговля BTCUSDT возобновлена!",
                                parse_mode="HTML"
                            )

                # --- ВХОД В НОВУЮ ОДИНОЧНУЮ СДЕЛКУ (1:2 R:R + Биржевые SL/TP) ---
                elif pos_size == 0 and not state.get("auto_paused"):
                    cooldown_until = max(safe_float(state.get("dump_pause_until", 0)), safe_float(state.get("entry_cooldown_until", 0)))
                    if state.get("pending_close_sync"):
                        # Ждем завершения синхронизации предыдущей закрытой сделки (чтобы не потерять паузу после SL)
                        pass
                    elif now_ts < cooldown_until:
                        rem_sec = int(cooldown_until - now_ts)
                        if now_ts - state.get("last_pause_msg", 0) > 300:
                            bot.send_message(ALLOWED_USER_ID, f"⏸ <b>Пауза после закрытия/сброса</b>\nОжидание еще {rem_sec // 60} мин {rem_sec % 60} сек...", parse_mode="HTML")
                            state["last_pause_msg"] = now_ts
                            save_state(state)
                    else:
                        klines = get_klines("BTCUSDT", "15", 100)
                        aggression = state.get("aggression", "normal")
                        should_enter, entry_reason, entry_rsi, market_trend = analyze_market_entry(klines, current_price, aggression)

                        # Баг 2: 1 сделка на одну закрытую свечу + фильтр отклонения цены от закрытия сигнальной свечи (> 0.3 ATR)
                        if should_enter and klines and len(klines) >= 16:
                            signal_candle_ts = str(klines[-2][0])
                            signal_close = float(klines[-2][4])
                            signal_atr = calculate_atr(klines[:-1])
                            max_chase = max(signal_atr * 0.3, signal_close * 0.0015) if signal_atr > 0 else (signal_close * 0.0015)

                            if state.get("last_entry_candle_ts") == signal_candle_ts:
                                should_enter = False
                                entry_reason = "Сделка на этой закрытой свече 15m уже отработана. Жду следующую свечу"
                            elif abs(current_price - signal_close) > max_chase:
                                should_enter = False
                                entry_reason = f"Цена ушла от закрытия сигнала ({signal_close:.1f} ➔ {current_price:.1f}, > 0.3 ATR). Жду откат или новую свечу"

                        if not should_enter:
                            if now_ts - state.get("last_entry_wait_msg", 0) > 600:
                                bot.send_message(
                                    ALLOWED_USER_ID,
                                    f"⏳ <b>Ожидаю чистый сетап 1:{rr:g} (BTCUSDT)</b>\n"
                                    f"Статус: {entry_reason}\n"
                                    f"Цена: <b>{current_price:.1f}</b> | RSI(15m закр.): <b>{entry_rsi:.1f}</b> | Режим: <b>{aggression.upper()}</b>",
                                    parse_mode="HTML"
                                )
                                state["last_entry_wait_msg"] = now_ts
                                save_state(state)
                        else:
                            sl_price, tp_price, sl_dist, tp_dist = calculate_sl_tp_levels(current_price, klines, rr_ratio=rr)
                            order_qty, qty_err = get_safe_order_qty(current_price, sl_dist, budget)
                            if qty_err:
                                if not state.get("budget_exceeded_notified"):
                                    bot.send_message(ALLOWED_USER_ID, f"⚠️ <b>Вход пропущен:</b> {qty_err}", parse_mode="HTML")
                                    state["budget_exceeded_notified"] = True
                                    save_state(state)
                            else:
                                qty = str(order_qty)
                                place_entry_with_tpsl("BTCUSDT", "Buy", qty, sl_price, tp_price, pos_idx=0)
                                log_trade("Entry Long 1:2", float(qty), current_price, 0.0)

                                state["in_position"] = True
                                state["position_opened_at"] = now_ts
                                state["last_known_upnl"] = 0.0
                                state["pending_close_sync"] = False
                                state["pending_close_silent"] = False
                                if klines and len(klines) >= 2:
                                    state["last_entry_candle_ts"] = str(klines[-2][0])
                                state["base_price"] = current_price
                                state["sl_price"] = sl_price
                                state["tp_price"] = tp_price
                                state["highest_price"] = current_price
                                state["lowest_price"] = current_price
                                state["trailing_active"] = False
                                state["breakeven_moved"] = False
                                state["trade_direction"] = "Buy"
                                state.pop("waiting_entry_notified", None)
                                state.pop("budget_exceeded_notified", None)
                                state.pop("sl_watchdog_notified", None)
                                state.pop("sl_watchdog_err_notified", None)
                                save_state(state)

                                notional = float(qty) * current_price
                                risk_usd = float(qty) * sl_dist
                                risk_pct_real = (risk_usd / budget * 100.0) if budget > 0 else 0.0
                                bot.send_message(
                                    ALLOWED_USER_ID,
                                    f"🚀 <b>Открыта одиночная сделка ЛОНГ 🟢 (BTCUSDT)</b>\n"
                                    f"• Причина: <i>{entry_reason}</i>\n"
                                    f"• Вход: <b>{current_price:.1f} USDT</b> | Объем: <b>{qty} BTC</b> (~{notional:.0f}$)\n"
                                    f"• Биржевой TP (1:{rr:g}): <code>{tp_price:.1f}</code> (+{tp_dist:.1f}$)\n"
                                    f"• Биржевой SL: <code>{sl_price:.1f}</code> (-{sl_dist:.1f}$ | Риск: <b>{risk_usd:.2f}$ / {risk_pct_real:.2f}%</b>)\n"
                                    f"<i>SL и TP выставлены на сервере Bybit.</i>",
                                    parse_mode="HTML"
                                )

            # Цикл полностью завершен без исключений — сбрасываем запомненную ошибку
            if state.get("last_error_text") or state.get("error_notified"):
                state["last_error_text"] = ""
                state["error_notified"] = False
                save_state(state)

        except Exception as e:
            err_str = str(e)
            print(f"Ошибка в мониторинге: {err_str}")

            if "110007" in err_str or "ab not enough" in err_str:
                if not state.get("margin_error_notified"):
                    try:
                        bot.send_message(ALLOWED_USER_ID, "⚠️ <b>Недостаточно маржи (USDT)!</b>\nОрдер отклонен биржей (ErrCode: 110007). Уменьшите объем (/set_qty) или пополните баланс аккаунта.", parse_mode="HTML")
                        state["margin_error_notified"] = True
                        save_state(state)
                    except Exception:
                        pass
                time.sleep(10)
                continue

            # Дедупликация по тексту ошибки (убираем меняющийся ErrTime): не спамит каждые 10с при постоянной ошибке,
            # но сразу присылает, если возникла новая/другая ошибка.
            err_sig = re.sub(r'\(ErrTime:[^)]+\)', '', err_str).strip()[:200]
            if err_sig and err_sig != state.get("last_error_text", ""):
                try:
                    hint = ""
                    if "from the usa" in err_str.lower() or "errcode: 403" in err_str.lower():
                        hint = "\n\n💡 <b>Подсказка:</b> Bybit блокирует этот IP дата-центра (403). Проверьте /check_keys — если там не EU или Bybit всё равно режет IP Railway в Амстердаме, задайте европейский HTTP-прокси в <b>BYBIT_PROXY</b>."
                    bot.send_message(ALLOWED_USER_ID, f"❌ <b>Ошибка в торговом цикле (BTCUSDT):</b>\n<code>{html.escape(err_str)}</code>{hint}", parse_mode="HTML")
                    state["last_error_text"] = err_sig
                    state["error_notified"] = True
                    save_state(state)
                except Exception:
                    pass
            time.sleep(10)
            continue

        time.sleep(10)

def setup_commands():
    commands = [
        telebot.types.BotCommand("start", "ℹ️ Меню и команды"),
        telebot.types.BotCommand("stats", "📊 Полная статистика и аналитика"),
        telebot.types.BotCommand("export_csv", "📥 Выгрузить историю сделок (CSV)"),
        telebot.types.BotCommand("last_trades", "🧾 Последние закрытые сделки"),
        telebot.types.BotCommand("profit", "💸 Экспресс-профит за 50 сделок"),
        telebot.types.BotCommand("force_buy", "⚡ Открыть одиночный ЛОНГ (1:2)"),
        telebot.types.BotCommand("start_auto", "▶️ Запуск автоторговли"),
        telebot.types.BotCommand("stop_auto", "⏸ Стоп автоторговли"),
        telebot.types.BotCommand("status", "📊 Статус бота и SL/TP на бирже"),
        telebot.types.BotCommand("balance", "💰 Баланс аккаунта"),
        telebot.types.BotCommand("price", "📈 Текущая цена BTC"),
        telebot.types.BotCommand("check_keys", "🔑 Проверка API ключей и среды"),
        telebot.types.BotCommand("check_ai", "🧠 ИИ-анализ (Gemini 4 Hydrogen)"),
        telebot.types.BotCommand("auto_pilot", "🤖 Автопилот риска и ATR"),
        telebot.types.BotCommand("set_rr", "⚖️ Задать Risk:Reward (1:2)"),
        telebot.types.BotCommand("set_risk", "🛡️ Фиксированный риск на сделку (%)"),
        telebot.types.BotCommand("set_breakeven", "🛡️ Безубыток на +1R (0=выкл, 1=вкл)"),
        telebot.types.BotCommand("set_aggression", "🎯 Фильтр входа (normal/high)"),
        telebot.types.BotCommand("set_trailing", "⚙️ Трейлинг (0 = выкл, чистый 1:2)"),
        telebot.types.BotCommand("set_early_cut", "✂️ Досрочный срез (% от SL, 0=выкл)"),
        telebot.types.BotCommand("set_qty", "⚙️ Объем ордера (auto или фикс)"),
        telebot.types.BotCommand("set_sl", "⚙️ Аварийный Stop-Loss (%)"),
        telebot.types.BotCommand("set_budget", "⚙️ Номинальный лимит (USDT)"),
        telebot.types.BotCommand("close_all", "🛑 Закрыть все позиции")
    ]
    bot.set_my_commands(commands)

if __name__ == "__main__":
    try:
        setup_commands()
    except Exception as cmd_err:
        print(f"setup_commands warning: {cmd_err}")

    if os.getenv("TG_API_ID") and os.getenv("TG_SESSION"):
        print("Запуск Userbot...")
        subprocess.Popen([sys.executable, "userbot.py"])

    t = threading.Thread(target=monitor_price, daemon=True)
    t.start()

    env_mode_str = "DEMO (api-demo.bybit.com)" if DEMO_MODE else "LIVE (api.bybit.com)"
    print(f"Бот BTCUSDT ({env_mode_str}) запущен!")

    while True:
        try:
            bot.remove_webhook()
        except Exception:
            pass
        try:
            bot.infinity_polling(timeout=20, long_polling_timeout=15, skip_pending=False)
        except Exception as poll_err:
            print(f"Telegram polling error (перезапуск через 5с): {poll_err}")
            time.sleep(5)
        else:
            time.sleep(5)
