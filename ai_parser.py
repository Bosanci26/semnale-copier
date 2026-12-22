"""
Cititorul cu AI: citeste mesajul ca un om si intoarce tranzactia in forma curata.
Foloseste Groq (rapid, ieftin). Daca cheia lipseste sau da eroare, programul
cade inapoi pe analizorul cu reguli (parser.py).

Rezultatul are ACEEASI forma ca parse_signal, plus 'is_management' si 'source'.
Siguranta (SL/TP pe partea corecta, fara SL etc.) ramane la parser.sides_consistent
si parser.is_tradeable - AI-ul doar CITESTE, regulile pazesc.
"""

import os
import ssl
import json
import logging
import urllib.request
import urllib.error
from concurrent.futures import ThreadPoolExecutor

try:
    import certifi
    _SSL_CTX = ssl.create_default_context(cafile=certifi.where())
except Exception:
    _SSL_CTX = ssl.create_default_context()

from parser import sides_consistent  # refolosim validarea

log = logging.getLogger("ai_parser")

# Provider flexibil (OpenAI-compatibil): OpenRouter / OpenAI / Groq.
# ATENTIE: citim TOT din os.environ la MOMENTUL apelului, nu la import,
# ca sa prindem valorile din .env (altfel ramanem pe valorile default gresit).
_DEFAULT_BASE = "https://api.groq.com/openai/v1"
_DEFAULT_MODELS = "anthropic/claude-sonnet-5.5,openai/gpt-5.1"


def _chat_url():
    return os.environ.get("AI_BASE_URL", _DEFAULT_BASE).rstrip("/") + "/chat/completions"


def _default_model():
    return os.environ.get("AI_MODEL") or os.environ.get("AI_MODELS", _DEFAULT_MODELS).split(",")[0].strip()


def _api_key():
    # ordinea: OpenRouter, OpenAI, Groq. .strip() scoate spatii/\r invizibile din .env
    k = (os.environ.get("OPENROUTER_API_KEY")
         or os.environ.get("OPENAI_API_KEY")
         or os.environ.get("GROQ_API_KEY"))
    return k.strip() if k else k


SYSTEM = (
    "You read Forex/crypto/metal trading signals from a Telegram channel and output "
    "ONLY strict JSON. Understand ANY wording, typos, emojis, ranges, pips. "
    "Trader slang MUST be mapped to the right symbol: cable=GBPUSD, fiber=EURUSD, "
    "gold/XAU=XAUUSD, silver/XAG=XAGUSD, aussie=AUDUSD, kiwi=NZDUSD, loonie=USDCAD, "
    "swissie=USDCHF, guppy=GBPJPY, euro=EURUSD, ninja/yen pairs keep the pair, "
    "dax=GER40, nas/nasdaq=NAS100, dow/us30=US30, spx=US500, btc/bitcoin=BTCUSD. "
    "Fields: is_signal(bool), is_management(bool, true if it only manages an existing "
    "trade like 'close half','move SL to BE','closed','TP1 hit'), symbol(string like "
    "XAUUSD/EURUSD), side('BUY' or 'SELL'), order_type('MARKET' if "
    "'now'/market else 'LIMIT' or 'STOP'), entry(number or null), entry_low(number or null), "
    "entry_high(number or null), sl(number price or null), sl_pips(number or null if SL given "
    "as pips), tps(array of numbers, skip 'open'/'running'), note(short string), "
    "risk('low'|'medium'|'high' - how risky/uncertain THIS trade looks: 'high' if "
    "counter-trend, very wide SL, vague/partial entry, or the author expresses caution "
    "or doubt; 'low' if a clean, clear, confident setup; else 'medium'). "
    "If not a trade signal, is_signal=false. Use null when unknown. Output JSON only, no prose."
)


def _to_result(d, raw):
    tps = [float(t) for t in (d.get("tps") or []) if isinstance(t, (int, float))]
    zone = None
    lo, hi = d.get("entry_low"), d.get("entry_high")
    if isinstance(lo, (int, float)) and isinstance(hi, (int, float)):
        zone = (min(lo, hi), max(lo, hi))
    r = {
        "symbol": (d.get("symbol") or None),
        "side": (d.get("side") or None),
        "order_type": (d.get("order_type") or ("MARKET" if d.get("entry") is None else "LIMIT")),
        "entry": d.get("entry"),
        "entry_zone": zone,
        "sl": d.get("sl"),
        "sl_pips": d.get("sl_pips"),
        "tps": tps,
        "is_management": bool(d.get("is_management")),
        "is_signal": bool(d.get("is_signal")),
        "note": d.get("note"),
        "risk": (str(d.get("risk")).lower() if d.get("risk") else None),
        "warnings": [],
        "source": "ai",
        "raw": raw,
    }
    if r["symbol"]:
        r["symbol"] = str(r["symbol"]).upper().replace("/", "")
    if r["side"]:
        r["side"] = str(r["side"]).upper()
    if not sides_consistent(r):
        r["warnings"].append("INCONSISTENT: SL/TP pe dos fata de directie - NU se executa")
    return r


def read_with_ai(text, timeout=20, model=None, image_b64=None):
    key = _api_key()
    if not key:
        return None
    chat_url = _chat_url()
    model = model or _default_model()
    if image_b64:
        user_content = [
            {"type": "text", "text": (text or "Extract the trading signal from this chart image.")},
            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{image_b64}"}},
        ]
    else:
        user_content = text
    body = json.dumps({
        "model": model,
        "temperature": 0,
        "max_tokens": 1024,
        "response_format": {"type": "json_object"},
        "messages": [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": user_content},
        ],
    }).encode()
    req = urllib.request.Request(
        chat_url, data=body,
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
            "User-Agent": "semnale-copier/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_SSL_CTX) as resp:
            data = json.loads(resp.read())
        content = data["choices"][0]["message"]["content"]
        parsed = json.loads(content)
        return _to_result(parsed, text)
    except urllib.error.HTTPError as e:
        try:
            body = e.read().decode("utf-8", "ignore")[:400]
        except Exception:
            body = "(fara corp)"
        log.warning("AI HTTP %s de la %s | model=%s | raspuns: %s",
                    e.code, chat_url, model, body)
        return None
    except Exception as e:
        log.warning("AI a esuat (%s) - cad pe regulile fixe.", e)
        return None


# --- citire cu DOUA modele bune (se verifica unul pe altul) ---
# fara Gemini. Modelele le citim din .env la momentul apelului (nu la import).
def _models():
    return [m.strip() for m in os.environ.get("AI_MODELS", _DEFAULT_MODELS).split(",") if m.strip()]


def _same_trade(a, b):
    def k(r):
        sl = round(r["sl"], 5) if r.get("sl") is not None else r.get("sl_pips")
        tps = tuple(round(t, 5) for t in sorted(r.get("tps") or []))
        return (r.get("symbol"), r.get("side"), r.get("order_type"), sl, tps)
    return k(a) == k(b)


def read_best(text, timeout=20, image_b64=None):
    """Citeste cu modelele din MODELS (text si/sau poza). Daca primele doua sunt de
    acord -> sigur. Daca nu -> marcheaza needs_review (nu se executa automat)."""
    results = []
    modele = _models()
    with ThreadPoolExecutor(max_workers=max(1, len(modele))) as ex:   # deodata, nu pe rand
        raspunsuri = list(ex.map(
            lambda m: read_with_ai(text, timeout=timeout, model=m, image_b64=image_b64), modele))
    for m, r in zip(modele, raspunsuri):
        if r:
            r["model_used"] = m
            results.append(r)
    if not results:
        return None
    main = results[0]
    main["models_tried"] = [r.get("model_used") for r in results]
    if len(results) >= 2:
        main["agreement"] = _same_trade(results[0], results[1])
        if not main["agreement"]:
            main["needs_review"] = True
            main["warnings"].append(
                "MODELELE NU-S DE ACORD - verifica manual, NU se executa automat")
    return main
