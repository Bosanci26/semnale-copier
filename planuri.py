"""
Tine minte planurile din video si urmareste pretul. Cand pretul intra in zona:
  - plan automat  -> intra la piata cu RISK_VIDEO % si te anunta;
  - doar alerta   -> te anunta, nu intra.
Planurile stau in planuri.json, deci rezista la restart.
"""
import os
import json
import time
import logging

try:
    import MetaTrader5 as mt5
except Exception:
    mt5 = None

log = logging.getLogger("planuri")
FISIER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "planuri.json")


class Planuri:
    def __init__(self, executor, risc=3.0, zile=3.0, permite_real=True, fisier=FISIER):
        self.ex, self.risc, self.zile, self.permite_real, self.fisier = executor, risc, zile, permite_real, fisier
        self.date = {"planuri": [], "video": []}
        if os.path.exists(fisier):
            try:
                self.date = json.load(open(fisier, encoding="utf-8"))
            except Exception as e:
                log.error("planuri.json nu se poate citi (%s) - pornesc cu lista goala", e)

    def salveaza(self):
        tmp = self.fisier + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.date, f, ensure_ascii=False, indent=1)
        os.replace(tmp, self.fisier)

    def active(self):
        return [p for p in self.date["planuri"] if p["stare"] == "asteapta"]

    # --- pret ---
    def _tick(self, bs):
        t = mt5.symbol_info_tick(bs) if mt5 else None
        return t if t and t.bid and t.ask else None

    def _atins_intre(self, p, bs, de_la):
        """A trecut deja pretul prin zona de la postarea video-ului? None = nu pot verifica."""
        t = self._tick(bs)
        for _ in range(6):
            if t:
                break
            time.sleep(0.5)
            t = self._tick(bs)
        if not t:
            return None
        # MT5 da orele in ora brokerului; decalajul il scot din ultimul tick
        dec = round((t.time - time.time()) / 3600) * 3600
        if not -3600 <= dec <= 4 * 3600:
            dec = 2 * 3600   # piata inchisa: tick vechi
        # barele de 1 minut incepute dupa postare (bara in care a postat nu se pune)
        n = min(int((time.time() - de_la) / 60) + 3, 20000)
        bare = None
        for _ in range(6):      # la o pereche nefolosita, MT5 descarca istoricul abia la prima cerere
            bare = mt5.copy_rates_from_pos(bs, mt5.TIMEFRAME_M1, 0, max(n, 3))
            if bare is not None:
                break
            time.sleep(0.5)
        if bare is None:
            log.warning("fara istoric pe %s: %s", bs, mt5.last_error())
            return None
        return any(b["time"] >= de_la + dec and b["low"] <= p["hi"] and b["high"] >= p["lo"] for b in bare)

    # --- adaugare ---
    def adauga(self, planuri, msg_id, postat, sursa="dani"):
        """Intoarce planurile noi, cu starea lor."""
        noi = []
        for p in planuri:
            p = dict(p, msg=msg_id, postat=postat, stare="asteapta", sursa=sursa)
            if self.ex.dry or mt5 is None:
                p["broker"] = p["symbol"]
            else:
                p["broker"] = self.ex._broker_symbol(p["symbol"])
                atins = self._atins_intre(p, p["broker"], postat)
                if atins is None:
                    p.update(auto=False, motiv="nu am putut verifica pretul de la postare")
                elif atins:
                    p["stare"] = "zona deja atinsa"
            # un video vechi citit tarziu nu are voie sa bata o analiza mai noua
            if p["stare"] == "asteapta" and any(v["symbol"] == p["symbol"] and v["msg"] != msg_id and v["postat"] > postat
                                                for v in self.date["planuri"]):
                p["stare"] = "inlocuit de o analiza mai noua"
            if p["stare"] == "asteapta":   # analiza noua pe aceeasi pereche o inlocuieste pe cea veche
                for v in self.active():
                    if v["symbol"] == p["symbol"] and v["msg"] != msg_id:
                        v["stare"] = "inlocuit"
            self.date["planuri"].append(p)
            noi.append(p)
        self.date["video"].append(msg_id)
        self.salveaza()
        return noi

    def anuleaza(self, symbol, de_ce):
        """Semnal scris pe aceeasi pereche: planul din video cade, ca sa nu riscam de doua ori."""
        n = 0
        for p in self.active():
            if p["symbol"] == symbol:
                p["stare"], n = de_ce, n + 1
        if n:
            self.salveaza()
        return n

    # --- urmarire: cheama-l des; intoarce mesajele de trimis pe Telegram ---
    def verifica(self):
        mesaje = []
        for p in self.active():
            if time.time() - p["postat"] > self.zile * 86400:
                p["stare"] = "expirat"
                self.salveaza()
                continue
            t = self._tick(p["broker"])
            if not t:
                continue
            pret = t.ask if p["side"] == "BUY" else t.bid
            nume = f"{p['side']} {p['symbol']} zona {p['lo']:g}-{p['hi']:g}"
            sarit = p["sl"] is not None and (pret <= p["sl"] if p["side"] == "BUY" else pret >= p["sl"])
            if sarit:
                p["stare"] = "invalidat"
                self.salveaza()
                mesaje.append(f"❌ Plan video anulat: {nume}. Pretul a trecut direct de SL.")
                continue
            if not p["lo"] <= pret <= p["hi"] and not self._trecut(p, pret):
                p["ultim"] = pret
                continue
            # starea se scrie INAINTE de ordin: la o cadere nu intra de doua ori
            p["stare"] = "declansat"
            self.salveaza()
            mesaje.append(self._declanseaza(p, pret, nume))
        return mesaje

    @staticmethod
    def _trecut(p, pret):
        """Pretul a sarit peste zona intre doua verificari."""
        u = p.get("ultim")
        return u is not None and ((u > p["hi"] and pret < p["lo"]) or (u < p["lo"] and pret > p["hi"]))

    def _declanseaza(self, p, pret, nume):
        if not p["auto"]:
            return f"🔔 Pretul a ajuns in zona din video: {nume} (acum {pret:g}).\nNU am intrat: {p['motiv']}.\n„{p['citat']}”"
        if not self.permite_real and mt5.account_info().trade_mode != mt5.ACCOUNT_TRADE_MODE_DEMO:
            return f"🔔 {nume}: zona atinsa, dar NU intru din video pe cont real (VIDEO_REAL=false)."
        ok, text = self._intra(p, pret)
        return text if ok else f"⚠️ {nume}: zona atinsa, dar nu am intrat: {text}"

    def _intra(self, p, pret):
        """Intrare la piata. Fara SL de la el: dupa ultimul high/low."""
        bs, de_unde = p["broker"], "de la el"
        dani = p.get("sursa", "dani") == "dani"
        ale = self.ex.deschise(p["symbol"])
        r = self.ex.trece_la_dani(p["symbol"], p["side"]) if dani else None
        if r is not None:
            n = sum(1 for o in r["orders"] if o.get("ok"))
            return True, f"✅ {p['symbol']}: aveam trade-ul de la altcineva, acum e al lui Dani" + (
                f", am completat riscul ({n} ordine)." if n else f". Nu am marit: {r.get('error') or 'ordin respins'}.")
        if [x for x in ale if not (dani and self.ex.e_strain(x))]:
            return False, f"ai deja pozitie deschisa pe {p['symbol']}"
        if any(o.symbol.lower() == bs.lower() and not (dani and self.ex.e_strain(o)) for o in self.ex.in_asteptare()):
            return False, f"ai deja un ordin in asteptare pe {p['symbol']}, intra acela"
        sl = p["sl"]
        if sl is None:
            sl, de_unde = self.ex.sl_din_swing(bs, p["side"], p.get("tf"), p.get("swing"))
            if sl is None:
                return False, de_unde
        s = 1 if p["side"] == "BUY" else -1
        tps = [t for t in p["tps"] if s * (t - pret) > 0 and abs(t / pret - 1) < 0.15]
        if not tps:
            return False, "pretul a trecut deja de targeturi"
        r = self.ex.execute({"symbol": p["symbol"], "side": p["side"], "order_type": "MARKET", "entry": None,
                             "sl": sl, "sl_pips": None, "tps": tps, "risk": "video", "sursa": p.get("sursa", "dani")}, risk_pct=self.risc)
        ok = [o for o in r.get("orders", []) if o.get("ok")]
        if not ok:
            return False, str(r.get("error") or [o.get("mesaj") for o in r.get("orders", [])])
        return True, (f"✅ Am intrat: {p['side']} {p['symbol']} la ~{pret:g}\n   SL {sl:g} ({de_unde})\n"
                      + "\n".join(f"   {o['lot']} lot -> TP {o['tp']:g}" for o in ok) + f"\n   risc max {getattr(self.ex, 'ultimul_risc', None) or self.risc:g}%")

    def intra_acum(self, idee, postat, max_min=30):
        """El intra ACUM (fara zona). Nu intru dintr-o analiza veche, citita la repornire."""
        if self.ex.dry or mt5 is None:
            return False, "simulare"
        if time.time() - postat > max_min * 60:
            return False, f"analiza e mai veche de {max_min} minute"
        if not self.permite_real and mt5.account_info().trade_mode != mt5.ACCOUNT_TRADE_MODE_DEMO:
            return False, "VIDEO_REAL=false pe cont real"
        p = dict(idee, broker=self.ex._broker_symbol(idee["symbol"]))
        t = self._tick(p["broker"])
        if not t:
            return False, f"nu am pret pentru {p['symbol']}"
        return self._intra(p, t.ask if p["side"] == "BUY" else t.bid)
