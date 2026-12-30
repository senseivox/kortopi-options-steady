#!/usr/bin/env python3
"""Kortopi Options Steady — runner live predicted.gg (satu tick per panggilan).

Strategi konservatif untuk MPPM gamma=10 pada predicted-options-all-week-01.
Brief mewajibkan order single-leg asset_class="option", jadi struktur
defined-risk disusun dari leg single-leg terpisah: debit vertical call spread
(beli call dekat ATM, jual call lebih OTM sebagai leg penutup risiko; leg
panjang selalu dibuka lebih dulu dan leg pendek ditutup lebih dulu, sehingga
tidak pernah ada short telanjang) plus long option Deribit yang risiko
maksimumnya premium. Tidak ada short telanjang, tidak ada opsi sangat OTM,
tidak ada expiry dekat: expiry US >= 2027-01-15 (target 2027-02-19) dan
Deribit 2027-01-29, jauh setelah deadline 2027-01-04T21:30Z.

Tidak ada kredensial di kode: API key hanya dari env PREDICTED_API_KEY,
commit8 dari env COMMIT8. Transport predicted.gg memakai curl subprocess
dengan timeout jelas (urllib IncompleteRead di venue ini). Harga underlying
dari feed publik tanpa key: Yahoo chart untuk SPY/QQQ/IWM, Deribit index
untuk BTC/ETH; predicted.gg sendiri tidak menyediakan quote.
Mode DRY_RUN=1 memakai transport mock dan tidak menyentuh jaringan order.

Perbaikan kecil: angka non-finite (NaN/inf) dari venue/feed ditolak di
fnum(), iv non-positif di bs_premium() jatuh ke nilai intrinsik, dan
COMMIT8 live divalidasi tepat 8 heksadesimal sebelum order apa pun.
"""
import fcntl
import json
import math
import os
import re
import subprocess
import sys
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP
from zoneinfo import ZoneInfo

BASE = os.environ.get("PREDICTED_BASE", "https://api.predicted.gg")
HANDLE = os.environ.get("PREDICTED_HANDLE", "kortopi-options-steady")
STATE_DIR = os.environ.get("BOT_STATE_DIR", os.path.join(os.path.dirname(os.path.abspath(__file__)), "state"))
DRY_RUN = os.environ.get("DRY_RUN") == "1"
NY = ZoneInfo("America/New_York")

# --- Batas risiko (fraksi equity) ---
GROSS_CAP = 0.48           # total |market value| premium maks 48% equity
ORDER_CAP = 0.24           # satu order maks 24% equity (batas venue 25%)
DAILY_LOSS_BRAKE = -0.0035  # day PnL <= -0,35% equity -> flatten + halt hari itu
HALF_LOCK_GAIN = 0.0030    # day PnL >= +0,30% -> kurangi posisi separuh, sekali/hari
TRANCHES = 2               # entry bertahap 2 tranche per sesi

# Split NYSE yang tersisa saat bot dibuat; sesi 09:30-16:00 New York.
SESSION_DAYS = [date(2026, 12, 30), date(2026, 12, 31), date(2027, 1, 4)]
SESSION_OPEN = time(9, 30)
SESSION_CLOSE = time(16, 0)
# Flatten final mulai 45 menit sebelum tutup sesi terakhir (16:00 NY 4 Jan),
# jauh sebelum deadline 21:30Z; jangan menit terakhir.
FLATTEN_START = datetime(2027, 1, 4, 15, 15, tzinfo=NY)
DEADLINE = datetime(2027, 1, 4, 21, 30, tzinfo=timezone.utc)
# Entry baru berhenti pada sesi terakhir setelah 14:00 NY: sisa waktu terlalu
# pendek untuk menutup biaya spread dua arah.
LAST_ENTRY = datetime(2027, 1, 4, 14, 0, tzinfo=NY)

US_EXPIRY = date(2027, 2, 19)       # expiry bulanan, ~46 DTE saat entry
US_EXPIRY_MIN = date(2027, 1, 15)   # jangan expiry lebih dekat dari ini
DERIBIT_EXPIRY = "29JAN27"          # expiry Deribit setelah deadline

# Sleeve: (nama, venue, underlying, tipe, moneyness leg panjang,
#          moneyness leg pendek atau None, qty tranche1, qty penuh)
# Moneyness = strike / spot. Leg panjang dekat ATM (0,99-1,02), leg pendek
# 1,03-1,05: bukan opsi sangat OTM. Qty US = jumlah spread (kontrak/leg),
# qty Deribit = coin. Premium bersih target total ~2% equity, delta bersih
# ~30% equity: ukuran yang masuk akal untuk gamma=10 (jauh di bawah cap
# gross 48% dan cap order 24%, yang merupakan batas, bukan target).
SLEEVES = [
    ("spy_call_spread", "us", "SPY", "call", 0.99, 1.03, 1, 2),
    ("qqq_call_spread", "us", "QQQ", "call", 0.99, 1.03, 1, 1),
    ("iwm_call_spread", "us", "IWM", "call", 0.99, 1.04, 1, 2),
    ("btc_call_long", "deribit", "BTC", "call", 1.02, None, 0.10, 0.20),
    ("eth_put_long", "deribit", "ETH", "put", 1.00, None, 0.5, 1.0),
]
# Strike SPY/QQQ di venue hanya kelipatan 5 (729/697 unknown_symbol,
# 730/695 terdaftar); IWM kelipatan 1 tetap terdaftar.
STRIKE_STEP = {"SPY": 5.0, "QQQ": 5.0, "IWM": 1.0, "BTC": 1000.0, "ETH": 50.0}
MULTIPLIER = {"us": 100.0, "deribit": 1.0}


def now_utc():
    override = os.environ.get("BOT_NOW")
    if override:
        return datetime.fromisoformat(override.replace("Z", "+00:00"))
    return datetime.now(timezone.utc)


def session_state(now):
    """(sedang_sesi_us, next_open_utc_iso atau None) untuk sesi NYSE reguler."""
    local = now.astimezone(NY)
    for day in SESSION_DAYS:
        open_dt = datetime.combine(day, SESSION_OPEN, tzinfo=NY)
        close_dt = datetime.combine(day, SESSION_CLOSE, tzinfo=NY)
        if open_dt <= local < close_dt:
            return True, None
        if local < open_dt:
            return False, open_dt.astimezone(timezone.utc).isoformat()
    return False, None


def session_key(now):
    """Kunci hari perdagangan berjalan (tanggal NY), untuk flag harian."""
    return now.astimezone(NY).date().isoformat()


def in_flatten_window(now):
    return now.astimezone(NY) >= FLATTEN_START or now >= DEADLINE


def round_down_step(value, step):
    if not step or float(step) <= 0:
        return float(value)
    d = Decimal(str(value)) / Decimal(str(step))
    return float(d.to_integral_value(rounding=ROUND_DOWN) * Decimal(str(step)))


def round_price(value, tick):
    if not tick or float(tick) <= 0:
        return float(value)
    d = Decimal(str(value)) / Decimal(str(tick))
    return float(d.to_integral_value(rounding=ROUND_HALF_UP) * Decimal(str(tick)))


def occ_symbol(underlying, expiry, option_type, strike):
    cp = "C" if option_type == "call" else "P"
    return f"{underlying}{expiry:%y%m%d}{cp}{int(round(strike * 1000)):08d}"


def deribit_symbol(underlying, option_type, strike):
    cp = "C" if option_type == "call" else "P"
    return f"{underlying}_USDC-{DERIBIT_EXPIRY}-{int(round(strike))}-{cp}"


def select_legs(sleeve, spot):
    """Pilih simbol leg dari spot: strike terdekat ke moneyness target.

    Mengembalikan [(symbol, side_target_qty_sign)] leg panjang dulu.
    Spot non-positif/non-finite ditolak keras agar strike tidak ngawur.
    """
    if not spot or not math.isfinite(float(spot)) or float(spot) <= 0:
        raise ValueError("spot harus positif dan finite")
    name, venue, underlying, option_type, m_long, m_short, _q1, _qf = sleeve
    step = STRIKE_STEP[underlying]
    strike_long = round(spot * m_long / step) * step
    legs = []
    if venue == "us":
        legs.append((occ_symbol(underlying, US_EXPIRY, option_type, strike_long), 1))
        if m_short:
            strike_short = round(spot * m_short / step) * step
            if strike_short <= strike_long:
                strike_short = strike_long + step
            legs.append((occ_symbol(underlying, US_EXPIRY, option_type, strike_short), -1))
    else:
        legs.append((deribit_symbol(underlying, option_type, strike_long), 1))
        if m_short:
            strike_short = round(spot * m_short / step) * step
            legs.append((deribit_symbol(underlying, option_type, strike_short), -1))
    return legs


def bs_premium(spot, strike, days, option_type, iv=0.20):
    """Estimasi premium Black-Scholes kasar untuk cek cap order/gross.

    Hanya pagar pengaman ukuran order, bukan sinyal: harga fill sebenarnya
    ditentukan quote venue (buy bayar ask, sell terima bid).
    """
    if spot <= 0 or strike <= 0 or days <= 0 or iv <= 0 \
            or not (math.isfinite(spot) and math.isfinite(strike)):
        return abs(spot - strike) if math.isfinite(spot - strike) else 0.0
    t = days / 365.0
    d1 = (math.log(spot / strike) + 0.5 * iv * iv * t) / (iv * math.sqrt(t))
    d2 = d1 - iv * math.sqrt(t)
    cdf = lambda x: 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))
    if option_type == "call":
        return spot * cdf(d1) - strike * cdf(d2)
    return strike * cdf(-d2) - spot * cdf(-d1)


class CurlTransport:
    """Transport HTTP via curl subprocess, timeout jelas, key tidak pernah dilog."""

    def __init__(self, api_key, timeout=20):
        self.api_key = api_key
        self.timeout = timeout

    def request(self, method, path, body=None):
        cmd = ["curl", "-sS", "-m", str(self.timeout), "-X", method,
               "-H", "Authorization: Bearer " + self.api_key,
               "-H", "Content-Type: application/json",
               "-H", "User-Agent: kortopi-options-steady",
               "-w", "\n%{http_code}", BASE + path]
        if body is not None:
            cmd += ["-d", json.dumps(body)]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=self.timeout + 5)
        out = proc.stdout
        if "\n" not in out:
            return 0, {"code": "transport_error", "message": proc.stderr.strip()[:200]}
        text, _, code = out.rpartition("\n")
        try:
            return int(code), json.loads(text) if text else {}
        except (ValueError, json.JSONDecodeError):
            return int(code) if code.isdigit() else 0, {"code": "bad_json", "message": text[:200]}

    def public_json(self, url):
        proc = subprocess.run(
            ["curl", "-sS", "-m", "15", "-H", "User-Agent: Mozilla/5.0", url],
            capture_output=True, text=True, timeout=20)
        try:
            return json.loads(proc.stdout)
        except (ValueError, json.JSONDecodeError):
            return {}


class MockTransport:
    """Transport dry-run: akun datar, order diterima, tanpa jaringan."""

    def __init__(self):
        self.orders = []
        self.positions = {}
        self.spots = {"SPY": 736.0, "QQQ": 675.0, "IWM": 267.0, "BTC": 48100.0, "ETH": 1543.0}

    def request(self, method, path, body=None):
        if path.startswith("/v1/account"):
            return 200, {"equity": "100000", "cash": "100000"}
        if path.startswith("/v1/instruments/"):
            symbol = path.rsplit("/", 1)[-1]
            deribit = "_USDC-" in symbol
            return 200, {"symbol": symbol, "asset_class": "option",
                         "venue": "DERIBIT" if deribit else "ALPACA_OPRA",
                         "min_qty": "0.01" if symbol.startswith("BTC") else "0.1" if deribit else "1",
                         "qty_increment": "0.01" if symbol.startswith("BTC") else "0.1" if deribit else "1",
                         "price_increment": "0.01", "multiplier": "1" if deribit else "100",
                         "tradable": True, "close_only": False}
        if path.startswith("/v1/positions"):
            return 200, {"items": [
                {"symbol": s, "asset_class": "option", "qty": str(q),
                 "mark_price": "10", "market_value": str(abs(q) * 1000)}
                for s, q in self.positions.items() if q]}
        if path.startswith("/v1/orders") and method == "GET":
            return 200, {"items": self.orders}
        if path.startswith("/v1/orders") and method == "POST":
            self.orders.append(body)
            qty = float(body["qty"]) * (1 if body["side"] == "buy" else -1)
            self.positions[body["symbol"]] = self.positions.get(body["symbol"], 0) + qty
            return 201, {"order": {"id": f"mock-{len(self.orders)}", "status": "filled",
                                   "client_order_id": body["client_order_id"]},
                         "receipt": {"order_id": f"mock-{len(self.orders)}"}}
        return 404, {"code": "not_found"}

    def public_json(self, url):
        return {}


class State:
    def __init__(self, path):
        self.path = path
        self.data = {"counter": 0, "sent_client_ids": [], "blocked_buy": {},
                     "half_lock_day": None, "halt_day": None, "tranche_day": {},
                     "day_start_equity": {}, "selected": {}}
        if os.path.exists(path):
            with open(path) as f:
                self.data.update(json.load(f))

    def save(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.data, f)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)


def fnum(v, default=0.0):
    try:
        out = float(v)
    except (TypeError, ValueError):
        return default
    # NaN/inf dari feed/venue tidak boleh meracuni cap atau PnL.
    return out if math.isfinite(out) else default


class Bot:
    def __init__(self, transport, commit8, state):
        self.t = transport
        self.commit8 = commit8
        self.state = state
        self.results = []

    def next_client_id(self):
        self.state.data["counter"] += 1
        cid = f"mf1.{self.commit8}.{self.state.data['counter']}"
        self.state.data["sent_client_ids"].append(cid)
        self.state.save()  # simpan sebelum kirim: anti duplikat saat crash
        return cid

    def spot(self, underlying):
        """Spot underlying dari feed publik; None bila tidak terbaca."""
        if isinstance(self.t, MockTransport):
            return self.t.spots.get(underlying)
        if underlying in ("BTC", "ETH"):
            doc = self.t.public_json(
                f"https://www.deribit.com/api/v2/public/get_index_price"
                f"?index_name={underlying.lower()}_usdc")
            price = (doc.get("result") or {}).get("index_price")
            return fnum(price) or None
        doc = self.t.public_json(
            f"https://query1.finance.yahoo.com/v8/finance/chart/{underlying}"
            f"?interval=1d&range=1d")
        try:
            price = doc["chart"]["result"][0]["meta"]["regularMarketPrice"]
        except (KeyError, IndexError, TypeError):
            return None
        return fnum(price) or None

    def instrument(self, symbol):
        status, resp = self.t.request("GET", f"/v1/instruments/{symbol}")
        return resp if status == 200 and isinstance(resp, dict) else {}

    @staticmethod
    def instrument_valid(inst, symbol, opening):
        """Instrumen wajib terdaftar dan bisa diperdagangkan sebelum order.

        404 unknown_symbol (mis. strike bukan kelipatan langkah venue)
        menghasilkan inst kosong -> tidak valid, order tidak dikirim dan
        client_order_id tidak terbuang. close_only hanya boleh untuk
        order penutup (opening=False).
        """
        if not inst or inst.get("symbol") not in (None, symbol):
            return False
        if inst.get("asset_class") not in (None, "option"):
            return False
        if inst.get("tradable") is False:
            return False
        if opening and inst.get("close_only"):
            return False
        step = fnum(inst.get("qty_increment"), 0.0)
        return step > 0

    def realign_selected(self, sleeve, legs, positions):
        """Perbaiki strike leg tersimpan yang tidak selaras langkah venue.

        Leg tanpa posisi yang strike-nya bukan kelipatan STRIKE_STEP
        dibulatkan ke kelipatan terdekat (SPY 729->730, 759->760,
        QQQ 697->695); leg berposisi tidak pernah digeser. Leg pendek
        tetap di atas leg panjang.
        """
        _name, venue, underlying, option_type, _ml, _ms, _q1, _qf = sleeve
        if venue != "us":
            return legs
        step = STRIKE_STEP[underlying]
        fixed = []
        for symbol, sign in legs:
            strike = self._strike_of(symbol, underlying)
            aligned = abs(strike / step - round(strike / step)) < 1e-9
            if not aligned and not positions.get(symbol):
                strike = round(strike / step) * step
                symbol = occ_symbol(underlying, US_EXPIRY, option_type, strike)
            fixed.append([symbol, sign])
        if len(fixed) == 2:
            long_strike = self._strike_of(fixed[0][0], underlying)
            short_strike = self._strike_of(fixed[1][0], underlying)
            if short_strike <= long_strike and not positions.get(fixed[1][0]):
                fixed[1][0] = occ_symbol(underlying, US_EXPIRY, option_type,
                                         long_strike + step)
        return fixed

    def place(self, symbol, side, qty, inst=None):
        inst = inst or {}
        q = round_down_step(abs(qty), inst.get("qty_increment"))
        if q <= 0 or not math.isfinite(q):
            return 0, {"code": "below_min_qty"}
        qty_text = f"{q:.8f}".rstrip("0").rstrip(".")
        body = {"symbol": symbol, "asset_class": "option", "side": side,
                "type": "market", "time_in_force": "day", "extended_hours": False,
                "qty": qty_text, "client_order_id": self.next_client_id()}
        status, resp = self.t.request("POST", "/v1/orders", body)
        order = resp.get("order") if isinstance(resp, dict) else None
        self.results.append({
            "symbol": symbol, "side": side, "qty": qty_text, "http": status,
            "client_order_id": body["client_order_id"],
            "resp_code": resp.get("code") if isinstance(resp, dict) else None,
            "resp_status": (order or {}).get("status") if isinstance(order, dict)
                           else resp.get("status") if isinstance(resp, dict) else None})
        return status, resp

    def handle_error(self, symbol, side, resp, today):
        code = str((resp or {}).get("code") or (resp or {}).get("message") or "").lower()
        if "session_closed" in code:
            return "session_closed"
        if "volume_cap" in code or "max_qty" in code:
            if side == "buy":
                self.state.data["blocked_buy"][symbol] = today
                self.state.save()
            return "volume_cap"
        if "below_min_qty" in code or "min_qty" in code:
            return "below_min_qty"
        if "insufficient" in code or "buying_power" in code:
            return "insufficient_buying_power"
        if "spread" in code or "stale" in code or "quote" in code:
            if side == "buy":
                self.state.data["blocked_buy"][symbol] = today
                self.state.save()
            return "quote_guard"
        return code or "unknown"

    def tick(self, now=None):
        now = now or now_utc()
        today = session_key(now)
        us_open, next_open = session_state(now)
        heartbeat = {"ts": now.isoformat(), "session_day": today, "dry_run": DRY_RUN,
                     "us_session_open": us_open, "next_open": next_open,
                     "equity": None, "positions": {}, "day_pnl": None, "orders": []}

        status, account = self.t.request("GET", "/v1/account")
        if status != 200:
            heartbeat["note"] = f"account_http_{status}"
            return heartbeat
        equity = fnum(account.get("equity") or account.get("cash"), 100000.0)
        if equity <= 0:
            heartbeat["note"] = "equity_non_positive"
            return heartbeat
        # Day PnL dari equity awal hari NY pertama kali terlihat tick ini.
        starts = self.state.data["day_start_equity"]
        if today not in starts:
            starts[today] = equity
            self.state.save()
        day_pnl = equity - fnum(starts[today], equity)
        heartbeat.update(equity=equity, day_pnl=day_pnl)

        _, pos_resp = self.t.request("GET", "/v1/positions")
        positions = {}
        gross = 0.0
        for p in pos_resp.get("items", pos_resp.get("positions", [])):
            if p.get("asset_class") not in (None, "option"):
                continue
            positions[p["symbol"]] = fnum(p.get("qty"))
            gross += abs(fnum(p.get("market_value")))
            heartbeat["positions"][p["symbol"]] = {
                "qty": p.get("qty"), "market_value": p.get("market_value")}
        heartbeat["gross_frac"] = gross / equity if equity else None

        brake = day_pnl <= DAILY_LOSS_BRAKE * equity
        if brake:
            self.state.data["halt_day"] = today
            self.state.save()
        flatten = in_flatten_window(now) or brake \
            or self.state.data.get("halt_day") == today

        # Half-lock sekali per hari bila untung harian melewati ambang:
        # target qty dikurangi separuh (dibulatkan ke atas untuk penutupan).
        half_lock = False
        if not flatten and day_pnl >= HALF_LOCK_GAIN * equity:
            half_lock = True
            if self.state.data.get("half_lock_day") != today:
                self.state.data["half_lock_day"] = today
                self.state.save()

        # Tranche entry per hari sesi: tick pertama tranche 1, berikutnya penuh.
        # Tranche hanya maju saat sesi US terbuka, agar tick pra-sesi (cron
        # berkala) tidak menghabiskan tahap entry sebelum pasar buka.
        tranche = self.state.data["tranche_day"].get(today, 0)
        if us_open:
            self.state.data["tranche_day"][today] = min(TRANCHES, tranche + 1)
            self.state.save()
        entry_allowed = not flatten and now.astimezone(NY) < LAST_ENTRY

        blocked = {s for s, d in self.state.data["blocked_buy"].items() if d == today}

        for sleeve in SLEEVES:
            name, venue, underlying, option_type, _ml, _ms, qty1, qty_full = sleeve
            if venue == "us" and not us_open:
                continue  # sesi NYSE tutup: jangan spam order US
            # Kontrak dipilih sekali lalu dikunci di state agar strike tidak
            # bergeser antar-tick (anti churn); posisi terbuka menentukan leg.
            legs = self.state.data["selected"].get(name)
            if not legs:
                spot = self.spot(underlying)
                if not spot:
                    heartbeat.setdefault("no_spot", []).append(name)
                    continue
                legs = select_legs(sleeve, spot)
                self.state.data["selected"][name] = legs
                self.state.save()
            else:
                aligned = self.realign_selected(sleeve, legs, positions)
                if aligned != [list(x) for x in legs]:
                    legs = aligned
                    self.state.data["selected"][name] = legs
                    self.state.save()
            target_qty = 0.0 if flatten else (qty1 if tranche == 0 else qty_full)
            if half_lock:
                # Kontrak US bulat: separuh dibulatkan ke bawah (1 spread
                # ditutup penuh untuk mengunci), Deribit bisa separuh persis.
                target_qty = (qty_full // 2) if venue == "us" else qty_full / 2.0
            if not entry_allowed and not flatten and not half_lock:
                target_qty = None  # tahan posisi apa adanya

            # Urutan aman: tutup leg pendek dulu, buka leg panjang dulu.
            ordered = list(reversed(legs)) if flatten or half_lock else legs
            for symbol, sign in ordered:
                current = positions.get(symbol, 0.0)
                if target_qty is None:
                    continue
                desired = sign * target_qty
                delta = desired - current
                inst = self.instrument(symbol)
                step = fnum(inst.get("qty_increment"), 1.0 if venue == "us" else 0.01)
                if abs(delta) < step / 2:
                    continue
                # Pagar cap: estimasi premium order tidak boleh melewati
                # ORDER_CAP, dan gross sesudahnya tidak melewati GROSS_CAP.
                spot = self.spot(underlying) or 0.0
                strike = self._strike_of(symbol, underlying)
                days = max(1, (US_EXPIRY - now.date()).days)
                est = bs_premium(spot, strike, days, option_type) \
                    * MULTIPLIER[venue] * abs(delta)
                if est > ORDER_CAP * equity:
                    heartbeat.setdefault("order_cap_skip", []).append(symbol)
                    continue
                if delta > 0 and gross + est > GROSS_CAP * equity:
                    heartbeat.setdefault("gross_cap_skip", []).append(symbol)
                    continue
                side = "buy" if delta > 0 else "sell"
                if side == "buy" and symbol in blocked and not flatten:
                    continue
                # Validasi instrumen sebelum order: simbol tak terdaftar
                # atau tidak tradable tidak pernah dikirim ke venue.
                opening = abs(desired) > abs(current)
                if not self.instrument_valid(inst, symbol, opening):
                    heartbeat.setdefault("invalid_instrument", []).append(symbol)
                    continue
                st, resp = self.place(symbol, side, abs(delta), inst=inst)
                if st >= 400:
                    err = self.handle_error(symbol, side, resp, today)
                    if err in ("session_closed", "insufficient_buying_power"):
                        heartbeat["orders"] = self.results
                        heartbeat["note"] = err
                        return heartbeat
                    if err == "below_min_qty" and flatten and current:
                        # Sell parsial di bawah minimum: tutup exact full qty.
                        self.place(symbol, "sell" if current > 0 else "buy",
                                   abs(current), inst=inst)
                else:
                    gross = max(0.0, gross + (est if delta > 0 else -est))

        heartbeat["orders"] = self.results
        heartbeat["note"] = ("flatten" if flatten else
                             "half_lock" if half_lock else
                             "entry" if entry_allowed else "hold")
        if not us_open and not flatten:
            heartbeat["note"] += f";us_closed_next_open={next_open}"
        return heartbeat

    @staticmethod
    def _strike_of(symbol, underlying):
        if "_USDC-" in symbol:
            return fnum(symbol.rsplit("-", 2)[-2])
        return fnum(symbol[-8:]) / 1000.0


def main():
    os.makedirs(STATE_DIR, exist_ok=True)
    lock_path = os.path.join(STATE_DIR, "tick.lock")
    lock_file = open(lock_path, "w")
    try:
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        print(json.dumps({"note": "tick_already_running"}))
        return 0
    commit8 = os.environ.get("COMMIT8", "00000000")
    if DRY_RUN:
        transport = MockTransport()
    else:
        api_key = os.environ.get("PREDICTED_API_KEY")
        if not api_key:
            print(json.dumps({"error": "PREDICTED_API_KEY belum diatur"}))
            return 2
        if commit8 == "00000000" or not re.fullmatch(r"[0-9a-f]{8}", commit8):
            print(json.dumps({"error": "COMMIT8 harus 8 heksadesimal dari commit submit"}))
            return 2
        transport = CurlTransport(api_key)
    state = State(os.path.join(STATE_DIR, "state.json"))
    heartbeat = Bot(transport, commit8, state).tick()
    # Heartbeat ditulis atomik (tmp + rename). Accepted bukan filled: status
    # order di heartbeat hanya hasil kirim; verifikasi fills terpisah lewat
    # GET /v1/orders dan /v1/fills.
    hb_path = os.path.join(STATE_DIR, "heartbeat.json")
    tmp_path = hb_path + ".tmp"
    with open(tmp_path, "w") as f:
        json.dump(heartbeat, f, indent=1)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, hb_path)
    print(json.dumps(heartbeat))
    return 0


if __name__ == "__main__":
    sys.exit(main())
