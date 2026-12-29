"""
Executia in MetaTrader 5 (RoboForex).
Transforma un semnal analizat in ordine reale (sau le arata doar, in DRY_RUN).

IMPORTANT:
  - DRY_RUN=True (implicit) => NU pune niciun ordin, doar scrie ce AR pune.
  - functioneaza doar pe Windows, cu MT5 pornit si logat (pachetul MetaTrader5).
  - riscul si marimea lotului le regleaza Lucian in .env.
"""

import os
import json
import math
import time
import logging
from datetime import datetime

log = logging.getLogger("executor")

try:
    import MetaTrader5 as mt5  # doar pe Windows cu MT5 instalat
except Exception:  # pe Mac/Linux la dezvoltare pachetul nu exista
    mt5 = None


class Executor:
    def __init__(self, cfg):
        self.cfg = cfg
        self.dry = cfg.get("DRY_RUN", True)
        self.suffix = cfg.get("SYMBOL_SUFFIX", "")  # ex ".r" la unele conturi RoboForex
        # risc intre MIN si MAX; AI alege unde in interval, dupa cat de riscant e semnalul
        self.risk_min = float(cfg.get("RISK_MIN", cfg.get("RISK_PERCENT", 3)))
        self.risk_max = float(cfg.get("RISK_MAX", self.risk_min))
        self.fixed_lot = cfg.get("FIXED_LOT")                  # daca e setat, ignora riscul
        self.max_lot = float(cfg.get("MAX_LOT", 1.0))
        self.connected = False

    # -- conectare --
    def connect(self):
        if self.dry:
            log.info("[DRY_RUN] nu ma conectez la MT5, doar simulez.")
            return True
        if mt5 is None:
            raise RuntimeError("Pachetul MetaTrader5 nu e instalat (ruleaza pe Windows).")
        if not mt5.initialize(
            login=int(self.cfg["MT5_LOGIN"]),
            password=self.cfg["MT5_PASSWORD"],
            server=self.cfg["MT5_SERVER"],
        ):
            raise RuntimeError(f"MT5 initialize a esuat: {mt5.last_error()}")
        self.connected = True
        acc = mt5.account_info()
        log.info("Conectat la MT5: cont %s, sold %.2f %s", acc.login, acc.balance, acc.currency)
        return True

    # nume alternative frecvente pentru indici/aur la brokeri
    _ALIAS = {
        "US30": ["US30Cash", "US30.cash", "DJI30", "DJ30", "USA30", "WS30", "DOW", "US30m"],
        "US100": ["NAS100", "NAS100Cash", "USTEC", "USTEC100", "NDX100", "US100Cash"],
        "NAS100": ["NAS100Cash", "USTEC", "US100", "NDX100"],
        "US500": ["US500Cash", "SPX500", "SP500", "US500m"],
        "UK100": ["UK100Cash", "FTSE100", "UK100m"],
        "GER40": ["GER40Cash", "DE40", "DAX40", "GER30", "DE30"],
        "XAUUSD": ["GOLD", "XAUUSDm", "XAUUSD.r"],
    }

    def _broker_symbol(self, symbol):
        base = symbol + self.suffix
        if self.dry or mt5 is None:
            return base
        if mt5.symbol_select(base, True):
            return base
        # incearca variante cunoscute
        for v in [symbol] + self._ALIAS.get(symbol, []):
            if mt5.symbol_select(v, True):
                log.info("Simbol %s gasit la broker ca %s", symbol, v)
                return v
        # cauta in toata lista brokerului dupa potrivire
        try:
            for s in mt5.symbols_get():
                if symbol.lower() in s.name.lower():
                    if mt5.symbol_select(s.name, True):
                        log.info("Simbol %s gasit la broker ca %s (cautare)", symbol, s.name)
                        return s.name
        except Exception:
            pass
        return base  # va esua la select in execute, dar e logat

    def _pip_size(self, bsymbol):
        """Marimea unui 'pip'. La 5/3 zecimale, 1 pip = 10 puncte; altfel 1 punct."""
        if self.dry or mt5 is None:
            return 0.0001
        info = mt5.symbol_info(bsymbol)
        if not info:
            return 0.0001
        return info.point * (10 if info.digits in (3, 5) else 1)

    # -- regulile lui Lucian (26 dec): Dani = 8% si intra mereu; strain = RISK_ALT, cel mult MAX_ALT deodata;
    #    STOP_SL pierderi pe SL la rand = gata pe ziua aia --
    def _registru(self):
        if not hasattr(self, "_reg"):
            self._reg_f = self.cfg.get("REGISTRU") or os.path.join(os.path.dirname(os.path.abspath(__file__)), "trades.json")
            try:
                self._reg = json.load(open(self._reg_f, encoding="utf-8"))
            except (OSError, ValueError):
                self._reg = {}
        return self._reg

    def info(self, tid):
        """Ce stim despre un semnal: sursa, intrarea lui si a noastra, SL, risc %."""
        x = self._registru().get(tid)
        return x if isinstance(x, dict) else {"sursa": x} if x else {}

    def _tine_minte(self, tid, sursa=None, **ce):
        reg = self._registru()
        reg[tid] = {**self.info(tid), **({"sursa": sursa} if sursa else {}), **ce}
        with open(self._reg_f + ".tmp", "w", encoding="utf-8") as f:
            json.dump(dict(list(reg.items())[-500:]), f)
        os.replace(self._reg_f + ".tmp", self._reg_f)

    @staticmethod
    def id_trade(x):
        """Semnalul din care vine pozitia / ordinul, din comentariul pus de noi ("cp <id> TP1"). None = pus de mana sau vechi."""
        c = (getattr(x, "comment", "") or "").split()
        return c[1] if len(c) >= 2 and c[0] == "cp" else None

    def e_strain(self, x):
        return self.info(self.id_trade(x)).get("sursa") == "alt"

    def straine(self):
        """Semnalele straine care au acum pozitii deschise sau ordine in asteptare."""
        return {self.id_trade(x) for x in self.deschise() + self.in_asteptare() if self.e_strain(x)}

    def _ora_server(self):
        """Ora brokerului; decalajul din ultimul tick, iar cu piata inchisa ramane cel stiut (sau 2 ore)."""
        t = mt5.symbol_info_tick(self._broker_symbol("EURUSD"))
        dec = round((t.time - time.time()) / 3600) if t else -1
        if 0 <= dec <= 4:
            self._decalaj = dec
        return time.time() + getattr(self, "_decalaj", 2) * 3600

    def oprit_azi(self):
        """True daca azi s-au luat STOP_SL stopuri la rand. Un semnal cu mai multe TP-uri = o singura pierdere;
        iesirea pe BE nu conteaza; un castig sterge numaratoarea."""
        limita = int(self.cfg.get("STOP_SL") or 2)
        if self.dry or mt5 is None or limita <= 0:
            return False
        zi = 86400
        azi = self._ora_server() // zi
        deals = mt5.history_deals_get(datetime.fromtimestamp(time.time() - 90 * zi), datetime.fromtimestamp(time.time() + 2 * zi)) or []
        intrare = {d.position_id: d for d in deals if d.entry == mt5.DEAL_ENTRY_IN}
        inca = {p.ticket for p in self.deschise()}
        info = mt5.account_info()
        grup = {}
        for d in deals:
            i = intrare.get(d.position_id)
            if i is None:
                continue
            g = grup.setdefault(self.id_trade(i) or (i.symbol, i.type, i.time // 60), {"net": 0, "sl": False, "t": 0, "deschis": False})
            g["net"] += d.profit + d.swap + d.commission + getattr(d, "fee", 0)
            g["deschis"] |= d.position_id in inca
            if d.entry == mt5.DEAL_ENTRY_OUT:
                g["t"] = max(g["t"], d.time)
                g["sl"] |= d.reason == mt5.DEAL_REASON_SL
        prag = 0.005 * (info.balance if info else 0)     # sub 0,5% din cont = iesire pe BE
        rand = 0
        for g in sorted((g for g in grup.values() if g["t"] // zi == azi and not g["deschis"]), key=lambda g: g["t"]):
            if g["sl"] and g["net"] < -prag:
                rand += 1
                if rand >= limita:
                    return True
            elif g["net"] > prag:
                rand = 0
        return False

    @staticmethod
    def sensul(p):
        return "BUY" if p.type == mt5.POSITION_TYPE_BUY else "SELL"

    def trece_la_dani(self, symbol=None, side=None):
        """Era semnal strain si acum a intrat si Dani: nu mai ocupa loc de strain, iar riscul se completeaza pana la al lui Dani.
        None = nu avem niciun trade strain pe perechea asta."""
        poz = [p for p in self.deschise(symbol) if self.e_strain(p) and side in (None, self.sensul(p))]
        ids = {self.id_trade(p) for p in poz}
        if len(ids) != 1:
            return None
        tid, p0 = ids.pop(), poz[0]
        self._tine_minte(tid, "dani")
        tinta = self._risc_mentor() or self._risk_pct({"tps": [p.tp for p in poz]})
        if self.e_prudent(symbol or p0.symbol):
            tinta = min(tinta, float(self.cfg.get("RISK_PRUDENT") or 5))
        lipsa = tinta - (
            self.info(tid).get("risc") or float(self.cfg.get("RISK_ALT") or 2))
        return self._completeaza(tid, poz, lipsa, symbol)

    def _completeaza(self, tid, poz, lipsa, symbol=None):
        """Mai adauga `lipsa` % risc la un semnal deschis, cu acelasi SL si TP, daca pretul e inca langa intrare."""
        p0 = poz[0]
        s = 1 if p0.type == mt5.POSITION_TYPE_BUY else -1
        tick = mt5.symbol_info_tick(p0.symbol)
        acum = (tick.ask if s == 1 else tick.bid) if tick else 0
        dist = s * (p0.price_open - p0.sl) if p0.sl else 0
        if lipsa <= 0 or dist <= 0 or not acum or not 0 < s * (acum - p0.sl) <= 1.25 * dist:
            return {"symbol": p0.symbol, "orders": [], "error": "pretul a plecat prea departe sau e deja pe BE, nu mai adaug"}
        vechi = self.info(tid).get("risc") or 0
        r = self.execute({"symbol": symbol or p0.symbol, "side": "BUY" if s == 1 else "SELL", "order_type": "MARKET", "entry": None,
                          "sl": p0.sl, "sl_pips": None, "tps": [p.tp for p in poz if p.tp], "risk": None, "sursa": "dani", "id": tid},
                         risk_pct=lipsa)
        if any(o.get("ok") for o in r.get("orders") or []):
            self._tine_minte(tid, risc=round(vechi + lipsa, 1))
        return dict(r, symbol=p0.symbol)

    def ca_dani(self, symbol, side, risc_lui, intrarea_lui):
        """El a aratat cat risca la trade-ul asta: aduc trade-ul nostru la acelasi procent.
        None = nu avem trade-ul; altfel text cu ce am facut."""
        t = mt5.POSITION_TYPE_BUY if side == "BUY" else mt5.POSITION_TYPE_SELL
        poz = [p for p in self.deschise(symbol) if p.type == t and self.info(self.id_trade(p)).get("sursa") == "dani"]
        if not poz:
            return None
        tid = max((self.id_trade(p) for p in poz), key=lambda x: int(x, 16))
        poz = [p for p in poz if self.id_trade(p) == tid]
        self._tine_minte(tid, intrarea_lui=intrarea_lui, risc_lui=risc_lui)
        # cu tot cu pozitiile adaugate pe acelasi trade
        ids = {self.id_trade(p) for p in self.deschise(symbol) if p.type == t and self.info(self.id_trade(p)).get("sursa") == "dani"}
        nostru = round(sum(self.info(i).get("risc") or 0 for i in ids), 1)
        if not self._ca_el_pornit() or not nostru:
            return f"El risca cam {risc_lui:g}%, noi {nostru or '?'}%."
        if abs(risc_lui - nostru) <= 0.15 * nostru:
            return f"Riscul e deja ca al lui: el cam {risc_lui:g}%, noi {nostru:g}%."
        if risc_lui > nostru and self.e_prudent(symbol):
            return f"El risca cam {risc_lui:g}%, noi {nostru:g}%. Nu maresc, pentru ca a zis ca e riscant."
        if risc_lui > nostru:
            r = self._completeaza(tid, poz, risc_lui - nostru, symbol)
            n = sum(o["lot"] for o in r.get("orders") or [] if o.get("ok"))
            return (f"El risca cam {risc_lui:g}%, noi aveam {nostru:g}%: am mai adaugat {n:g} loturi." if n else
                    f"El risca cam {risc_lui:g}%, noi {nostru:g}%. Nu am adaugat: {r.get('error') or 'ordin respins'}.")
        if any((p.price_open - p.sl) * (1 if side == "BUY" else -1) <= 0 for p in poz if p.sl):
            return f"El risca cam {risc_lui:g}%, noi {nostru:g}%, dar suntem deja pe BE, deci nu inchid nimic."
        poz = [p for p in self.deschise(symbol) if p.type == t and self.id_trade(p) in ids]
        rez = self.inchide(poz, round((1 - risc_lui / nostru) * 100, 1))
        n = sum(v for _, v, e in rez if e is None)
        if not n:
            return f"El risca doar {risc_lui:g}%, noi {nostru:g}%. Nu am putut micsora: {rez[0][2]}."
        ramas = 1 - n / sum(p.volume for p in poz)
        for i in ids:
            self._tine_minte(i, risc=round((self.info(i).get("risc") or 0) * ramas, 1))
        return f"El risca doar {risc_lui:g}%, noi aveam {nostru:g}%: am inchis {n:g} loturi."

    def be_straine(self):
        """La straine, BE repede: cand pretul a mers jumatate din distanta pana la SL (BE_ALT)."""
        gata = []
        for p in self.deschise():
            adaugata = bool(self.info(self.id_trade(p)).get("adaugare"))
            if not p.sl or not (adaugata or self.e_strain(p)):
                continue
            prag = float(self.cfg.get("BE_ADD") or 0.4) if adaugata else float(self.cfg.get("BE_ALT") or 0.5)
            s = 1 if p.type == mt5.POSITION_TYPE_BUY else -1
            tick = mt5.symbol_info_tick(p.symbol)
            acum = (tick.bid if s == 1 else tick.ask) if tick else 0
            dist = s * (p.price_open - p.sl)
            if acum and dist > 0 and s * (acum - p.price_open) >= prag * dist:
                gata.append(p)
        return self.pune_be(gata)

    def muta(self, pozitii, sl=None, tp=None):
        """SL / TP nou, cerut de el. La TP cu mai multe pozitii se muta doar ultimul target. Nu largesc niciodata SL-ul."""
        if tp is not None and pozitii:
            s = 1 if pozitii[0].type == mt5.POSITION_TYPE_BUY else -1
            ultim = max(s * p.tp for p in pozitii)
            pozitii = [p for p in pozitii if s * p.tp == ultim]
        out = []
        for p in pozitii:
            s = 1 if p.type == mt5.POSITION_TYPE_BUY else -1
            tick = mt5.symbol_info_tick(p.symbol)
            acum = (tick.bid if s == 1 else tick.ask) if tick else 0
            nou = sl if sl is not None else tp
            err = None
            if not acum or abs(nou / acum - 1) > 0.1:
                err = f"{nou:g} nu pare pret de {p.symbol.upper()}"
            elif sl is not None and s * (acum - sl) <= 0 or tp is not None and s * (tp - acum) <= 0:
                err = f"pretul acum e {acum:g}, nivelul e pe partea gresita"
            elif sl is not None and p.sl and s * (sl - p.sl) < 0:
                err = "ar mari riscul peste cel hotarat de tine"
            if err is None:
                r = mt5.order_send({"action": mt5.TRADE_ACTION_SLTP, "position": p.ticket, "symbol": p.symbol, "magic": p.magic,
                                    "sl": sl if sl is not None else p.sl, "tp": tp if tp is not None else p.tp})
                if r is None or r.retcode != mt5.TRADE_RETCODE_DONE:
                    err = f"brokerul a refuzat: {getattr(r, 'comment', r)}"
            out.append((p, err))
        return out

    prudent = None          # functie: simbol -> a avertizat Dani ca e riscant?

    def e_prudent(self, symbol):
        return bool(self.prudent and symbol and self.prudent(str(symbol).upper()))

    risc_urma = None        # functie: () -> (procent, simbol, fel) sau None
    risc_motiv = None
    risc_mentor = None      # functie: sold -> (procent sau None, cate trade-uri)
    ultimul_risc = None

    def sanatate(self):
        """Ce il impiedica acum sa puna ordine. Lista goala = totul e bine."""
        if self.dry or mt5 is None:
            return []
        t, a = mt5.terminal_info(), mt5.account_info()
        if t is None or a is None:
            try:
                self.connect()      # MT5 inchis sau delogat: incerc sa-l pornesc la loc
            except Exception as e:
                log.warning("MT5: %s", e)
            t, a = mt5.terminal_info(), mt5.account_info()
            if t is None or a is None:
                return ["MT5 e inchis sau delogat"]
        p = []
        if not t.connected:
            p.append("MT5 nu are legatura cu brokerul")
        if not t.trade_allowed:
            p.append("butonul Algo Trading din MT5 e oprit")
        if not a.trade_allowed or not a.trade_expert:
            p.append("brokerul nu lasa contul sa tranzactioneze")
        if a.balance <= 0 or a.margin_free < 0.1 * a.balance:
            p.append(f"aproape nu mai sunt bani liberi in cont (liber {a.margin_free:.2f} din {a.balance:.2f})")
        return p

    def cont(self):
        return mt5.account_info() if mt5 is not None and not self.dry else None

    def sold(self):
        info = mt5.account_info() if mt5 is not None else None
        return info.balance if info else None

    def _risc_mentor(self):
        """RISC_CA_EL: nu = doar observ (implicit); live = il copiez pe contul real; da = si pe demo."""
        self.risc_motiv = None
        info = mt5.account_info() if mt5 is not None and not self.dry else None
        if (info and self.risc_urma and str(self.cfg.get("RISC_DEMO") or "urma").lower() == "urma"
                and info.trade_mode != mt5.ACCOUNT_TRADE_MODE_REAL):
            u = self.risc_urma()        # pe demo: cu un trade in urma lui
            if u:
                self.risc_motiv = f"cat a riscat Dani la {u[1]}, {u[2]}"
                return u[0]
            return None
        return self.risc_mentor(info.balance)[0] if self._ca_el_pornit() else None

    def _ca_el_pornit(self):
        mod = str(self.cfg.get("RISC_CA_EL") or "nu").lower()
        if self.risc_mentor is None or self.dry or mt5 is None or mod == "nu":
            return False
        info = mt5.account_info()
        return bool(info) and (mod == "da" or info.trade_mode == mt5.ACCOUNT_TRADE_MODE_REAL)

    def risc_dani(self):
        """Cat riscam acum la un trade de-al lui Dani (daca n-a avertizat ca e riscant)."""
        return self._risc_mentor() or self.risk_max

    def _risk_pct(self, sig):
        """1 TP = min (3%), 2-3 TP = mijloc (4%), 4+ TP = max (5%), impartit egal pe TP-uri:
        la 5 TP-uri fiecare inchide cate 1%. Semnal riscant = mereu min."""
        n = len(sig.get("tps") or [])
        if (sig.get("risk") or "").lower() == "high" or n <= 1:
            return self.risk_min
        return self.risk_max if n >= 4 else round((self.risk_min + self.risk_max) / 2, 2)

    # -- marimea lotului din risc --
    def _pierdere_pe_lot(self, bsymbol, side, entry, sl):
        """Cati bani (in moneda contului) pierde 1 lot daca ia SL."""
        t = mt5.ORDER_TYPE_BUY if side == "BUY" else mt5.ORDER_TYPE_SELL
        p = mt5.order_calc_profit(t, bsymbol, 1.0, float(entry), float(sl))
        if p is not None and p < 0:
            return -p
        info = mt5.symbol_info(bsymbol)
        if not info:
            return 0.0
        return abs(entry - sl) / (info.trade_tick_size or info.point) * info.trade_tick_value

    def _taie_la_levier(self, bsymbol, side, pret, loturi):
        """Cu SL foarte aproape, procentul singur ar da loturi uriase: nu trec de expunerea lui (cam 350 x contul) si de marja libera."""
        info, acc = mt5.symbol_info(bsymbol), mt5.account_info()
        marja = mt5.order_calc_margin(mt5.ORDER_TYPE_BUY if side == "BUY" else mt5.ORDER_TYPE_SELL, bsymbol, 1.0, float(pret))
        if not loturi or not marja or not info or not acc:
            return []
        levier, deja = getattr(acc, "leverage", 0) or 500, getattr(acc, "margin", 0) or 0
        maxim = min((float(self.cfg.get("ADD_LEVIER") or 350) * acc.balance / levier - deja) / marja, 0.9 * acc.margin_free / marja)
        total = sum(loturi)
        if total <= maxim:
            return loturi
        pas = info.volume_step or 0.01
        taiate = [round(math.floor(l * max(0, maxim) / total / pas + 1e-9) * pas, 2) for l in loturi]
        return [l for l in taiate if l >= info.volume_min]

    def e_real(self):
        a = self.cont()
        return bool(a) and a.trade_mode == mt5.ACCOUNT_TRADE_MODE_REAL

    def _loturi(self, bsymbol, side, entry, sl, risk_pct, n):
        """Lista de loturi (cate unul pe TP, primele TP-uri intai). Suma lor NU depaseste
        riscul cerut. Lista goala = nici lotul minim nu incape in risc, deci nu intram."""
        if self.dry or mt5 is None:
            return [0.01] * n
        info, acc = mt5.symbol_info(bsymbol), mt5.account_info()
        pe_lot = self._pierdere_pe_lot(bsymbol, side, entry, sl) if info else 0
        if not info or not acc or pe_lot <= 0:
            return []
        pas = info.volume_step or 0.01
        if self.fixed_lot:
            total = float(self.fixed_lot)
        else:
            total = acc.balance * risk_pct / 100.0 / pe_lot
        total = min(total, self.max_lot)
        unitati = math.floor(total / pas + 1e-9)
        minim = max(1, math.ceil(info.volume_min / pas - 1e-9))
        k = min(n, unitati // minim)
        if k <= 0:
            return []
        baza, rest = divmod(unitati, k)
        maxim = math.floor(info.volume_max / pas + 1e-9)
        return [round(min(baza + (1 if i < rest else 0), maxim) * pas, 4) for i in range(k)]

    # -- SL dupa structura, cand mentorul nu il da --
    def sl_din_swing(self, bsymbol, side, tf=None, indiciu=None):
        """SL putin dincolo de ultimul low (BUY) / high (SELL), cu tot cu fitil.
        indiciu = swing-ul vazut de AI pe graficul lui; il potrivesc pe lumanarea reala din MT5.
        Intoarce (sl, explicatie) sau (None, motiv)."""
        nume = {"M15": "M15", "H1": "H1", "1H": "H1", "H2": "H2", "H4": "H4", "4H": "H4", "D1": "D1"}.get(str(tf).upper(), "H1")
        bare = mt5.copy_rates_from_pos(bsymbol, getattr(mt5, "TIMEFRAME_" + nume), 0, 150)
        tick = mt5.symbol_info_tick(bsymbol)
        if bare is None or len(bare) < 20 or not tick:
            return None, "nu am lumanari din MT5"
        s = 1 if side == "BUY" else -1             # la SELL oglindesc preturile
        ext = [s * float(b["low"] if s == 1 else b["high"]) for b in bare]
        pret = s * float(tick.bid if s == 1 else tick.ask)

        def pivoti(k):   # minime locale nesparte de atunci, sub pret; cel mai nou primul
            return [ext[i] for i in range(len(ext) - 1 - k, k - 1, -1)
                    if ext[i] == min(ext[i - k:i + k + 1]) and ext[i] <= min(ext[i:]) and ext[i] < pret]
        ales = None
        if indiciu is not None:
            aproape = [x for x in pivoti(2) if abs(x - s * indiciu) <= 0.003 * abs(indiciu)]
            ales = min(aproape, key=lambda x: abs(x - s * indiciu)) if aproape else None
        cum = "vazut pe graficul lui"
        if ales is None:
            piv = pivoti(3)
            if not piv:
                return None, f"nu gasesc un {'low' if s == 1 else 'high'} valabil pe {nume}"
            ales, cum = piv[0], "ultimul din MT5"
        info = mt5.symbol_info(bsymbol)
        spread = float(tick.ask - tick.bid)
        # masurat pe trade-urile lui reale: ~4 pips dincolo de swing, 2-4$ la aur
        marja = 3.0 if "XAU" in bsymbol or "GOLD" in bsymbol else 0.0004 * abs(ales)
        sl = s * ales - s * max(marja, 2 * spread)
        return round(sl, info.digits), f"{'low' if s == 1 else 'high'} {s * ales:g} pe {nume}, {cum}"

    # -- executie --
    la_semnal = None     # functie(semnal, prins, motiv): jurnalul semnalelor

    def execute(self, sig, risk_pct=None):
        r = self._execute(sig, risk_pct)
        if self.la_semnal and not sig.get("id") and not self.dry:
            bune = [o for o in r.get("orders") or [] if o.get("ok")]
            self.la_semnal(sig, bool(bune), r.get("error") or (None if bune else "ordin respins de broker"),
                           r.get("id") if bune else None, r.get("pret") or self._pret(sig))
        return r

    def _pret(self, sig):
        t = mt5.symbol_info_tick(self._broker_symbol(sig["symbol"])) if mt5 is not None else None
        return (t.ask if sig["side"] == "BUY" else t.bid) if t else None

    def piata(self, symbol):
        """Cum arata piata acum pe o pereche, in cateva cuvinte: trend zilnic fata de EMA 50 si unde e pretul in ultimele 5 zile."""
        if self.dry or mt5 is None:
            return None
        bs = self._broker_symbol(symbol)
        z = None
        for _ in range(4):
            z = mt5.copy_rates_from_pos(bs, mt5.TIMEFRAME_D1, 0, 160)
            if z is not None and len(z) >= 60:
                break
            time.sleep(0.5)
        if z is None or len(z) < 60:
            return None
        c, e, E = [float(b["close"]) for b in z], None, []
        for x in c:
            e = x if e is None else e + (x - e) * 2 / 51
            E.append(e)
        lo, hi = min(float(b["low"]) for b in z[-5:]), max(float(b["high"]) for b in z[-5:])
        return (f"pret {c[-1]:g}, {'peste' if c[-1] > E[-1] else 'sub'} EMA50 zilnica, care {'urca' if E[-1] > E[-6] else 'coboara'}; "
                f"la {100 * (c[-1] - lo) / (hi - lo or 1):.0f}% din miscarea ultimelor 5 zile ({lo:g}-{hi:g})")

    def pret_la(self, symbol, t):
        """Pretul din minutul in care a scris el (t = ora mesajului). None = nu pot afla."""
        self._ora_server()
        dec = getattr(self, "_decalaj", 2) * 3600
        bare = mt5.copy_rates_from_pos(self._broker_symbol(symbol), mt5.TIMEFRAME_M1, 0, int((time.time() - t) / 60) + 4)
        if bare is None:
            return None
        inainte = [b for b in bare if b["time"] <= t + dec]
        return float(inainte[-1]["close"]) if len(inainte) else None

    def din_grafic(self, x):
        """Un trade al lui pe care nu l-am prins: (rezultat in R, cand) din barele de 5 minute, ca la noi:
        riscul impartit egal pe TP-uri, BE dupa TP1. None = inca deschis sau nu am date."""
        if self.dry or mt5 is None or not x["tps"]:
            return None
        self._ora_server()
        dec = getattr(self, "_decalaj", 2) * 3600
        bare = mt5.copy_rates_from_pos(self._broker_symbol(x["symbol"]), mt5.TIMEFRAME_M5, 0,
                                       min(int((time.time() - x["t"]) / 300) + 3, 20000))
        if bare is None:
            return None
        s = 1 if x["side"] == "BUY" else -1
        dist, sl = abs(x["entry"] - x["sl"]), x["sl"]
        tps, n, r = sorted(x["tps"], key=lambda t: s * t), len(x["tps"]), 0.0
        for b in bare:
            if b["time"] < x["t"] + dec:
                continue
            rau, bun = (b["low"], b["high"]) if s == 1 else (b["high"], b["low"])
            if s * (rau - sl) <= 0:
                return round(r + len(tps) / n * s * (sl - x["entry"]) / dist, 2), b["time"] - dec
            while tps and s * (bun - tps[0]) >= 0:
                r += s * (tps.pop(0) - x["entry"]) / dist / n
                sl = x["entry"]
            if not tps:
                return round(r, 2), b["time"] - dec
        return None

    def _execute(self, sig, risk_pct=None):
        """sig = rezultatul din parser.parse_signal. Pune cate un ordin pe fiecare TP.
        risk_pct: risc fix pentru intrarea asta (planurile din video); None = min..max."""
        bsymbol = self._broker_symbol(sig["symbol"])
        tps = sig["tps"]
        sl = sig["sl"]
        strain = sig.get("sursa") == "alt"
        if self.oprit_azi():
            return {"error": f"{self.cfg.get('STOP_SL') or 2} SL la rand azi, nu mai intru pana maine"}
        maxim = int(self.cfg.get("MAX_ALT") or 3)
        if strain and len(self.straine()) >= maxim:
            return {"error": f"sunt deja {maxim} trade-uri straine deschise (cele ale lui Dani intra in continuare)"}
        side = sig["side"]
        otype = sig["order_type"]

        if not tps:
            return {"error": "pretul a trecut deja de targeturi"}

        # ne asiguram ca simbolul exista si e pornit la broker
        if not self.dry and mt5 is not None:
            if not mt5.symbol_select(bsymbol, True):
                log.error("Simbolul %s nu exista la broker - semnal SARIT.", bsymbol)
                return {"error": f"symbol {bsymbol} inexistent"}

        # El e deja in trade? Daca pretul e langa intrarea lui (sau chiar mai bun), intru la piata;
        # un ordin limit la cativa pips distanta rateaza trade-ul. Raman pe limit doar daca el asteapta.
        if otype != "MARKET" and sig["entry"] is not None and sl is not None and not self.dry and mt5 is not None:
            tick = mt5.symbol_info_tick(bsymbol)
            if tick and tick.bid:
                s = 1 if side == "BUY" else -1
                acum = tick.ask if side == "BUY" else tick.bid
                peste = s * (acum - sig["entry"])          # >0: pretul a plecat deja in directia lui
                dist = abs(sig["entry"] - sl)
                mai_bun = otype == "LIMIT" and peste <= 0 and s * (acum - sl) > 0
                langa = abs(peste) <= 0.25 * dist and not sig.get("asteapta")
                if mai_bun or langa:
                    log.info("Pretul %s e langa intrarea lui %s: intru la piata.", acum, sig["entry"])
                    otype = "MARKET"

        # pretul de referinta: entry (sau mijlocul zonei)
        # La MARKET conteaza pretul de ACUM, nu cel din mesaj (poate a trecut timp).
        ref = sig["entry"]
        if (ref is None or otype == "MARKET") and not self.dry and mt5 is not None:
            tick = mt5.symbol_info_tick(bsymbol)
            if not tick or not tick.bid:
                log.error("Nu am pret pentru %s - semnal SARIT.", bsymbol)
                return {"error": "fara pret"}
            ref = tick.ask if side == "BUY" else tick.bid

        # SL dat in pipi -> il transformam in pret, din ref
        if sl is None and sig.get("sl_pips") is not None and ref is not None:
            pip = self._pip_size(bsymbol)
            dist = sig["sl_pips"] * pip
            sl = ref - dist if side == "BUY" else ref + dist
            sl = round(sl, 5)
            log.info("SL calculat din %s pipi -> pret %s", sig["sl_pips"], sl)

        # ultima plasa de siguranta: SL/TP pe partea corecta fata de ref
        if ref is not None and sl is not None:
            bad = ((side == "BUY" and (sl >= ref or any(t <= ref for t in tps))) or
                   (side == "SELL" and (sl <= ref or any(t >= ref for t in tps))))
            if bad:
                log.error("REFUZ: SL/TP pe partea gresita fata de pret (%s). Semnal SARIT.", ref)
                return {"error": "SL/TP pe dos"}

        rp = risk_pct if risk_pct is not None else self._risk_pct(sig)
        ca_el = self._risc_mentor()
        if strain or sig.get("id"):
            self.risc_motiv = None
        if strain:
            rp = float(self.cfg.get("RISK_ALT") or 2)
        elif ca_el and not sig.get("id"):      # la completari riscul e deja socotit
            rp = ca_el
        if sig.get("adaugare"):
            # "exact ca el" (29 dec, Lucian, doar pe demo): 3 loturi pe 518 $, adica aproape tot contul pana la SL
            rp, self.risc_motiv = float(self.cfg.get("RISK_ADD") or 95), "adaugare ca Dani, aproape tot contul"
        if not strain and self.e_prudent(sig["symbol"]):
            mic = float(self.cfg.get("RISK_PRUDENT") or 5)
            if rp > mic:
                rp, self.risc_motiv = mic, "Dani a zis ca e riscant"
        self.ultimul_risc = rp
        log.info("Risc ales: %.1f%% (semnal evaluat ca risc=%s)", rp, sig.get("risk") or "necunoscut")
        loturi = self._loturi(bsymbol, side, ref, sl, rp, len(tps))
        if sig.get("adaugare"):
            loturi = self._taie_la_levier(bsymbol, side, ref, loturi)
        if not loturi:
            log.error("REFUZ: nici lotul minim pe %s nu incape in %.1f%% risc.", bsymbol, rp)
            return {"error": f"lotul minim pe {bsymbol} ar risca mai mult de {rp:g}%"}
        if len(loturi) < len(tps):
            log.warning("Contul e mic: pun %d din %d TP-uri ca sa nu depasesc riscul.", len(loturi), len(tps))
        tps = sorted(tps, reverse=(side == "SELL"))   # cel mai apropiat TP intai

        plan = [{"symbol": bsymbol, "side": side, "type": otype, "lot": lot,
                 "entry": ref, "sl": sl, "tp": tp, "idx": i}
                for i, (lot, tp) in enumerate(zip(loturi, tps), 1)]

        if self.dry:
            log.info("[DRY_RUN] AS PUNE %d ordine pe %s %s (%s), SL %s:",
                     len(plan), side, bsymbol, otype, sl)
            for p in plan:
                log.info("   -> #%d  %s %s  lot %.2f  entry %s  SL %s  TP %s",
                         p["idx"], p["side"], p["symbol"], p["lot"], p["entry"], p["sl"], p["tp"])
            return {"dry_run": True, "orders": plan}

        tid = sig.get("id")
        if not tid:
            self._nr = max(int(time.time()), getattr(self, "_nr", 0) + 1)     # unic si la doua semnale in aceeasi secunda
            tid = f"{self._nr:x}"
            self._tine_minte(tid, "alt" if strain else "dani", symbol=sig["symbol"], side=side, risc=rp, sl=sl,
                             intrarea_noastra=ref, intrarea_lui=sig.get("entry"), parinte=sig.get("parinte"), adaugare=bool(sig.get("adaugare")),
                             din_plan=sig.get("risk") == "video")
        results = []
        for p in plan:
            results.append(self._send_one(dict(p, id=tid)))
        return {"dry_run": False, "orders": results, "id": tid, "pret": ref}

    def confirmat_de_el(self, symbol=None):
        """El scrie "am deschis si eu": ordinul nostru in asteptare devine intrare la piata.
        None = nu avem niciun ordin de transformat."""
        if self.dry or mt5 is None:
            return None
        magic = int(self.cfg.get("MAGIC", 777001))
        ord_ = [o for o in (mt5.orders_get() or []) if o.magic == magic]
        if symbol:
            bs = self._broker_symbol(symbol)
            ord_ = [o for o in ord_ if o.symbol.lower() == bs.lower()]
        if not ord_ or len({o.symbol for o in ord_}) != 1:
            return None
        if self.oprit_azi():
            return {"error": "2 SL la rand azi, nu mai intru pana maine", "symbol": ord_[0].symbol}
        o0 = ord_[0]
        buy = o0.type in (mt5.ORDER_TYPE_BUY_LIMIT, mt5.ORDER_TYPE_BUY_STOP)
        for o in ord_:
            r = mt5.order_send({"action": mt5.TRADE_ACTION_REMOVE, "order": o.ticket})
            if r is None or r.retcode != mt5.TRADE_RETCODE_DONE:
                return {"error": "nu am putut sterge ordinul in asteptare", "symbol": o0.symbol}
        r = self.execute({"symbol": symbol or o0.symbol, "side": "BUY" if buy else "SELL", "order_type": "MARKET",
                          "entry": None, "sl": o0.sl, "sl_pips": None, "tps": [o.tp for o in ord_], "risk": None, "sursa": "dani"})
        r["symbol"] = o0.symbol
        return r

    def inchise(self, de_la):
        """Toate trade-urile inchise pe cont de la `de_la` (secunde), cu % din soldul de dinainte."""
        if mt5 is None:
            return []
        zi = 86400
        deals = mt5.history_deals_get(datetime.fromtimestamp(de_la - 90 * zi), datetime.fromtimestamp(time.time() + 2 * zi))
        info = mt5.account_info()
        if not deals or info is None:
            return []
        net = lambda d: d.profit + d.swap + d.commission + getattr(d, "fee", 0)
        deals = sorted(deals, key=lambda d: d.time_msc)
        sold, inainte = info.balance, {}
        for d in reversed(deals):          # soldul de dinaintea fiecarei miscari, mergand inapoi
            sold -= net(d)
            inainte[d.ticket] = sold
        deschise = {p.ticket for p in (mt5.positions_get() or [])}
        poz = {}
        for d in deals:
            if d.position_id and d.type in (mt5.DEAL_TYPE_BUY, mt5.DEAL_TYPE_SELL):
                poz.setdefault(d.position_id, []).append(d)
        out = []
        for pid, ds in poz.items():
            intrari = [d for d in ds if d.entry == mt5.DEAL_ENTRY_IN]
            # ora serverului e inaintea UTC cu 2-3 h, deci las o marja
            if pid in deschise or not intrari or len(ds) == len(intrari) or ds[-1].time < de_la:
                continue
            profit, baza = sum(net(d) for d in ds), inainte[intrari[0].ticket]
            out.append({"id": pid, "tid": self.id_trade(intrari[0]), "t": ds[-1].time, "symbol": ds[0].symbol.upper(), "lots": round(sum(d.volume for d in intrari), 2),
                        "side": "BUY" if intrari[0].type == mt5.DEAL_TYPE_BUY else "SELL", "profit": round(profit, 2),
                        "pct": round(profit / baza * 100, 2) if baza > 0 else None})
        return out

    # -- BE: SL-ul mutat pe pretul de intrare --
    def acelasi_trade(self, sig):
        """El reposteaza graficul unui trade pe care il avem deja (si pus de mana). Un forward confirmat de Dani NU intra aici."""
        if self.dry or mt5 is None or sig.get("sl") is None:
            return None
        buy = sig["side"] == "BUY"
        for x in self.deschise(sig["symbol"]) + [o for o in self.in_asteptare()
                                                 if o.symbol.lower() == self._broker_symbol(sig["symbol"]).lower()]:
            e_buy = x.type in (mt5.POSITION_TYPE_BUY, mt5.ORDER_TYPE_BUY_LIMIT, mt5.ORDER_TYPE_BUY_STOP)
            if e_buy != buy or (sig.get("sursa") == "dani" and self.e_strain(x)):
                continue
            i = self.info(self.id_trade(x))
            if i.get("din_plan") and x in self.deschise():
                return "e deschis, am intrat din analiza lui"      # planul si semnalul scris de dupa = acelasi trade
            intrare, sl = i.get("intrarea_lui") or x.price_open, i.get("sl") or x.sl
            if sig.get("entry") is not None:
                if abs(sig["entry"] - intrare) <= 0.25 * abs(sig["entry"] - sig["sl"]):
                    return "e deschis" if x in self.deschise() else "asteapta deja"
            elif sl and abs(sl - sig["sl"]) <= 0.1 * abs(x.price_open - sig["sl"]):
                return "e deschis"
        return None

    def pune_be(self, pozitii):
        """Intoarce [(pozitie, None daca a mers | motivul)]. Cele deja pe BE (sau mai bine) sunt sarite."""
        out = []
        for p in pozitii:
            s = 1 if p.type == mt5.POSITION_TYPE_BUY else -1
            if p.sl and s * (p.sl - p.price_open) >= 0:
                continue
            info, tick = mt5.symbol_info(p.symbol), mt5.symbol_info_tick(p.symbol)
            acum = (tick.bid if s == 1 else tick.ask) if tick else 0
            minim = (getattr(info, "trade_stops_level", 0) or 0) * info.point if info else 0
            if not acum or s * (acum - p.price_open) <= minim:
                out.append((p, "pretul e prea aproape de intrare sau pe minus"))
                continue
            r = mt5.order_send({"action": mt5.TRADE_ACTION_SLTP, "position": p.ticket, "symbol": p.symbol,
                                "sl": p.price_open, "tp": p.tp, "magic": p.magic})
            ok = r is not None and r.retcode == mt5.TRADE_RETCODE_DONE
            out.append((p, None if ok else f"brokerul a refuzat: {getattr(r, 'comment', r)}"))
        return out

    def inchide(self, pozitii, procent=100):
        """Inchide toata pozitia sau o parte. Intoarce [(pozitie, loturi inchise, None | motiv)]."""
        out = []
        for p in pozitii:
            info, tick = mt5.symbol_info(p.symbol), mt5.symbol_info_tick(p.symbol)
            if not info or not tick:
                out.append((p, 0, "nu am pretul de la broker"))
                continue
            pas = info.volume_step or 0.01
            vol = p.volume if procent >= 100 else round(math.floor(p.volume * procent / 100 / pas + 1e-9) * pas, 8)
            if vol < info.volume_min or (vol < p.volume and p.volume - vol < info.volume_min - 1e-9):
                out.append((p, 0, f"{p.volume:g} loturi e prea putin ca sa inchid doar {procent:g}%"))
                continue
            buy = p.type == mt5.POSITION_TYPE_BUY
            req = {"action": mt5.TRADE_ACTION_DEAL, "position": p.ticket, "symbol": p.symbol, "volume": float(vol),
                   "type": mt5.ORDER_TYPE_SELL if buy else mt5.ORDER_TYPE_BUY, "price": tick.bid if buy else tick.ask,
                   "deviation": 30, "magic": p.magic, "comment": "copier inchis", "type_time": mt5.ORDER_TIME_GTC}
            r = None
            for fill in (mt5.ORDER_FILLING_IOC, mt5.ORDER_FILLING_FOK, mt5.ORDER_FILLING_RETURN):
                r = mt5.order_send(dict(req, type_filling=fill))
                if r is None or r.retcode != mt5.TRADE_RETCODE_INVALID_FILL:
                    break
            ok = r is not None and r.retcode == mt5.TRADE_RETCODE_DONE
            out.append((p, vol if ok else 0, None if ok else f"brokerul a refuzat: {getattr(r, 'comment', r)}"))
        return out

    def anuleaza_asteptari(self, symbol=None, doar_straine=False):
        """Sterge ordinele botului care inca asteapta pe perechea asta. Intoarce (sterse, esuate)."""
        if self.dry or mt5 is None:
            return 0, 0
        bs, n, rau = (self._broker_symbol(symbol) or symbol) if symbol else None, 0, 0
        for o in self.in_asteptare():
            if (bs is None or o.symbol.lower() == bs.lower()) and (not doar_straine or self.e_strain(o)):
                r = mt5.order_send({"action": mt5.TRADE_ACTION_REMOVE, "order": o.ticket})
                if r is not None and r.retcode == mt5.TRADE_RETCODE_DONE:
                    n += 1
                else:
                    rau += 1
        return n, rau

    def curata_limite(self, ore=24):
        """Limita de adaugare are rost doar cat traieste trade-ul: o sterg daca pozitia de baza s-a inchis sau au trecut 24 de ore."""
        out = []
        for o in self.in_asteptare():
            i = self.info(self.id_trade(o))
            if not i.get("adaugare"):
                continue
            buy = o.type in (mt5.ORDER_TYPE_BUY_LIMIT, mt5.ORDER_TYPE_BUY_STOP)
            baza = [p for p in self.deschise() if p.symbol.lower() == o.symbol.lower() and (self.sensul(p) == "BUY") == buy and not self.e_strain(p)]
            veche = time.time() - int(self.id_trade(o), 16) > ore * 3600
            if baza and not veche:
                continue
            r = mt5.order_send({"action": mt5.TRADE_ACTION_REMOVE, "order": o.ticket})
            if r is not None and r.retcode == mt5.TRADE_RETCODE_DONE:
                out.append(f"🧹 {o.symbol.upper()}: am sters limita de adaugare, " + ("au trecut 24 de ore." if baza else "trade-ul s-a inchis."))
        return out

    def in_asteptare(self):
        if self.dry or mt5 is None:
            return []
        return [o for o in (mt5.orders_get() or []) if o.magic == int(self.cfg.get("MAGIC", 777001))]

    def deschise(self, symbol=None):
        """Toate pozitiile, si cele puse de mana."""
        if self.dry or mt5 is None:
            return []
        bs = self._broker_symbol(symbol) if symbol else None
        return [p for p in (mt5.positions_get() or []) if bs is None or p.symbol.lower() == bs.lower()]

    def be_dupa_tp1(self):
        """Cand primul TP al unui semnal s-a inchis pe profit, restul pozitiilor lui trec pe BE."""
        poz = self.deschise()
        if not poz:
            return []
        zi = 86400
        deals = mt5.history_deals_get(datetime.fromtimestamp(time.time() - 14 * zi), datetime.fromtimestamp(time.time() + 2 * zi)) or []
        intrari = {d.position_id: d for d in deals if d.entry == mt5.DEAL_ENTRY_IN}
        castigate = [intrari[d.position_id] for d in deals
                     if d.entry == mt5.DEAL_ENTRY_OUT and d.reason == mt5.DEAL_REASON_TP and d.position_id in intrari]
        buy = {True: mt5.DEAL_TYPE_BUY, False: mt5.DEAL_TYPE_SELL}
        # acelasi semnal = aceeasi pereche si directie, intrate in acelasi minut
        frati = [p for p in poz if any(d.symbol == p.symbol and d.type == buy[p.type == mt5.POSITION_TYPE_BUY]
                                       and (self.id_trade(d) == self.id_trade(p) if self.id_trade(p) and self.id_trade(d)
                                            else abs(d.time - p.time) <= 60) for d in castigate)]
        return self.pune_be(frati)

    def _send_one(self, p):
        if mt5 is None:
            raise RuntimeError("MT5 indisponibil")
        is_market = p["type"] == "MARKET"
        tick = mt5.symbol_info_tick(p["symbol"])
        if p["side"] == "BUY":
            price = tick.ask if is_market else p["entry"]
            otype = (mt5.ORDER_TYPE_BUY if is_market else
                     (mt5.ORDER_TYPE_BUY_LIMIT if p["type"] == "LIMIT" else mt5.ORDER_TYPE_BUY_STOP))
        else:
            price = tick.bid if is_market else p["entry"]
            otype = (mt5.ORDER_TYPE_SELL if is_market else
                     (mt5.ORDER_TYPE_SELL_LIMIT if p["type"] == "LIMIT" else mt5.ORDER_TYPE_SELL_STOP))
        action = mt5.TRADE_ACTION_DEAL if is_market else mt5.TRADE_ACTION_PENDING
        req = {
            "action": action, "symbol": p["symbol"], "volume": float(p["lot"]),
            "type": otype, "price": float(price), "sl": float(p["sl"]),
            "tp": float(p["tp"]), "deviation": 20,
            "magic": int(self.cfg.get("MAGIC", 777001)),
            "comment": f"cp {p.get('id', '0')} TP{p['idx']}",
            "type_time": mt5.ORDER_TIME_GTC,
        }
        moduri = ([mt5.ORDER_FILLING_IOC, mt5.ORDER_FILLING_FOK, mt5.ORDER_FILLING_RETURN] if is_market
                  else [mt5.ORDER_FILLING_RETURN, mt5.ORDER_FILLING_IOC, mt5.ORDER_FILLING_FOK])
        r = None
        for fill in moduri:
            r = mt5.order_send(dict(req, type_filling=fill))
            if r is None or r.retcode != mt5.TRADE_RETCODE_INVALID_FILL:
                break
        ok = r is not None and r.retcode in (mt5.TRADE_RETCODE_DONE, mt5.TRADE_RETCODE_PLACED)
        log.info("ordin #%d %s: %s", p["idx"], "OK" if ok else "ESEC",
                 getattr(r, "comment", r))
        return {"idx": p["idx"], "ok": bool(ok), "retcode": getattr(r, "retcode", None),
                "ticket": getattr(r, "order", None), "lot": p["lot"], "tp": p["tp"], "mesaj": getattr(r, "comment", None)}
