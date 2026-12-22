"""
Citeste analizele VIDEO: scoate vocea (transcriere Groq Whisper) si cadre din grafic,
apoi doua modele extrag PLANURILE ("daca pretul ajunge la X, intram, SL Y, TP Z").

Un plan se poate executa automat doar daca:
  - amandoua modelele au gasit acelasi plan (pereche, directie, zona, SL apropiate);
  - are zona de intrare, SL si cel putin un TP, toate pe partea corecta;
  - autorul NU cere confirmare inainte de intrare.
Restul raman "doar alerta": primesti mesaj cand pretul ajunge acolo, dar nu intra.
"""
import os
import re
import glob
import json
import base64
import logging
import subprocess
import tempfile
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor

import ai_parser

log = logging.getLogger("video")
MAX_CADRE = 14

SISTEM = (
    "You analyse a Romanian trading mentor's video. You get the timestamped transcript of his "
    "voice and frames of his chart in time order. Extract ONLY FUTURE trade plans he describes: "
    "'if price reaches this zone, we enter'. Output ONLY strict JSON: "
    '{"summary": string in simple Romanian without diacritics (max 3 sentences), "plans": [{'
    '"symbol": like XAUUSD/NZDJPY, "side": "BUY"|"SELL", '
    '"zone_low": number|null, "zone_high": number|null (entry zone), '
    '"sl": number|null, "tps": [numbers], '
    '"needs_confirmation": bool, "confirmation": string|null, '
    '"entry_basis": "spoken"|"chart"|"both", "quote": his exact words for the entry condition}], '
    '"ideas": [{"symbol": str, "side": "BUY"|"SELL", "now": bool (he is ready to trade it at the current price), '
    '"waits_for": short Romanian without diacritics or null, "sl": number|null, "tps": [numbers]}]}. '
    "ideas = trades he wants from now on but WITHOUT a clear entry zone (those with a zone go in plans). "
    "Rules: read prices from the chart's price axis and labels; NEVER invent a number: use null when "
    "he neither says it nor clearly marks it as entry, stop or target. A level he merely mentions is "
    "not a plan. Trades already taken, already finished, or targets already reached are NOT plans. "
    "needs_confirmation=true if he wants to see something first (rejection, candle close, structure "
    "break, 'vedem acolo', 'asteptam confirmare'). If there is no plan, plans=[]. "
    "Input may also be chart photos with text instead of a video: same rules. " + ai_parser.DESEN
)


def _ffmpeg():
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return "ffmpeg"


def _ruleaza(args):
    return subprocess.run([_ffmpeg(), "-hide_banner", *args], capture_output=True, text=True,
                          encoding="utf-8", errors="ignore", timeout=300)


def durata(cale):
    m = re.search(r"Duration: (\d+):(\d+):([\d.]+)", _ruleaza(["-i", cale]).stderr)
    return int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3]) if m else 0.0


def cadre(cale, folder):
    """Cadre la distante egale, plus unul chiar de la final (desenul complet)."""
    d = durata(cale)
    if d <= 0:
        return []
    n = max(2, min(MAX_CADRE, int(d // 8) + 2))
    out = []
    for i in range(n):
        t = min(d * (i + 0.5) / n, d - 0.1) if i < n - 1 else max(0, d - 0.7)
        f = os.path.join(folder, f"c{i:02d}.jpg")
        _ruleaza(["-y", "-ss", f"{t:.2f}", "-i", cale, "-frames:v", "1",
                  "-vf", "scale='min(1280,iw)':-2", "-q:v", "4", f])
        if os.path.exists(f):
            out.append((t, base64.b64encode(open(f, "rb").read()).decode()))
    return out


def transcrie(cale, folder):
    """Text cu secunde in fata. Ridica eroare daca nu se poate (nu ghicim fara voce)."""
    key = (os.environ.get("GROQ_API_KEY") or "").strip()
    if not key:
        raise RuntimeError("lipseste GROQ_API_KEY in .env")
    mp3 = os.path.join(folder, "voce.mp3")
    _ruleaza(["-y", "-i", cale, "-vn", "-ac", "1", "-ar", "16000", "-b:a", "48k", mp3])
    if not os.path.exists(mp3) or os.path.getsize(mp3) < 1000:
        return ""   # video fara sunet
    b = uuid.uuid4().hex
    corp = b""
    for k, v in {"model": "whisper-large-v3", "language": "ro", "temperature": "0",
                 "response_format": "verbose_json",
                 "prompt": "Analiza forex: XAUUSD, NZDJPY, stop loss, take profit, target, lichiditate, "
                           "order block, fibonacci, buy, sell, suport, rezistenta."}.items():
        corp += f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
    corp += (f'--{b}\r\nContent-Disposition: form-data; name="file"; filename="voce.mp3"\r\n'
             "Content-Type: audio/mpeg\r\n\r\n").encode() + open(mp3, "rb").read() + f"\r\n--{b}--\r\n".encode()
    req = urllib.request.Request(
        "https://api.groq.com/openai/v1/audio/transcriptions", data=corp,
        headers={"Authorization": f"Bearer {key}", "User-Agent": "semnale-copier/1.0",
                 "Content-Type": f"multipart/form-data; boundary={b}"})
    with urllib.request.urlopen(req, timeout=180, context=ai_parser._SSL_CTX) as r:
        d = json.loads(r.read())
    return "\n".join(f"[{s['start']:.0f}s] {s['text'].strip()}" for s in d.get("segments") or []) or d.get("text", "")


def _intreaba(model, text, imagini):
    continut = [{"type": "text", "text": text}]
    for t, b64 in imagini:
        continut += [{"type": "text", "text": f"Frame at {t:.0f}s:"},
                     {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}}]
    req = urllib.request.Request(
        ai_parser._chat_url(),
        data=json.dumps({"model": model, "max_tokens": 6000, "response_format": {"type": "json_object"},
                         "messages": [{"role": "system", "content": SISTEM},
                                      {"role": "user", "content": continut}]}).encode(),
        headers={"Authorization": f"Bearer {ai_parser._api_key()}", "Content-Type": "application/json",
                 "User-Agent": "semnale-copier/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=180, context=ai_parser._SSL_CTX) as r:
            c = json.loads(r.read())["choices"][0]["message"]["content"]
        return json.loads(c[c.index("{"):c.rindex("}") + 1])
    except Exception as e:
        log.warning("modelul %s nu a putut citi video-ul: %s", model, e)
        return None


def _numar(x):
    return float(x) if isinstance(x, (int, float)) and not isinstance(x, bool) else None


def curata(p):
    """Normalizeaza un plan brut; None daca nu are macar pereche + directie + zona."""
    lo, hi = _numar(p.get("zone_low")), _numar(p.get("zone_high"))
    lo, hi = (lo if lo is not None else hi), (hi if hi is not None else lo)
    sym = re.sub(r"[^A-Z0-9]", "", str(p.get("symbol") or "").upper())
    side = str(p.get("side") or "").upper()
    if not sym or side not in ("BUY", "SELL") or lo is None:
        return None
    return {"symbol": {"GOLD": "XAUUSD"}.get(sym, sym), "side": side, "lo": min(lo, hi), "hi": max(lo, hi),
            "sl": _numar(p.get("sl")), "tps": [float(t) for t in p.get("tps") or [] if _numar(t) is not None],
            "confirmare": bool(p.get("needs_confirmation")), "ce_confirmare": p.get("confirmation"),
            "citat": str(p.get("quote") or "")[:300]}


def complet(p):
    if p["sl"] is None or not p["tps"]:
        return False
    if p["side"] == "BUY":
        return p["sl"] < p["lo"] and min(p["tps"]) > p["hi"]
    return p["sl"] > p["hi"] and max(p["tps"]) < p["lo"]


def idei(brut):
    """Directii pe care le vrea, dar fara zona clara: doar pentru anunt, nu se tranzactioneaza."""
    out = []
    for i in brut or []:
        sym, side = re.sub(r"[^A-Z0-9]", "", str(i.get("symbol") or "").upper()), str(i.get("side") or "").upper()
        if sym and side in ("BUY", "SELL"):
            out.append({"symbol": sym, "side": side, "acum": bool(i.get("now")), "asteapta": i.get("waits_for"),
                        "sl": _numar(i.get("sl")), "tps": [float(t) for t in i.get("tps") or [] if _numar(t) is not None]})
    return out


def text_idee(i):
    return (f"{i['side']} {i['symbol']} | " + ("vrea sa intre ACUM" if i["acum"] else f"asteapta: {i['asteapta'] or '?'}")
            + f" | TP {', '.join(f'{t:g}' for t in i['tps']) or '?'} | SL {i['sl'] or 'NU a spus'}")


def _seamana(a, b):
    if (a["symbol"], a["side"]) != (b["symbol"], b["side"]):
        return False
    ma, mb = (a["lo"] + a["hi"]) / 2, (b["lo"] + b["hi"]) / 2
    if a["sl"] is not None and b["sl"] is not None:
        tol = 0.25 * min(abs(ma - a["sl"]), abs(mb - b["sl"]))
        return abs(ma - mb) <= tol and abs(a["sl"] - b["sl"]) <= tol
    return abs(ma - mb) <= 0.001 * ma


def combina(liste):
    """Planul gasit de amandoua modelele poate fi automat; cel gasit de unul singur = doar alerta."""
    liste = [[q for q in map(curata, l) if q] for l in liste]
    rezultat, folosite = [], set()
    for p in liste[0] if liste else []:
        per = next((i for i, q in enumerate(liste[1]) if i not in folosite and _seamana(p, q)), None) \
            if len(liste) > 1 else None
        q = liste[1][per] if per is not None else None
        if q:
            folosite.add(per)
            p["confirmare"] = p["confirmare"] or q["confirmare"]
            p["ce_confirmare"] = p["ce_confirmare"] or q["ce_confirmare"]
        motiv = ("doar un model a gasit planul" if not q else
                 "nu are SL si TP clare" if not (complet(p) and complet(q)) else
                 f"cere confirmare: {p['ce_confirmare'] or 'nespecificat'}" if p["confirmare"] else None)
        rezultat.append(dict(p, auto=motiv is None, motiv=motiv))
    for i, q in enumerate(liste[1] if len(liste) > 1 else []):
        if i not in folosite:
            rezultat.append(dict(q, auto=False, motiv="doar un model a gasit planul"))
    return rezultat


def _amandoua(intrebare, imagini):
    with ThreadPoolExecutor(2) as ex:
        r = [x for x in ex.map(lambda m: _intreaba(m, intrebare, imagini), ai_parser._models()[:2]) if x]
    if not r:
        raise RuntimeError("niciun model AI nu a raspuns")
    return r


def analizeaza_poze(text, poze):
    """Poza cu analiza (si textul ei): ce asteapta, unde are SL si TP desenate."""
    r = _amandoua(f"Chart photos posted by the mentor. Messages:\n{text or '-'}", list(enumerate(poze)))
    return {"rezumat": str(r[0].get("summary") or ""), "idei": idei(r[0].get("ideas")), "planuri": combina([x.get("plans") or [] for x in r])}


def analizeaza(cale, descriere=""):
    """-> {"rezumat", "transcriere", "planuri"}. Blocheaza (ruleaza-l in to_thread)."""
    with tempfile.TemporaryDirectory() as folder:
        with ThreadPoolExecutor(2) as ex:
            ft, fc = ex.submit(transcrie, cale, folder), ex.submit(cadre, cale, folder)
            text, imagini = ft.result(), fc.result()
        intrebare = f"Caption: {descriere or '-'}\n\nTranscript:\n{text or '(no speech)'}"
        r = _amandoua(intrebare, imagini)
    return {"rezumat": str(r[0].get("summary") or ""), "transcriere": text,
            "idei": idei(r[0].get("ideas")), "planuri": combina([x.get("plans") or [] for x in r])}
