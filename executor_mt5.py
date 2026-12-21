"""
Executia in MetaTrader 5 (RoboForex).
Transforma un semnal analizat in ordine reale (sau le arata doar, in DRY_RUN).

IMPORTANT:
  - DRY_RUN=True (implicit) => NU pune niciun ordin, doar scrie ce AR pune.
  - functioneaza doar pe Windows, cu MT5 pornit si logat (pachetul MetaTrader5).
  - riscul si marimea lotului le regleaza Lucian in .env.
"""

import math
import logging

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

    def _risk_pct(self, sig):
        """AI alege riscul in intervalul [min, max] dupa cat de riscant e semnalul."""
        r = (sig.get("risk") or "").lower()
        if r == "low":
            return self.risk_max          # setup curat -> risc mai mare
        if r == "high":
            return self.risk_min          # riscant -> risc mai mic (mai prudent)
        return round((self.risk_min + self.risk_max) / 2, 2)  # medium/necunoscut -> mijloc

    # -- marimea lotului din risc --
    def _lot_for(self, bsymbol, entry_price, sl_price, risk_pct):
        if self.fixed_lot:
            return min(float(self.fixed_lot), self.max_lot)
        if self.dry or mt5 is None:
            return min(0.01, self.max_lot)  # valoare orientativa in simulare
        info = mt5.symbol_info(bsymbol)
        acc = mt5.account_info()
        if not info or not acc:
            return 0.01
        risk_money = acc.balance * risk_pct / 100.0
        dist = abs(entry_price - sl_price)
        if dist <= 0:
            return info.volume_min
        # valoarea unui "point" pentru 1 lot
        tick_val = info.trade_tick_value
        tick_size = info.trade_tick_size or info.point
        loss_per_lot = (dist / tick_size) * tick_val
        if loss_per_lot <= 0:
            return info.volume_min
        lot = risk_money / loss_per_lot
        # rotunjim la pasul lotului
        step = info.volume_step or 0.01
        lot = math.floor(lot / step) * step
        lot = max(info.volume_min, min(lot, self.max_lot, info.volume_max))
        return round(lot, 2)

    # -- executie --
    def execute(self, sig):
        """sig = rezultatul din parser.parse_signal. Pune cate un ordin pe fiecare TP."""
        bsymbol = self._broker_symbol(sig["symbol"])
        tps = sig["tps"]
        sl = sig["sl"]
        side = sig["side"]
        otype = sig["order_type"]

        # ne asiguram ca simbolul exista si e pornit la broker
        if not self.dry and mt5 is not None:
            if not mt5.symbol_select(bsymbol, True):
                log.error("Simbolul %s nu exista la broker - semnal SARIT.", bsymbol)
                return {"error": f"symbol {bsymbol} inexistent"}

        # pretul de referinta: entry (sau mijlocul zonei)
        ref = sig["entry"]
        if ref is None and not self.dry and mt5 is not None:
            tick = mt5.symbol_info_tick(bsymbol)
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

        rp = self._risk_pct(sig)
        log.info("Risc ales: %.1f%% (semnal evaluat ca risc=%s)", rp, sig.get("risk") or "necunoscut")
        n = max(1, len(tps))
        total_lot = self._lot_for(bsymbol, ref or 0, sl or 0, rp)
        per = max(0.01, round(total_lot / n, 2)) if total_lot else 0.01

        plan = []
        for i, tp in enumerate(tps, 1):
            plan.append({
                "symbol": bsymbol, "side": side, "type": otype,
                "lot": per, "entry": ref, "sl": sl, "tp": tp, "idx": i,
            })

        if self.dry:
            log.info("[DRY_RUN] AS PUNE %d ordine pe %s %s (%s), lot %.2f fiecare, SL %s:",
                     len(plan), side, bsymbol, otype, per, sl)
            for p in plan:
                log.info("   -> #%d  %s %s  lot %.2f  entry %s  SL %s  TP %s",
                         p["idx"], p["side"], p["symbol"], p["lot"], p["entry"], p["sl"], p["tp"])
            return {"dry_run": True, "orders": plan}

        results = []
        for p in plan:
            results.append(self._send_one(p))
        return {"dry_run": False, "orders": results}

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
            "comment": f"copier TP{p['idx']}",
            "type_time": mt5.ORDER_TIME_GTC,
            "type_filling": mt5.ORDER_FILLING_IOC,
        }
        r = mt5.order_send(req)
        ok = r and r.retcode == mt5.TRADE_RETCODE_DONE
        log.info("ordin #%d %s: %s", p["idx"], "OK" if ok else "ESEC",
                 getattr(r, "comment", r))
        return {"idx": p["idx"], "ok": bool(ok), "retcode": getattr(r, "retcode", None)}
