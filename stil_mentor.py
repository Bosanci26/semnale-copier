"""Invata stilul de risc al mentorului din pozele cu contul lui (MT5: pozitii, istoric, balanta).
Nu schimba NIMIC la riscul nostru: doar noteaza in stil.json si raporteaza."""
import os
import json
import time
import logging

from statistics import median

import ai_parser
import video_plan

log = logging.getLogger("stil")
SISTEM = (
    "You read screenshots of a MetaTrader account and output ONLY strict JSON. Copy digits exactly, never guess. "
    "If the image is a chart, a person, anything that is not an account/positions/history screen: {\"is_account\": false}. "
    "Else: {\"is_account\": true, \"balance\": number|null, \"equity\": number|null, "
    "\"open\": [{\"symbol\",\"side\":\"BUY|SELL\",\"lots\",\"entry\",\"now\",\"profit\",\"sl\",\"tp\"}], "
    "\"history\": [{\"kind\":\"trade|balance\",\"symbol\",\"side\",\"lots\",\"entry\",\"exit\",\"profit\",\"time\"}]}. "
    "MT5 rows look like 'XAUUSD sell 2 / 3775.46 -> 3746.95' with profit on the right (red or minus = loss). "
    "history = CLOSED rows only, top to bottom in screen order; kind=balance is a deposit/withdrawal row "
    "(profit = signed amount). Skip rows cut off by the screen edge. balance is the final Balance line "
    "(after withdrawals), not the header. Numbers without thousand separators. null when not visible.")


def _n(x):
    try:
        return float(str(x).replace(" ", "").replace(",", "")) if x is not None else None
    except ValueError:
        return None


def _cheie(t):
    return "|".join(str(x) for x in (t["symbol"], t["side"], t["lots"], t["entry"], t["exit"]))


def _curat(r, camp):
    out = []
    for t in (r or {}).get(camp) or []:
        if not isinstance(t, dict):
            continue
        d = {k: _n(t.get(k)) for k in ("lots", "entry", "exit", "now", "profit", "sl", "tp")}
        d.update(symbol=str(t.get("symbol") or "").upper().split(".")[0], side=str(t.get("side") or "").upper(),
                 time=t.get("time"), kind=t.get("kind") or "trade")
        out.append(d)
    return out


def _acord(a, b):
    """Pastrez doar cifrele pe care le-au citit la fel ambele modele."""
    if a is None or b is None or abs(a - b) > 0.02:
        return None
    return a


def _iese_socoteala(t):
    """Profitul scris = (iesire - intrare) x loturi x contract? Atunci randul e citit corect sigur."""
    iesire = t["exit"] if t["exit"] is not None else t["now"]
    if None in (t["entry"], iesire, t["lots"], t["profit"]) or t["side"] not in ("BUY", "SELL"):
        return False
    m = (iesire - t["entry"]) * (1 if t["side"] == "BUY" else -1) * t["lots"]
    s = t["symbol"]
    if s.startswith(("XAU", "GOLD")):
        contracte = (100,)
    elif s.startswith("XAG"):
        contracte = (5000,)
    elif len(s) == 6 and s.isalpha() and s.endswith("USD"):
        contracte = (100000, 1) if s[:3] in ("BTC", "ETH") else (100000,)
    elif any(ch.isdigit() for ch in s):
        contracte = (1, 10)
    else:
        return False   # profit in alta moneda: hotaraste al doilea model
    return any(abs(m * c - t["profit"]) <= max(0.05, 0.01 * abs(t["profit"])) for c in contracte)


def _model(m, img):
    for _ in range(2):   # uneori vine un raspuns stricat
        r = video_plan._intreaba(m, "Read this screenshot.", [(0, img)], sistem=SISTEM)
        if r:
            return r
    return None


def citeste(img):
    """None = nu e poza de cont. Al doilea model e intrebat doar daca primul zice ca e cont."""
    modele = ai_parser._models()[:2]
    a = _model(modele[0], img)
    if not a or not a.get("is_account"):
        return None
    b = _model(modele[-1], img) or _model(modele[0], img) or {}   # al doilea tace uneori: mai citesc o data cu primul
    ob = {_cheie(dict(t, exit=None)): t for t in _curat(b, "open")}
    deschise = [t for t in _curat(a, "open") if t["entry"] and t["lots"] and (
        _iese_socoteala(t) or _acord(t["profit"], (ob.get(_cheie(dict(t, exit=None))) or {}).get("profit")) is not None)]
    hb = _curat(b, "history")
    kb = {_cheie(t): t for t in hb}
    miscari = [t["profit"] for t in hb if t["kind"] == "balance"]
    bal = _acord(_n(a.get("balance")), _n(b.get("balance")))
    # soldul de dinaintea fiecarui trade se socoteste inapoi; la primul rand nesigur ma opresc cu procentele
    inchise, sold = [], bal
    for t in reversed(_curat(a, "history")):
        if t["kind"] == "balance":
            sigur = t["profit"] is not None and t["profit"] in miscari
        else:
            sigur = _iese_socoteala(t) or _acord(t["profit"], (kb.get(_cheie(t)) or {}).get("profit")) is not None
        inainte = sold - t["profit"] if sigur and sold is not None else None
        if sigur and t["kind"] == "trade":
            inchise.append(dict(t, pct=round(t["profit"] / inainte * 100, 2) if inainte and inainte > 0 else None))
        sold = inainte
    return {"balance": bal, "deschise": deschise, "inchise": inchise[::-1]}


def risc_deschis(t, bal, sl=None):
    """Cat % din cont pierde daca ia SL. Se scoate din profitul de acum, fara sa stiu contractul brokerului."""
    sl = t.get("sl") or sl
    if not (sl and bal and t["entry"] and t["now"] and t["profit"]) or t["now"] == t["entry"]:
        return None
    if (sl - t["entry"]) * (1 if t["side"] == "BUY" else -1) >= 0:
        return None
    return round(-t["profit"] * (sl - t["entry"]) / (t["now"] - t["entry"]) / bal * 100, 1)


class Stil:
    def __init__(self, cale):
        self.cale = cale
        self.d = {"inchise": {}, "deschise": {}, "start": time.time(), "ale_mele": [], "raport_la": ""}
        if os.path.exists(cale):
            try:
                self.d.update(json.load(open(cale, encoding="utf-8")))
            except ValueError:
                log.warning("stil.json stricat, incep de la zero")
        self.salveaza()   # tin minte de cand am inceput, si dupa repornire

    def salveaza(self):
        with open(self.cale + ".tmp", "w", encoding="utf-8") as f:
            json.dump(self.d, f, ensure_ascii=False, indent=1)
        os.replace(self.cale + ".tmp", self.cale)

    def adauga(self, r, sl_uri=None):
        """Intoarce doar ce e nou."""
        noi, desch = [], []
        ziua0 = time.strftime("%Y.%m.%d", time.localtime(self.d["start"]))
        for t in r["inchise"]:
            zi = str(t.get("time") or "").replace("-", ".")[:10]
            if len(zi) == 10 and zi[:4].isdigit() and zi < ziua0:
                continue   # doar ce face de cand am inceput sa-l urmarim
            k = _cheie(t)
            vechi = self.d["inchise"].get(k)
            if vechi is None or (vechi.get("pct") is None and t["pct"] is not None):
                self.d["inchise"][k] = t
                if vechi is None:
                    noi.append(t)
        for t in r["deschise"]:
            k = _cheie(dict(t, exit=None))
            t = dict(t, balance=r["balance"], risc=risc_deschis(t, r["balance"], (sl_uri or {}).get(t["symbol"])))
            if k not in self.d["deschise"]:
                desch.append(t)
            self.d["deschise"][k] = t
        self.salveaza()
        return noi, desch

    def ale_mele_noi(self, trades):
        """Trade-urile noastre (bot sau puse de mana) inchise de la ultima verificare."""
        noi = [t for t in trades if t["id"] not in {x["id"] for x in self.d["ale_mele"]}]
        if noi:
            self.d["ale_mele"] += noi
            self.salveaza()
        return noi

    def raport_meu(self):
        T = self.d["ale_mele"]
        if not T:
            return "📈 Tu: niciun trade inchis inca."
        c = [t for t in T if t["profit"] > 0]
        pierderi = [-t["pct"] for t in T if t["profit"] < 0 and t["pct"] is not None]
        s = (f"📈 Tu: {len(T)} trade-uri inchise, {len(c)} castigate, {len(T) - len(c)} pierdute, "
             f"total {sum(t['profit'] for t in T):+.2f}")
        if pierderi:
            s += f"\nO pierdere ti-a luat de obicei {median(pierderi):.0f}% din cont (cea mai mare {max(pierderi):.0f}%)"
        return s + ("\nSub 30 de trade-uri: prea putine ca sa tragi o concluzie." if len(T) < 30 else "")

    def raport(self, riscul_meu):
        T = [t for t in self.d["inchise"].values() if t["profit"]]
        if not T:
            return "📒 Mentorul: nicio poza cu trade-uri inchise inca."
        castig = [t for t in T if t["profit"] > 0]
        L = ["📒 Stilul mentorului (din pozele cu contul lui)",
             f"Trade-uri vazute: {len(T)} | castigate {len(castig)}, pierdute {len(T) - len(castig)}"]
        # sub 1% din cont = inchise aproape pe zero, nu arata riscul
        p = [-t["pct"] for t in T if t.get("pct") is not None and t["pct"] <= -1]
        c = [t["pct"] for t in T if t.get("pct") is not None and t["pct"] >= 1]
        r = [t["risc"] for t in self.d["deschise"].values() if t.get("risc")]
        if p:
            L.append(f"O pierdere ii ia de obicei {median(p):.0f}% din cont (cea mai mare {max(p):.0f}%), pierderi vazute: {len(p)}")
        if c:
            L.append(f"Un castig ii aduce de obicei {median(c):.0f}% (cel mai mare {max(c):.0f}%), castiguri vazute: {len(c)}")
        if r:
            L.append(f"Risc la pozitiile deschise vazute: {min(r):.0f}-{max(r):.0f}% (estimat)")
        L.append(f"Tu: {riscul_meu}% pe trade")
        L.append("Procente aproximative, fara swap si comision. El alege ce poze arata, deci nu se vede totul.")
        return "\n".join(L)


def text_deschise(desch, riscul_meu):
    out = []
    for t in desch:
        s = f"👀 El a intrat: {t['side']} {t['symbol']} {t['lots']:g} loturi la {t['entry']:g}"
        if t["balance"]:
            s += f", cont {t['balance']:.0f}"
        s += f"\n   Risca cam {t['risc']:g}% din cont. Tu: {riscul_meu}%." if t["risc"] else "\n   Nu stiu SL-ul lui, deci nici riscul."
        out.append(s)
    return "\n".join(out)
