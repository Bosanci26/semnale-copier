"""
Analizorul de semnale (signal parser).
Citeste un mesaj de text (dintr-un canal Telegram) si scoate:
  - symbol      (ex. XAUUSD, EURUSD, GBPUSD, GBPCAD)
  - side        ("BUY" / "SELL")
  - order_type  ("MARKET" / "LIMIT" / "STOP")
  - entry       (pret de intrare; None la MARKET; mijlocul intervalului daca e interval)
  - entry_zone  (interval (low, high) daca semnalul da o zona, altfel None)
  - sl          (stop loss; None daca lipseste)
  - tps         (lista de take-profit, in ordine)
  - warnings    (lista de avertismente, ex. lipseste SL)

NU executa nimic. Doar intelege mesajul. Tolerant la greseli de scriere.
"""

import re

# --- simboluri cunoscute si porecle ---------------------------------------

# porecla -> symbol standard
ALIASES = {
    "GOLD": "XAUUSD", "XAU": "XAUUSD", "XAUUSD": "XAUUSD",
    "SILVER": "XAGUSD", "XAG": "XAGUSD", "XAGUSD": "XAGUSD",
    "OIL": "XTIUSD", "WTI": "XTIUSD", "USOIL": "XTIUSD",
    "US30": "US30", "DOW": "US30",
    "NAS": "NAS100", "NASDAQ": "NAS100", "NAS100": "NAS100", "US100": "NAS100",
    "SPX": "US500", "SP500": "US500", "US500": "US500",
    "BTC": "BTCUSD", "BITCOIN": "BTCUSD", "BTCUSD": "BTCUSD",
    "ETH": "ETHUSD", "ETHUSD": "ETHUSD",
    "DAX": "GER40", "GER40": "GER40", "DE40": "GER40",
}

# perechi forex cu 3+3 litere (EURUSD etc.) le prindem cu regex generic,
# DAR numai daca ambele jumatati sunt coduri de valuta reale (nu "PROFIT").
FX_RE = re.compile(r"\b([A-Z]{3})([A-Z]{3})\b")
CURRENCIES = {
    "USD", "EUR", "GBP", "JPY", "CHF", "CAD", "AUD", "NZD",
    "SEK", "NOK", "DKK", "PLN", "HUF", "CZK", "TRY", "ZAR",
    "MXN", "SGD", "HKD", "CNH", "RUB",
}

SIDE_MAP = {
    "BUY": "BUY", "LONG": "BUY", "BUYING": "BUY",
    "SELL": "SELL", "SHORT": "SELL", "SELLING": "SELL",
}


def _complete_range_end(low_str, high_str):
    """ '3680' + '84' -> 3684 ; '1.0800' + '50' -> 1.0850 """
    if "." in low_str and "." not in high_str:
        # zecimale scurtate: 1.0800 - 50  => 1.0850
        intpart, dec = low_str.split(".", 1)
        if len(high_str) <= len(dec):
            dec2 = dec[: len(dec) - len(high_str)] + high_str
            return float(f"{intpart}.{dec2}")
        return float(high_str)
    # intregi scurtati: 3680 - 84 => 3684
    if len(high_str) < len(low_str):
        prefix = low_str[: len(low_str) - len(high_str)]
        return float(prefix + high_str)
    return float(high_str)


def _num(s):
    return float(s.replace(",", "").strip())


def parse_signal(text):
    if not text:
        return None
    raw = text
    up = text.upper()

    # curatam emoji/semne, pastram cifre, litere, . , - : / @
    up = re.sub(r"[^\w\s.,:\-/@]", " ", up)

    result = {
        "symbol": None, "side": None, "order_type": None,
        "entry": None, "entry_zone": None, "sl": None, "tps": [],
        "warnings": [], "raw": raw,
    }

    # --- directie ---
    for m in re.finditer(r"\b([A-Z]+)\b", up):
        w = m.group(1)
        if w in SIDE_MAP:
            result["side"] = SIDE_MAP[w]
            break

    # --- symbol ---
    # intai poreclele (GOLD etc.), apoi perechile 6-litere
    for alias, std in ALIASES.items():
        if re.search(r"\b" + re.escape(alias) + r"\b", up):
            result["symbol"] = std
            break
    if not result["symbol"]:
        for m in FX_RE.finditer(up):
            a, b = m.group(1), m.group(2)
            if a in CURRENCIES and b in CURRENCIES:
                result["symbol"] = a + b
                break

    # --- tip ordin ---
    if re.search(r"\bNOW\b|\bMARKET\b|\bINSTANT\b", up):
        result["order_type"] = "MARKET"
    elif re.search(r"\bLIMIT\b", up):
        result["order_type"] = "LIMIT"
    elif re.search(r"\bSTOP\b", up):
        result["order_type"] = "STOP"

    # --- SL (pret sau in pipi) ---
    result["sl_pips"] = None
    m = re.search(r"\b(?:SL|STOP\s*LOSS|S/L|STOPLOSS)\b[:\s@=]*([0-9][0-9.,]*)\s*(PIPS?)?", up)
    if m:
        if m.group(2):  # "SL 20 pips" -> distanta, nu pret
            result["sl_pips"] = _num(m.group(1))
        else:
            result["sl"] = _num(m.group(1))

    # --- TP-uri (toate). "TP open"/"TP running" = fara numar, le sarim. ---
    for m in re.finditer(r"\b(?:TP|TAKE\s*PROFIT|T/P|TARGET)\s*\d*\b[:\s@=]*([0-9][0-9.,]*)", up):
        val = _num(m.group(1))
        if val not in result["tps"]:
            result["tps"].append(val)

    # --- intrare / zona ---
    # cautam interval tip "3680-84" sau "3680 - 3684" (dar nu SL/TP)
    # luam portiunea de la directie pana la primul SL/TP
    head = up
    cut = re.search(r"\b(SL|TP|STOP\s*LOSS|TAKE\s*PROFIT|S/L|T/P|TARGET)\b", up)
    if cut:
        head = up[: cut.start()]

    zone = re.search(r"([0-9][0-9.,]*)\s*[-/]\s*([0-9][0-9.,]*)", head)
    if zone:
        low = _num(zone.group(1))
        high = _complete_range_end(zone.group(1).replace(",", ""), zone.group(2).replace(",", ""))
        lo, hi = min(low, high), max(low, high)
        result["entry_zone"] = (lo, hi)
        result["entry"] = round((lo + hi) / 2, 5)
    else:
        # un singur pret de intrare (dupa @, ENTRY, sau primul numar din head)
        m = re.search(r"(?:@|ENTRY|ENTRYPRICE|PRICE|BUY|SELL|LONG|SHORT)\b[:\s@=]*([0-9][0-9.,]+)", head)
        if m:
            result["entry"] = _num(m.group(1))
        else:
            nums = re.findall(r"\b([0-9][0-9.,]*\.?[0-9]*)\b", head)
            nums = [n for n in nums if re.search(r"[.\d]", n) and n not in ("",)]
            # ignoram numere mici care sunt doar "100" din NAS100 etc deja in symbol
            cand = [n for n in nums if _num(n) > 0]
            if cand:
                result["entry"] = _num(cand[-1])

    # la MARKET pretul de intrare e doar orientativ
    if result["order_type"] == "MARKET":
        # pastram entry_zone ca info, dar entry concret nu e obligatoriu
        pass
    if result["order_type"] is None:
        # fara NOW/LIMIT explicit: daca avem pret de intrare -> LIMIT, altfel MARKET
        result["order_type"] = "LIMIT" if result["entry"] is not None else "MARKET"

    # --- validari / avertismente ---
    if not result["symbol"]:
        result["warnings"].append("NU am gasit perechea (symbol)")
    if not result["side"]:
        result["warnings"].append("NU am gasit directia (BUY/SELL)")
    if result["sl"] is None and result.get("sl_pips") is None:
        result["warnings"].append("NU are SL - PERICULOS, nu se executa fara SL")
    if not result["tps"]:
        result["warnings"].append("NU are niciun TP")
    if result["order_type"] in ("LIMIT", "STOP") and result["entry"] is None:
        result["warnings"].append("ordin in asteptare dar fara pret de intrare")

    # SL in pipi: ramane de calculat pretul in executor (din entry +- pipi)
    if result["sl_pips"] is not None:
        result["warnings"].append("SL dat in pipi - se calculeaza pretul la executie")

    # validarea pe DIRECTIE: la BUY, SL sub intrare si TP-urile deasupra; la SELL invers.
    if not sides_consistent(result):
        result["warnings"].append(
            "INCONSISTENT: SL/TP nu se potrivesc cu directia (citire gresita sau semnal pe dos) - NU se executa")

    return result


def sides_consistent(r):
    """La BUY: SL sub pret, TP-urile deasupra. La SELL: invers. Prinde citirile gresite."""
    s = r.get("side")
    sl = r.get("sl")
    tps = r.get("tps") or []
    e = r.get("entry")
    if not s or sl is None or not tps:
        return True  # prea putine date ca sa judecam; alte verificari se ocupa
    if e is not None:
        if s == "BUY":
            return sl < e and all(t > e for t in tps)
        return sl > e and all(t < e for t in tps)
    # fara pret de intrare: comparam SL cu TP-urile
    if s == "BUY":
        return sl < min(tps)
    return sl > max(tps)


def is_tradeable(result):
    """Semnal bun de executat: symbol, side, SL (pret sau pipi), cel putin un TP,
    si directia consistenta (SL/TP pe partea corecta)."""
    if not result:
        return False
    has_sl = result.get("sl") is not None or result.get("sl_pips") is not None
    return bool(result["symbol"] and result["side"] and has_sl
                and result["tps"] and sides_consistent(result))


def signature(result):
    """Amprenta unui semnal, pentru a nu-l executa de doua ori (repost)."""
    tps = tuple(round(t, 5) for t in sorted(result.get("tps") or []))
    sl = round(result["sl"], 5) if result.get("sl") is not None else result.get("sl_pips")
    return (result.get("symbol"), result.get("side"), sl, tps)
